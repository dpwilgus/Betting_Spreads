from datetime import datetime, timezone
import unittest
from late_season import build_late_season_context, confirmed_rest, rest_risk

NOW = datetime(2026, 12, 26, 18, tzinfo=timezone.utc)
GAME = {"week": 16, "season_type": 2, "event_start_utc": "2026-12-27T18:00:00Z",
        "Away Team": "Kansas City Chiefs", "Home Team": "San Francisco 49ers",
        "away_team_id": "12", "home_team_id": "25"}
CANDIDATES = {"Kansas City Chiefs": [{"name": "Patrick Mahomes"}, {"name": "Other Runner"}],
              "San Francisco 49ers": [{"name": "Other Receiver"}]}
TEAM = GAME["Away Team"]


def article(headline, date="2026-12-26T13:00:00Z", url="https://example.com/current"):
    return {"headline": headline, "published": date, "url": url}


class LateSeasonTests(unittest.TestCase):
    def build(self, articles=(), standings=None, game=GAME):
        return build_late_season_context(game, CANDIDATES, standings or {},
                                         "https://example.com/standings" if standings else "", articles, NOW)

    def test_clinched_berth_is_monitor_not_automatic_rest(self):
        standings = {"children": [{"standings": {"entries": [
            {"team": {"id": "12"}, "clincher": "x", "stats": [{"name": "playoffSeed", "value": 1}],
             "note": {"description": "Clinched playoff berth"}}]}}]}
        context = self.build(standings=standings)
        self.assertEqual(context[0]["reports"][0]["level"], "monitor")
        self.assertFalse(rest_risk(context, TEAM, "Patrick Mahomes"))
        self.assertFalse(confirmed_rest(context, TEAM, "Patrick Mahomes"))
        standings["children"][0]["standings"]["entries"][0].pop("note")
        self.assertFalse(self.build(standings=standings)[0]["reports"])

    def test_named_confirmed_rest_vs_conditional_and_group_risk(self):
        context = self.build([article("Chiefs will rest Patrick Mahomes against the 49ers in Week 16"),
                              article("Chiefs could rest starters in Week 16 against the 49ers", url="https://example.com/risk")])
        self.assertTrue(confirmed_rest(context, TEAM, "Patrick Mahomes"))
        self.assertTrue(rest_risk(context, TEAM, "Other Runner"))
        self.assertFalse(rest_risk(context, GAME["Home Team"], "Other Receiver"))
        possible = self.build([article("Chiefs might rest Patrick Mahomes in Week 16 against the 49ers")])
        self.assertFalse(confirmed_rest(possible, TEAM, "Patrick Mahomes"))
        self.assertTrue(rest_risk(possible, TEAM, "Patrick Mahomes"))
        self.assertFalse(rest_risk(possible, TEAM, "Other Runner"))

    def test_wrong_week_stale_future_undated_and_negation_not_used(self):
        cases = [
            article("Chiefs will rest Patrick Mahomes in Week 17"),
            article("Chiefs will rest Patrick Mahomes against the 49ers in Week 17"),
            article("Chiefs will rest Patrick Mahomes in Week 16", "2026-12-01T13:00:00Z"),
            article("Chiefs will rest Patrick Mahomes in Week 16", "2026-12-27T19:00:00Z"),
            article("Chiefs will rest Patrick Mahomes in Week 16", ""),
            article("Chiefs will not rest Patrick Mahomes in Week 16"),
            article("Chiefs will rest Patrick Mahomes in Week 16", url=""),
            article("Chiefs will rest Patrick Mahomes next season in Week 16"),
        ]
        for report in cases:
            with self.subTest(report=report):
                context = self.build([report])
                self.assertFalse(confirmed_rest(context, TEAM, "Patrick Mahomes"))
                self.assertFalse(rest_risk(context, TEAM, "Patrick Mahomes"))

    def test_newer_named_starting_report_supersedes_older_rest(self):
        context = self.build([
            article("Chiefs will rest Patrick Mahomes in Week 16", "2026-12-25T13:00:00Z"),
            article("Patrick Mahomes will start against the 49ers in Week 16", "2026-12-26T13:00:00Z")])
        self.assertFalse(confirmed_rest(context, TEAM, "Patrick Mahomes"))
        self.assertFalse(rest_risk(context, TEAM, "Patrick Mahomes"))

    def test_early_and_postseason_not_flagged(self):
        self.assertEqual(self.build([article("Chiefs will rest Patrick Mahomes in Week 16")], game={**GAME, "week": 12}), [])
        self.assertEqual(self.build([article("Chiefs will rest Patrick Mahomes in Week 16")], game={**GAME, "season_type": 3}), [])


    def test_newer_team_negation_clears_named_rest(self):
        context = self.build([
            article("Chiefs will rest Patrick Mahomes in Week 16", "2026-12-25T13:00:00Z"),
            article("Chiefs will not rest Patrick Mahomes in Week 16")])
        self.assertFalse(confirmed_rest(context, TEAM, "Patrick Mahomes"))
        self.assertFalse(rest_risk(context, TEAM, "Patrick Mahomes"))

    def test_start_on_snap_count_and_partial_rest_are_risks(self):
        for headline in ("Patrick Mahomes will start against the 49ers in Week 16 on a snap count",
                         "Patrick Mahomes will sit for the first quarter in Week 16"):
            with self.subTest(headline=headline):
                context = self.build([article(headline)])
                self.assertTrue(rest_risk(context, TEAM, "Patrick Mahomes"))
                self.assertFalse(confirmed_rest(context, TEAM, "Patrick Mahomes"))
