"""Freeze paid AI recommendations before kickoff and grade public final results.

The database is deliberately separate from the free research-history database.
Recorded model descriptions are not independent verification of a sportsbook
quote, a placed bet, profit, or official settlement.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
import json
from pathlib import Path
import re
import sqlite3
import tempfile

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from late_season import name_key, parse_time, rest_risk, confirmed_rest
from paid_grading import _final, grade_selection, number, MARKETS

DB_NAME = "paid_research_history.sqlite3"
WORKBOOK_NAME = "NFL_Paid_Research_History.xlsx"
SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary?event={}"
TRACKER_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, mode TEXT NOT NULL, model TEXT NOT NULL,
    season TEXT NOT NULL, week TEXT NOT NULL, matchup TEXT NOT NULL,
    away_id TEXT NOT NULL, home_id TEXT NOT NULL, kickoff TEXT NOT NULL,
    captured TEXT NOT NULL, response_id TEXT NOT NULL, tracker_version INTEGER NOT NULL,
    analysis_json TEXT NOT NULL, UNIQUE(event_id,mode,model)
);
CREATE TABLE IF NOT EXISTS selections (
    id INTEGER PRIMARY KEY, snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    section TEXT NOT NULL, rank INTEGER NOT NULL, player TEXT NOT NULL,
    team_id TEXT NOT NULL, market TEXT NOT NULL, period TEXT NOT NULL, side TEXT NOT NULL,
    threshold REAL, description TEXT NOT NULL, market_line TEXT NOT NULL,
    play_threshold TEXT NOT NULL, probability REAL, confidence REAL, conditional INTEGER NOT NULL,
    outcome TEXT NOT NULL, actual REAL, result_source TEXT, graded_at TEXT,
    UNIQUE(snapshot_id,section,rank)
);
CREATE TABLE IF NOT EXISTS settlement_attempts (
    event_id TEXT PRIMARY KEY, attempt_order INTEGER NOT NULL
);
"""


def _connect(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def _team_id(game, text):
    key = name_key(text)
    matches = []
    for location in ("Away", "Home"):
        team = str(game.get(location + " Team") or "")
        aliases = {name_key(team), name_key(team.split()[-1]) if team else "",
                   name_key(game.get(location.lower() + "_team_abbreviation"))}
        if key and key in aliases:
            matches.append(str(game.get(location.lower() + "_team_id") or ""))
    return matches[0] if len(matches) == 1 else ""


def _conditional(item, game, analysis, player, team_id):
    text = " ".join(str(item.get(key) or "") for key in
                    ("risk_factors", "availability", "bet_description", "play_threshold"))
    if re.search(r"\b(?:questionable|doubtful|if (?:active|cleared|available|he plays|starting)|snap count|limited (?:snaps|workload)|starter.rest|rest risk)\b", text, re.I):
        return True
    for impact in analysis.get("injury_news_impact") or []:
        if name_key(impact.get("player")) == name_key(player) and re.search(r"\b(?:questionable|doubtful|inactive|out|limited|snap count)\b", str(impact.get("status") or ""), re.I):
            return True
    context = (analysis.get("independent_context") or {}).get("starter_rest") or []
    for location in ("Away", "Home"):
        team = game[location + " Team"]
        if team_id and str(game.get(location.lower() + "_team_id")) != team_id:
            continue
        if (team_id and rest_risk(context, team, player)) or confirmed_rest(context, team, player) or any(
                row.get("player") and name_key(row["player"]) == name_key(player)
                and row.get("level") == "workload_risk"
                for entry in context if entry.get("team") == team for row in entry.get("reports", [])):
            return True
    return False


# Do not grade "play up to X" as though X were the recommendation. Parse only
# an explicit, unambiguous description; keep other original rows for review.
_PLAYER_SUFFIX = {
    "passing yards": "passing_yards", "pass yards": "passing_yards",
    "passing attempts": "passing_attempts", "pass attempts": "passing_attempts",
    "completions": "completions", "passing completions": "completions",
    "passing touchdowns": "passing_touchdowns", "passing tds": "passing_touchdowns",
    "interceptions": "interceptions", "interceptions thrown": "interceptions",
    "rushing yards": "rushing_yards", "rush yards": "rushing_yards",
    "rushing attempts": "rushing_attempts", "carries": "rushing_attempts",
    "receiving yards": "receiving_yards", "receptions": "receptions",
    "rushing touchdowns": "rushing_touchdowns", "receiving touchdowns": "receiving_touchdowns",
}


def _parse(game, item, section):
    desc = str(item.get("bet_description") or "").strip()
    player = str(item.get("player") or item.get("player_or_team") or "").strip()
    team_id = _team_id(game, item.get("team"))
    text = re.sub(r"\s+", " ", desc.casefold().replace("−", "-").strip())
    if section == "touchdown_scorers":
        return player, team_id, "anytime_td", "full_game", "Yes", None
    if section == "upset_watch":
        return player, team_id, "upset_watch", "", "", None
    if item.get("market_type") == "Player Prop":
        if player and text.startswith(player.casefold() + " "):
            text = text[len(player.casefold()) + 1:]
        if text in {"first touchdown (game)", "first touchdown", "first team touchdown", "first half touchdown"}:
            return player, team_id, text.replace(" ", "_"), "", "Yes", None
        # No period-specific/combined/ladders inferred from a full-game boxscore.
        if text in {"anytime touchdown", "anytime td", "anytime touchdown scorer", "to score a touchdown"}:
            return player, team_id, "anytime_td", "full_game", "Yes", None
        match = re.fullmatch(r"(over|under) (\d+(?:\.\d+)?) (.+)", text)
        if match and match[3] in _PLAYER_SUFFIX:
            return player, team_id, _PLAYER_SUFFIX[match[3]], "full_game", match[1].title(), number(match[2])
        return player, team_id, "unsupported_player", "", "", None
    if item.get("market_type") == "Game Prop":
        team_id = _team_id(game, item.get("player_or_team")) or team_id
        period = "first_half" if re.search(r"\b(?:first[- ]half|1st half|1h)\b", text) else "full_game"
        # The ordered game-level contract explicitly identifies half entries,
        # but only use a half score when the description itself says so.
        core = re.sub(r"\b(?:full[- ]game|first[- ]half|1st half|1h|game total|total|spread)\b", "", text)
        core = re.sub(r"\s+", " ", core.replace("()", "").replace("( )", "")).strip(" :")
        total = re.fullmatch(r"(over|under) (\d+(?:\.\d+)?)(?: points)?", core)
        # Combined-game total only; not a team total.
        game_designation = name_key(player) in {"game", "fullgame", "gametotal", "total", "firsthalf", "firsthalftotal", "bothteams", "matchup", "", name_key(game["Away Team"] + " at " + game["Home Team"])}
        if total and not team_id and game_designation and "team total" not in text:
            return player, "", "total", period, total[1].title(), number(total[2])
        if team_id:
            # Accept a team name followed by a signed spread, or the bare
            # signed value for the exact team in the structured player/team field.
            spread = re.fullmatch(r"(.*?)([+-]\d+(?:\.\d+)?)", core)
            if spread and (not spread[1].strip() or _team_id(game, spread[1].strip()) == team_id):
                return player, team_id, "spread", period, "Spread", number(spread[2])
            ml = re.fullmatch(r"(.*?)(?:moneyline|ml|to win)", core)
            if ml and (not ml[1].strip() or _team_id(game, ml[1].strip()) == team_id) and period == "full_game":
                return player, team_id, "moneyline", period, "Win", None
    return player, team_id, "unsupported_game", "", "", None


def _items(game, analysis):
    seen = set()
    for section in ("picks", "touchdown_scorers", "sneaky_props", "game_level_bets", "upset_watch"):
        for rank, item in enumerate(analysis.get(section) or [], 1):
            if not isinstance(item, dict):
                continue
            player, team, market, period, side, threshold = _parse(game, item, section)
            conditional = _conditional(item, game, analysis, player, team)
            supported = market in MARKETS or market in {"anytime_td", "spread", "total", "moneyline"}
            # Never silently infer first-half from a positional slot or grade it
            # as full-game when the ordered contract requires an explicit half.
            if section == "game_level_bets":
                expected = {1: ("spread", "full_game"), 2: ("spread", "first_half"),
                            3: ("total", "full_game"), 4: ("total", "first_half")}.get(rank)
                if (market, period) != expected:
                    supported = False
            if market in MARKETS or market == "anytime_td":
                supported = supported and bool(name_key(player))
                if section == "touchdown_scorers" and not team:
                    supported = False
            key = (name_key(player) if market in MARKETS or market == "anytime_td" else team,
                   market, period, side, threshold)
            outcome = "Pending" if supported else "Review (unsupported)"
            if supported:
                if key in seen:
                    outcome = "Review (duplicate)"
                seen.add(key)
            probability = number(item.get("estimated_td_probability") if section == "touchdown_scorers" else item.get("estimated_hit_probability"))
            if probability is not None and not 0 <= probability <= 100:
                probability = None
            yield (section, rank, player, team, market, period, side, threshold,
                   "Anytime offensive TD" if section == "touchdown_scorers" else str(item.get("bet_description") or ""),
                   str(item.get("market_line") or ""), str(item.get("play_threshold") or ""),
                   probability, number(item.get("confidence")), int(conditional), outcome)


def record_pregame(path, game, analysis, season, week, now=None):
    """First fresh response per event/mode/model, independent of cache reuse."""
    now = now or datetime.now(timezone.utc)
    kickoff = parse_time(game.get("event_start_utc"))
    event_id, away_id, home_id = (str(game.get(k) or "") for k in ("event_id", "away_team_id", "home_team_id"))
    usage = analysis.get("api_usage") or {}
    response_id = str(usage.get("response_id") or "")
    model = str(usage.get("model") or "")
    if (not kickoff or now >= kickoff or not all(v.isdigit() for v in (event_id, away_id, home_id))
            or away_id == home_id or analysis.get("cache_reused") or not response_id or not model
            or re.search(r"\b(?:final|completed|in progress|halftime|quarter|overtime|cancelled|canceled|postponed)\b",
                         str(game.get("Game Status") or ""), re.I)):
        return 0
    # Keep incomplete model responses out of the first-snapshot comparison.
    if (len(analysis.get("picks") or []) != 5 or len(analysis.get("touchdown_scorers") or []) != 3
            or len(analysis.get("game_level_bets") or []) != 4
            or not 1 <= len(analysis.get("sneaky_props") or []) <= 3 or len(analysis.get("upset_watch") or []) != 1):
        return 0
    sections = ("picks", "touchdown_scorers", "game_level_bets", "sneaky_props", "upset_watch")
    if any(not isinstance(item, dict) for section in sections for item in analysis[section]):
        return 0
    items = list(_items(game, analysis))
    if not items:
        return 0
    mode = "Paid context" if "independent_context" in analysis else "Paid original"
    with closing(_connect(path)) as conn, conn:
        cursor = conn.execute("""INSERT OR IGNORE INTO snapshots
            (event_id,mode,model,season,week,matchup,away_id,home_id,kickoff,captured,response_id,tracker_version,analysis_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (event_id, mode, model, str(season), str(week), f"{game['Away Team']} at {game['Home Team']}",
             away_id, home_id, kickoff.isoformat(), now.isoformat(), response_id, TRACKER_VERSION,
             json.dumps(analysis, ensure_ascii=False)))
        if not cursor.rowcount:
            return 0
        conn.executemany("""INSERT INTO selections (snapshot_id,section,rank,player,team_id,market,period,side,
            threshold,description,market_line,play_threshold,probability,confidence,conditional,outcome)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", [(cursor.lastrowid, *item) for item in items])
    return len(items)


def settle_pending(path, fetch_json, now=None, limit=32):
    now = now or datetime.now(timezone.utc)
    count = failures = 0
    with closing(_connect(path)) as conn:
        events = conn.execute("""SELECT s.event_id FROM snapshots s JOIN selections p ON p.snapshot_id=s.id
            LEFT JOIN settlement_attempts a ON a.event_id=s.event_id
            WHERE p.outcome IN ('Pending','Unresolved') AND s.kickoff <= ?
            GROUP BY s.event_id ORDER BY COALESCE(MAX(a.attempt_order),0),MIN(s.kickoff),s.event_id LIMIT ?""",
            (now.isoformat(), limit)).fetchall()
        for event in events:
            event_id = event["event_id"]
            with conn:
                conn.execute("""INSERT INTO settlement_attempts VALUES (?,(SELECT COALESCE(MAX(attempt_order),0)+1 FROM settlement_attempts))
                    ON CONFLICT(event_id) DO UPDATE SET attempt_order=excluded.attempt_order""", (event_id,))
            url = SUMMARY_URL.format(event_id)
            try:
                payload = fetch_json(url)
                if not _final(payload, event_id):
                    continue
                picks = conn.execute("""SELECT p.*,s.away_id,s.home_id FROM selections p JOIN snapshots s ON s.id=p.snapshot_id
                    WHERE s.event_id=? AND p.outcome IN ('Pending','Unresolved')""", (event_id,)).fetchall()
                grades = [(p["id"], *grade_selection(payload, dict(p))) for p in picks]
                with conn:
                    for pick_id, outcome, actual in grades:
                        updated = conn.execute("""UPDATE selections SET outcome=?,actual=?,result_source=?,graded_at=?
                            WHERE id=? AND outcome IN ('Pending','Unresolved')""",
                            (outcome, actual, url, now.isoformat(), pick_id))
                        count += updated.rowcount if outcome != "Unresolved" else 0
            except (OSError, HTTPException, RuntimeError, ValueError, TypeError, KeyError, AttributeError, IndexError):
                failures += 1
    return count, failures


def history_rows(path):
    with closing(_connect(path)) as conn:
        return [dict(row) for row in conn.execute("""SELECT s.season,s.week,s.matchup,s.mode,s.model,s.captured,
            s.response_id,s.tracker_version,s.event_id,p.* FROM selections p JOIN snapshots s ON p.snapshot_id=s.id
            ORDER BY s.kickoff DESC,s.mode,p.section,p.rank""")]


def summarize(rows):
    groups = defaultdict(Counter)
    for item in rows:
        base = (item["season"], item["week"], item["mode"], item["model"])
        for label in ("All", item["section"], item["market"]):
            groups[(*base, label)][item["outcome"]] += 1
    for key, counts in sorted(groups.items()):
        hits, misses = counts["Hit"], counts["Miss"]
        yield (*key, hits, misses, counts["Push"], counts["Void"], counts["Review (conditional)"],
               counts["Review (unsupported)"], counts["Review (duplicate)"], counts["Unresolved"], counts["Pending"],
               hits / (hits + misses) if hits + misses else None)


def _append_safe(sheet, values):
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"  # prevent externally supplied strings becoming formulas


def _header(sheet, row):
    for cell in sheet[row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="17365D")
        cell.alignment = Alignment(wrap_text=True)


def add_history_sheet(workbook, rows):
    sheet = workbook.create_sheet("Paid Historical Results")
    sheet.sheet_view.showGridLines = False
    sheet.append(["PAID HISTORY — FROZEN RECOMMENDATIONS"])
    sheet.merge_cells("A1:O1")
    _header(sheet, 1)
    sheet.append(["Hit rate = hits / (hits + misses). Exact description thresholds only; no sportsbook verification or actual wager/ROI inferred. Full-game includes overtime. Unsupported, duplicate, conditional and unresolved rows excluded. Original and context modes are separate; compare matched games, not unequal samples."])
    sheet.merge_cells("A2:O2")
    sheet["A2"].alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[2].height = 46
    sheet.append(["Season", "Week", "Mode", "Model", "Section / market", "Hits", "Misses", "Pushes", "Voids", "Conditional", "Unsupported", "Duplicate", "Unresolved", "Pending", "Hit rate"])
    _header(sheet, 3)
    for row in summarize(rows):
        _append_safe(sheet, list(row))
        sheet.cell(sheet.max_row, 15).number_format = "0.0%"
    if not rows:
        sheet.append(["No fresh pregame paid snapshots recorded yet."])
    # Cohort comparison includes only same-event/same-model snapshots for which
    # both modes exist. Unsupported/conditional rows still remain excluded.
    present = defaultdict(set)
    for item in rows:
        present[(item["event_id"], item["model"])].add(item["mode"])
    paired = [item for item in rows
              if present[(item["event_id"], item["model"])] == {"Paid original", "Paid context"}]
    sheet.append([])
    sheet.append(["MATCHED GAMES ONLY — ORIGINAL VS CONTEXT"])
    _header(sheet, sheet.max_row)
    sheet.append(["Season", "Week", "Mode", "Model", "Section / market", "Hits", "Misses", "Pushes", "Voids", "Conditional", "Unsupported", "Duplicate", "Unresolved", "Pending", "Hit rate"])
    _header(sheet, sheet.max_row)
    for row in summarize(paired):
        _append_safe(sheet, list(row))
        sheet.cell(sheet.max_row, 15).number_format = "0.0%"
    if not paired:
        sheet.append(["No matched original/context snapshots recorded yet."])
    sheet.append([])
    sheet.append(["FROZEN SELECTION DETAILS"])
    _header(sheet, sheet.max_row)
    labels = ["Season", "Week", "Mode", "Model", "Matchup", "Section", "Rank", "Player / team", "Market", "Period",
              "Description", "AI-reported market line", "Model play threshold", "Graded threshold", "Probability (%)",
              "Confidence", "Conditional", "Outcome", "Actual", "Captured (UTC)", "Result source", "Response ID", "ESPN event ID"]
    keys = ["season", "week", "mode", "model", "matchup", "section", "rank", "player", "market", "period",
            "description", "market_line", "play_threshold", "threshold", "probability", "confidence", "conditional",
            "outcome", "actual", "captured", "result_source", "response_id", "event_id"]
    sheet.append(labels)
    _header(sheet, sheet.max_row)
    for row in rows:
        _append_safe(sheet, [row.get(key) for key in keys])
        cell = sheet.cell(sheet.max_row, 21)
        if isinstance(cell.value, str) and cell.value.startswith("https://site.api.espn.com/"):
            cell.hyperlink = cell.value
            cell.style = "Hyperlink"
    for i, width in enumerate([12, 10, 19, 24, 42, 22, 11, 25, 24, 19, 33, 30, 28, 18, 17, 13, 13, 25, 14, 28, 47, 24, 19], 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    sheet.freeze_panes = "F4"
    return sheet


def write_history_workbook(path, rows):
    workbook = Workbook()
    workbook.remove(workbook.active)
    add_history_sheet(workbook, rows)
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".xlsx", prefix=".paid-history-", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        workbook.save(temporary)
        temporary.replace(path)
    finally:
        workbook.close()
        temporary.unlink(missing_ok=True)
    return path
