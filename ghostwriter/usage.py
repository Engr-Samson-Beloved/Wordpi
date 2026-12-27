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


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def record(*, model, purpose, elapsed, input_chars, output_chars, provider_usage=None, status="ok",
           finish_reason=None, output_limit=None, system_chars=None, prompt_chars=None):
    reported = provider_usage if isinstance(provider_usage, dict) else {}
    input_tokens = _count(reported.get("prompt_tokens", reported.get("input_tokens")))
    output_tokens = _count(reported.get("completion_tokens", reported.get("output_tokens")))
    total = _count(reported.get("total_tokens"))
    if total is None and input_tokens is not None and output_tokens is not None:
        total = input_tokens + output_tokens
    details = reported.get("completion_tokens_details") or reported.get("output_tokens_details") or {}
    reasoning = _count(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    entry = {
        "time": datetime.now(timezone.utc).isoformat(), "model": model, "purpose": purpose,
        "status": status, "seconds": round(elapsed, 3), "input_chars": input_chars,
        "output_chars": output_chars, "input_tokens": input_tokens, "output_tokens": output_tokens,
        "total_tokens": total, "reasoning_tokens": reasoning,
        "finish_reason": finish_reason, "output_limit": output_limit,
        "system_chars": system_chars, "prompt_chars": prompt_chars,
    }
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


def summarize(day=None):
    day = day or datetime.now(timezone.utc).date().isoformat()
    groups = defaultdict(lambda: {"calls": 0, "reported_tokens": 0, "input_tokens": 0,
                                  "output_tokens": 0, "unreported_calls": 0, "errors": 0})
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
