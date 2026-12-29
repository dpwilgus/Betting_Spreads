from datetime import datetime, timezone
from http.client import IncompleteRead
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock
import unittest

import main
from research_history import record_pregame, history_rows, settle_pending, grade_selection, summarize, summarize_by_week

BEFORE = datetime(2026, 12, 26, 18, tzinfo=timezone.utc)
AFTER = datetime(2026, 12, 28, 18, tzinfo=timezone.utc)
GAME = {"event_id": "12345", "event_start_utc": "2026-12-27T18:00:00Z",
        "Away Team": "Away", "Home Team": "Home", "away_team_id": "1", "home_team_id": "2",
        "Game Status": "Scheduled"}
PROP = {"team": "Away", "player_or_team": "Example Runner", "market_key": "player_rush_yds",
        "bet_description": "Over 50.5 rushing yards", "play_threshold": "Over 50.5",
        "research_source": "https://example.com/athletes/42/gamelog", "historical_hits": 2, "historical_sample": 3}
TD = {"team": "Away", "player": "Example Runner", "market_key": "player_anytime_td",
      "research_source": PROP["research_source"], "historical_hits": 2, "historical_sample": 3}
ANALYSIS = {"research_mode": "research_only_no_sportsbook_odds", "analysis_version": 31,
            "ai_providers_used": ["groq"], "research_ai_comparison": {"props_ai_selected": 1, "td_ai_selected": 1},
            "research_based_picks": [PROP], "research_based_touchdown_scorers": [TD],
            "research_baseline_picks": [{**PROP, "play_threshold": "Under 50.5", "bet_description": "Under 50.5 rushing yards"}],
            "research_baseline_touchdown_scorers": [TD]}


def row(athlete_id, name, stats, **kw):
    return {"athlete": {"id": athlete_id, "displayName": name}, "stats": stats, **kw}


def final_boxscore(rush_td="1", rec_td="0", status="final"):
    return {"header": {"competitions": [{"id": "12345", "status": {"type": {
        "completed": status == "final", "state": "post" if status == "final" else "in", "name": "STATUS_FINAL" if status == "final" else "STATUS_IN_PROGRESS"}}}]},
        "boxscore": {"players": [{"team": {"id": "1"}, "statistics": [
            {"name": "rushing", "labels": ["CAR", "YDS", "TD"], "athletes": [row("42", "Example Runner", ["12", "66", rush_td])]},
            {"name": "receiving", "labels": ["REC", "YDS", "TD"], "athletes": [row("99", "Other Receiver", ["4", "56", rec_td])]},
            {"name": "passing", "labels": ["C/ATT", "YDS", "TD"], "athletes": [row("42", "Example Runner", ["2/3", "12", "1"])]},
        ]}]}}


class HistoryTests(unittest.TestCase):
    def test_failed_retry_does_not_starve_new_events(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "history.sqlite3"
            for event_id in ("12345", "23456"):
                record_pregame(db, {**GAME, "event_id": event_id}, ANALYSIS, 2026, 16, BEFORE)
            fetch = Mock(side_effect=IncompleteRead(b"{}", 1))
            self.assertEqual(settle_pending(db, fetch, AFTER, limit=1), (0, 1))
            payload = final_boxscore()
            payload["header"]["competitions"][0]["id"] = "23456"
            fetch.side_effect = None
            fetch.return_value = payload
            self.assertEqual(settle_pending(db, fetch, AFTER, limit=1), (4, 0))

    def test_missing_athlete_identity_cannot_prove_zero_td(self):
        payload = final_boxscore(rush_td="0")
        payload["boxscore"]["players"][0]["statistics"][1]["athletes"][0]["athlete"].pop("id")
        pick = {"team_id": "1", "athlete_id": "42", "player": "Example Runner",
                "kind": "td", "conditional": 0}
        self.assertEqual(grade_selection(payload, pick), ("Unresolved", None))

    def test_paired_frozen_snapshot_deduplication_and_grade(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "history.sqlite3"
            self.assertEqual(record_pregame(db, GAME, ANALYSIS, 2026, 16, BEFORE), 4)
            changed = {**ANALYSIS, "research_based_picks": [{**PROP, "play_threshold": "Over 99.5"}]}
            self.assertEqual(record_pregame(db, GAME, changed, 2026, 16, BEFORE), 0)
            self.assertEqual(record_pregame(db, {**GAME, "event_id": "99999"}, ANALYSIS, 2026, 16, AFTER), 0)
            self.assertEqual(len(history_rows(db)), 4)
            fetch = Mock(return_value=final_boxscore(status="live"))
            self.assertEqual(settle_pending(db, fetch, AFTER), (0, 0))
            self.assertTrue(all(p["outcome"] == "Pending" for p in history_rows(db)))
            fetch.return_value = final_boxscore()
            self.assertEqual(settle_pending(db, fetch, AFTER), (4, 0))
            rows = history_rows(db)
            self.assertEqual(sorted(p["outcome"] for p in rows), ["Hit", "Hit", "Hit", "Miss"])
            self.assertEqual(next(p["threshold"] for p in rows if p["strategy"] == "AI-assisted" and p["kind"] == "prop"), 50.5)
            self.assertEqual(settle_pending(db, fetch, AFTER), (0, 0))
            overall = {r[0]: r[-1] for r in summarize(rows) if r[2] == "All"}
            self.assertEqual(overall, {"AI-assisted": 1, "Paired baseline": .5})
            workbook = main.Workbook()
            main._write_history_sheet(workbook, rows, standalone=True)
            self.assertEqual(workbook.active.title, "Historical Results")
            self.assertTrue(any(cell.hyperlink and "summary?event=12345" in cell.hyperlink.target
                                for line in workbook.active for cell in line))

    def test_history_handles_truncated_summary_and_continues_to_other_games(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "history.sqlite3"
            record_pregame(db, GAME, ANALYSIS, 2026, 16, BEFORE)
            record_pregame(db, {**GAME, "event_id": "23456"}, ANALYSIS, 2026, 16, BEFORE)
            def fetch(url):
                if url.endswith("12345"):
                    raise IncompleteRead(b"{}", 1)
                payload = final_boxscore()
                payload["header"]["competitions"][0]["id"] = "23456"
                return payload
            self.assertEqual(settle_pending(db, fetch, AFTER), (4, 1))
            self.assertEqual(sum(p["outcome"] == "Pending" for p in history_rows(db)), 4)
            self.assertEqual(settle_pending(db, Mock(return_value=final_boxscore()), AFTER), (4, 0))

    def test_malformed_event_leaves_all_selections_pending(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "history.sqlite3"
            record_pregame(db, GAME, ANALYSIS, 2026, 16, BEFORE)
            with patch("research_history.grade_selection", side_effect=[("Hit", 66), ValueError("malformed")]):
                self.assertEqual(settle_pending(db, Mock(return_value=final_boxscore()), AFTER), (0, 1))
            self.assertTrue(all(p["outcome"] == "Pending" for p in history_rows(db)))

    def test_final_overtime_and_weekly_breakdowns(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "history.sqlite3"
            record_pregame(db, GAME, ANALYSIS, 2026, 16, BEFORE)
            record_pregame(db, {**GAME, "event_id": "23456"}, {**ANALYSIS, "analysis_version": 32}, 2026, 17, BEFORE)
            payload = final_boxscore()
            payload["header"]["competitions"][0]["status"]["type"]["name"] = "STATUS_FINAL_OVERTIME"
            self.assertEqual(settle_pending(db, Mock(return_value=payload), AFTER), (4, 0))
            rows = history_rows(db)
            weekly = summarize_by_week(rows)
            totals = {(r[1], r[2], r[3], r[4]): r[-1] for r in weekly}
            self.assertEqual(totals[("16", "AI-assisted", "31", "All")], 1)
            self.assertEqual(totals[("16", "Paired baseline", "31", "All player props")], 0)
            self.assertIsNone(totals[("17", "AI-assisted", "32", "All")])
            workbook = main.Workbook()
            main._write_history_sheet(workbook, rows, standalone=True)
            sheet = workbook.active
            self.assertEqual(sheet["A4"].value, "Strategy")
            self.assertEqual(sheet["K4"].value, "Observed hit rate")
            self.assertIn("A2:K3", [str(x) for x in sheet.merged_cells.ranges])
            self.assertTrue(any(row[0] == "WEEKLY PERFORMANCE BY STRATEGY" for row in sheet.values))

    def test_standalone_is_not_paired_and_no_backfill(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "history.sqlite3"
            independent = {**ANALYSIS, "ai_providers_used": []}
            self.assertEqual(record_pregame(db, GAME, independent, 2026, 16, BEFORE), 2)
            self.assertEqual(record_pregame(db, GAME, ANALYSIS, 2026, 16, BEFORE), 4)
            self.assertEqual({p["strategy"] for p in history_rows(db)}, {"Standalone baseline", "Paired baseline", "AI-assisted"})
            self.assertEqual(record_pregame(db, {**GAME, "event_id": "77", "Game Status": "Final"}, ANALYSIS, 2026, 16, BEFORE), 0)
            self.assertEqual(record_pregame(db, {**GAME, "event_id": "77", "event_start_utc": ""}, ANALYSIS, 2026, 16, BEFORE), 0)

    def test_td_does_not_count_passing_td_and_missing_data_not_miss(self):
        pick = {"athlete_id": "42", "team_id": "1", "player": "Example Runner",
                "kind": "td", "conditional": 0}
        data = final_boxscore(rush_td="0")
        self.assertEqual(grade_selection(data, pick), ("Miss", 0))
        data["boxscore"]["players"][0]["statistics"].pop(1)
        self.assertEqual(grade_selection(data, pick), ("Unresolved", None))
        self.assertEqual(grade_selection(final_boxscore(), {**pick, "conditional": 1}), ("Review (conditional)", 1))
        self.assertEqual(grade_selection(final_boxscore(), {**pick, "athlete_id": "999"}), ("Unresolved", None))
        self.assertEqual(grade_selection(final_boxscore(), {**pick, "team_id": "2"}), ("Unresolved", None))
        passing = {**pick, "kind": "prop", "market": "player_pass_attempts", "threshold": 2.5, "side": "Over"}
        self.assertEqual(grade_selection(final_boxscore(), passing), ("Hit", 3))

    def test_explicit_inactive_void_and_conditional_excluded(self):
        pick = {"athlete_id": "42", "team_id": "1", "player": "Example Runner",
                "kind": "td", "conditional": 1}
        payload = {"boxscore": {"players": [{"team": {"id": "1"}, "statistics": [
            {"name": "rushing", "labels": ["CAR", "YDS", "TD"], "athletes": [row("42", "Example Runner", [], didNotPlay=True)]}]}]}}
        self.assertEqual(grade_selection(payload, pick), ("Void", None))
        sample = [{"strategy": "AI-assisted", "version": "31", "market": "player_anytime_td", "outcome": result}
                  for result in ["Hit", "Miss", "Pending", "Void", "Unresolved", "Review (conditional)", "Push"]]
        overall = next(row for row in summarize(sample) if row[2] == "All")
        self.assertEqual(overall[-1], .5)

    def test_history_only_never_calls_scoreboard_ai_or_odds(self):
        with TemporaryDirectory() as directory, patch("main.application_directory", return_value=Path(directory)), \
                patch("sys.argv", ["main.py", "--history-only"]), patch("main.fetch_scoreboard") as scoreboard, \
                patch("main.ensure_configured") as ai, patch("main.ensure_api_key_configured") as odds:
            self.assertEqual(main.main(), 0)
            scoreboard.assert_not_called()
            ai.assert_not_called()
            odds.assert_not_called()
            self.assertTrue((Path(directory) / "NFL_Research_History.xlsx").is_file())
