import unittest
from openpyxl import Workbook

from main import (
    _cached_analysis_is_complete,
    _write_matchup_sheet,
    filter_requested_matchup,
    filter_sunday_games,
    requested_week,
    scoreboard_url,
)


class MatchupFilterTests(unittest.TestCase):
    def setUp(self):
        self.games = [
            {"Away Team": "New England Patriots", "Home Team": "Detroit Lions"},
            {"Away Team": "Kansas City Chiefs", "Home Team": "Atlanta Falcons"},
        ]

    def test_empty_analysis_cache_is_not_considered_complete(self):
        cached = {
            "picks": [],
            "touchdown_scorers": [],
            "injury_impact": [],
            "player_research_summary": [],
            "analysis_version": 18,
            "ai_provider": "groq",
        }
        self.assertFalse(_cached_analysis_is_complete(cached))

    def test_cache_with_exact_free_tier_counts_is_complete(self):
        cached = {
            "picks": [{"market_type": "Player Prop", "market_line": "Over 50.5", "market_source": "https://the-odds-api.com/"} for _ in range(5)],
            "touchdown_scorers": [{"market_line": "Anytime TD Yes (+250)", "market_source": "https://the-odds-api.com/"} for _ in range(3)],
            "injury_impact": [],
            "player_research_summary": [],
            "analysis_version": 18,
            "analysis_quality_status": "COMPLETE",
            "statistical_game_analysis": {},
            "ai_provider": "gemini",
        }
        self.assertTrue(_cached_analysis_is_complete(cached))

    def test_cache_rejects_pick_without_player_prop_market_type(self):
        cached = {
            "picks": [{"market_line": "Over 50.5", "market_source": "https://the-odds-api.com/"} for _ in range(5)],
            "touchdown_scorers": [{"market_line": "Anytime TD Yes (+250)", "market_source": "https://the-odds-api.com/"} for _ in range(3)],
            "injury_impact": [],
            "player_research_summary": [],
            "analysis_version": 18,
            "analysis_quality_status": "COMPLETE",
            "statistical_game_analysis": {},
            "ai_provider": "gemini",
        }
        self.assertFalse(_cached_analysis_is_complete(cached))

    def test_cache_without_current_version_or_provider_is_incomplete(self):
        cached = {
            "picks": [{"bet_description": "Lions moneyline"}],
            "touchdown_scorers": [],
            "underdog_analysis": [],
            "analysis_version": 10,
            "ai_provider": "groq",
        }
        self.assertFalse(_cached_analysis_is_complete(cached))
        cached["analysis_version"] = 13
        cached["ai_provider"] = ""
        self.assertFalse(_cached_analysis_is_complete(cached))

    def test_cache_requires_five_picks_and_complete_quality_status(self):
        cached = {
            "picks": [{"market_line": "Over 50.5", "market_source": "https://the-odds-api.com/"} for _ in range(4)],
            "touchdown_scorers": [{"market_line": "Anytime TD Yes (+250)", "market_source": "https://the-odds-api.com/"} for _ in range(3)],
            "injury_impact": [],
            "player_research_summary": [],
            "analysis_version": 18,
            "analysis_quality_status": "COMPLETE",
            "statistical_game_analysis": {},
            "ai_provider": "gemini",
        }
        self.assertFalse(_cached_analysis_is_complete(cached))
        cached["picks"].append({"market_line": "Over 50.5", "market_source": "https://the-odds-api.com/"})
        cached["analysis_quality_status"] = "DEGRADED"
        self.assertFalse(_cached_analysis_is_complete(cached))

    def test_sunday_only_filter_uses_eastern_kickoff_date(self):
        games = [
            {"Away Team": "Sunday Early", "Home Team": "Sunday Home",
             "event_start_utc": "2026-11-29T18:00:00Z"},
            {"Away Team": "Sunday Night", "Home Team": "Sunday Night Home",
             "event_start_utc": "2026-11-30T01:20:00Z"},
            {"Away Team": "Monday", "Home Team": "Monday Home",
             "event_start_utc": "2026-11-30T06:15:00Z"},
        ]
        selected = filter_sunday_games(games, enabled=True)
        self.assertEqual(
            [game["Away Team"] for game in selected],
            ["Sunday Early", "Sunday Night"],
        )
        self.assertEqual(filter_sunday_games(games, enabled=False), games)

    def test_filter_selects_one_matchup_case_insensitively(self):
        result = filter_requested_matchup(self.games, ["--matchup", "patriots at lions"])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["Away Team"], "New England Patriots")


    def test_filter_accepts_full_team_names(self):
        result = filter_requested_matchup(
            self.games, ["--matchup", "New England Patriots at Detroit Lions"]
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["Home Team"], "Detroit Lions")

    def test_filter_accepts_city_names(self):
        result = filter_requested_matchup(
            self.games, ["--matchup", "New England at Detroit"]
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["Away Team"], "New England Patriots")

    def test_filter_without_option_keeps_full_slate(self):
        self.assertEqual(filter_requested_matchup(self.games, []), self.games)

    def test_requested_week_parses_week_11(self):
        self.assertEqual(requested_week(["--week", "11", "--matchup", "Colts at Texans"]), 11)

    def test_requested_week_rejects_missing_or_invalid_values(self):
        for arguments in (["--week"], ["--week", "0"], ["--week", "19"], ["--week", "next"]):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValueError):
                    requested_week(arguments)

    def test_scoreboard_url_targets_requested_regular_season_week(self):
        self.assertEqual(
            scoreboard_url(11, 2026),
            "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates=2026&seasontype=2&week=11",
        )
        self.assertEqual(scoreboard_url(), "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard")

    def test_matchup_sheet_omits_paid_only_sections_and_shows_compacted_status(self):
        workbook = Workbook()
        workbook.remove(workbook.active)
        game = {
            "Away Team": "New England Patriots",
            "Home Team": "Detroit Lions",
            "Game Date (ET)": "Sunday",
            "Betting Line": "DET -2.5",
        }
        analysis = {
            "summary": "Balanced matchup",
            "game_script": "Competitive game",
            "ai_provider": "nvidia",
            "research_mode": "independent_espn_plus_ai",
            "research_truncated_for_prompt": False,
            "research_compacted_for_prompt": True,
            "research_prompt_characters": 12000,
            "odds_api_status": "fetched",
            "odds_api_usage": {},
            "picks": [],
            "model_only_picks": [],
            "underdog_analysis": [{
                "underdog": "New England Patriots",
                "spread": "+2.5",
                "cover_probability": 54,
                "upset_probability": 38,
                "recommendation": "Monitor",
                "rationale": "Pressure mismatch keeps the game close",
                "risk_factors": "Turnover variance",
                "evidence_quality": "Moderate",
            }],
            "touchdown_scorers": [],
            "injury_impact": [],
            "sneaky_props": [],
            "data_gaps": [],
            "sources": [],
        }
        _write_matchup_sheet(workbook, game, analysis, set())
        sheet = workbook.worksheets[0]
        values = [cell.value for row in sheet.iter_rows() for cell in row if cell.value]
        self.assertNotIn("UNDERDOG / UPSET WATCH", values)
        self.assertNotIn("SNEAKY PROPS & LADDER OPPORTUNITIES", values)
        self.assertNotIn("MODEL-ONLY PROP LEANS (NOT VERIFIED SPORTSBOOK BETS)", values)
        self.assertNotIn("GAME-LEVEL BET (FULL GAME ONLY)", values)
        self.assertIn("Verified Anytime TD Market Line", values)
        self.assertIn("STATISTICAL GAME-LEVEL ANALYSIS — NO AI PICKS", values)
        self.assertIn("Last 5 Results", values)
        self.assertTrue(any(str(value).startswith("Statistical projection unavailable") for value in values))
        self.assertIn("INJURY / NEWS IMPACT ANALYSIS", values)
        self.assertIn("COMPACTED (12,000 chars)", sheet["A3"].value)

    def test_filter_rejects_unknown_matchup(self):
        with self.assertRaisesRegex(ValueError, "No matchup matched"):
            filter_requested_matchup(self.games, ["--matchup", "Bills at Jets"])

    def test_filter_requires_matchup_value(self):
        with self.assertRaisesRegex(ValueError, "Use --matchup"):
            filter_requested_matchup(self.games, ["--matchup"])


if __name__ == "__main__":
    unittest.main()
