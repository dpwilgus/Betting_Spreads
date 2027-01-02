"""Summarize local OpenAI API usage telemetry without estimating provider charges."""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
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
    query_counts = Counter()
    source_counts = Counter()
    for record in responses:
        for action in record.get("web_search_actions", []):
            for query in action.get("queries", []):
                normalized = " ".join(str(query).lower().split())
                if normalized:
                    query_counts[normalized] += 1
            for url in action.get("source_urls", []):
                if url:
                    source_counts[str(url)] += 1
    return {
        "response_count": len(responses),
        "http_errors": sum(r.get("event") == "http_error" for r in records),
        "transport_errors": sum(r.get("event") == "transport_error" for r in records),
        "search_query_count": sum(query_counts.values()),
        "unique_search_query_count": len(query_counts),
        "repeated_search_queries": {
            query: count for query, count in query_counts.most_common() if count > 1
        },
        "repeated_source_urls": {
            url: count for url, count in source_counts.most_common() if count > 1
        },
        "models": dict(by_model),
    }


def compare_modes(records: list[dict]) -> list[dict]:
    """Compare first recorded successful response by exact event and model.

    Different weekly-bundle settings are explicitly marked as confounded.
    Historical entries lacking event IDs cannot establish a paired run.
    """
    pairs = defaultdict(dict)
    for row in sorted(records, key=lambda r: str(r.get("recorded_at", ""))):
        event_id = str(row.get("event_id") or "")
        model = str(row.get("model") or "")
        if row.get("event") != "response_received" or row.get("response_status") != "completed" or not event_id.isdigit() or not model:
            continue
        if row.get("input_tokens") is None or row.get("output_tokens") is None:
            continue
        mode = "context" if row.get("independent_context_enabled") else "original"
        pairs[(event_id, model)].setdefault(mode, row)
    results = []
    for (event_id, model), modes in sorted(pairs.items()):
        if set(modes) != {"original", "context"}:
            continue
        original, context = modes["original"], modes["context"]
        def metrics(row):
            return {
                "input_tokens": row["input_tokens"],
                "cached_input_tokens": (row.get("input_tokens_details") or {}).get("cached_tokens"),
                "output_tokens": row["output_tokens"],
                "web_search_call_items": row.get("web_search_call_items"),
            }
        results.append({"event_id": event_id, "model": model, "matchup": original.get("matchup"),
                        "weekly_research_original": original.get("weekly_research_mode"),
                        "weekly_research_context": context.get("weekly_research_mode"),
                        "same_weekly_research_mode": bool(original.get("weekly_research_mode")) and original.get("weekly_research_mode") == context.get("weekly_research_mode"),
                        "original": metrics(original), "context": metrics(context)})
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("all", "original", "context"), default="all")
    parser.add_argument("--compare-modes", action="store_true", help="Compare same-event, same-model completed responses.")
    parser.add_argument("--matchup", help="Filter to one exact matchup (case insensitive).")
    parser.add_argument("--since", help="Only records on or after this ISO UTC date/time.")
    args = parser.parse_args()
    path = usage_log_path()
    records = load_records(path)
    if args.mode != "all":
        records = [r for r in records if bool(r.get("independent_context_enabled")) == (args.mode == "context")]
    if args.matchup:
        records = [r for r in records if str(r.get("matchup", "")).casefold() == args.matchup.casefold()]
    if args.since:
        records = [r for r in records if str(r.get("recorded_at", "")) >= args.since]
    if args.compare_modes:
        if args.mode != "all":
            parser.error("--compare-modes requires --mode all")
        comparisons = compare_modes(records)
        print(f"Paired completed response comparisons: {len(comparisons)}")
        for pair in comparisons:
            print(f"\n{pair['matchup']} | event {pair['event_id']} | {pair['model']}")
            print(f"Original: {pair['original']}")
            print(f"Context:  {pair['context']}")
            print(f"Weekly research mode: {pair['weekly_research_original']} vs {pair['weekly_research_context']}")
            if not pair["same_weekly_research_mode"]:
                print("Different weekly research requirements: costs are not an isolated context comparison.")
        print("Telemetry only; use actual API billing for charges. No API requests made.")
        return 0
    summary = summarize(records)
    print(f"Usage ledger: {path}")
    print(f"Successful API responses recorded: {summary['response_count']}")
    print(f"HTTP errors: {summary['http_errors']}")
    print(f"Transport errors: {summary['transport_errors']}")
    print(f"Search queries: {summary['search_query_count']} ({summary['unique_search_query_count']} unique)")
    if summary["repeated_search_queries"]:
        print("Repeated search queries:")
        for query, count in summary["repeated_search_queries"].items():
            print(f"  {count}x {query}")
    if summary["repeated_source_urls"]:
        print("Repeated source URLs:")
        for url, count in summary["repeated_source_urls"].items():
            print(f"  {count}x {url}")
    if not summary["response_count"]:
        print("No API response usage has been recorded yet.")
        return 0
    for model, values in summary["models"].items():
        print(f"\nModel: {model}")
        for key, value in values.items():
            print(f"  {key.replace('_', ' ')}: {value}")
    print("\nNote: web_search_call_items are response telemetry, not a billable search count.")
    print("Token totals are usage data, not a dollar-cost estimate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
