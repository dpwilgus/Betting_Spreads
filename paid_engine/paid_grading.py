"""Conservative ESPN result grading for frozen paid recommendations.
Player-stat grading follows the free tracker; no sportsbook settlement is inferred.
"""
from __future__ import annotations

import math
import re

from late_season import name_key

MARKETS = {
    "passing_yards": "passingYards", "passing_attempts": "passingAttempts",
    "completions": "completions", "passing_touchdowns": "passingTouchdowns",
    "interceptions": "interceptions", "rushing_yards": "rushingYards",
    "rushing_attempts": "rushingAttempts", "receiving_yards": "receivingYards",
    "receptions": "receptions", "rushing_touchdowns": "rushingTouchdowns",
    "receiving_touchdowns": "receivingTouchdowns",
}


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(str(value).replace(",", ""))
        return value if math.isfinite(value) else None
    except (ValueError, TypeError):
        return None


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
    "passingYards": ("passing", "YDS"), "passingTouchdowns": ("passing", "TD"), "interceptions": ("passing", "INT"), "passingAttempts": ("passing", "ATT"),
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


def grade_player(payload, pick):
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

    if pick["market"] == "anytime_td":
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
        actual = stat_value(MARKETS[pick["market"]])
        if actual is None:
            return "Unresolved", None
        outcome = "Push" if actual == pick["threshold"] else "Hit" if (
            actual > pick["threshold"] if pick["side"] == "Over" else actual < pick["threshold"]) else "Miss"
    if pick["conditional"]:
        return "Review (conditional)", actual
    return outcome, actual



def _player_identity(payload, pick):
    """Resolve one exact athlete across the two teams; never guess a club/name."""
    team_ids = {pick["away_id"], pick["home_id"]}
    groups = []
    for entry in (payload.get("boxscore") or {}).get("players") or []:
        team_id = str((entry.get("team") or {}).get("id") or "")
        if team_id in team_ids:
            groups.extend((team_id, group.get("athletes") or []) for group in entry.get("statistics") or [])
    for entry in payload.get("rosters") or []:
        team_id = str((entry.get("team") or {}).get("id") or "")
        if team_id in team_ids:
            groups.append((team_id, entry.get("roster") or []))
    found = set()
    missing_ids = False
    for team_id, rows in groups:
        for row in rows:
            athlete = row.get("athlete") or {}
            if name_key(athlete.get("displayName") or athlete.get("fullName")) != name_key(pick["player"]):
                continue
            athlete_id = str(athlete.get("id") or "").strip()
            if not athlete_id or not athlete_id.isdigit():
                missing_ids = True
            else:
                found.add((team_id, athlete_id))
    if len(found) != 1 or missing_ids:
        return None
    team_id, athlete_id = found.pop()
    if pick["team_id"] and team_id != pick["team_id"]:
        return None
    return {**pick, "team_id": team_id, "athlete_id": athlete_id}


def _scores(payload, pick):
    """Strictly require both exact team identities and complete period scores."""
    competitors = payload["header"]["competitions"][0].get("competitors") or []
    scores = {}
    for competitor in competitors:
        team_id = str((competitor.get("team") or {}).get("id") or competitor.get("id") or "")
        if team_id not in {pick["away_id"], pick["home_id"]} or team_id in scores:
            return None
        if pick["period"] == "first_half":
            lines = competitor.get("linescores") or []
            if len(lines) < 2:
                return None
            values = []
            for index, line in enumerate(lines[:2], 1):
                if not isinstance(line, dict) or (line.get("period") not in (None, index)):
                    return None
                values.append(number(line.get("value", line.get("displayValue"))))
            if any(v is None or v < 0 or not v.is_integer() for v in values):
                return None
            score = sum(values)
        else:
            raw = competitor.get("score")
            score = number(raw.get("value", raw.get("displayValue")) if isinstance(raw, dict) else raw)
            if score is None or score < 0 or not score.is_integer():
                return None
        scores[team_id] = score
    return scores if set(scores) == {pick["away_id"], pick["home_id"]} else None


def grade_selection(payload, pick):
    """Observed recommendation threshold only, including OT for full-game stats."""
    market = pick["market"]
    if market in MARKETS or market == "anytime_td":
        resolved = _player_identity(payload, pick)
        return grade_player(payload, resolved) if resolved else ("Unresolved", None)
    if market not in {"spread", "total", "moneyline"}:
        return "Review (unsupported)", None
    scores = _scores(payload, pick)
    if not scores:
        return "Unresolved", None
    if market == "total":
        actual = sum(scores.values())
        difference = actual - pick["threshold"]
        if pick["side"] == "Under":
            difference = -difference
    else:
        team = pick["team_id"]
        opponent = pick["home_id"] if team == pick["away_id"] else pick["away_id"]
        if team not in scores:
            return "Unresolved", None
        actual = scores[team] - scores[opponent]
        difference = actual + (pick["threshold"] if market == "spread" else 0)
    if pick["conditional"]:
        return "Review (conditional)", actual
    return ("Push" if difference == 0 else "Hit" if difference > 0 else "Miss"), actual
