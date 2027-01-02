from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import ai_analysis
import main
from paid_context import ContextCollector
from test_usage_instrumentation import FakeResponse

NOW = datetime(2026, 12, 28, 14, tzinfo=timezone.utc)
GAME = {"Away Team": "Kansas City Chiefs", "Home Team": "Detroit Lions",
        "event_start_utc": "2027-01-03T18:00:00Z", "Game Date (ET)": "Jan 3",
        "season": 2026, "season_type": 2, "week": 17, "event_id": "12345",
        "away_team_id": "12", "home_team_id": "8",
        "venue": {"fullName": "Ford Field", "indoor": True}}


class IndependentContextTests(unittest.TestCase):
    def setUp(self):
        stub = patch("contract_incentives.search_articles",return_value=([],True))
        stub.start()
        self.addCleanup(stub.stop)

    def test_indoor_clinching_and_named_rest_risk_are_sourced(self):
        urls = []
        def fetch(url):
            urls.append(url)
            if "standings?" in url:
                return {"children": [{"standings": {"entries": [
                    {"team": {"id": "12"}, "note": {"description": "Clinched playoff berth"}}]}}]}
            if "teams/12/roster" in url:
                return {"athletes": [{"items": [{"displayName": "Patrick Mahomes"}]}]}
            if "news?" in url:
                return {"articles": [{"headline": "Chiefs may rest Patrick Mahomes in Week 17",
                    "published": "2026-12-27T12:00:00Z",
                    "links": {"web": {"href": "https://www.espn.com/example"}}}]}
            return {}
        collector = ContextCollector(fetch=fetch, now=NOW)
        context = collector.collect(GAME)
        self.assertEqual(context["weather"]["status"], "indoor")
        reports = context["starter_rest"][0]["reports"]
        self.assertEqual({r["level"] for r in reports}, {"monitor", "workload_risk"})
        self.assertIn("https://www.espn.com/example", [s["url"] for s in context["sources"]])
        collector.collect(GAME)
        self.assertEqual(sum("standings?" in u for u in urls), 1)
        self.assertFalse(any("open-meteo" in u for u in urls))

    def test_unavailable_public_sources_do_not_invent_rest(self):
        def fail(url):
            raise OSError("network down")
        result = ContextCollector(fetch=fail, now=NOW).collect(GAME)
        self.assertTrue(all(not t["reports"] for t in result["starter_rest"]))
        self.assertFalse(any(t["standings_checked"] for t in result["starter_rest"]))
        self.assertEqual(ContextCollector(fetch=fail, now=NOW).collect(
            {**GAME, "event_start_utc": "2026-12-27T18:00:00Z"}), {})

    def test_opt_in_keeps_original_api_contract(self):
        payloads = []
        result = {"picks": [], "touchdown_scorers": []}
        def fetch(request, **kwargs):
            payloads.append(json.loads(request.data))
            return FakeResponse({"output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(result)}]}], "usage": {}})
        context = {"weather": {"status": "indoor"}, "sources": []}
        with patch.object(ai_analysis.urllib.request, "urlopen", side_effect=fetch), \
             patch.object(ai_analysis, "_record_api_usage") as record, \
             patch.object(ai_analysis, "_safe_usage_print"):
            baseline = ai_analysis.analyze_game(GAME, "fake")
            treatment = ai_analysis.analyze_game(GAME, "fake", independent_context=context)
        original, enhanced = payloads
        for field in ("model", "reasoning", "text", "tools", "tool_choice", "include"):
            self.assertEqual(original[field], enhanced[field])
        self.assertEqual(original["input"][0], enhanced["input"][0])
        self.assertTrue(enhanced["input"][1]["content"].startswith(original["input"][1]["content"]))
        self.assertNotIn("independent_context", baseline)
        self.assertEqual(treatment["independent_context"], context)
        self.assertFalse(record.call_args_list[0].args[0]["independent_context_enabled"])
        self.assertTrue(record.call_args_list[1].args[0]["independent_context_enabled"])

    def test_opt_in_cache_and_workbook_are_separate(self):
        experimental = {**GAME, "independent_context_enabled": True}
        with TemporaryDirectory() as tmp, patch.object(main, "application_directory", return_value=Path(tmp)):
            self.assertNotEqual(main._analysis_cache_path(GAME), main._analysis_cache_path(experimental))
            initial = main.write_workbook([GAME], [{}], 2026, 17)
            enhanced = main.write_workbook([experimental], [{"independent_context": {
                "weather": {"conditions": "Enclosed venue"}, "starter_rest": [], "sources": []}}], 2026, 17)
            self.assertNotEqual(initial, enhanced)
            self.assertTrue(initial.is_file())
            self.assertTrue(enhanced.is_file())
