#!/usr/bin/env python3
"""Create a model-blinded CSV for human review of benchmark rewrites."""

import argparse
import csv
import hashlib
import json
import random
from pathlib import Path


RATING_FIELDS = [
    "meaning_preservation_1_5",
    "author_voice_similarity_1_5",
    "naturalness_readability_1_5",
    "facts_citations_1_5",
    "repeatability_1_5",
    "grammar_coherence_1_5",
    "notes",
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="JSONL produced by run_local_benchmark.py")
    parser.add_argument("--output", required=True, help="blind review CSV")
    parser.add_argument("--key-output", required=True, help="private mapping from review IDs to model runs")
    parser.add_argument("--seed", type=int, default=41)
    args = parser.parse_args()

    latest_success = {}
    with Path(args.input).open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("error") or not row.get("output"):
                continue
            identity = (row.get("model"), row.get("sample_id"), row.get("run_index"))
            latest_success[identity] = row

    rows = list(latest_success.values())
    rng = random.Random(args.seed)
    rng.shuffle(rows)
    blind_rows, key_rows = [], []
    for row in rows:
        identity = "|".join(str(row.get(k, "")) for k in ("model", "sample_id", "run_index"))
        digest = hashlib.sha256(identity.encode()).hexdigest()[:10].upper()
        review_id = f"R-{digest}"
        blind_rows.append({
            "review_id": review_id,
            "sample_id": row.get("sample_id", ""),
            "category": row.get("category", ""),
            "source_text": row.get("input", ""),
            "rewritten_text": row.get("output", ""),
            **{field: "" for field in RATING_FIELDS},
        })
        key_rows.append({
            "review_id": review_id,
            "model": row.get("model", ""),
            "sample_id": row.get("sample_id", ""),
            "run_index": row.get("run_index", ""),
        })

    output = Path(args.output)
    key_output = Path(args.key_output)
    output.parent.mkdir(parents=True, exist_ok=True)
    key_output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(blind_rows[0]) if blind_rows else ["review_id"] + RATING_FIELDS)
        writer.writeheader()
        writer.writerows(blind_rows)
    with key_output.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=["review_id", "model", "sample_id", "run_index"])
        writer.writeheader()
        writer.writerows(key_rows)
    print(f"Wrote {len(blind_rows)} blind review rows to {output}")
    print(f"Keep the model key private at {key_output}")


if __name__ == "__main__":
    main()
