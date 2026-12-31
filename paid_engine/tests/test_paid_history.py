import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from openpyxl import load_workbook
import main
from paid_history import (DB_NAME, WORKBOOK_NAME, record_pregame, settle_pending,
                          history_rows, summarize, write_history_workbook, _parse)

BEFORE = datetime(2026, 12, 31, 18, tzinfo=timezone.utc)
AFTER = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)
GAME = {"Away Team": "Baltimore Ravens", "Home Team": "Cincinnati Bengals",
        "event_id": "12345", "away_team_id": "33", "home_team_id": "4",
        "away_team_abbreviation": "BAL", "home_team_abbreviation": "CIN",
        "event_start_utc": "2027-01-01T01:15:00Z", "Game Status": "Scheduled"}


def prop(player, description, **kwargs):
    return {"player_or_team": player, "market_type": "Player Prop", "bet_description": description,
            "market_line": "Model reported quote", "play_threshold": "Alternate threshold", "estimated_hit_probability": 60,
            "confidence": 7, "risk_factors": "", **kwargs}


def gamepick(team, description):
    return prop(team, description, market_type="Game Prop")


def analysis(context=False):
    result = {
        "picks": [prop("Example Runner", "Over 50.5 rushing yards"),
                  prop("Example Receiver", "Over 5 receptions"),
                  prop("Example Runner", "Under 40 receiving yards"),
                  prop("Example Quarterback", "Over 1.5 passing touchdowns"),
                  prop("Example Receiver", "Over 50 receiving yards", risk_factors="Questionable; if active")],
        "touchdown_scorers": [
            {"player": "Example Runner", "team": "Baltimore Ravens", "estimated_td_probability": 50},
            {"player": "Example Receiver", "team": "Cincinnati Bengals", "estimated_td_probability": 50},
            {"player": "Example Quarterback", "team": "Baltimore Ravens", "estimated_td_probability": 40}],
        "sneaky_props": [prop("Example Runner", "First Touchdown (game)"),
                         prop("Example Runner", "Over 50.5 rushing yards")],
        "game_level_bets": [gamepick("Baltimore Ravens", "Ravens -3.5"),
                            gamepick("Cincinnati Bengals", "First Half Bengals +2.5"),
                            gamepick("Game", "Over 43.5 total points"),
                            gamepick("Game", "First Half Under 24.5")],
        "upset_watch": [gamepick("Cincinnati Bengals", "Bengals moneyline")],
        "api_usage": {"model": "paid-model", "response_id": "resp_example"},
        "injury_news_impact": [],
    }
    if context:
        result["independent_context"] = {"starter_rest": []}
    return result


def athlete(id, name, stats, **kwargs):
    return {"athlete": {"id": id, "displayName": name}, "stats": stats, **kwargs}


def group(name, labels, rows):
    return {"name": name, "labels": labels, "athletes": rows}


def final(event_id="12345"):
    return {
        "header": {"competitions": [{"id": event_id, "status": {"type": {
            "completed": True, "state": "post", "name": "STATUS_FINAL"}},
            "competitors": [
                {"team": {"id": "33"}, "score": "28", "linescores": [{"value": 7}, {"value": 7}, {"value": 7}, {"value": 7}]},
                {"team": {"id": "4"}, "score": "21", "linescores": [{"value": 7}, {"value": 3}, {"value": 7}, {"value": 4}]}
            ]}]},
        "boxscore": {"players": [
            {"team": {"id": "33"}, "statistics": [
                group("rushing", ["CAR", "YDS", "TD"], [athlete("42", "Example Runner", ["12", "66", "1"]),
                                                         athlete("57", "Example Quarterback", ["3", "12", "0"])]),
                group("receiving", ["REC", "YDS", "TD"], [athlete("42", "Example Runner", ["3", "20", "0"])]),
                group("passing", ["C/ATT", "YDS", "TD", "INT"], [athlete("57", "Example Quarterback", ["20/30", "249", "2", "0"])])]},
            {"team": {"id": "4"}, "statistics": [
                group("rushing", ["CAR", "YDS", "TD"], [athlete("99", "Other Player", ["8", "30", "0"])]),
                group("receiving", ["REC", "YDS", "TD"], [athlete("99", "Other Player", ["1", "10", "0"]),
                                                          athlete("77", "Example Receiver", ["5", "80", "0"])])]}
        ]}
    }


class PaidHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / DB_NAME

    def test_freezes_both_modes_no_overwrites_or_postgame_backfill(self):
        self.assertEqual(record_pregame(self.db, GAME, analysis(), 2026, 17, BEFORE), 15)
        changed = analysis()
        changed["picks"][0]["bet_description"] = "Over 99.5 rushing yards"
        self.assertEqual(record_pregame(self.db, GAME, changed, 2026, 17, BEFORE), 0)
        self.assertEqual(record_pregame(self.db, GAME, analysis(True), 2026, 17, BEFORE), 15)
        self.assertEqual(record_pregame(self.db, {**GAME, "event_id": "999"}, analysis(), 2026, 17, AFTER), 0)
        self.assertEqual(record_pregame(self.db, {**GAME, "event_id": "998"}, {**analysis(), "cache_reused": True}, 2026, 17, BEFORE), 0)
        self.assertEqual(record_pregame(self.db, {**GAME, "event_id": "997"}, {**analysis(), "picks": []}, 2026, 17, BEFORE), 0)
        rows = history_rows(self.db)
        self.assertEqual(len(rows), 30)
        self.assertEqual({r["threshold"] for r in rows if r["section"] == "picks" and r["rank"] == 1}, {50.5})
        self.assertEqual({r["mode"] for r in rows}, {"Paid original", "Paid context"})
        self.assertFalse((self.root / "research_history.sqlite3").exists())

    def test_grade_supported_markets_and_review_unavailable(self):
        record_pregame(self.db, GAME, analysis(), 2026, 17, BEFORE)
        fetch = Mock(return_value=final())
        self.assertEqual(settle_pending(self.db, fetch, AFTER), (12, 0))
        fetch.assert_called_once()
        rows = history_rows(self.db)
        outcome = {(r["section"], r["rank"]): (r["outcome"], r["actual"]) for r in rows}
        self.assertEqual(outcome["picks", 1], ("Hit", 66))
        self.assertEqual(outcome["picks", 2], ("Push", 5))
        self.assertEqual(outcome["picks", 4], ("Hit", 2))
        self.assertEqual(outcome["picks", 5], ("Review (conditional)", 80))
        self.assertEqual(outcome["touchdown_scorers", 1], ("Hit", 1))
        self.assertEqual(outcome["touchdown_scorers", 2], ("Miss", 0))
        self.assertEqual(outcome["touchdown_scorers", 3], ("Miss", 0))  # passing TDs are not own TDs
        self.assertEqual(outcome["game_level_bets", 1], ("Hit", 7))
        self.assertEqual(outcome["game_level_bets", 2], ("Miss", -4))
        self.assertEqual(outcome["game_level_bets", 3], ("Hit", 49))
        self.assertEqual(outcome["game_level_bets", 4], ("Hit", 24))
        self.assertEqual(outcome["sneaky_props", 1][0], "Review (unsupported)")
        self.assertEqual(outcome["sneaky_props", 2][0], "Review (duplicate)")
        self.assertEqual(outcome["upset_watch", 1][0], "Review (unsupported)")
        self.assertEqual(settle_pending(self.db, fetch, AFTER), (0, 0))
        self.assertEqual(fetch.call_count, 1)
        totals = next(row for row in summarize(rows) if row[4] == "All")
        self.assertEqual(totals[5:7], (7, 3))

    def test_unresolved_does_not_turn_into_a_loss_and_retry_rotates(self):
        record_pregame(self.db, GAME, analysis(), 2026, 17, BEFORE)
        record_pregame(self.db, {**GAME, "event_id": "999"}, analysis(), 2026, 17, BEFORE)
        failure = Mock(side_effect=OSError("network unavailable"))
        self.assertEqual(settle_pending(self.db, failure, AFTER, limit=1), (0, 1))
        payload = final("999")
        # Ambiguous cross-team name or missing ID cannot be graded.
        payload["boxscore"]["players"][1]["statistics"][1]["athletes"].append(athlete("88", "Example Runner", ["2", "12", "0"]))
        fetch = Mock(return_value=payload)
        settle_pending(self.db, fetch, AFTER, limit=1)
        self.assertTrue(fetch.call_args.args[0].endswith("999"))
        row = next(r for r in history_rows(self.db) if r["event_id"] == "999" and r["section"] == "picks" and r["rank"] == 1)
        self.assertEqual(row["outcome"], "Unresolved")

    def test_partial_stats_and_missing_half_not_inferred(self):
        record_pregame(self.db, GAME, analysis(), 2026, 17, BEFORE)
        payload = final()
        payload["header"]["competitions"][0]["competitors"][0]["linescores"].pop(0)
        payload["header"]["competitions"][0]["competitors"][0]["linescores"] = [{"value": 7}]
        payload["boxscore"]["players"][1]["statistics"][0]["athletes"][0]["athlete"].pop("id")
        settle_pending(self.db, Mock(return_value=payload), AFTER)
        outcome = {(r["section"], r["rank"]): r["outcome"] for r in history_rows(self.db)}
        self.assertEqual(outcome["game_level_bets", 2], "Unresolved")
        self.assertEqual(outcome["touchdown_scorers", 2], "Unresolved")

    def test_exact_parse_signed_line_and_no_team_totals(self):
        self.assertEqual(_parse(GAME, gamepick("BAL", "-3.5"), "picks")[-1], -3.5)
        self.assertNotEqual(_parse(GAME, gamepick("Baltimore Ravens", "Over 23.5 team total"), "picks")[2], "total")
        self.assertEqual(_parse(GAME, prop("Example Runner", "First Quarter Over 10 rushing yards"), "picks")[2], "unsupported_player")

    def test_history_workbook_includes_matched_modes_and_safe_strings(self):
        record_pregame(self.db, GAME, analysis(), 2026, 17, BEFORE)
        record_pregame(self.db, GAME, analysis(True), 2026, 17, BEFORE)
        settle_pending(self.db, Mock(return_value=final()), AFTER)
        rows = history_rows(self.db)
        rows[0]["description"] = '=HYPERLINK("https://example.com","bad")'
        path = write_history_workbook(self.root / WORKBOOK_NAME, rows)
        wb = load_workbook(path)
        self.addCleanup(wb.close)
        sheet = wb["Paid Historical Results"]
        self.assertTrue(any(c.value == "MATCHED GAMES ONLY — ORIGINAL VS CONTEXT" for row in sheet for c in row))
        self.assertTrue(any(c.data_type == "s" and str(c.value).startswith("=HYPERLINK") for row in sheet for c in row))

    def test_history_only_never_loads_paid_key_or_scoreboard(self):
        with patch.object(main, "application_directory", return_value=self.root), \
             patch.object(main, "get_api_key") as key, patch.object(main, "fetch_scoreboard") as scoreboard, \
             patch.object(main, "analyze_game") as analyze, patch("sys.argv", ["main.py", "--history-only"]), \
             patch.object(main, "_safe_print"):
            self.assertEqual(main.main(), 0)
        key.assert_not_called()
        scoreboard.assert_not_called()
        analyze.assert_not_called()
        self.assertTrue((self.root / WORKBOOK_NAME).is_file())

    def test_paid_request_cap_and_next_game_skipped(self):
        future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        games = [{**GAME, "event_start_utc": future, "Game Date (ET)": "test1"},
                 {**GAME, "Home Team": "Other", "event_id": "222", "event_start_utc": future, "Game Date (ET)": "test2"}]
        with patch.object(main, "application_directory", return_value=self.root), \
             patch.object(main, "get_api_key", return_value="fake") as key, \
             patch.object(main, "fetch_scoreboard", return_value={}), patch.object(main, "extract_games", return_value=(games, 2026, 17)), \
             patch.object(main, "analyze_game", return_value=analysis()) as analyze, patch.object(main, "_safe_print"), \
             patch("sys.argv", ["main.py", "--no-gui", "--max-ai-requests", "1"]):
            self.assertEqual(main.main(), 0)
        key.assert_called_once()
        analyze.assert_called_once()
        self.assertIn("Paid request cap reached", (self.root / "Betting_Spreads.log").read_text())

    def test_requested_wrong_week_aborts_before_credentials(self):
        with patch.object(main, "application_directory", return_value=self.root), \
             patch.object(main, "get_api_key") as key, patch.object(main, "analyze_game") as ai, \
             patch.object(main, "fetch_scoreboard", return_value={}), patch.object(main, "extract_games", return_value=([GAME], 2027, 17)), \
             patch.object(main, "_safe_print"), patch("sys.argv", ["main.py", "--week", "17", "--season", "2026", "--no-gui"]):
            self.assertEqual(main.main(), 1)
        key.assert_not_called()
        ai.assert_not_called()
