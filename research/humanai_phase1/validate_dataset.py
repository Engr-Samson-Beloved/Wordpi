#!/usr/bin/env python3
"""Check Phase 1 JSONL data for sample counts, categories, splits and consent."""

import argparse
import json
from collections import Counter
from pathlib import Path


CATEGORIES = {
    "academic",
    "technical",
    "business",
    "conversational",
    "creative",
    "nigerian_regional",
}
SPLITS = {"train", "prompt_dev", "evaluation"}
CONSENT_STATUSES = {"public_domain", "licensed", "consented", "pending_review"}
APPROVAL_STATUSES = {"pending", "approved_as_is", "edited_and_approved", "rejected"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", help="JSONL matching sample.schema.json")
    parser.add_argument("--minimum", type=int, default=100)
    args = parser.parse_args()

    errors = []
    rows = []
    with Path(args.dataset).open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as error:
                errors.append(f"line {line_number}: invalid JSON ({error.msg})")
                continue
            if not isinstance(row, dict):
                errors.append(f"line {line_number}: each JSONL row must be an object")
                continue
            rows.append(row)

    ids = [row.get("id") for row in rows]
    if len(ids) != len(set(ids)):
        errors.append("sample IDs must be unique")
    for row in rows:
        ident = row.get("id", "<missing id>")
        if not isinstance(row.get("input"), str) or not row["input"].strip():
            errors.append(f"{ident}: missing input text")
        if row.get("category") not in CATEGORIES:
            errors.append(f"{ident}: category must be one of {', '.join(sorted(CATEGORIES))}")
        if row.get("split") not in SPLITS:
            errors.append(f"{ident}: split must be one of {', '.join(sorted(SPLITS))}")
        if not isinstance(row.get("source_provenance"), str) or not row["source_provenance"].strip():
            errors.append(f"{ident}: missing source provenance")
        if row.get("consent_status") not in CONSENT_STATUSES:
            errors.append(f"{ident}: consent_status must be one of {', '.join(sorted(CONSENT_STATUSES))}")
        if row.get("consent_status") == "pending_review":
            errors.append(f"{ident}: rights/consent review is still pending")
        approval = row.get("approval_status")
        if approval is not None and approval not in APPROVAL_STATUSES:
            errors.append(f"{ident}: unsupported approval_status")
        target_rewrite = row.get("target_rewrite")
        if approval in {"approved_as_is", "edited_and_approved"} and (
                not isinstance(target_rewrite, str) or not target_rewrite.strip()):
            errors.append(f"{ident}: an approved sample needs its exact accepted target_rewrite")
        if row.get("split") == "train" and approval in {"pending", "rejected"}:
            errors.append(f"{ident}: pending or rejected output cannot be a positive training example")
    category_counts = Counter(row.get("category", "missing") for row in rows)
    split_counts = Counter(row.get("split", "missing") for row in rows)
    if len(rows) < args.minimum:
        errors.append(f"only {len(rows)} rows found, fewer than the required {args.minimum}")
    missing_categories = CATEGORIES - set(category_counts)
    if missing_categories:
        errors.append("missing required categories: " + ", ".join(sorted(missing_categories)))
    missing_splits = SPLITS - set(split_counts)
    if missing_splits:
        errors.append("missing required splits: " + ", ".join(sorted(missing_splits)))

    print(f"Samples: {len(rows)}")
    print("Categories: " + ", ".join(f"{key}={category_counts.get(key, 0)}" for key in sorted(CATEGORIES)))
    print("Splits: " + ", ".join(f"{key}={split_counts.get(key, 0)}" for key in sorted(SPLITS)))
    if errors:
        print(f"Validation failed with {len(errors)} issue(s):")
        for error in errors:
            print(f"- {error}")
        raise SystemExit(1)
    print("Dataset passed Phase 1 checks.")


if __name__ == "__main__":
    main()
