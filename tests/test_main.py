import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from openpyxl import Workbook

from ai_analysis import _normalize_probability_percentage

from main import (
    _cached_analysis_is_complete,
    _save_cached_analysis,
    _analysis_cache_path,
    _write_matchup_sheet,
    attach_sportsbook_quotes,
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
            "analysis_version": 27,
            "ai_provider": "groq",
        }
        self.assertFalse(_cached_analysis_is_complete(cached))

    def _valid_cached_analysis(self):
        return {
            "picks": [{"market_type": "Player Prop", "market_line": "Over 50.5", "market_source": "https://the-odds-api.com/", "market_quote_verified": True} for _ in range(5)],
            "touchdown_scorers": [{"market_line": "Anytime TD Yes (+250)", "market_source": "https://the-odds-api.com/"} for _ in range(3)],
            "injury_impact": [], "player_research_summary": [],
            "analysis_version": 27, "analysis_quality_status": "COMPLETE",
            "statistical_game_analysis": {}, "ai_provider": "gemini",
        }

    def test_cache_with_exact_free_tier_counts_is_complete(self):
        self.assertTrue(_cached_analysis_is_complete(self._valid_cached_analysis()))

    def test_cache_rejects_player_prop_without_exact_quote_verification_flag(self):
        cached = self._valid_cached_analysis()
        self.assertTrue(_cached_analysis_is_complete(cached))
        del cached["picks"][0]["market_quote_verified"]
        self.assertFalse(_cached_analysis_is_complete(cached))

    def test_cache_rejects_pick_without_player_prop_market_type(self):
        cached = self._valid_cached_analysis()
        self.assertTrue(_cached_analysis_is_complete(cached))
        del cached["picks"][0]["market_type"]
        self.assertFalse(_cached_analysis_is_complete(cached))

    def test_cache_rejects_malformed_pick_and_scorer_rows(self):
        for collection in ("picks", "touchdown_scorers"):
            with self.subTest(collection=collection):
                cached = self._valid_cached_analysis()
                self.assertTrue(_cached_analysis_is_complete(cached))
                cached[collection][0] = None
                self.assertFalse(_cached_analysis_is_complete(cached))

    def test_cache_writers_use_independent_temporary_paths(self):
        with tempfile.TemporaryDirectory() as directory, patch("main.application_directory", return_value=Path(directory)):
            game = self.games[0]
            original_replace = Path.replace
            observed = []
            def interleaved_replace(source, destination):
                observed.append(source)
                if len(observed) == 1:
                    _save_cached_analysis(game, {"writer": "second"})
                    self.assertEqual(json.loads(source.read_text()), {"writer": "first"})
                return original_replace(source, destination)
            with patch.object(Path, "replace", autospec=True, side_effect=interleaved_replace):
                _save_cached_analysis(game, {"writer": "first"})
            self.assertEqual(len(set(observed)), 2)
            self.assertEqual(json.loads(_analysis_cache_path(game).read_text()), {"writer": "first"})
            self.assertEqual(list(_analysis_cache_path(game).parent.glob("*.tmp")), [])

    def test_cache_save_uses_atomic_replace_and_preserves_prior_file_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            game = {
                "Away Team": "Away Team", "Home Team": "Home Team",
                "Game Date (ET)": "2026-12-01",
            }
            with patch("main.application_directory", return_value=Path(directory)):
                cache_path = _analysis_cache_path(game)
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text('{"prior": true}', encoding="utf-8")
                with patch.object(Path, "replace", side_effect=OSError("simulated replace failure")):
                    with self.assertRaises(OSError):
                        _save_cached_analysis(game, {"new": True})
                self.assertEqual(
                    json.loads(cache_path.read_text(encoding="utf-8")),
                    {"prior": True},
                )
                self.assertEqual(list(cache_path.parent.glob("*.tmp")), [])

    def test_cache_key_uses_normalized_event_identity(self):
        g={"Away Team":"Away","Home Team":"Home","event_id":"123","event_start_utc":"2027-01-02T18:00:00Z"}
        self.assertNotEqual(_analysis_cache_path(g),_analysis_cache_path({**g,"event_id":"456"}))
        self.assertNotEqual(_analysis_cache_path(g),_analysis_cache_path({**g,"event_start_utc":"2027-01-03T18:00:00Z"}))
        self.assertEqual(_analysis_cache_path(g),_analysis_cache_path({**g,"event_start_utc":"2027-01-02T13:00:00-05:00","Game Date (ET)":"different display"}))

    def test_research_only_cache_never_overwrites_verified_cache(self):
        with tempfile.TemporaryDirectory() as directory, patch("main.application_directory", return_value=Path(directory)):
            game = self.games[0]
            _save_cached_analysis(game, {"verified": True})
            _save_cached_analysis(game, {"research_mode": "research_only_no_sportsbook_odds"})
            self.assertEqual(json.loads(_analysis_cache_path(game).read_text()), {"verified": True})
            self.assertEqual(json.loads(_analysis_cache_path(game, research_only=True).read_text()),
                             {"research_mode": "research_only_no_sportsbook_odds"})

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

    def test_cache_requires_five_verified_picks_and_complete_quality_status(self):
        pick = {
            "market_type": "Player Prop", "market_line": "Over 50.5",
            "market_source": "https://the-odds-api.com/",
            "market_quote_verified": True,
        }
        cached = {
            "picks": [dict(pick) for _ in range(4)],
            "touchdown_scorers": [{"market_line": "Anytime TD Yes (+250)", "market_source": "https://the-odds-api.com/"} for _ in range(3)],
            "injury_impact": [],
            "player_research_summary": [],
            "analysis_version": 27,
            "analysis_quality_status": "COMPLETE",
            "statistical_game_analysis": {},
            "ai_provider": "gemini",
        }
        self.assertFalse(_cached_analysis_is_complete(cached))
        cached["picks"].append(dict(pick))
        self.assertTrue(_cached_analysis_is_complete(cached))
        cached["analysis_quality_status"] = "DEGRADED"
        self.assertFalse(_cached_analysis_is_complete(cached))

    def test_fractional_probabilities_are_converted_to_percentage_points(self):
        self.assertEqual(_normalize_probability_percentage(0.6), 60.0)
        self.assertEqual(_normalize_probability_percentage(0.125), 12.5)
        self.assertEqual(_normalize_probability_percentage(62.4), 62.4)
        self.assertEqual(_normalize_probability_percentage(0), 0.0)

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

    def test_january_regular_season_week_uses_preceding_year(self):
        from datetime import datetime, timezone
        with patch("main.datetime") as clock:
            clock.now.return_value = datetime(2027, 1, 1, 16, tzinfo=timezone.utc)
            self.assertEqual(scoreboard_url(17), "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates=2026&seasontype=2&week=17")
            self.assertIn("dates=2025", scoreboard_url(17, 2025))

    def test_scoreboard_url_targets_requested_regular_season_week(self):
        self.assertEqual(
            scoreboard_url(11, 2026),
            "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates=2026&seasontype=2&week=11",
        )
        self.assertEqual(
            scoreboard_url(11, 2024),
            "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates=2024&seasontype=2&week=11",
        )
        self.assertEqual(scoreboard_url(), "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard")

    def test_primary_odds_error_retains_observed_usage(self):
        research = {"research_text": "Current matchup research", "sources": []}
        before = {"requests": 2, "credits_used": 3, "requests_remaining": 90}
        after = {"requests": 3, "credits_used": 5, "requests_remaining": 88}
        with patch("main.get_run_usage_stats", side_effect=[before, after]), \
             patch("main.fetch_event_quotes", side_effect=RuntimeError("market failure")):
            with self.assertRaisesRegex(RuntimeError, "market failure"):
                attach_sportsbook_quotes({"Away Team": "Away", "Home Team": "Home"}, research)
        self.assertEqual(research["odds_api_usage"]["requests_used_this_matchup"], 1)
        self.assertEqual(research["odds_api_usage"]["credits_used_this_matchup"], 2)
        self.assertEqual(research["odds_api_usage"]["requests_remaining"], 88)

    def test_cached_supplement_does_not_replace_live_odds_api_usage(self):
        research = {"research_text": "Current matchup research", "sources": []}
        pass1 = {"status": "fetched", "quotes": [], "usage": {"requests_remaining": 90},
                 "available_markets": [], "requested_markets": []}
        cached_supplement = {"status": "cached", "quotes": [],
                             "usage": {"requests_remaining": 100}}
        with patch("main.fetch_event_quotes", side_effect=[pass1, cached_supplement]), patch("main.research_supports_first_td", return_value=False):
            attach_sportsbook_quotes({"Away Team": "Bills", "Home Team": "Patriots"}, research)
        self.assertEqual(research["odds_api_usage"]["requests_remaining"], 90)

    def test_supplemental_markets_trigger_when_only_two_unique_markets_exist(self):
        research = {"research_text": "Current matchup research", "sources": []}
        quotes = []
        for market_key in ("player_pass_yds", "player_rush_yds"):
            for side in ("Over", "Under"):
                quotes.append({
                    "market_type": "player", "market_key": market_key,
                    "player": "Starting Quarterback", "side": side, "point": 250,
                })
        pass1 = {
            "status": "fetched", "quotes": quotes, "usage": {},
            "available_markets": [], "requested_markets": [],
        }
        supplement = {"status": "fetched", "quotes": [], "usage": {}}
        with patch("main.fetch_event_quotes", side_effect=[pass1, supplement]) as fetch, \
             patch("main.research_supports_first_td", return_value=False):
            attach_sportsbook_quotes(
                {"Away Team": "Away", "Home Team": "Home"}, research
            )
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(research["verified_player_prop_markets"]), 4)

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
            "picks": [
                {"market_type": "Player Prop", "player_or_team": "Jahmyr Gibbs",
                 "bet_description": "Over 89.5 rushing yards", "market_line": "Over 89.5 (-110) — DraftKings",
                 "market_source": "https://the-odds-api.com/", "market_quote_verified": True},
                {"market_type": "Player Prop", "player_or_team": "A.J. Brown",
                 "bet_description": "Anytime Touchdown", "market_line": "Anytime TD Yes (+200)",
                 "market_source": "https://the-odds-api.com/", "market_quote_verified": True},
            ],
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
            "touchdown_scorers": [{
                "player": "A.J. Brown", "team": "Philadelphia Eagles",
                "market_line": "Anytime TD Yes (+200)", "market_source": "https://the-odds-api.com/",
            }],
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
        self.assertEqual(sheet["B14"].value, "Jahmyr Gibbs")
        self.assertIn("A.J. Brown", values)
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
