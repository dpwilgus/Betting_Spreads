import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import ai_analysis
import main


def valid_research():
    return {
        "verified": True,
        "season": 2026,
        "week": 12,
        "as_of": "2026-11-28",
        "underdog_outcomes": {
            "games_with_decided_underdog_result": 100,
            "underdog_wins": 38,
            "underdog_losses": 62,
            "underdog_pushes": 0,
            "outright_win_rate": 38.0,
            "games_with_decided_spread": 96,
            "underdog_covers": 47,
            "underdog_fails_to_cover": 49,
            "spread_pushes": 2,
            "cover_rate": 48.96,
            "counting_method": "One underdog per completed game; ties and spread pushes are excluded from their respective rate denominators.",
        },
        "slate_observations": "The supplied slate has a mix of favorites and underdogs.",
        "source_urls": ["https://example.com/underdog-records"],
        "data_gaps": [],
    }


class WeeklyResearchTests(unittest.TestCase):
    def setUp(self):
        self.slate = [
            {
                "Away Team": "Away A",
                "Home Team": "Home A",
                "event_start_utc": "2026-11-29T18:00:00Z",
            },
            {
                "Away Team": "Away B",
                "Home Team": "Home B",
                "event_start_utc": "2026-11-29T21:25:00Z",
            },
        ]

    def test_weekly_cache_key_uses_full_slate_identity(self):
        first = main._weekly_research_cache_path(2026, 12, self.slate)
        reversed_slate = main._weekly_research_cache_path(2026, 12, list(reversed(self.slate)))
        changed_slate = [dict(self.slate[0]), dict(self.slate[1])]
        changed_slate[1]["Home Team"] = "Different Home"
        changed = main._weekly_research_cache_path(2026, 12, changed_slate)

        self.assertEqual(first, reversed_slate)
        self.assertNotEqual(first, changed)
        self.assertNotEqual(first, main._weekly_research_cache_path(2026, 13, self.slate))

    def test_only_verified_consistent_sourced_evidence_is_usable(self):
        research = valid_research()
        self.assertTrue(main._weekly_research_is_usable(research, 2026, 12))

        no_source = dict(research, source_urls=[])
        self.assertFalse(main._weekly_research_is_usable(no_source, 2026, 12))
        uncited_source = [{"url": "https://different-source.example/"}]
        self.assertFalse(main._weekly_research_is_usable(research, 2026, 12, uncited_source))

        wrong_denominator = json.loads(json.dumps(research))
        wrong_denominator["underdog_outcomes"]["underdog_wins"] = 39
        self.assertFalse(main._weekly_research_is_usable(wrong_denominator, 2026, 12))

        wrong_week = dict(research, week=11)
        self.assertFalse(main._weekly_research_is_usable(wrong_week, 2026, 12))

        unverified = dict(research, verified=False)
        self.assertFalse(main._weekly_research_is_usable(unverified, 2026, 12))

    def test_verified_research_is_saved_and_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(main, "application_directory", return_value=Path(directory)):
                research = valid_research()
                self.assertTrue(main._save_weekly_research(2026, 12, self.slate, research, [{"url": "https://example.com/underdog-records"}]))
                loaded = main._load_weekly_research(2026, 12, self.slate)
                self.assertEqual(loaded, research)

    def test_stale_weekly_research_is_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(main, "application_directory", return_value=Path(directory)):
                path = main._weekly_research_cache_path(2026, 12, self.slate)
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({
                    "cache_version": main.WEEKLY_RESEARCH_CACHE_VERSION,
                    "generated_at": (datetime.now(timezone.utc) - timedelta(hours=main.WEEKLY_RESEARCH_TTL_HOURS + 1)).isoformat(),
                    "season": 2026,
                    "week": 12,
                    "weekly_research": valid_research(),
                }), encoding="utf-8")
                self.assertIsNone(main._load_weekly_research(2026, 12, self.slate))

    def test_first_request_schema_requires_weekly_bundle_only_when_collecting(self):
        standard = ai_analysis._analysis_schema(False)
        collecting = ai_analysis._analysis_schema(True)

        self.assertNotIn("weekly_research", standard["properties"])
        self.assertIn("weekly_research", collecting["properties"])
        self.assertIn("weekly_research", collecting["required"])
        self.assertNotIn("weekly_research", standard["required"])


if __name__ == "__main__":
    unittest.main()
