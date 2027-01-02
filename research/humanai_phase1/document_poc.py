#!/usr/bin/env python3
"""Plain-text chunk/recovery POC using a local OpenAI-compatible model server."""

import argparse
from bisect import bisect_left
from datetime import datetime, timezone
import hashlib
import json
import re
import sys
from pathlib import Path

from run_local_benchmark import call_model


WORD = re.compile(r"\S+")
PARAGRAPH_BREAK = re.compile(r"(?:\r?\n[ \t]*){2,}")
SENTENCE_BREAK = re.compile(r"[.!?][\"')\]]*(?=\s|$)")


def smart_chunks(text, target_words=300):
    """Split at paragraph/sentence boundaries near the target while preserving source bytes."""
    if target_words < 1:
        raise ValueError("target_words must be positive")
    words = list(WORD.finditer(text))
    if not words:
        return []
    word_starts = [match.start() for match in words]
    word_ends = [match.end() for match in words]
    paragraph_ends = [match.end() for match in PARAGRAPH_BREAK.finditer(text)]
    sentence_ends = [match.end() for match in SENTENCE_BREAK.finditer(text)]

    chunks = []
    cursor = 0
    start_word = 0
    while start_word < len(words):
        stop_word = min(start_word + target_words, len(words))
        target_char = len(text) if stop_word == len(words) else word_ends[stop_word - 1]
        candidates = []
        for priority, boundaries in ((2, paragraph_ends), (1, sentence_ends)):
            right = bisect_left(boundaries, target_char + 1)
            candidates.extend((end, priority) for end in boundaries[:right] if end > cursor)
        viable = []
        for end, priority in candidates:
            words_in_chunk = bisect_left(word_ends, end) - start_word
            if words_in_chunk >= max(1, target_words // 2):
                viable.append((end, priority))
        if stop_word == len(words):
            end_char = len(text)
        elif viable:
            end_char = max(
                viable,
                key=lambda candidate: (
                    bisect_left(word_ends, candidate[0]) - start_word,
                    candidate[1],
                ),
            )[0]
        else:
            end_char = target_char

        if end_char <= cursor:
            end_char = target_char
        chunks.append(text[cursor:end_char])
        cursor = end_char
        start_word = bisect_left(word_starts, cursor)
    if cursor < len(text):
        chunks[-1] += text[cursor:]
    return chunks


def load_completed(path, doc_id, model, config_id):
    completed = {}
    if not path.exists():
        return completed
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if (row.get("doc_id") == doc_id and row.get("model") == model
                    and row.get("config_id") == config_id and row.get("output") and not row.get("error")):
                completed[int(row["chunk_index"])] = row
    return completed


def atomic_write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(path.name + ".tmp")
    temporary_path.write_text(text, encoding="utf-8")
    temporary_path.replace(path)


def export_partial(chunks, completed, output_path, status_path, doc_id, model, config_id):
    first_missing = next((index for index in range(len(chunks)) if index not in completed), None)
    assembled = []
    for index, source in enumerate(chunks):
        row = completed.get(index)
        if row:
            rewritten = str(row.get("output", ""))
            prefix = source[:len(source) - len(source.lstrip(" \t\r\n"))]
            suffix = source[len(source.rstrip(" \t\r\n")):]
            assembled.append(prefix + rewritten.strip(" \t\r\n") + suffix)
        else:
            assembled.append(source)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(output_path, "".join(assembled))
    status = {
        "doc_id": doc_id,
        "model": model,
        "config_id": config_id,
        "chunk_count": len(chunks),
        "completed_chunks": len(completed),
        "first_unprocessed_chunk": first_missing,
        "complete": first_missing is None,
    }
    atomic_write_text(status_path, json.dumps(status, indent=2) + "\n")
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="plain-text source document")
    parser.add_argument("--system-prompt", required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:19032/v1")
    parser.add_argument("--model", required=True)
    parser.add_argument("--results", required=True, help="append-only chunk JSONL")
    parser.add_argument("--partial-output", required=True, help="export, with unprocessed source preserved")
    parser.add_argument("--status-output", required=True)
    parser.add_argument("--target-words", type=int, default=300)
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument("--top-p", type=float, default=0.9)
    parser.add_argument("--max-tokens", type=int, default=700)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--runtime-version", default="not recorded")
    parser.add_argument("--max-new-chunks", type=int, help="stop cleanly after this many new chunks, for interruption tests")
    args = parser.parse_args()

    source_path = Path(args.source)
    text = source_path.read_text(encoding="utf-8")
    chunks = smart_chunks(text, args.target_words)
    if not chunks:
        parser.error("source document is empty")
    prompt = Path(args.system_prompt).read_text(encoding="utf-8").strip()
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    doc_id = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    config_data = json.dumps({
        "model": args.model,
        "runtime_version": args.runtime_version,
        "base_url": args.base_url,
        "prompt_sha256": prompt_hash,
        "target_words": args.target_words,
        "temperature": args.temperature,
        "top_p": args.top_p,
        "max_tokens": args.max_tokens,
    }, sort_keys=True)
    config_id = hashlib.sha256(config_data.encode("utf-8")).hexdigest()[:16]
    results_path = Path(args.results)
    completed = load_completed(results_path, doc_id, args.model, config_id)
    pending = [index for index in range(len(chunks)) if index not in completed]
    if args.max_new_chunks is not None:
        pending = pending[:max(0, args.max_new_chunks)]

    results_path.parent.mkdir(parents=True, exist_ok=True)
    failure = None
    with results_path.open("a", encoding="utf-8") as stream:
        for index in pending:
            row = {
                "doc_id": doc_id,
                "config_id": config_id,
                "started_at_utc": datetime.now(timezone.utc).isoformat(),
                "source_name": source_path.name,
                "chunk_index": index,
                "chunk_count": len(chunks),
                "chunk_words": len(chunks[index].split()),
                "model": args.model,
                "runtime_version": args.runtime_version,
                "base_url": args.base_url,
                "system_prompt_sha256": prompt_hash,
                "temperature": args.temperature,
                "top_p": args.top_p,
                "max_tokens": args.max_tokens,
                "source": chunks[index],
            }
            try:
                output, latency, usage, finish_reason = call_model(
                    args.base_url,
                    args.model,
                    prompt,
                    chunks[index],
                    args.temperature,
                    args.top_p,
                    args.max_tokens,
                    args.timeout,
                )
                if not output:
                    raise RuntimeError("model returned empty text")
                row.update({"output": output, "latency_seconds": round(latency, 3), "usage": usage, "finish_reason": finish_reason})
                completed[index] = row
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                stream.flush()
                print(f"chunk {index + 1}/{len(chunks)} rewritten in {latency:.2f}s", flush=True)
            except Exception as error:
                row["error"] = f"{type(error).__name__}: {error}"
                row["failed_at_utc"] = datetime.now(timezone.utc).isoformat()
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                stream.flush()
                failure = row["error"]
                print(f"chunk {index + 1}/{len(chunks)} failed: {failure}", file=sys.stderr, flush=True)
                break
            export_partial(chunks, completed, Path(args.partial_output), Path(args.status_output), doc_id, args.model, config_id)

    status = export_partial(chunks, completed, Path(args.partial_output), Path(args.status_output), doc_id, args.model, config_id)
    print(json.dumps(status, indent=2))
    if failure:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
