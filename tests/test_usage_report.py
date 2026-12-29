import json
import tempfile
import unittest
from pathlib import Path

from usage_report import load_records, summarize


class UsageReportTests(unittest.TestCase):
    def test_summarize_token_usage_by_model(self):
        records = [{
            "event": "response_received",
            "model": "model-a",
            "input_tokens": 100,
            "output_tokens": 40,
            "input_tokens_details": {"cached_tokens": 25},
            "output_tokens_details": {"reasoning_tokens": 10},
            "web_search_call_items": 2,
        }, {
            "event": "http_error",
            "model": "model-a",
        }]
        result = summarize(records)
        self.assertEqual(result["response_count"], 1)
        self.assertEqual(result["http_errors"], 1)
        self.assertEqual(result["models"]["model-a"]["input_tokens"], 100)
        self.assertEqual(result["models"]["model-a"]["cached_input_tokens"], 25)
        self.assertEqual(result["models"]["model-a"]["reasoning_tokens"], 10)
        self.assertEqual(result["models"]["model-a"]["web_search_call_items"], 2)

    def test_summarize_detects_repeated_searches_and_sources(self):
        records = [
            {
                "event": "response_received",
                "web_search_actions": [{
                    "type": "search",
                    "queries": ["NFL underdog win rate 2026"],
                    "source_urls": ["https://example.com/nfl-underdogs"],
                }],
            },
            {
                "event": "response_received",
                "web_search_actions": [{
                    "type": "search",
                    "queries": ["  nfl   underdog win rate 2026 "],
                    "source_urls": ["https://example.com/nfl-underdogs"],
                }],
            },
        ]
        result = summarize(records)
        self.assertEqual(result["search_query_count"], 2)
        self.assertEqual(result["unique_search_query_count"], 1)
        self.assertEqual(
            result["repeated_search_queries"]["nfl underdog win rate 2026"], 2
        )
        self.assertEqual(
            result["repeated_source_urls"]["https://example.com/nfl-underdogs"], 2
        )

    def test_load_records_skips_malformed_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage.jsonl"
            path.write_text(
                json.dumps({"event": "response_received"}) + "\nnot-json\n",
                encoding="utf-8",
            )
            self.assertEqual(len(load_records(path)), 1)


if __name__ == "__main__":
    unittest.main()


class PairedUsageTests(unittest.TestCase):
    def test_compare_same_event_and_model_only(self):
        from usage_report import compare_modes
        common = {"event": "response_received", "response_status": "completed",
                  "event_id": "123", "model": "m", "input_tokens": 100,
                  "output_tokens": 50, "weekly_research_mode": "collected"}
        pairs = compare_modes([common,
            {**common, "independent_context_enabled": True, "weekly_research_mode": "reused"},
            {**common, "event_id": "456", "independent_context_enabled": True},
            {**common, "model": "other", "independent_context_enabled": True}])
        self.assertEqual(len(pairs), 1)
        self.assertFalse(pairs[0]["same_weekly_research_mode"])
