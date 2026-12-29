"""Deterministic game-level projections from ESPN statistics and sportsbook lines.

This module intentionally does not call or consume an AI model.
"""
from __future__ import annotations

import re
from typing import Any


def _number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        match = re.search(r"-?\d+(?:\.\d+)?", str(value).replace(",", ""))
        return float(match.group(0)) if match else None
    except (TypeError, ValueError):
        return None


def _team_stat(team_stats: dict[str, Any], category: str, names: tuple[str, ...]) -> float | None:
    categories = team_stats.get("categories", {})
    rows = categories.get(category, []) if isinstance(categories, dict) else []
    for name in names:
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("name") == name:
                value = _number(row.get("value"))
                if value is not None:
                    return value
    return None


def _season_scoring(team_stats: dict[str, Any]) -> tuple[float | None, float | None]:
    games = _team_stat(team_stats, "general", ("gamesPlayed",))
    ppg = _team_stat(team_stats, "scoring", ("pointsPerGame", "avgPointsFor"))
    if ppg is None:
        total_points = _team_stat(team_stats, "scoring", ("totalPoints", "pointsFor", "pointsScored"))
        if total_points is not None and games:
            ppg = total_points / games
    points_allowed = _team_stat(
        team_stats, "defensive", ("pointsAllowedPerGame", "avgPointsAllowed")
    )
    if points_allowed is None:
        raw_allowed = _team_stat(team_stats, "defensive", ("pointsAllowed",))
        if raw_allowed is not None:
            points_allowed = raw_allowed / games if games else None
    return ppg, points_allowed


def _recent_results_label(results: list[dict[str, Any]]) -> str:
    rows = [
        row for row in results
        if isinstance(row, dict)
        and _number(row.get("team_score")) is not None
        and _number(row.get("opponent_score")) is not None
    ][:5]
    if not rows:
        return "Unavailable"
    return "; ".join(
        f"{row.get('result', '?')} {row.get('team_score'):g}-{row.get('opponent_score'):g} vs {row.get('opponent', 'Unknown')}"
        for row in rows
    )


def _recent_scoring(results: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    rows = [
        row for row in results
        if isinstance(row, dict)
        and _number(row.get("team_score")) is not None
        and _number(row.get("opponent_score")) is not None
    ][:5]
    if not rows:
        return None, None
    points_for = sum(float(row["team_score"]) for row in rows) / len(rows)
    points_against = sum(float(row["opponent_score"]) for row in rows) / len(rows)
    return points_for, points_against


def _record_parts(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\s*[-–]\s*(\d+)(?:\s*[-–]\s*(\d+))?", str(value or ""))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def _ats_display(record: str) -> str:
    parts = _record_parts(record)
    if not parts:
        return record or "Unavailable"
    wins, losses, pushes = parts
    decisions = wins + losses
    if decisions == 0:
        if pushes == 0:
            return f"{record} (cover rate unavailable; no games recorded)"
        return f"{record} (cover rate unavailable; no decisions, pushes only)"
    percentage = wins / decisions * 100
    return f"{record} ({percentage:.1f}% covers; pushes excluded)"


def _ats_records(records: list[dict[str, Any]]) -> tuple[str, str]:
    season = ""
    last_five = ""
    for item in records if isinstance(records, list) else []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").casefold()
        record = str(item.get("record") or "")
        if not _record_parts(record):
            continue
        if any(term in label for term in ("last 5", "last five", "last5", "lastfive")):
            last_five = record
        elif any(term in label for term in ("overall", "season", "all games", "total")):
            season = record
    # Never relabel a last-five or home/away split as the overall season record.
    return _ats_display(season), _ats_display(last_five)


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _best_quote(quotes: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not quotes:
        return None
    def score(item: dict[str, Any]) -> tuple[int, float, str]:
        book = str(item.get("sportsbook") or "").casefold()
        try:
            price = float(str(item.get("price") or "0").replace("+", ""))
        except (TypeError, ValueError):
            price = 0.0
        return (1 if book == "draftkings" else 0, price, str(item.get("retrieved_at") or ""))
    return max(quotes, key=score)


def build_statistical_game_analysis(
    game: dict[str, Any],
    research: dict[str, Any],
) -> dict[str, Any]:
    """Project team scores and compare spread/total lines using season + last-five data."""
    names = (str(game.get("Away Team") or ""), str(game.get("Home Team") or ""))
    team_stats = research.get("team_statistics", {})
    recent_results = research.get("team_recent_results", {})
    ats_data = research.get("team_ats_records", {})
    teams = []
    for name in names:
        stats = team_stats.get(name, {}) if isinstance(team_stats, dict) else {}
        season_for, season_against = _season_scoring(stats if isinstance(stats, dict) else {})
        recent_rows = recent_results.get(name, []) if isinstance(recent_results, dict) else []
        recent_for, recent_against = _recent_scoring(recent_rows)
        recent_results_label = _recent_results_label(recent_rows)
        ats_season, ats_last5 = _ats_records(
            ats_data.get(name, []) if isinstance(ats_data, dict) else []
        )
        teams.append({
            "team": name,
            "season_points_for_per_game": season_for,
            "season_points_allowed_per_game": season_against,
            "last5_points_for_per_game": recent_for,
            "last5_points_allowed_per_game": recent_against,
            "last5_results": recent_results_label,
            "ats_season": ats_season,
            "ats_last5": ats_last5,
        })

    projections: list[float | None] = []
    projection_components: list[str] = []
    for index, team in enumerate(teams):
        opponent = teams[1 - index]
        offense_season = team["season_points_for_per_game"]
        offense_recent = team["last5_points_for_per_game"]
        defense_season = opponent["season_points_allowed_per_game"]
        defense_recent = opponent["last5_points_allowed_per_game"]
        # Prefer a season/last-five blend, but do not abandon the projection
        # when one ESPN statistics feed is missing. Use available recent results
        # as the fallback evidence, and disclose unavailable components below.
        offense_blend = (
            0.60 * offense_season + 0.40 * offense_recent
            if offense_season is not None and offense_recent is not None
            else offense_season if offense_season is not None else offense_recent
        )
        defense_blend = (
            0.60 * defense_season + 0.40 * defense_recent
            if defense_season is not None and defense_recent is not None
            else defense_season if defense_season is not None else defense_recent
        )
        if offense_blend is None and defense_blend is None:
            projections.append(None)
            projection_components.append(f"{team['team']}: unavailable")
        elif offense_blend is None:
            projections.append(round(defense_blend, 1))
            projection_components.append(f"{team['team']}: opponent defense only")
        elif defense_blend is None:
            projections.append(round(offense_blend, 1))
            projection_components.append(f"{team['team']}: offense only")
        else:
            projections.append(round((offense_blend + defense_blend) / 2, 1))
            projection_components.append(f"{team['team']}: offense and opponent defense")

    quotes = research.get("verified_sportsbook_game_markets", [])
    quotes = quotes if isinstance(quotes, list) else []
    spread_quotes = [
        quote for quote in quotes
        if isinstance(quote, dict) and quote.get("market_key") == "spreads"
        and quote.get("point") not in (None, "")
        and quote.get("sportsbook") and quote.get("price") not in (None, "")
    ]
    total_quotes = [
        quote for quote in quotes
        if isinstance(quote, dict) and quote.get("market_key") == "totals"
        and quote.get("point") not in (None, "")
        and str(quote.get("side") or "").casefold() in {"over", "under"}
        and quote.get("sportsbook") and quote.get("price") not in (None, "")
    ]
    away_key, home_key = map(_norm, names)
    away_spread_quotes = [q for q in spread_quotes if _norm(q.get("player")) == away_key]
    home_spread_quotes = [q for q in spread_quotes if _norm(q.get("player")) == home_key]
    spread_quote = None
    total_quote = None
    away_points, home_points = projections
    projected_total = (
        round(away_points + home_points, 1)
        if away_points is not None and home_points is not None else None
    )
    spread_edge = None
    spread_recommendation = "No statistical spread recommendation — verified spread quote or scoring projection unavailable."
    spread_candidates = []
    if away_points is not None and home_points is not None:
        for quote in away_spread_quotes + home_spread_quotes:
            quote_team = _norm(quote.get("player"))
            point = _number(quote.get("point"))
            if point is None:
                continue
            if quote_team == away_key:
                edge = (away_points - home_points) + point
                selected_team = names[0]
            elif quote_team == home_key:
                edge = (home_points - away_points) + point
                selected_team = names[1]
            else:
                continue
            spread_candidates.append((edge, quote, selected_team))
    actionable_spreads = [item for item in spread_candidates if item[0] >= 1.5]
    if actionable_spreads:
        spread_edge, spread_quote, selected_team = max(actionable_spreads, key=lambda item: item[0])
        spread_edge = round(spread_edge, 1)
        spread_recommendation = (
            f"{selected_team} to cover {_number(spread_quote.get('point')):+g} "
            f"({spread_edge:+.1f}-point model edge)"
        )
    elif spread_candidates:
        spread_edge, spread_quote, _selected_team = max(spread_candidates, key=lambda item: abs(item[0]))
        spread_edge = round(spread_edge, 1)
        spread_recommendation = "No spread edge — no exact quote supports a side with at least a 1.5-point edge."
    total_edge = None
    total_recommendation = "No statistical total recommendation — verified total quote or scoring projection unavailable."
    if projected_total is not None:
        total_candidates = []
        for quote in total_quotes:
            line = _number(quote.get("point"))
            side = str(quote.get("side") or "").casefold()
            if line is None or side not in {"over", "under"}:
                continue
            edge = projected_total - line if side == "over" else line - projected_total
            total_candidates.append((edge, quote, side))
        actionable_totals = [item for item in total_candidates if item[0] >= 1.5]
        if actionable_totals:
            total_edge, total_quote, side = max(actionable_totals, key=lambda item: item[0])
            total_edge = round(total_edge, 1)
            total_recommendation = (
                f"{side.title()} {_number(total_quote.get('point')):g} "
                f"({total_edge:.1f}-point model edge)"
            )
        elif total_candidates:
            total_edge, total_quote, _side = max(total_candidates, key=lambda item: abs(item[0]))
            total_edge = round(total_edge, 1)
            total_recommendation = "No total edge — no exact quote supports a side with at least a 1.5-point edge."

    # Free-tier scope permits at most one actionable deterministic game-level
    # recommendation. Keep the comparison data, but suppress the weaker pick.
    spread_actionable = spread_quote is not None and spread_edge is not None and abs(spread_edge) >= 1.5 and "No spread edge" not in spread_recommendation
    total_actionable = total_quote is not None and total_edge is not None and abs(total_edge) >= 1.5 and "No total edge" not in total_recommendation
    if spread_actionable and total_actionable:
        if abs(spread_edge) >= abs(total_edge):
            total_recommendation = "Comparison only — spread has the stronger verified statistical edge."
        else:
            spread_recommendation = "Comparison only — total has the stronger verified statistical edge."

    return {
        "methodology": (
            "Deterministic calculation only: 60% season scoring/allowance average plus 40% last-five "
            "average where available; projected team points are the mean of the team's blended scoring "
            "rate and opponent's blended points-allowed rate when both are available; otherwise use the available component. "
            + "; ".join(projection_components) + ". No AI-generated game-level analysis."
        ),
        "teams": teams,
        "projected_away_points": away_points,
        "projected_home_points": home_points,
        "projected_total": projected_total,
        "spread_market": (
            f"{spread_quote.get('line')} ({spread_quote.get('price')}) — {spread_quote.get('sportsbook')}"
            if spread_quote else "No verified sportsbook spread quote"
        ),
        "spread_edge_points": spread_edge,
        "spread_recommendation": spread_recommendation,
        "total_market": (
            f"Total {total_quote.get('point')} "
            f"(quoted side {total_quote.get('side')}, {total_quote.get('price')}) — {total_quote.get('sportsbook')}"
            if total_quote else "No verified sportsbook total quote"
        ),
        "total_edge_points": total_edge,
        "total_recommendation": total_recommendation,
    }
