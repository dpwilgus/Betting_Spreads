"""Compact, source-linked evidence and non-predictive research-only prop fallback."""
from __future__ import annotations

import math
import re
from statistics import median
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


def _touchdown_profile(usage: dict, position: str, college: bool = False) -> dict | None:
    """Observed own offensive touchdowns and workload, not passing TDs or red-zone guesses."""
    games = number(usage.get("games_available"))
    if games is None or games < 3:
        return None
    season = usage.get("season") or {}
    recent = (usage.get("recent") or [])[:3]
    if not recent:
        return None
    if position == "QB":
        scoring_keys, opportunity_keys, minimum, high_volume = ("rushingTouchdowns",), ("rushingAttempts",), 3, 999
    elif position == "RB":
        scoring_keys, opportunity_keys, minimum, high_volume = ("rushingTouchdowns", "receivingTouchdowns"), ("rushingAttempts", "receivingTargets"), 4, 12
    elif position in {"WR", "TE"}:
        scoring_keys, opportunity_keys, minimum, high_volume = ("receivingTouchdowns", "rushingTouchdowns"), ("receivingTargets", "rushingAttempts"), 2.5, 6
    else:
        return None

    if college and "receivingTargets" not in season:
        opportunity_keys = tuple("receptions" if k == "receivingTargets" else k for k in opportunity_keys)
        if position in {"WR", "TE"}:
            minimum, high_volume = 2, 4

    def valid_stat(stats, key):
        value = number(stats.get(key))
        return value if value is not None and value >= 0 else None

    # Use only consistently available categories and explicitly label partial
    # category coverage; never infer a TD from passingTouchdowns.
    stats_rows = [item.get("stats") or {} for item in recent]
    def comparable_categories(keys):
        # Start with the category covering the most recent games (role order
        # breaks ties). Add another only if it does not shrink that sample.
        coverage = {
            key: {i for i, stats in enumerate(stats_rows) if valid_stat(stats, key) is not None}
            for key in keys if valid_stat(season, key) is not None
        }
        if not coverage or not any(coverage.values()):
            return [], []
        primary = max(coverage, key=lambda key: len(coverage[key]))
        indices = coverage[primary]
        retained = [key for key in keys if key in coverage and indices <= coverage[key]]
        return retained, [sum(valid_stat(stats_rows[i], key) for key in retained) for i in sorted(indices)]

    score_keys, score_games = comparable_categories(scoring_keys)
    volume_keys, volume_games = comparable_categories(opportunity_keys)
    if not score_games or not volume_games:
        return None
    total = sum(valid_stat(season, key) for key in score_keys)
    season_volume = sum(valid_stat(season, key) for key in volume_keys) / games
    recent_volume = sum(volume_games) / len(volume_games)
    # A scoring candidate must have current workload. A high-volume non-scorer
    # is a lower-tier watch candidate, never presented as a demonstrated scorer.
    volume = min(season_volume, recent_volume)
    if (total > 0 and len(volume_games) >= 3 and recent_volume >= max(minimum,season_volume*1.25,season_volume+1)
            and sum(v >= minimum for v in volume_games) >= 2):
        volume = recent_volume
    if position == "QB":
        eligible = total >= 2 and volume >= minimum
    else:
        eligible = (total >= 1 and volume >= minimum) or (volume >= high_volume and len(score_keys) == len(scoring_keys) and len(score_games) == len(recent))
        # Receiving-only WR/TE coverage is sufficient to identify a volume watch
        # for that documented role; do not assert zero total offensive TDs.
        if position in {"WR", "TE"} and volume >= high_volume and "receivingTouchdowns" in score_keys:
            eligible = True
    if not eligible:
        return None
    sample = len(score_games)
    scoring_opportunities = {}
    opportunity_fields = ("redZoneRushingAttempts", "redZoneTargets", "goalLineRushingAttempts", "goalLineTargets")
    for key in opportunity_fields:
        if position == "QB" and key.endswith("Targets"):
            continue
        values = _stats(usage, key)
        if values and values[0] >= 0 and all(v >= 0 for v in values[1]):
            scoring_opportunities[key] = [values[0], round(sum(values[1])/len(values[1]), 2)]
    return {
        "season_total": total, "season_rate": round(total / games, 3),
        "recent_values": score_games, "recent_games_scored": sum(value > 0 for value in score_games),
        "recent_sample": sample, "season_opportunities": round(season_volume, 2),
        "recent_opportunities": round(recent_volume, 2),
        "scoring_categories": score_keys, "opportunity_categories": volume_keys,
        "partial_categories": len(score_keys) < len(scoring_keys),
        "scoring_opportunities": scoring_opportunities,
    }


def evidence_rows(research: dict, usage_by_player: dict, teams: tuple[str, str]) -> list[dict]:
    """Select sourced current candidates with meaningful season and recent usage."""
    from late_season import confirmed_rest, rest_risk
    college = research.get("sport") == "college"
    rest_context = research.get("starter_rest_context") or []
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
            if confirmed_rest(rest_context, team, player):
                continue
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
                if (not starter or name_key(starter) != key) and not (college and candidate.get("college_qb_leader")):
                    continue
            markets = {}
            workload_keys = {}
            workload_minima = {}
            for market, (_, stat, workload, minimum, positions) in MARKETS.items():
                if position not in positions:
                    continue
                values = _stats(usage, stat)
                if college and workload == "receivingTargets" and workload not in (usage.get("season") or {}):
                    workload, minimum = "receptions", 2
                volume = _stats(usage, workload)
                if not values or not volume:
                    continue
                recent_volume = sum(volume[1]) / 3
                established = min(volume[0], recent_volume) >= minimum
                expanded_role = (recent_volume >= max(minimum, volume[0]*1.25, volume[0]+1)
                                 and sum(v >= minimum for v in volume[1]) >= 2)
                if not established and not expanded_role:
                    continue
                if values[0] <= 0:
                    continue
                markets[market] = values
                workload_keys[market] = workload
                workload_minima[workload] = minimum
            # Retain TD-specific usage even when no yardage market qualifies.
            # Missing TD values are not silently converted to zero.
            td = _touchdown_profile(usage, position, college=college)
            if not markets and not td:
                continue
            workload_stats = {}
            for market in markets:
                workload = workload_keys[market]
                workload_stats[workload] = _stats(usage, workload)
            # One newest independently archived previous-event line per market,
            # selected before examining outcomes. Ignore user-imported quotes
            # for automatic threshold construction.
            anchors = {}
            for market in markets:
                observations = [q for q in research.get("market_history_rows", [])
                    if q.get("team")==team and q.get("player_key")==key and q.get("market")==market
                    and q.get("origin")=="odds_api"
                    and number(q.get("point")) is not None]
                latest = max(observations,key=lambda q:(q.get("event_id")==str(research.get("market_event_id")),q["observed_at"]),default=None)
                if latest:
                    anchors[market] = {**latest, "same_event":latest.get("event_id")==str(research.get("market_event_id"))}
            watches = [w for w in research.get("role_value_watch",[]) if w.get("team")==team and name_key(w.get("player"))==key]
            rows.append({
                "team": team, "player": player, "position": position,
                "games": usage["games_available"], "availability": "; ".join(labels) or "No designation found; not confirmed active",
                "markets": markets, "workload": workload_stats, "workload_keys": workload_keys,
                "workload_minima": workload_minima, "td": td, "college": college,
                "source": sources[key], "rest_risk": rest_risk(rest_context, team, player),
                "reason": str(candidate.get("research_reason") or "")[:180],
                "market_anchors": anchors, "value_watches": watches,
                "contract_incentives": [r for r in (research.get("contract_incentive_context") or {}).get("reports", [])
                                        if r.get("eligible") and r.get("team")==team and name_key(r.get("player"))==key],
            })
        # Favor established, current workloads and retain deterministic order.
        rows.sort(key=lambda r: (
            not r["rest_risk"],
            max((min(v[0], sum(v[1]) / 3) / r["workload_minima"][stat]
                for stat, v in r["workload"].items()), default=0), number(r["games"]) or 0
        ), reverse=True)
        grouped.append(rows)
    balanced = []
    for index in range(max(map(len, grouped), default=0)):
        for group in grouped:
            if index < len(group):
                balanced.append(group[index])
    return balanced


def model_reference(row,market):
    """Preselect an archived reference or cautiously blend season and recent form.
    This is a model center, not a forecast sportsbook line or prediction.
    """
    average,recent=row["markets"][market]
    anchor=row.get("market_anchors",{}).get(market)
    original=math.floor(average)+.5
    # Use a single independently observed reference, never shop for the line
    # that gives the most historical hits. Same-event saved lines outrank
    # previous events, but still require a reasonable current role/stat range.
    if anchor:
        point=number(anchor.get("point"))
        if point is not None and point > 0 and point % 1 == .5 and abs(point-original)<=max(2.,average*.35):
            label="Saved same-event sportsbook reference (not live)" if anchor.get("same_event") else "Archived prior-event reference (not current)"
            return point,label
    # Mean alone is vulnerable to skew. Limit the median adjustment to 15%
    # of season usage, and avoid unstable adjustment in very small seasons.
    if len(recent)>=3 and row.get("games",0)>=5:
        adjustment=max(-average*.15,min(average*.15,(median(recent)-average)*.25))
        return max(.5,math.floor(max(0.,average+adjustment))+.5),"Season + recent median model reference (not sportsbook)"
    return original,"Season-average model reference (not sportsbook)"

def direction_supported(side, threshold, recent):
    """Reject strong mean/median conflicts rather than selecting an easy side.
    A modest conflict is allowed (outliers exist), but cannot outrank agreement.
    """
    if len(recent)<3:return False
    mean=sum(recent)/len(recent)
    sign=1 if side=="Over" else -1
    return sign*(mean-threshold)>=-max(1.,threshold*.15)

def direction_agrees(side,threshold,recent):
    mean=sum(recent)/len(recent)
    return mean>threshold if side=="Over" else mean<threshold

def historical_picks(rows: list[dict], existing: list[dict], target: int = 5) -> list[dict]:
    """Fill missing slots using observed recent results, NOT a predicted hit probability.

    Use a half-point near the season average, rather than lowering a line until
    every game clears it. Require at least two of the last three games on one side.
    """
    from contract_incentives import aligned
    used = {name_key(pick.get("player_or_team")) for pick in existing}
    result = []
    for row in rows:
        if len(existing) + len(result) >= target:
            break
        if name_key(row["player"]) in used:
            continue
        choices = []
        for market, (average, recent) in row["markets"].items():
            # Select one supported market per player; workload markets are
            # secondary choices when recent outcomes support the threshold.
            threshold,basis=model_reference(row,market)
            anchored=bool(row.get("market_anchors",{}).get(market)) and "reference" in basis and ("Saved same-event" in basis or "Archived prior" in basis)
            if threshold <= 0 or any(value < 0 for value in recent) and market == "player_receptions":
                continue
            over = sum(value > threshold for value in recent)
            side, hits = ("Over", over) if over >= 2 else ("Under", 3 - over)
            recent_average = sum(recent) / 3
            if not direction_supported(side,threshold,recent):
                continue
            # Keep the same usage plausibility checks as model props; avoid
            # extreme thresholds in low-volume, discretized markets.
            if side == "Over" and threshold > 1.10 * max(average, recent_average, 0.1):
                continue
            if side == "Under" and threshold < 0.70 * min(average, recent_average):
                continue
            incentive = any(aligned(r,row["team"],row["player"],market,side,threshold) for r in row.get("contract_incentives",[]))
            choices.append((hits, market, side, threshold, average, recent_average, recent, anchored,basis,incentive))
        if not choices:
            continue
        hits, market, side, threshold, average, recent_average, recent, anchored,basis,incentive = max(choices, key=lambda c: (c[0], direction_agrees(c[2],c[3],c[6]), c[7], c[9], c[1] in {"player_pass_yds", "player_rush_yds", "player_reception_yds", "player_receptions"}))
        label = MARKETS[market][0]
        result.append({
            "market_type": "Player Prop", "player_or_team": row["player"],
            "team": row["team"], "market_key": market, "side": side,
            "bet_description": f"{side} {threshold:g} {label}",
            "play_threshold": f"{side} {threshold:g}",
            "estimated_hit_probability": None,
            "historical_hits": hits, "historical_sample": len(recent),
            "confidence": 4, "data_quality": "Limited — historical only",
            "statistical_rationale": (
                f"ESPN: {average:.1f} season / {recent_average:.1f} last 3; "
                f"recent results {', '.join(f'{v:g}' for v in recent)}; "
                f"{hits}/3 on this side of the reference: {basis}."
            ),
            "risk_factors": "Small historical sample; no calibrated probability, matchup adjustment or live price.",
            "research_source": row["source"], "research_origin": "historical_fallback",
            "threshold_basis": basis, "direction_mean_agrees":direction_agrees(side,threshold,recent),
            "incentive_aligned": incentive,
            "line_reference":row.get("market_anchors",{}).get(market) if anchored else None,
            "average_per_game": f"{label.capitalize()}: {average:.1f} season / {recent_average:.1f} last 3",
        })
        used.add(name_key(row["player"]))
    return result

def strong_td_form(profile: dict) -> bool:
    """Positive recent scoring, or established season production despite a quiet stretch."""
    return (profile.get("season_total", 0) > 0 and
            (profile.get("recent_games_scored", 0) > 0 or profile.get("season_rate", 0) >= .5))


def historical_touchdown_candidates(rows: list[dict]) -> list[dict]:
    """Rank independent current-season TD candidates, preserving observation counts."""
    from contract_incentives import aligned
    ranked = []
    seen = set()
    for row in rows:
        profile = row.get("td")
        key = name_key(row["player"])
        if not profile or key in seen:
            continue
        seen.add(key)
        total, rate = profile["season_total"], profile["season_rate"]
        hits, sample = profile["recent_games_scored"], profile["recent_sample"]
        recent_rate = sum(profile["recent_values"]) / sample
        category_label = "rushing" if profile["scoring_categories"] == ["rushingTouchdowns"] else (
            "receiving" if profile["scoring_categories"] == ["receivingTouchdowns"] else "rushing + receiving")
        workload_label = " + ".join({"rushingAttempts": "carries", "receivingTargets": "targets", "receptions": "receptions (targets unavailable)"}.get(k, k) for k in profile["opportunity_categories"])
        scoring_opportunities = profile.get("scoring_opportunities") or {}
        risk = "Observed TDs are not a forecast; scoring variance and goal-line usage unverified." if not scoring_opportunities else (
            "Observed TDs and documented scoring-zone usage are not a forecast; game-day role can differ.")
        zone_note = " ".join(f"{key}: {values[0]:g} season / {values[1]:g} last 3 per game."
                             for key, values in scoring_opportunities.items())
        if profile["partial_categories"]:
            risk += " Only available scoring categories counted."
        if total == 0:
            risk += " Volume-only watch; no TD recorded in the documented category."
        elif not hits:
            risk += " No TD in the recent sample; season scoring evidence only."
        if "questionable" in row["availability"].casefold():
            risk = "Questionable: availability unconfirmed. " + risk
        model = {
            "player": row["player"], "team": row["team"], "availability": row["availability"],
            "availability_evidence": ("ESPN current roster and game logs; college game-day availability unconfirmed." if row.get("college") else "ESPN sourced current roster and injury report; confirm final game-day status."),
            "estimated_td_probability": None, "historical_hits": hits, "historical_sample": sample,
            "confidence": 4 if total > 0 else 2,
            "average_per_game": f"{rate:.2f} season / {recent_rate:.2f} last {sample} ({category_label} TDs)",
            "rationale": (
                f"{total:g} documented {category_label} TDs in {row['games']} season games; "
                f"scored in {hits}/{sample} recent games. {profile['season_opportunities']:.1f} season / "
                f"{profile['recent_opportunities']:.1f} recent {workload_label}/game." + (" " + zone_note if zone_note else "")
            ),
            "risk_factors": risk, "research_source": row["source"],
            "research_origin": "historical_fallback", "market_key": "player_anytime_td",
            "scoring_evidence": profile,
        }
        # Positive scoring evidence outranks volume-only watches; prefer current
        # available roles over questionable designations, then production/usage.
        score = (total > 0, not row.get("rest_risk"), "questionable" not in row["availability"].casefold(), strong_td_form(profile),
                 rate * 3 + hits / sample + min(profile["recent_opportunities"], 20) * .03,
                 any(aligned(r,row["team"],row["player"],"player_anytime_td","yes") for r in row.get("contract_incentives",[])))
        ranked.append((score, model))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [model for _, model in ranked]
