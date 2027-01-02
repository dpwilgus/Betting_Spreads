"""Regression coverage for the independent NCAA adapter and shared workbook."""
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ai_analysis
import college_football as cfb
import main
import sportsbook_odds
from openpyxl import load_workbook


def event(i, ranks=(1, 2), stamp="2027-01-02T01:00Z", cfp_game=True):
    return {"id": str(i), "date": stamp, "status": {"type": {"state": "pre", "description": "Scheduled"}},
            "competitions": [{"competitors": [
                {"homeAway": side, "curatedRank": {"current": rank},
                 "team": {"id": f"{i}{side}", "displayName": f"Team {i} {side}"}}
                for side, rank in zip(("away", "home"), ranks)],
                "neutralSite": True, "notes": [{"headline": "College Football Playoff Quarterfinal"}] if cfp_game else []}]}


class CollegeSlateTests(unittest.TestCase):
    def test_cfp_date_is_eastern_and_unranked_is_excluded(self):
        payload = {"season": {"year": 2026, "type": 3}, "events": [
            event(1), event(2, ranks=(99, 99)), event(3, cfp_game=False),
            event(4, stamp="2027-01-02T06:00Z"), event(5, ranks=(7, 99)),
        ]}
        with patch.object(cfb, "_get_json", return_value=payload):
            games, season, day = cfb.fetch_college_games(date(2027, 1, 1), True)
        self.assertEqual([g["event_id"] for g in games], ["1", "5"])
        self.assertEqual(season, 2026)
        self.assertEqual(day, "2027-01-01")
        self.assertTrue(all(g["sport"] == "college" for g in games))
        self.assertIsNone(games[1]["home_rank"])

    def test_regular_season_ranked_filter_and_explicit_unranked_opt_out(self):
        payload = {"season": {"year": 2026}, "events": [
            event(1, (12, 99), cfp_game=False), event(2, (99, 99), cfp_game=False),
            event(3, (1, 2)),
        ]}
        with patch.object(cfb, "_get_json", return_value=payload):
            ranked, _, _ = cfb.fetch_college_games(date(2027, 1, 1))
            all_games, _, _ = cfb.fetch_college_games(date(2027, 1, 1), top25_only=False)
            playoff, _, _ = cfb.fetch_college_games(date(2027, 1, 1), True)
        self.assertEqual({g["event_id"] for g in ranked}, {"1", "3"})
        self.assertEqual({g["event_id"] for g in all_games}, {"1", "2", "3"})
        self.assertEqual({g["event_id"] for g in playoff}, {"3"})

    def test_cap_and_prefer_ranked_matchups(self):
        events = [event(i, (25, 99), cfp_game=False) for i in range(25)]
        events.append(event(99, (1, 2)))
        with patch.object(cfb, "_get_json", return_value={"season": {"year": 2026}, "events": events}):
            games, _, _ = cfb.fetch_college_games(date(2027, 1, 1))
        self.assertEqual(len(games), 16)
        self.assertIn("99", {g["event_id"] for g in games})

    def test_live_or_past_college_game_never_has_pregame_picks(self):
        game = {"sport": "college", "scoreboard_state": "in", "event_start_utc": "2090-01-01T00:00Z"}
        self.assertTrue(main.game_is_no_longer_pregame(game))
        self.assertTrue(main.game_is_no_longer_pregame({**game, "scoreboard_state": "pre", "event_start_utc": "2000-01-01T00:00Z"}))

    def test_no_odds_path_does_not_fetch_any_odds(self):
        research = {"research_text": "College data"}
        with patch.object(main, "fetch_event_quotes") as fetch:
            main.attach_sportsbook_quotes({"sport": "college"}, research, False)
        fetch.assert_not_called()
        self.assertFalse(research["odds_api_enabled"])

    def test_odds_uses_college_endpoint_and_no_nfl_cache(self):
        game = {"sport": "college", "event_id": "123", "Away Team": "Team A", "Home Team": "Team B"}
        with patch.object(sportsbook_odds, "get_api_key", return_value="fake"), \
             patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None) as cache, \
             patch.object(sportsbook_odds, "_known_remaining_credits", return_value=500), \
             patch.object(sportsbook_odds, "_request_json", return_value=([], {})) as request, \
             patch.object(sportsbook_odds, "_save_quota_state"):
            result = sportsbook_odds.fetch_event_quotes(game)
        self.assertEqual(result["status"], "event_not_matched")
        self.assertTrue(cache.call_args.args[0].startswith("americanfootball_ncaaf|"))
        self.assertEqual(request.call_args.args[0], "/sports/americanfootball_ncaaf/events")


class CollegeLogTests(unittest.TestCase):
    def test_pregame_totals_include_prior_cfp_but_exclude_future_and_other_team(self):
        def meta(day, team="7"):
            return {"gameDate": f"2026-12-{day:02}T12:00Z", "gameResult": "W",
                    "homeTeamId": "7", "awayTeamId": "9", "team": {"id": team}}
        payload = {"names": ["receptions", "receivingYards", "receivingTouchdowns"], "events": {
            "a": meta(1), "b": meta(12), "c": meta(19), "future": meta(30), "transfer": meta(13, "9")},
            "seasonTypes": [
                {"displayName": "2026 Regular Season", "categories": [{"totals": [100, 1000, 8],
                    "events": [{"eventId": "a", "stats": ["4", "50", "1"]},
                               {"eventId": "b", "stats": ["5", "60", "0"]},
                               {"eventId": "transfer", "stats": ["10", "120", "4"]}]}]},
                {"displayName": "2026 Postseason", "categories": [{"totals": [100, 1000, 8],
                    "events": [{"eventId": "b", "stats": ["5", "60", "0"]},
                               {"eventId": "c", "stats": ["6", "70", "1"]},
                               {"eventId": "future", "stats": ["8", "100", "1"]}]}]}]}
        result = cfb._college_log(payload, "WR", "7", datetime(2026, 12, 25, tzinfo=timezone.utc), 2026)
        self.assertEqual(result["games_available"], 3)
        self.assertEqual(result["season"]["receivingYards"], 180)
        self.assertEqual(result["season"]["receptions"], 15)
        self.assertNotIn("receivingTargets", result["season"])
        self.assertEqual(result["recent"][0]["stats"]["receivingTouchdowns"], 1)


class CollegeAnalysisTests(unittest.TestCase):
    def fixture(self):
        game = {"sport": "college", "Away Team": "Team A", "Home Team": "Team B",
                "Game Date (ET)": "Fri Jan 1", "Game Status": "Scheduled", "event_start_utc": "2090-01-01T00:00Z",
                "scoreboard_state": "pre", "neutral_site": True, "venue": {"indoor": True}, "bowl": "CFP"}
        research = {"sport": "college", "odds_api_enabled": False, "ai_enabled": False,
                    "sources": [], "rosters": {}, "selected_player_candidates": {}, "injury_statuses": [],
                    "research_text": ""}
        lines = []
        for team in ("Team A", "Team B"):
            research["rosters"][team], research["selected_player_candidates"][team] = [], []
            for i in range(4):
                name = f"{team} Receiver {i}"
                record = {"player": name, "position": "WR", "usage_and_recent_stats": {
                    "games_available": 10, "season": {"receptions": 50, "receivingYards": 600, "receivingTouchdowns": 8},
                    "recent": [{"stats": {"receptions": 6, "receivingYards": yards, "receivingTouchdowns": 1}} for yards in (70, 75, 90)]}}
                lines.append(f"ESPN CURRENT-SEASON PLAYER GAME LOGS — {team} (college): " + json.dumps([record]))
                research["rosters"][team].append(name)
                research["selected_player_candidates"][team].append({"name": name, "position": "WR"})
                research["sources"].append({"title": f"ESPN player game log — {name}", "url": "https://example.com/college"})
        research["research_text"] = "\n\n".join(lines)
        return game, research

    def test_five_props_three_tds_and_workbook_shortlist(self):
        game, research = self.fixture()
        with patch.object(ai_analysis, "generate_json_ensemble") as provider:
            result = ai_analysis.analyze_game(game, research)
        provider.assert_not_called()
        self.assertEqual(len(result["research_based_picks"]), 5)
        self.assertEqual(len(result["research_based_touchdown_scorers"]), 3)
        self.assertTrue(all(not item["market_quote_verified"] for item in result["research_based_picks"]))
        self.assertIn("receptions (targets unavailable)", result["research_based_touchdown_scorers"][0]["rationale"])
        self.assertIn("Neutral-site", result["summary"])
        self.assertEqual(result["research_based_picks"][0]["availability"], "College game-day status unconfirmed")
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, "application_directory", return_value=Path(tmp)):
            path = main.write_workbook([game], [result], 2026, "2027-01-01")
            book = load_workbook(path)
            self.assertEqual(path.name, "CFB_Matchups.xlsx")
            self.assertIn("Best Overall Bets", book.sheetnames)
            self.assertIn("college_analysis_cache", str(main._analysis_cache_path(game)))
            self.assertNotIn("college_analysis_cache", str(main._analysis_cache_path({**game, "sport": "nfl"})))

    def test_verified_mode_no_quotes_is_unverified_and_no_ai_request(self):
        game, research = self.fixture()
        research.update(odds_api_enabled=True, ai_enabled=True, verified_player_prop_markets=[])
        with patch.object(ai_analysis, "generate_json_ensemble") as provider:
            result = ai_analysis.analyze_game(game, research)
        provider.assert_not_called()
        self.assertEqual(result["picks"], [])
        self.assertEqual(len(result["research_based_picks"]), 5)
        self.assertIn("no eligible sportsbook quote received", result["research_based_picks"][0]["market_line"])
        self.assertIn("Odds API was enabled", result["data_gaps"][0])
        self.assertTrue(any("opt-outs" in g for g in result["data_gaps"]))
        self.assertFalse(any("sportsbook odds not requested" in g for g in result["data_gaps"]))


if __name__ == "__main__":
    unittest.main()
