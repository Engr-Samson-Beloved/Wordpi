"""Local, content-free FreeModel usage records."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading

_PATH = Path(__file__).resolve().parent.parent / "data" / "token_usage.jsonl"
_LOCK = threading.Lock()
_JOB_TOTALS = {}


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def record(*, model, purpose, elapsed, input_chars, output_chars, provider_usage=None, status="ok",
           finish_reason=None, output_limit=None, system_chars=None, prompt_chars=None,
           job_id=None, billable_plan_units=None, wallet_charged_units=None, output_words=0):
    reported = provider_usage if isinstance(provider_usage, dict) else {}
    input_tokens = _count(reported.get("prompt_tokens", reported.get("input_tokens")))
    output_tokens = _count(reported.get("completion_tokens", reported.get("output_tokens")))
    total = _count(reported.get("total_tokens"))
    if total is None and input_tokens is not None and output_tokens is not None:
        total = input_tokens + output_tokens
    details = reported.get("completion_tokens_details") or reported.get("output_tokens_details") or {}
    reasoning = _count(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    if job_id is None:
        try:
            from . import billing
            _, job_id = billing.request_context()
        except Exception:
            job_id = None
    entry = {
        "time": datetime.now(timezone.utc).isoformat(), "model": model, "purpose": purpose,
        "status": status, "seconds": round(elapsed, 3), "input_chars": input_chars,
        "output_chars": output_chars, "output_words": max(0, int(output_words or 0)),
        "input_tokens": input_tokens, "output_tokens": output_tokens,
        "total_tokens": total, "reasoning_tokens": reasoning,
        "finish_reason": finish_reason, "output_limit": output_limit,
        "system_chars": system_chars, "prompt_chars": prompt_chars,
        "job_id": job_id, "billable_plan_units": billable_plan_units,
        "wallet_charged_units": wallet_charged_units,
    }
    if job_id:
        with _LOCK:
            job_total = _JOB_TOTALS.setdefault(job_id, {
                "calls": 0, "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
                "reported_tokens": 0, "unreported_calls": 0, "errors": 0,
                "plan_units": 0, "wallet_charged_units": 0, "output_words": 0,
            })
            job_total["calls"] += 1
            job_total["errors"] += status != "ok"
            job_total["input_tokens"] += input_tokens or 0
            job_total["output_tokens"] += output_tokens or 0
            job_total["output_words"] += max(0, int(output_words or 0))
            job_total["reasoning_tokens"] += reasoning or 0
            if total is None:
                job_total["unreported_calls"] += 1
            else:
                job_total["reported_tokens"] += total
            if billable_plan_units is not None:
                job_total["plan_units"] += billable_plan_units
            if wallet_charged_units is not None:
                job_total["wallet_charged_units"] += wallet_charged_units
    try:
        with _LOCK:
            _PATH.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, (json.dumps(entry) + "\n").encode("utf8"))
            finally:
                os.close(fd)
    except OSError:
        pass  # Accounting must never interrupt a rewrite.


def job_summary(job_id):
    with _LOCK:
        total = dict(_JOB_TOTALS.get(job_id, {}))
        if not total and _PATH.exists():
            total = {
                "calls": 0, "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
                "reported_tokens": 0, "unreported_calls": 0, "errors": 0,
                "plan_units": 0, "wallet_charged_units": 0, "output_words": 0,
            }
            try:
                with _PATH.open(encoding="utf8") as stream:
                    for line in stream:
                        try:
                            entry = json.loads(line)
                        except (ValueError, TypeError):
                            continue
                        if entry.get("job_id") != job_id:
                            continue
                        total["calls"] += 1
                        total["errors"] += entry.get("status") != "ok"
                        total["input_tokens"] += entry.get("input_tokens") or 0
                        total["output_tokens"] += entry.get("output_tokens") or 0
                        total["output_words"] += entry.get("output_words") or 0
                        total["reasoning_tokens"] += entry.get("reasoning_tokens") or 0
                        if entry.get("total_tokens") is None:
                            total["unreported_calls"] += 1
                        else:
                            total["reported_tokens"] += entry["total_tokens"]
                        total["plan_units"] += entry.get("billable_plan_units") or 0
                        total["wallet_charged_units"] += entry.get("wallet_charged_units") or 0
            except OSError:
                total = {}
            if total and not total["calls"]:
                total = {}
            elif total:
                _JOB_TOTALS[job_id] = dict(total)
    if not total:
        return {
            "calls": 0, "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "reported_tokens": 0, "unreported_calls": 0, "errors": 0,
            "plan_units": 0, "wallet_charged_units": 0, "output_words": 0,
        }
    return total


def forget_job(job_id):
    with _LOCK:
        _JOB_TOTALS.pop(job_id, None)


def summarize(day=None):
    day = day or datetime.now(timezone.utc).date().isoformat()
    groups = defaultdict(lambda: {"calls": 0, "reported_tokens": 0, "input_tokens": 0,
                                  "output_tokens": 0, "output_words": 0, "plan_units": 0,
                                  "wallet_charged_units": 0, "unreported_calls": 0, "errors": 0})
    if not _PATH.exists():
        return {}
    with _PATH.open(encoding="utf8") as stream:
        for line in stream:
            try:
                entry = json.loads(line)
                if not entry["time"].startswith(day):
                    continue
                group = groups[entry["purpose"]]
                group["calls"] += 1
                group["errors"] += entry["status"] != "ok"
                group["input_tokens"] += entry.get("input_tokens") or 0
                group["output_tokens"] += entry.get("output_tokens") or 0
                group["output_words"] += entry.get("output_words") or 0
                group["plan_units"] += entry.get("billable_plan_units") or 0
                group["wallet_charged_units"] += entry.get("wallet_charged_units") or 0
                if entry["total_tokens"] is None:
                    group["unreported_calls"] += 1
                else:
                    group["reported_tokens"] += entry["total_tokens"]
            except (ValueError, KeyError, TypeError):
                continue
    return dict(groups)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Summarize locally reported FreeModel tokens in UTC.")
    parser.add_argument("--day", help="UTC date in YYYY-MM-DD format")
    args = parser.parse_args()
    print(json.dumps(summarize(args.day), indent=2))
