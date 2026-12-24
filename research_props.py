"""Compact, source-linked evidence and non-predictive research-only prop fallback."""
from __future__ import annotations

import json
import math
import re
from typing import Any


def name_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def number(value: Any) -> float | None:
    try:
        result = float(str(value).replace(",", ""))
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


# Each statistic needs a relevant workload signal, not just an isolated result.
MARKETS = {
    "player_pass_yds": ("passing yards", "passingYards", "passingAttempts", 15, {"QB"}),
    "player_pass_attempts": ("passing attempts", "passingAttempts", "passingAttempts", 15, {"QB"}),
    "player_pass_completions": ("completions", "completions", "passingAttempts", 15, {"QB"}),
    "player_rush_yds": ("rushing yards", "rushingYards", "rushingAttempts", 5, {"QB", "RB"}),
    "player_rush_attempts": ("rushing attempts", "rushingAttempts", "rushingAttempts", 5, {"QB", "RB"}),
    "player_reception_yds": ("receiving yards", "receivingYards", "receivingTargets", 3, {"RB", "WR", "TE"}),
    "player_receptions": ("receptions", "receptions", "receivingTargets", 3, {"RB", "WR", "TE"}),
}


def _stats(usage: dict, key: str) -> tuple[float, list[float]] | None:
    games = number(usage.get("games_available"))
    season = usage.get("season") or {}
    recent = (usage.get("recent") or [])[:3]
    total = number(season.get(key))
    values = [number((game.get("stats") or {}).get(key)) for game in recent]
    if not games or games < 3 or total is None or len(values) != 3 or any(v is None for v in values):
        return None
    return round(total / games, 2), values


def evidence_rows(research: dict, usage_by_player: dict, teams: tuple[str, str]) -> list[dict]:
    """Select sourced current candidates with meaningful season and recent usage."""
    sources = {}
    for source in research.get("sources") or []:
        title = str(source.get("title") or "")
        url = str(source.get("url") or "")
        prefix = "ESPN player game log — "
        if title.startswith(prefix) and url.startswith("https://"):
            sources[name_key(title[len(prefix):])] = url
    statuses = {}
    for report in research.get("injury_statuses") or []:
        statuses.setdefault(name_key(report.get("player")), []).append(str(report.get("status") or ""))
    candidates = research.get("selected_player_candidates") or {}
    rosters = research.get("rosters") or {}
    confirmed = research.get("confirmed_starting_qbs") or {}
    chart = {}
    for line in str(research.get("research_text") or "").splitlines():
        match = re.match(r"ESPN OFFENSIVE DEPTH CHART QUARTERBACKS — (.+?): QB1: ([^;]+?)(?:;|\. Treat QB1|$)", line)
        if match:
            chart[match[1]] = match[2]
    grouped = []
    for team in teams:
        rows = []
        roster = {name_key(name) for name in rosters.get(team, [])}
        for candidate in candidates.get(team, []):
            player = str(candidate.get("name") or "")
            key = name_key(player)
            usage = usage_by_player.get(key) or {}
            position = str(candidate.get("position") or "").upper()
            if not key or key not in sources or (roster and key not in roster):
                continue
            if "not a prop candidate" in str(usage.get("research_reason") or "").casefold():
                continue
            labels = statuses.get(key, [])
            # Unknown status is not a confirmation of game-day availability.
            if any(re.search(r"\b(out|doubtful|ir|pup|nfi|suspended|inactive)\b|injured reserve|physically unable", s, re.I) for s in labels):
                continue
            if position == "QB":
                starter = confirmed.get(team)
                # Do not promote an unconfirmed backup just because he has logs.
                # The collector records the ordered depth chart separately.
                if not starter:
                    starter = chart.get(team)
                if not starter or name_key(starter) != key:
                    continue
            markets = {}
            for market, (_, stat, workload, minimum, positions) in MARKETS.items():
                if position not in positions:
                    continue
                values = _stats(usage, stat)
                volume = _stats(usage, workload)
                if not values or not volume or min(volume[0], sum(volume[1]) / 3) < minimum:
                    continue
                if values[0] <= 0:
                    continue
                markets[market] = values
            if not markets:
                continue
            td = {}
            for stat in ("rushingTouchdowns", "receivingTouchdowns"):
                if values := _stats(usage, stat):
                    td[stat] = values
            # Keep the data needed for the chosen markets and the workload
            # evidence alongside the player, not in a separate oversized block.
            workload_stats = {}
            for market in markets:
                workload = MARKETS[market][2]
                workload_stats[workload] = _stats(usage, workload)
            rows.append({
                "team": team, "player": player, "position": position,
                "games": usage["games_available"], "availability": "; ".join(labels) or "No designation found; not confirmed active",
                "markets": markets, "workload": workload_stats, "td": td,
                "source": sources[key],
                "reason": str(candidate.get("research_reason") or "")[:180],
            })
        # Favor established, current workloads and retain deterministic order.
        rows.sort(key=lambda r: (
            max(min(v[0], sum(v[1]) / 3) / next(m[3] for m in MARKETS.values() if m[2] == stat)
                for stat, v in r["workload"].items()), number(r["games"]) or 0
        ), reverse=True)
        grouped.append(rows)
    balanced = []
    for index in range(max(map(len, grouped), default=0)):
        for group in grouped:
            if index < len(group):
                balanced.append(group[index])
    return balanced


def compact_prompt(rows: list[dict], research: dict, budget: int) -> tuple[str, bool]:
    """Pack whole player records before optional team context; each retains its source."""
    header = (
        "SELECTED PLAYER EVIDENCE (current candidates; each statistic is "
        "[season per-game average, [last 3 game values newest first]]. "
        "Market keys identify full-game statistics; workload is in attempts/targets. "
        "Source URLs are supplied with each row. Missing evidence is not zero. "
        "Availability not confirmed unless explicitly stated.)"
    )
    if len(header) > budget:
        return "", bool(rows)
    lines = [header]
    used = len(header)
    omitted = False
    for row in rows:
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        if used + 1 + len(line) <= budget:
            lines.append(line)
            used += 1 + len(line)
        else:
            omitted = True
    # Optional opponent context, using complete sections only; never consume
    # the primary evidence budget with the source index or news feed.
    for section in str(research.get("research_text") or "").split("\n\n"):
        if section.startswith("ESPN CURRENT-SEASON TEAM STATISTICS"):
            if used + 2 + len(section) <= budget:
                lines.append("\n" + section)
                used += 2 + len(section)
            else:
                omitted = True
    return "\n".join(lines), omitted


def supported_pick(pick: dict, row: dict, market: str | None) -> bool:
    """Require a real, supported full-game market and a consistent exact threshold."""
    if market not in row["markets"]:
        return False
    description = str(pick.get("bet_description") or "")
    threshold = str(pick.get("play_threshold") or "")
    match = re.match(r"\s*(over|under)\s+(\d+(?:\.\d+)?)\b", description, re.I)
    other = re.fullmatch(r"\s*(?:(over|under)\s+)?(\d+(?:\.\d+)?)\s*", threshold, re.I)
    if not match or not other or float(match[2]) != float(other[2]):
        return False
    if description[match.end():].strip().casefold() != MARKETS[market][0]:
        return False
    if other[1] and match[1].casefold() != other[1].casefold():
        return False
    return True


def historical_picks(rows: list[dict], existing: list[dict], target: int = 3) -> list[dict]:
    """Fill missing slots using observed recent results, NOT a predicted hit probability.

    Use a half-point near the season average, rather than lowering a line until
    every game clears it. Require at least two of the last three games on one side.
    """
    used = {name_key(pick.get("player_or_team")) for pick in existing}
    result = []
    for row in rows:
        if len(existing) + len(result) >= target:
            break
        if name_key(row["player"]) in used:
            continue
        choices = []
        for market, (average, recent) in row["markets"].items():
            # Primary yardage/reception markets; avoid counting workload itself
            # as another candidate for the same player.
            if market not in {"player_pass_yds", "player_rush_yds", "player_reception_yds", "player_receptions"}:
                continue
            threshold = math.floor(average) + 0.5
            if threshold <= 0 or any(value < 0 for value in recent) and market == "player_receptions":
                continue
            over = sum(value > threshold for value in recent)
            side, hits = ("Over", over) if over >= 2 else ("Under", 3 - over)
            recent_average = sum(recent) / 3
            # Keep the same usage plausibility checks as model props; avoid
            # extreme thresholds in low-volume, discretized markets.
            if side == "Over" and threshold > 1.10 * max(average, recent_average, 0.1):
                continue
            if side == "Under" and threshold < 0.70 * min(average, recent_average):
                continue
            choices.append((hits, market, side, threshold, average, recent_average, recent))
        if not choices:
            continue
        hits, market, side, threshold, average, recent_average, recent = max(choices, key=lambda c: c[0])
        label = MARKETS[market][0]
        result.append({
            "market_type": "Player Prop", "player_or_team": row["player"],
            "bet_description": f"{side} {threshold:g} {label}",
            "play_threshold": f"{side} {threshold:g}",
            "estimated_hit_probability": None,
            "historical_hits": hits, "historical_sample": len(recent),
            "confidence": 4, "data_quality": "Limited — historical only",
            "statistical_rationale": (
                f"ESPN: {average:.1f} season / {recent_average:.1f} last 3; "
                f"recent results {', '.join(f'{v:g}' for v in recent)}; "
                f"{hits}/3 on this side of the season-average model threshold."
            ),
            "risk_factors": "Small historical sample; no calibrated probability, matchup adjustment or live price.",
            "research_source": row["source"], "research_origin": "historical_fallback",
            "average_per_game": f"{label.capitalize()}: {average:.1f} season / {recent_average:.1f} last 3",
        })
        used.add(name_key(row["player"]))
    return result
