"""Summarize local OpenAI API usage telemetry without estimating provider charges."""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path


def usage_log_path() -> Path:
    return Path.home() / ".betting_spreads" / "api_usage.jsonl"


def load_records(path: Path | None = None) -> list[dict]:
    source = path or usage_log_path()
    if not source.is_file():
        return []
    records = []
    for line in source.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def summarize(records: list[dict]) -> dict:
    responses = [r for r in records if r.get("event") == "response_received"]
    by_model = defaultdict(lambda: {
        "responses": 0, "input_tokens": 0, "output_tokens": 0,
        "cached_input_tokens": 0, "reasoning_tokens": 0,
        "web_search_call_items": 0,
    })
    for record in responses:
        model = record.get("model") or "unknown"
        row = by_model[model]
        row["responses"] += 1
        row["input_tokens"] += int(record.get("input_tokens") or 0)
        row["output_tokens"] += int(record.get("output_tokens") or 0)
        row["cached_input_tokens"] += int(
            (record.get("input_tokens_details") or {}).get("cached_tokens") or 0
        )
        row["reasoning_tokens"] += int(
            (record.get("output_tokens_details") or {}).get("reasoning_tokens") or 0
        )
        row["web_search_call_items"] += int(record.get("web_search_call_items") or 0)
    return {
        "response_count": len(responses),
        "http_errors": sum(r.get("event") == "http_error" for r in records),
        "transport_errors": sum(r.get("event") == "transport_error" for r in records),
        "models": dict(by_model),
    }


def main() -> int:
    path = usage_log_path()
    records = load_records(path)
    summary = summarize(records)
    print(f"Usage ledger: {path}")
    print(f"Successful API responses recorded: {summary['response_count']}")
    print(f"HTTP errors: {summary['http_errors']}")
    print(f"Transport errors: {summary['transport_errors']}")
    if not summary["response_count"]:
        print("No API response usage has been recorded yet.")
        return 0
    for model, values in summary["models"].items():
        print(f"\\nModel: {model}")
        for key, value in values.items():
            print(f"  {key.replace('_', ' ')}: {value}")
    print("\\nNote: web_search_call_items are response telemetry, not a billable search count.")
    print("Token totals are usage data, not a dollar-cost estimate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
