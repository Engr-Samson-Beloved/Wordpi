#!/usr/bin/env python3
"""Summarize preservation, change, latency, and repeatability diagnostics."""

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from statistics import mean


NUMBER = re.compile(r"(?<![A-Za-z])\d+(?:[,.]\d+)*(?:\s?%|\s?percent)?(?![A-Za-z])", re.I)
CITATION = re.compile(r"\([^()]*\b(?:19|20)\d{2}\b[^()]*\)|\[\d+(?:[\s,\-–]+\d+)*\]")


def ratio(left, right):
    return SequenceMatcher(None, left.casefold(), right.casefold()).ratio()


def containment(source, output, pattern):
    wanted = Counter(pattern.findall(source))
    found = Counter(pattern.findall(output))
    total = sum(wanted.values())
    if total == 0:
        return None
    return sum(min(count, found[item]) for item, count in wanted.items()) / total


def read_rows(path):
    with Path(path).open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input")
    parser.add_argument("--output", required=True)
    parser.add_argument("--summary-output")
    args = parser.parse_args()
    rows = [row for row in read_rows(args.input) if row.get("output") and not row.get("error")]
    by_sample = defaultdict(list)
    category_by_sample = {}
    scored = []
    for row in rows:
        source, output, reference = row.get("input", ""), row["output"], row.get("reference", "")
        numbers = containment(source, output, NUMBER)
        citations = containment(source, output, CITATION)
        usage = row.get("usage") or {}
        number_anchors = len(NUMBER.findall(source))
        citation_anchors = len(CITATION.findall(source))
        scored_row = {
            "sample_id": row.get("sample_id"),
            "category": row.get("category"),
            "model": row.get("model"),
            "run_index": row.get("run_index"),
            "latency_seconds": row.get("latency_seconds"),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "input_words": len(source.split()),
            "output_words": len(output.split()),
            "output_words_per_second": round(len(output.split()) / row["latency_seconds"], 3)
            if row.get("latency_seconds") else None,
            "char_similarity_to_input": round(ratio(source, output), 4),
            "char_similarity_to_human_reference": round(ratio(reference, output), 4) if reference else None,
            "number_anchors": number_anchors,
            "number_retention": round(numbers, 4) if numbers is not None else None,
            "citation_anchors": citation_anchors,
            "citation_retention": round(citations, 4) if citations is not None else None,
        }
        scored.append(scored_row)
        by_sample[(row.get("model"), row.get("sample_id"))].append(output)
        category_by_sample[(row.get("model"), row.get("sample_id"))] = row.get("category")

    stability = {}
    for key, outputs in by_sample.items():
        pairs = [ratio(outputs[i], outputs[j]) for i in range(len(outputs)) for j in range(i + 1, len(outputs))]
        if pairs:
            stability[key] = mean(pairs)

    summary = defaultdict(list)
    for row in scored:
        summary[(row["model"], row["category"])].append(row)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as stream:
        fields = list(scored[0]) if scored else ["model", "category", "runs"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(scored)

    print("model,category,runs,mean_latency,number_retention,citation_retention,reference_similarity,repeatability")
    summary_rows = []
    for (model, category), values in sorted(summary.items()):
        latencies = [row["latency_seconds"] for row in values if row["latency_seconds"] is not None]
        speeds = [row["output_words_per_second"] for row in values if row["output_words_per_second"] is not None]
        ref_similarities = [row["char_similarity_to_human_reference"] for row in values
                            if row["char_similarity_to_human_reference"] is not None]
        input_similarities = [row["char_similarity_to_input"] for row in values]
        number_scores = [row["number_retention"] for row in values if row["number_retention"] is not None]
        citation_scores = [row["citation_retention"] for row in values if row["citation_retention"] is not None]
        sample_stability = [
            score for (m, sample_id), score in stability.items()
            if m == model and category_by_sample.get((m, sample_id)) == category
        ]
        summary_rows.append({
            "model": model,
            "category": category,
            "successful_runs": len(values),
            "unique_samples": len({row["sample_id"] for row in values}),
            "mean_latency_seconds": round(mean(latencies), 3) if latencies else None,
            "mean_output_words_per_second": round(mean(speeds), 3) if speeds else None,
            "number_anchor_runs": sum(row["number_anchors"] > 0 for row in values),
            "number_retention": round(mean(number_scores), 4) if number_scores else None,
            "citation_anchor_runs": sum(row["citation_anchors"] > 0 for row in values),
            "citation_retention": round(mean(citation_scores), 4) if citation_scores else None,
            "mean_char_similarity_to_input": round(mean(input_similarities), 4) if input_similarities else None,
            "mean_char_similarity_to_human_reference": round(mean(ref_similarities), 4) if ref_similarities else None,
            "mean_repeatability_char_similarity": round(mean(sample_stability), 4) if sample_stability else None,
        })
        print(",".join([
            str(model), str(category), str(len(values)),
            f"{mean(latencies):.3f}" if latencies else "",
            f"{mean(number_scores):.3f}" if number_scores else "",
            f"{mean(citation_scores):.3f}" if citation_scores else "",
            f"{mean(ref_similarities):.3f}" if ref_similarities else "",
            f"{mean(sample_stability):.3f}" if sample_stability else "",
        ]))

    if args.summary_output:
        summary_path = Path(args.summary_output)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        fields = list(summary_rows[0]) if summary_rows else ["model", "category", "successful_runs"]
        with summary_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(summary_rows)


if __name__ == "__main__":
    main()
