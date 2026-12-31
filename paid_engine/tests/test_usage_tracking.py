import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_analysis


class UsageTrackingTests(unittest.TestCase):
    def test_usage_records_append_as_jsonl(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage.jsonl"
            with patch.object(ai_analysis, "_usage_log_path", return_value=path):
                ai_analysis._record_api_usage({"event": "response_received", "total_tokens": 123})
                ai_analysis._record_api_usage({"event": "analysis_validated", "total_tokens": 123})

            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn('"total_tokens": 123', lines[0])
            self.assertIn('"analysis_validated"', lines[1])

    def test_usage_ledger_failure_does_not_raise(self):
        with patch.object(ai_analysis, "_usage_log_path", side_effect=OSError("read-only")):
            ai_analysis._record_api_usage({"event": "response_received"})

    def test_broken_stdout_does_not_raise(self):
        class BrokenOutput:
            def write(self, value):
                raise BrokenPipeError("pipe closed")

            def flush(self):
                raise BrokenPipeError("pipe closed")

        with patch.object(ai_analysis.sys, "stdout", BrokenOutput()):
            ai_analysis._safe_usage_print({"total_tokens": 123})


if __name__ == "__main__":
    unittest.main()
