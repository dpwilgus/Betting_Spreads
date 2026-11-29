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
            points_allowed = raw_allowed / games if games and raw_allowed > games * 10 else raw_allowed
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
    percentage = (wins / decisions * 100) if decisions else 0.0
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
    if not season:
        for item in records if isinstance(records, list) else []:
            if isinstance(item, dict) and _record_parts(str(item.get("record") or "")):
                season = str(item["record"])
                break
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
        elif offense_blend is None:
            projections.append(round(defense_blend, 1))
        elif defense_blend is None:
            projections.append(round(offense_blend, 1))
        else:
            projections.append(round((offense_blend + defense_blend) / 2, 1))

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
    spread_quote = _best_quote(away_spread_quotes) or _best_quote(home_spread_quotes)
    total_quote = _best_quote(total_quotes)
    away_points, home_points = projections
    projected_total = (
        round(away_points + home_points, 1)
        if away_points is not None and home_points is not None else None
    )
    spread_edge = None
    spread_recommendation = "No statistical spread recommendation — verified spread quote or scoring projection unavailable."
    if spread_quote and away_points is not None and home_points is not None:
        quote_team = _norm(spread_quote.get("player"))
        point = _number(spread_quote.get("point"))
        if point is not None:
            if quote_team == away_key:
                edge = (away_points - home_points) + point
                selected_team = names[0]
            else:
                edge = (home_points - away_points) + point
                selected_team = names[1]
            spread_edge = round(edge, 1)
            opposite_team = names[1] if selected_team == names[0] else names[0]
            opposite_line = -point
            spread_recommendation = (
                f"{selected_team} to cover {point:+g} "
                f"({spread_edge:+.1f}-point model edge)"
                if spread_edge >= 1.5 else
                f"{opposite_team} to cover {opposite_line:+g} "
                f"({abs(spread_edge):.1f}-point model edge)"
                if spread_edge <= -1.5 else
                "No spread edge — model is within 1.5 points of the market"
            )
    total_edge = None
    total_recommendation = "No statistical total recommendation — verified total quote or scoring projection unavailable."
    if total_quote and projected_total is not None:
        line = _number(total_quote.get("point"))
        if line is not None:
            total_edge = round(projected_total - line, 1)
            total_recommendation = (
                f"Over {line:g} ({total_edge:.1f}-point model edge)"
                if total_edge >= 1.5 else
                f"Under {line:g} ({abs(total_edge):.1f}-point model edge; model total is below the line)"
                if total_edge <= -1.5 else
                "No total edge — model is within 1.5 points of the market"
            )

    return {
        "methodology": (
            "Deterministic calculation only: 60% season scoring/allowance average plus 40% last-five "
            "average where available; projected team points are the mean of the team's blended scoring "
            "rate and opponent's blended points-allowed rate. No AI-generated game-level analysis."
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
