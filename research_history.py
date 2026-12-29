"""Immutable pregame research snapshots and conservative completed-game grading.

No prices, wagers, ROI, or bookmaker settlement are inferred. Only recorded
model thresholds and own offensive TDs are evaluated against final ESPN stats.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
import re
import sqlite3

from late_season import parse_time
from research_props import MARKETS, name_key, number

SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary?event={}"
DB_NAME = "research_history.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, cohort TEXT NOT NULL,
    season TEXT NOT NULL, week TEXT NOT NULL, matchup TEXT NOT NULL,
    kickoff TEXT NOT NULL, captured TEXT NOT NULL, version TEXT NOT NULL,
    UNIQUE(event_id, cohort)
);
CREATE TABLE IF NOT EXISTS settlement_attempts (
    event_id TEXT PRIMARY KEY, attempt_order INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS selections (
    id INTEGER PRIMARY KEY, snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    strategy TEXT NOT NULL, kind TEXT NOT NULL, rank INTEGER NOT NULL,
    player TEXT NOT NULL, athlete_id TEXT NOT NULL, team TEXT NOT NULL, team_id TEXT NOT NULL,
    market TEXT NOT NULL, side TEXT NOT NULL, threshold REAL, description TEXT NOT NULL,
    source TEXT NOT NULL, conditional INTEGER NOT NULL, origin TEXT NOT NULL,
    historical_hits INTEGER, historical_sample INTEGER,
    outcome TEXT NOT NULL DEFAULT 'Pending', actual REAL, result_source TEXT, graded_at TEXT,
    UNIQUE(snapshot_id, strategy, kind, rank)
);
"""


def _connect(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def _items(game, analysis, strategy, baseline=False):
    prefix = "research_baseline_" if baseline else "research_based_"
    for kind, collection in (("prop", prefix + "picks"), ("td", prefix + "touchdown_scorers")):
        for rank, item in enumerate(analysis.get(collection) or [], 1):
            team, player = str(item.get("team") or ""), str(item.get("player") or item.get("player_or_team") or "")
            team_id = str(game.get("away_team_id") if team == game.get("Away Team") else
                          game.get("home_team_id") if team == game.get("Home Team") else "")
            market = "player_anytime_td" if kind == "td" else item.get("market_key")
            source = str(item.get("research_source") or "")
            if not player or not team_id or team_id == "None" or not source.startswith("https://"):
                continue
            athlete_match = re.search(r"/athletes/(\d+)/", source)
            side, threshold = "Yes", None
            if kind == "prop":
                match = re.fullmatch(r"(Over|Under)\s+(\d+(?:\.\d+)?)", str(item.get("play_threshold") or ""), re.I)
                if not match or market not in MARKETS:
                    continue
                side, threshold = match[1].title(), number(match[2])
                if threshold is None or threshold <= 0:
                    continue
            conditional = bool(item.get("rest_risk") or item.get("availability_contingency") or
                               "questionable" in str(item.get("availability", "")).casefold())
            yield (strategy, kind, rank, player, athlete_match[1] if athlete_match else "", team, team_id,
                   market, side, threshold, "Anytime offensive TD" if kind == "td" else str(item.get("bet_description") or ""),
                   source, int(conditional), str(item.get("research_origin") or ""),
                   item.get("historical_hits"), item.get("historical_sample"))


def record_pregame(path, game, analysis, season, week, now=None):
    """Freeze first eligible snapshot per event/cohort; never backfill after kickoff."""
    if analysis.get("research_mode") != "research_only_no_sportsbook_odds":
        return 0
    event_id = str(game.get("event_id") or "")
    kickoff = parse_time(game.get("event_start_utc"))
    now = now or datetime.now(timezone.utc)
    if (not event_id.isdigit() or not kickoff or now >= kickoff or
            re.search(r"\b(?:final|completed|in progress|halftime|quarter|overtime|cancelled|postponed)\b",
                      str(game.get("Game Status") or ""), re.I)):
        return 0
    audit = analysis.get("research_ai_comparison") or {}
    paired = bool(analysis.get("ai_providers_used") and
                  (audit.get("props_ai_selected", 0) or audit.get("td_ai_selected", 0)))
    cohort = "paired" if paired else "standalone"
    items = list(_items(game, analysis, "AI-assisted" if paired else "Standalone baseline"))
    if not items:
        return 0
    if paired:
        baseline = list(_items(game, analysis, "Paired baseline", baseline=True))
        if not baseline:
            return 0  # do not claim a comparison without the frozen counterpart
        items.extend(baseline)
    with closing(_connect(path)) as conn, conn:
        cursor = conn.execute("""INSERT OR IGNORE INTO snapshots
            (event_id,cohort,season,week,matchup,kickoff,captured,version) VALUES (?,?,?,?,?,?,?,?)""",
            (event_id, cohort, str(season), str(week), f"{game['Away Team']} at {game['Home Team']}",
             kickoff.isoformat(), now.isoformat(), str(analysis.get("analysis_version", ""))))
        if not cursor.rowcount:
            return 0
        conn.executemany("""INSERT INTO selections
            (snapshot_id,strategy,kind,rank,player,athlete_id,team,team_id,market,side,threshold,
             description,source,conditional,origin,historical_hits,historical_sample)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", [(cursor.lastrowid, *item) for item in items])
    return len(items)


def _final(payload, event_id):
    competitions = (payload.get("header") or {}).get("competitions") or []
    if not competitions or not isinstance(competitions[0], dict):
        return False
    game = competitions[0]
    status = (game.get("status") or {}).get("type") or {}
    return (str(game.get("id") or (payload.get("header") or {}).get("id")) == event_id
            and status.get("completed") is True and status.get("state") == "post"
            and (str(status.get("name", "")).upper() in {"STATUS_FINAL", "STATUS_FINAL_OVERTIME"} or
                 bool(re.fullmatch(r"final(?:\s*/\s*ot)?", str(status.get("description", "")).casefold()))))


STAT_LABELS = {
    "passingYards": ("passing", "YDS"), "passingAttempts": ("passing", "ATT"),
    "completions": ("passing", "CMP"), "rushingYards": ("rushing", "YDS"),
    "rushingAttempts": ("rushing", "CAR"), "receivingYards": ("receiving", "YDS"),
    "receptions": ("receiving", "REC"), "rushingTouchdowns": ("rushing", "TD"),
    "receivingTouchdowns": ("receiving", "TD"),
}


def _athlete_matches(athlete, pick):
    if pick["athlete_id"]:
        return str(athlete.get("id") or "") == pick["athlete_id"]
    return name_key(athlete.get("displayName") or athlete.get("fullName")) == name_key(pick["player"])


def _stat_from_row(group, row, stat):
    keys, labels, values = group.get("keys") or [], group.get("labels") or [], row.get("stats") or []
    if not isinstance(values, list):
        return None
    if stat in keys:
        index = keys.index(stat)
        if index < len(values):
            return number(values[index])
    label = STAT_LABELS[stat][1]
    if label in labels:
        index = labels.index(label)
        if index < len(values):
            return number(values[index])
    # ESPN passing boxscores may combine completions and attempts (C/ATT).
    if stat in {"passingAttempts", "completions"} and "C/ATT" in labels:
        index = labels.index("C/ATT")
        if index < len(values):
            match = re.fullmatch(r"(\d+)\s*/\s*(\d+)", str(values[index]))
            if match:
                return float(match[1 if stat == "completions" else 2])
    return None


def grade_selection(payload, pick):
    """Return outcome, observed statistic; missing evidence is never a miss.

    Official inactive/DNP entries are void. For a TD miss, require evidence
    of participation and both scoring channels in a complete team boxscore.
    Conditional normal-workload selections are review-only, not auto-scored.
    """
    groups = []
    for entry in (payload.get("boxscore") or {}).get("players") or []:
        if str((entry.get("team") or {}).get("id")) == pick["team_id"]:
            groups.extend(entry.get("statistics") or [])
    matches = []
    for group in groups:
        for row in group.get("athletes") or []:
            if _athlete_matches(row.get("athlete") or {}, pick):
                matches.append((group, row))
    if any(row.get("didNotPlay") is True or row.get("didNotDress") is True or row.get("inactive") is True for _, row in matches):
        # If ESPN also has genuine recorded statistics, conflicting status
        # cannot justify automatic exclusion or scoring.
        if any(any(number(v) not in (None, 0) for v in row.get("stats", [])) for _, row in matches):
            return "Unresolved", None
        return "Void", None
    if not matches:
        # Inactive list may be explicit even if not in player stat groups.
        for entry in payload.get("rosters") or []:
            if str((entry.get("team") or {}).get("id")) != pick["team_id"]:
                continue
            for row in entry.get("roster") or []:
                if _athlete_matches(row.get("athlete") or {}, pick) and (
                        row.get("didNotPlay") is True or row.get("didNotDress") is True or row.get("inactive") is True):
                    return "Void", None
        return "Unresolved", None

    def stat_value(stat, allow_absent=False):
        category, _ = STAT_LABELS[stat]
        relevant = [g for g in groups if str(g.get("name") or g.get("type") or "").casefold() == category]
        if len(relevant) != 1:
            return None
        group = relevant[0]
        rows = group.get("athletes") or []
        matched = [row for row in rows if _athlete_matches(row.get("athlete") or {}, pick)]
        if len(matched) == 1:
            return _stat_from_row(group, matched[0], stat)
        if not matched and allow_absent and rows and all(
                isinstance(r.get("athlete"), dict)
                and (str(r["athlete"].get("id") or "").strip() if pick["athlete_id"] else
                     name_key(r["athlete"].get("displayName") or r["athlete"].get("fullName")))
                and _stat_from_row(group, r, stat) is not None for r in rows):
            # A complete scoring category with no recorded athlete entry
            # contributes zero only when participation is independently shown.
            return 0.
        return None

    if pick["kind"] == "td":
        participated = any(str(g.get("name") or g.get("type") or "").casefold() in {"passing", "rushing", "receiving"}
                           and any(number(v) is not None or re.fullmatch(r"\d+/\d+", str(v)) for v in row.get("stats", []))
                           for g, row in matches)
        if not participated:
            return "Unresolved", None
        rush, receive = (stat_value(key, allow_absent=True) for key in ("rushingTouchdowns", "receivingTouchdowns"))
        if (rush is not None and rush < 0) or (receive is not None and receive < 0):
            return "Unresolved", None
        if rush is None or receive is None:
            # Positive scoring is verifiable even if the other channel is
            # missing, but actual combined total is not known.
            if not any(v is not None and v > 0 for v in (rush, receive)):
                return "Unresolved", None
            actual, outcome = None, "Hit"
        else:
            actual = rush + receive
            outcome = "Hit" if actual > 0 else "Miss"
    else:
        if pick["market"] not in MARKETS or pick["threshold"] is None:
            return "Unresolved", None
        actual = stat_value(MARKETS[pick["market"]][1])
        if actual is None:
            return "Unresolved", None
        outcome = "Push" if actual == pick["threshold"] else "Hit" if (
            actual > pick["threshold"] if pick["side"] == "Over" else actual < pick["threshold"]) else "Miss"
    if pick["conditional"]:
        return "Review (conditional)", actual
    return outcome, actual


def settle_pending(path, fetch_json, now=None, limit=32):
    """One final summary per pending event; retry unresolved data on later runs."""
    now = now or datetime.now(timezone.utc)
    count = failures = 0
    with closing(_connect(path)) as conn:
        events = conn.execute("""SELECT s.event_id,MIN(s.kickoff) AS kickoff FROM snapshots s
            JOIN selections p ON p.snapshot_id=s.id
            LEFT JOIN settlement_attempts a ON a.event_id=s.event_id
            WHERE p.outcome IN ('Pending','Unresolved')
            AND s.kickoff <= ? GROUP BY s.event_id
            ORDER BY COALESCE(MAX(a.attempt_order),0),MIN(s.kickoff),s.event_id LIMIT ?""", (now.isoformat(), limit)).fetchall()
        for event in events:
            # Advance the retry queue even if a result is unavailable/non-final.
            with conn:
                conn.execute("""INSERT INTO settlement_attempts(event_id,attempt_order)
                    VALUES (?, (SELECT COALESCE(MAX(attempt_order),0)+1 FROM settlement_attempts))
                    ON CONFLICT(event_id) DO UPDATE SET attempt_order=excluded.attempt_order""",
                    (event["event_id"],))
            url = SUMMARY_URL.format(event["event_id"])
            try:
                payload = fetch_json(url)
                if not _final(payload, event["event_id"]):
                    continue
                picks = conn.execute("""SELECT p.* FROM selections p JOIN snapshots s ON s.id=p.snapshot_id
                    WHERE s.event_id=? AND p.outcome IN ('Pending','Unresolved')""", (event["event_id"],)).fetchall()
                # Stage the whole event before writing. An incomplete/malformed
                # response must not commit a partially graded set of selections.
                grades = [(pick["id"], *grade_selection(payload, pick)) for pick in picks]
                newly_graded = 0
                with conn:
                    for pick_id, outcome, actual in grades:
                        cursor = conn.execute("""UPDATE selections SET outcome=?,actual=?,result_source=?,graded_at=?
                            WHERE id=? AND outcome IN ('Pending','Unresolved')""",
                            (outcome, actual, url, now.isoformat(), pick_id))
                        newly_graded += cursor.rowcount if outcome != "Unresolved" else 0
                count += newly_graded
            except (OSError, HTTPException, RuntimeError, ValueError, TypeError, KeyError, AttributeError, IndexError):
                failures += 1
    return count, failures


def history_rows(path):
    with closing(_connect(path)) as conn:
        return [dict(row) for row in conn.execute("""SELECT s.season,s.week,s.matchup,s.kickoff,s.captured,s.version,
            s.event_id,s.cohort,p.* FROM selections p JOIN snapshots s ON s.id=p.snapshot_id
            ORDER BY s.kickoff DESC,p.strategy,p.kind,p.rank""")]


def summarize(rows):
    buckets = defaultdict(Counter)
    for row in rows:
        market_groups = ("All", row["market"])
        if row["market"] != "player_anytime_td":
            market_groups += ("All player props",)
        for market in market_groups:
            buckets[(row["strategy"], row["version"], market)][row["outcome"]] += 1
    results = []
    for (strategy, version, market), counts in sorted(buckets.items()):
        wins, losses = counts["Hit"], counts["Miss"]
        results.append([strategy, version, market, wins, losses, counts["Push"], counts["Void"],
                        counts["Review (conditional)"], counts["Unresolved"], counts["Pending"],
                        wins/(wins+losses) if wins+losses else None])
    return results


def summarize_by_week(rows):
    """Keep weekly results separate by season, version, and strategy."""
    weeks = defaultdict(list)
    for row in rows:
        weeks[(row["season"], row["week"])].append(row)
    output = []
    for (season, week), items in sorted(weeks.items(), key=lambda kv: tuple(int(v) if str(v).isdigit() else -1 for v in kv[0]), reverse=True):
        for summary in summarize(items):
            if summary[2] in {"All", "All player props", "player_anytime_td"}:
                output.append([season, week, *summary])
    return output
