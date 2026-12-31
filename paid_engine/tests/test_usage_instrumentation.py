import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_analysis


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class UsageInstrumentationTests(unittest.TestCase):
    def test_usage_is_persisted_before_output_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            instructions = root / "instructions.md"
            instructions.write_text("test instructions", encoding="utf-8")
            ledger = root / "api_usage.jsonl"
            response_payload = {
                "id": "resp_test_123",
                "model": "test-model",
                "status": "completed",
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 30,
                    "total_tokens": 150,
                    "input_tokens_details": {"cached_tokens": 20},
                    "output_tokens_details": {"reasoning_tokens": 10},
                },
                "output": [],
            }
            with (
                patch.object(ai_analysis, "_resource_path", return_value=instructions),
                patch.object(ai_analysis, "_usage_log_path", return_value=ledger),
                patch.object(ai_analysis.urllib.request, "urlopen", return_value=FakeResponse(response_payload)),
                patch.object(ai_analysis, "_safe_usage_print"),
            ):
                with self.assertRaisesRegex(RuntimeError, "no structured analysis text"):
                    ai_analysis.analyze_game(
                        {
                            "Away Team": "Away",
                            "Home Team": "Home",
                            "Game Date (ET)": "Test kickoff",
                            "Betting Line": "Unavailable",
                            "Game Status": "Scheduled",
                            "weekly_slate": [],
                        },
                        "test-key",
                    )

            lines = ledger.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["response_id"], "resp_test_123")
            self.assertEqual(record["usage"]["total_tokens"], 150)
            self.assertEqual(record["event"], "response_received")

    def test_broken_stdout_does_not_raise(self):
        with patch("builtins.print", side_effect=BrokenPipeError):
            ai_analysis._safe_usage_print({"model": "test-model", "tokens": {}})


if __name__ == "__main__":
    unittest.main()
