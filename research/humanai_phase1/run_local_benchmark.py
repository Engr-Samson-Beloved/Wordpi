#!/usr/bin/env python3
"""Run a repeatable local-model benchmark through llama-server's OpenAI API."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import random
import time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError


def load_samples(path):
    with Path(path).open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def choose_samples(samples, limit, seed, category):
    if category:
        samples = [sample for sample in samples if sample.get("category") == category]
    if not limit or limit >= len(samples):
        return samples
    grouped = {}
    for sample in samples:
        grouped.setdefault(sample.get("category", "other"), []).append(sample)
    rng = random.Random(seed)
    for values in grouped.values():
        rng.shuffle(values)
    selected = []
    categories = sorted(grouped)
    while len(selected) < limit:
        added = False
        for name in categories:
            if grouped[name] and len(selected) < limit:
                selected.append(grouped[name].pop())
                added = True
        if not added:
            break
    return selected


def call_model(base_url, model, system_prompt, text, temperature, top_p, max_tokens, timeout):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": text},
        ],
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
    }
    request = Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    with urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8"))
    elapsed = time.monotonic() - started
    choice = result.get("choices", [{}])[0]
    message = choice.get("message", {})
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content or "").strip(), elapsed, result.get("usage"), choice.get("finish_reason")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--system-prompt", required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:19031/v1")
    parser.add_argument("--model", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--category")
    parser.add_argument("--split", choices=("train", "prompt_dev", "evaluation"))
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--seed", type=int, default=41)
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument("--top-p", type=float, default=0.9)
    parser.add_argument("--max-tokens", type=int, default=700)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--runtime-version", default="not recorded")
    parser.add_argument("--fresh", action="store_true", help="replace the output file instead of resuming it")
    args = parser.parse_args()

    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.limit < 0:
        parser.error("--limit must be zero (all samples) or a positive count")

    system_prompt = Path(args.system_prompt).read_text(encoding="utf-8").strip()
    prompt_sha256 = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()
    all_samples = load_samples(args.dataset)
    if args.split:
        all_samples = [sample for sample in all_samples if sample.get("split") == args.split]
    samples = choose_samples(all_samples, args.limit, args.seed, args.category)
    if not samples:
        parser.error("no samples matched the requested category and limit")
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    completed = set()
    if output_path.exists() and not args.fresh:
        for existing in load_samples(output_path):
            if existing.get("model") == args.model and not existing.get("error") and existing.get("output"):
                completed.add((str(existing.get("sample_id")), int(existing.get("run_index", 0))))
    mode = "w" if args.fresh else "a"
    remaining = sum(
        (str(sample.get("id")), run_index) not in completed
        for sample in samples
        for run_index in range(1, args.runs + 1)
    )
    written = 0
    with output_path.open(mode, encoding="utf-8") as stream:
        for sample in samples:
            for run_index in range(1, args.runs + 1):
                key = (str(sample.get("id")), run_index)
                if key in completed:
                    continue
                record = {
                    "sample_id": sample.get("id"),
                    "category": sample.get("category", "other"),
                    "model": args.model,
                    "run_index": run_index,
                    "started_at_utc": datetime.now(timezone.utc).isoformat(),
                    "runtime_version": args.runtime_version,
                    "base_url": args.base_url,
                    "system_prompt_path": str(Path(args.system_prompt)),
                    "system_prompt_sha256": prompt_sha256,
                    "settings": {
                        "temperature": args.temperature,
                        "top_p": args.top_p,
                        "max_tokens": args.max_tokens,
                        "timeout_seconds": args.timeout,
                        "seed": "server default",
                    },
                    "input": sample.get("input", ""),
                    "reference": sample.get("output", ""),
                }
                try:
                    output, latency, usage, finish_reason = call_model(
                        args.base_url,
                        args.model,
                        system_prompt,
                        record["input"],
                        args.temperature,
                        args.top_p,
                        args.max_tokens,
                        args.timeout,
                    )
                    record.update({
                        "output": output,
                        "latency_seconds": round(latency, 3),
                        "usage": usage,
                        "finish_reason": finish_reason,
                    })
                except Exception as error:
                    record["error"] = f"{type(error).__name__}: {error}"
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                stream.flush()
                written += 1
                print(f"{written}/{remaining} {record['sample_id']} run {run_index}" + (f" ERROR {record['error']}" if record.get("error") else ""), flush=True)


if __name__ == "__main__":
    main()
