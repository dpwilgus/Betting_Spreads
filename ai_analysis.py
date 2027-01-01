"""Provider-independent NFL matchup analysis with independent live research."""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any

from ai_providers import generate_json_ensemble, remember_verified_provider
from live_research import collect_game_research
from prop_averages import attach_per_game_averages
from research_props import evidence_rows, historical_picks, historical_touchdown_candidates
from research_matchup_ai import prepare_prompt, reconcile, add_availability_contingencies
from late_season import rest_reports
from contract_incentives import applies as incentive_week, assess_context, annotate_selections, compact_reports
from game_level_stats import build_statistical_game_analysis
from game_weather import game_weather_context, prop_weather_risk

MAX_RESEARCH_PROMPT_CHARS = 24000


def _compact_matchup_evidence(section: str) -> str:
    """Drop bulky recap trees while preserving venue, weather, markets and ATS evidence."""
    if not section.startswith("ESPN MATCHUP, PLAYER, INJURY, MARKET"):
        return section
    prefix, separator, payload_text = section.partition(":")
    if not separator:
        return section
    try:
        payload = json.loads(payload_text.strip())
    except (TypeError, ValueError):
        return section
    keep = ("retrieved_at_utc", "header", "game_info", "pickcenter_markets",
            "against_the_spread", "omitted_oversized_sections")
    compact = {key: payload[key] for key in keep if key in payload}
    return prefix + ": " + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))


def _bounded_research_text(
    research_text: str, max_chars: int | None = None
) -> tuple[str, bool]:
    """Keep priority evidence within a provider-specific character budget.

    Resolve the module default at call time so tests and runtime configuration
    can safely override MAX_RESEARCH_PROMPT_CHARS after import.
    """
    text = str(research_text or "")
    if max_chars is None:
        max_chars = MAX_RESEARCH_PROMPT_CHARS
    max_chars = max(100, int(max_chars))
    if len(text) <= max_chars:
        return text, False

    sections = text.split("\n\n")
    prioritized = []
    for index, original in enumerate(sections):
        upper = original[:120].upper()
        if upper.startswith("CURRENT ESPN ACTIVE TEAM ROSTER"):
            continue
        section = _compact_matchup_evidence(original)
        upper = section[:120].upper()
        if (upper.startswith("ODDS QUOTES RETRIEVED")
                or upper.startswith("THE ODDS API VERIFIED PLAYER-PROP QUOTES")
                or upper.startswith("THE ODDS API VERIFIED FULL-GAME SPORTSBOOK MARKETS")):
            priority = -2
        elif upper.startswith("RESEARCH SOURCE INDEX"):
            priority = -1
        elif (upper.startswith("HEADER") or upper.startswith("INJURIES:")
                or upper.startswith("ESPN OFFENSIVE DEPTH CHART QUARTERBACKS")
                or upper.startswith("ODDS API MARKET DISCOVERY")
                or upper.startswith("THE ODDS API VERIFIED FULL-GAME")
                or upper.startswith("THE ODDS API VERIFIED PLAYER-PROP")
                or upper.startswith("CURRENT INJURY EVIDENCE")
                or upper.startswith("INDEPENDENT LIVE NFL RESEARCH")
                or upper.startswith("MATCHUP:") or upper.startswith("KICKOFF")
                or upper.startswith("SCOREBOARD LINE") or upper.startswith("RESEARCH RETRIEVED")
                or upper.startswith("MARKET DATA RULE")
                or upper.startswith("ESPN CURRENT PLAYER INJURIES")
                or upper.startswith("ESPN GAME SUMMARY INJURY DATA")
                or upper.startswith("ESPN RECENT TEAM NEWS")
                or upper.startswith("ADAM SCHEFTER PRIORITY NEWS")
                or upper.startswith("SELECTED PLAYER PER-GAME AVERAGES")):
            priority = 0
        elif (upper.startswith("PLAYER LOGS")
                or upper.startswith("ESPN CURRENT-SEASON PLAYER GAME LOGS")):
            priority = 1
        elif (upper.startswith("ESPN CURRENT-SEASON TEAM STATISTICS")
                or upper.startswith("TEAM STATS:")):
            priority = 2
        elif upper.startswith("ESPN MATCHUP, PLAYER, INJURY, MARKET"):
            priority = 3
        else:
            priority = 4
        if upper.startswith("RESEARCH SOURCE INDEX"):
            index_lines = section.splitlines()
            if len(index_lines) > 1:
                index_lines[1:] = sorted(
                    index_lines[1:],
                    key=lambda line: 0 if "ESPN player game log" in line.casefold() else 1,
                )
                section = "\n".join(index_lines)
        prioritized.append((priority, index, section))

    prioritized.sort(key=lambda item: (item[0], item[1]))

    # Player logs are emitted one player per section. A simple stable sort lets
    # the first team's logs consume the entire provider budget before the second
    # team's candidates are considered. Interleave log sections by team so both
    # sides retain comparable evidence under tight free-tier TPM limits.
    priority_critical = [item for item in prioritized if item[0] < 0]
    priority_zero = [item for item in prioritized if item[0] == 0]
    player_logs = [item for item in prioritized if item[0] == 1]
    remaining = [item for item in prioritized if item[0] > 1]
    logs_by_team: dict[str, list[tuple[int, int, str]]] = {}
    for item in player_logs:
        match = re.match(
            r"ESPN CURRENT-SEASON PLAYER GAME LOGS — (.+?) \(",
            item[2],
        )
        team_key = _normalize_name(match.group(1)) if match else "__unassigned__"
        logs_by_team.setdefault(team_key, []).append(item)
    balanced_player_logs = []
    while any(logs_by_team.values()):
        for team_key in list(logs_by_team):
            if logs_by_team[team_key]:
                balanced_player_logs.append(logs_by_team[team_key].pop(0))
    prioritized = priority_critical + priority_zero + balanced_player_logs + remaining

    kept = []
    used = 0
    essential_omitted = False
    optional_omitted = False
    marker = "[Research truncated.]"
    budget = max(0, max_chars - len(marker) - 2)
    for priority, _, section in prioritized:
        separator = 2 if kept else 0
        if len(section) + separator > budget - used:
            if priority < 0:
                # Never discard the whole verified quote/source block. Retain as
                # many complete lines as fit, beginning with its heading.
                remaining_budget = max(0, budget - used - separator)
                compact_lines = []
                compact_length = 0
                for line in section.splitlines():
                    addition = len(line) + (1 if compact_lines else 0)
                    if compact_length + addition > remaining_budget:
                        break
                    compact_lines.append(line)
                    compact_length += addition
                if compact_lines:
                    compact_section = "\n".join(compact_lines)
                    kept.append(compact_section)
                    used += separator + len(compact_section)
                essential_omitted = True
            elif priority <= 2:
                essential_omitted = True
            else:
                optional_omitted = True
            continue
        kept.append(section)
        used += separator + len(section)

    # Do not retain player logs when prompt truncation removed their source URLs.
    retained_index = next((
        section for section in kept
        if section.startswith("RESEARCH SOURCE INDEX")
    ), "")
    if retained_index or any(
        section.startswith("ESPN CURRENT-SEASON PLAYER GAME LOGS") for section in kept
    ):
        filtered_kept = []
        for section in kept:
            if section.startswith("ESPN CURRENT-SEASON PLAYER GAME LOGS"):
                try:
                    _prefix, _separator, payload = section.partition(": ")
                    records = json.loads(payload) if _separator else []
                    player_name = str(records[0].get("player") or "") if records else ""
                except (TypeError, ValueError, IndexError, AttributeError):
                    player_name = ""
                if not player_name or not any(
                    (
                        "espn player game log" in line.casefold()
                        or "espn injury-subject game log" in line.casefold()
                    )
                    and player_name.casefold() in line.casefold()
                    for line in retained_index.splitlines()
                ):
                    essential_omitted = True
                    continue
            filtered_kept.append(section)
        kept = filtered_kept
    result = "\n\n".join(kept)
    if essential_omitted:
        result += ("\n\n" if result else "") + marker
    elif optional_omitted:
        result += (
            "\n\n[Optional historical matchup recap compacted; player logs, injuries, "
            "news and current team statistics were retained.]"
        )
    return result[:max_chars], essential_omitted


ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "game_script": {"type": "string"},
        "picks": {
            "type": "array", "minItems": 0, "maxItems": 5,
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "rank": {"type": "integer"},
                    "market_type": {"type": "string", "enum": ["Player Prop"]},
                    "player_or_team": {"type": "string"},
                    "bet_description": {"type": "string"},
                    "market_line": {"type": "string"},
                    "play_threshold": {"type": "string"},
                    "estimated_hit_probability": {"type": "number"},
                    "confidence": {"type": "integer"},
                    "statistical_rationale": {"type": "string"},
                    "risk_factors": {"type": "string"},
                    "data_quality": {"type": "string", "enum": ["Strong", "Moderate", "Limited"]},
                },
                "required": [
                    "rank", "market_type", "player_or_team", "bet_description", "market_line",
                    "play_threshold", "estimated_hit_probability", "confidence",
                    "statistical_rationale", "risk_factors", "data_quality",
                ],
            },
        },
        "touchdown_scorers": {
            "type": "array", "minItems": 0, "maxItems": 3,
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "rank": {"type": "integer"},
                    "player": {"type": "string"},
                    "team": {"type": "string"},
                    "availability": {"type": "string"},
                    "availability_evidence": {"type": "string"},
                    "estimated_td_probability": {"type": "number"},
                    "confidence": {"type": "integer"},
                    "rationale": {"type": "string"},
                    "risk_factors": {"type": "string"},
                },
                "required": [
                    "rank", "player", "team", "availability", "availability_evidence",
                    "estimated_td_probability", "confidence", "rationale", "risk_factors",
                ],
            },
        },
        "injury_impact": {
            "type": "array", "maxItems": 5,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "impact_type": {"type": "string", "enum": ["Injury", "News", "Role Change", "Return"]},
                    "injured_player": {"type": "string"},
                    "team": {"type": "string"},
                    "availability": {"type": "string"},
                    "affected_player": {"type": "string"},
                    "affected_team": {"type": "string"},
                    "impact_direction": {
                        "type": "string",
                        "enum": ["Positive", "Negative", "Mixed"],
                    },
                    "statistical_effect": {"type": "string"},
                    "prop_market": {"type": "string"},
                    "evidence": {"type": "string"},
                    "confidence": {"type": "integer"},
                    "conditions": {"type": "string"},
                },
                "required": [
                    "impact_type", "injured_player", "team", "availability",
                    "affected_player", "affected_team", "impact_direction",
                    "statistical_effect", "prop_market", "evidence",
                    "confidence", "conditions",
                ],
            },
        },
        "data_gaps": {"type": "array", "maxItems": 4, "items": {"type": "string"}},
    },
    "required": [
        "summary", "game_script", "picks", "touchdown_scorers",
        "injury_impact", "data_gaps",
    ],
}


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


# Canonical NFL team identity lets provider output use ESPN abbreviations.
_NFL_TEAM_ABBREVIATIONS = {
    "ari": "arizonacardinals", "atl": "atlantafalcons",
    "bal": "baltimoreravens", "buf": "buffalobills",
    "car": "carolinapanthers", "chi": "chicagobears",
    "cin": "cincinnatibengals", "cle": "clevelandbrowns",
    "dal": "dallascowboys", "den": "denverbroncos",
    "det": "detroitlions", "gb": "greenbaypackers",
    "hou": "houstontexans", "ind": "indianapoliscolts",
    "jax": "jacksonvillejaguars", "kc": "kansascitychiefs",
    "lv": "lasvegasraiders", "lac": "losangeleschargers",
    "lar": "losangelesrams", "mia": "miamidolphins",
    "min": "minnesotavikings", "ne": "newenglandpatriots",
    "no": "neworleanssaints", "nyg": "newyorkgiants",
    "nyj": "newyorkjets", "phi": "philadelphiaeagles",
    "pit": "pittsburghsteelers", "sf": "sanfrancisco49ers",
    "sea": "seattleseahawks", "tb": "tampabaybuccaneers",
    "ten": "tennesseetitans", "was": "washingtoncommanders",
}


def _team_key(value: str) -> str:
    normalized = _normalize_name(value)
    return _NFL_TEAM_ABBREVIATIONS.get(normalized, normalized)


def _is_unavailable_status(value: str) -> bool:
    """Recognize explicit inactive designations without broad substring matches."""
    status = re.sub(r"[^a-z ]", " ", str(value).casefold())
    status = " ".join(status.split())
    return (
        status in {"out", "doubtful", "ir", "pup", "nfi"}
        or "injured reserve" in status
        or "physically unable to perform" in status
        or status.startswith("out ")
        or status.startswith("doubtful ")
    )


def _build_player_research_summary(
    player_usage: dict[str, dict[str, Any]],
    selected_candidates: dict[str, list[dict[str, Any]]] | None,
) -> list[dict[str, Any]]:
    """Build season and recent per-game averages for every selected offensive player."""
    stat_fields = (
        ("passingYards", "passing_yards_per_game"),
        ("passingAttempts", "passing_attempts_per_game"),
        ("passingTouchdowns", "passing_tds_per_game"),
        ("rushingYards", "rushing_yards_per_game"),
        ("rushingAttempts", "rushing_attempts_per_game"),
        ("rushingTouchdowns", "rushing_tds_per_game"),
        ("receivingYards", "receiving_yards_per_game"),
        ("receptions", "receptions_per_game"),
        ("receivingTargets", "targets_per_game"),
        ("receivingTouchdowns", "receiving_tds_per_game"),
    )
    rows = []
    for team, candidates in (selected_candidates or {}).items():
        for candidate in candidates if isinstance(candidates, list) else []:
            if not isinstance(candidate, dict):
                continue
            position = str(candidate.get("position") or "").upper()
            if position not in {"QB", "RB", "WR", "TE"}:
                continue
            name = str(candidate.get("name") or "").strip()
            usage = player_usage.get(_normalize_name(name), {})
            season = usage.get("season") if isinstance(usage.get("season"), dict) else {}
            recent = usage.get("recent") if isinstance(usage.get("recent"), list) else []
            games = int(usage.get("games_available") or 0)
            row = {
                "team": team, "player": name, "position": position,
                "games": games, "research_reason": str(candidate.get("research_reason") or ""),
            }
            for stat_key, output_key in stat_fields:
                total = season.get(stat_key)
                recent_key = output_key.replace("_per_game", "_recent")
                if total in (None, "") or games <= 0:
                    row[output_key] = None
                    row[recent_key] = None
                    continue
                row[output_key] = round(_stat_number(season, stat_key) / games, 2)
                recent_values = [
                    _stat_number(item.get("stats", {}), stat_key)
                    for item in recent[:3]
                    if isinstance(item, dict) and isinstance(item.get("stats"), dict)
                    and stat_key in item["stats"]
                ]
                row[recent_key] = (
                    round(sum(recent_values) / len(recent_values), 2)
                    if recent_values else None
                )
            rush_td = row.get("rushing_tds_per_game")
            rec_td = row.get("receiving_tds_per_game")
            row["tds_scored_per_game"] = (
                round((rush_td or 0) + (rec_td or 0), 2)
                if rush_td is not None or rec_td is not None else None
            )
            recent_td_values = []
            for item in recent[:3]:
                stats = item.get("stats", {}) if isinstance(item, dict) else {}
                if isinstance(stats, dict) and (
                    "rushingTouchdowns" in stats or "receivingTouchdowns" in stats
                ):
                    recent_td_values.append(
                        _stat_number(stats, "rushingTouchdowns")
                        + _stat_number(stats, "receivingTouchdowns")
                    )
            row["tds_scored_recent"] = (
                round(sum(recent_td_values) / len(recent_td_values), 2)
                if recent_td_values else None
            )
            rows.append(row)
    return rows


def _apply_independent_injury_statuses(
    data: dict[str, Any],
    injury_statuses: list[dict[str, Any]] | None,
) -> list[str]:
    """Remove unavailable player picks and TD candidates using independent ESPN reports."""
    unavailable: dict[str, str] = {}
    questionable: set[str] = set()
    explicitly_available: dict[str, str] = {}
    other_statuses: dict[str, str] = {}
    for report in injury_statuses or []:
        if not isinstance(report, dict):
            continue
        player_key = _normalize_name(str(report.get("player", "")))
        status = str(report.get("status", "")).strip()
        if not player_key or not status:
            continue
        if _is_unavailable_status(status):
            unavailable[player_key] = status
        elif "questionable" in status.casefold():
            questionable.add(player_key)
        elif status.casefold() in {"active", "available"}:
            explicitly_available[player_key] = status
        elif status:
            other_statuses[player_key] = status

    gaps: list[str] = []
    reported_players = set(unavailable) | set(questionable)
    for collection, name_field in (("picks", "player_or_team"), ("touchdown_scorers", "player")):
        retained = []
        for item in data.get(collection, []):
            if collection == "picks" and item.get("market_type") != "Player Prop":
                retained.append(item)
                continue
            player = str(item.get(name_field, ""))
            player_key = _normalize_name(player)
            status = unavailable.get(player_key)
            if status:
                gaps.append(
                    f"Removed {player} from {collection.replace('_', ' ')}: ESPN lists {status}."
                )
                continue
            if player_key in questionable:
                item["availability"] = "Questionable"
                item["availability_evidence"] = (
                    "ESPN's injury feed lists Questionable; final game-day active status is pending."
                )
                item["confidence"] = min(int(item.get("confidence", 6)), 6)
                risk = str(item.get("risk_factors", "")).strip()
                if "question" not in risk.casefold():
                    item["risk_factors"] = (
                        "Questionable: availability unconfirmed"
                        if not risk else "Questionable: availability unconfirmed; " + risk
                    )
            elif player_key in explicitly_available:
                item["availability"] = "Available (ESPN injury feed)"
                item["availability_evidence"] = (
                    f"ESPN's injury feed explicitly lists {explicitly_available[player_key]}."
                )
            elif player_key in other_statuses:
                item["availability"] = f"ESPN status: {other_statuses[player_key]}"
                item["availability_evidence"] = (
                    f"ESPN's injury feed lists {other_statuses[player_key]}; "
                    "final game-day active status may still be pending."
                )
            else:
                # ESPN's Core injury endpoint contains non-active designations, not
                # a complete game-day inactive list. No matching record means
                # "no designation found", never a claim that the player is active.
                item["availability"] = "No injury designation found"
                item["availability_evidence"] = (
                    "No non-active designation appeared in ESPN's injury feed; "
                    "final game-day active status is not confirmed."
                )
            retained.append(item)
        data[collection] = retained
    return gaps



def _research_player_usage(research_text: str) -> dict[str, dict[str, Any]]:
    """Extract structured current-season player usage from independent ESPN log sections."""
    usage_by_player: dict[str, dict[str, Any]] = {}
    for line in str(research_text or "").splitlines():
        if not line.startswith("ESPN CURRENT-SEASON PLAYER GAME LOGS"):
            continue
        marker = line.find(": [")
        if marker < 0:
            continue
        try:
            records = json.loads(line[marker + 2:])
        except (TypeError, ValueError):
            continue
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            player = str(record.get("player") or "").strip()
            usage = record.get("usage_and_recent_stats")
            if not isinstance(usage, dict):
                # The active legacy collector stores the full normalized ESPN log.
                game_log = record.get("season_game_log")
                if isinstance(game_log, dict):
                    totals_by_category = game_log.get("season_totals", {})
                    totals = (
                        next(iter(totals_by_category.values()), {})
                        if isinstance(totals_by_category, dict) else {}
                    )
                    usage = {
                        "games_available": game_log.get("games_available", 0),
                        "season": totals if isinstance(totals, dict) else {},
                        "recent": game_log.get("recent_games", []),
                    }
            if player and isinstance(usage, dict):
                usage_by_player[_normalize_name(player)] = {
                    "player": player,
                    "position": str(record.get("position") or "").upper(),
                    "research_reason": str(record.get("research_reason") or ""),
                    **usage,
                }
    return usage_by_player


def _stat_number(stats: dict[str, Any], key: str) -> float:
    try:
        return float(str(stats.get(key, 0)).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def _filter_player_props_by_usage(
    data: dict[str, Any],
    player_usage: dict[str, dict[str, Any]],
) -> list[str]:
    """Reject player props that materially contradict independent season/recent production."""
    stat_patterns = (
        (r"passing yards?", "passingYards"),
        (r"rushing yards?", "rushingYards"),
        (r"receiving yards?", "receivingYards"),
        (r"receptions?", "receptions"),
        (r"receiving targets?|targets?", "receivingTargets"),
        (r"rushing attempts?|carries", "rushingAttempts"),
        (r"passing attempts?", "passingAttempts"),
        (r"completions?", "completions"),
        (r"interceptions?", "interceptions"),
        (r"sacks?", "sacks"),
        (r"tackles for loss", "tacklesForLoss"),
        (r"quarterback hits?", "quarterbackHits"),
        (r"tackles?", "totalTackles"),
        (r"passes defended", "passesDefended"),
        (r"passing touchdowns?", "passingTouchdowns"),
        (r"rushing touchdowns?", "rushingTouchdowns"),
        (r"receiving touchdowns?", "receivingTouchdowns"),
        (r"forced fumbles?", "forcedFumbles"),
        (r"fumble recoveries?", "fumbleRecoveries"),
        (r"field goals? attempted", "fieldGoalsAttempted"),
        (r"field goals? made", "fieldGoalsMade"),
        (r"extra points? attempted", "extraPointsAttempted"),
        (r"extra points? made", "extraPointsMade"),
        (r"punting yards?", "puntingYards"),
        (r"longest punt", "longPunt"),
        (r"punts?", "punts"),
        (r"longest pass", "longestPass"),
        (r"longest rush", "longRushing"),
        (r"longest reception", "longReception"),
    )
    combined_stats = {
        "player_pass_rush_yds": ("passingYards", "rushingYards"),
        "player_rush_reception_yds": ("rushingYards", "receivingYards"),
        "player_pass_rush_reception_yds": ("passingYards", "rushingYards", "receivingYards"),
    }
    retained = []
    gaps = []
    for pick in data.get("picks", []):
        if pick.get("market_type") != "Player Prop":
            retained.append(pick)
            continue
        player = str(pick.get("player_or_team") or "")
        usage = player_usage.get(_normalize_name(player))
        if not usage:
            gaps.append(f"Removed {player} player prop: no structured ESPN season game log was available.")
            continue
        description = str(pick.get("bet_description") or "").casefold()
        if any(term in description for term in (
            "anytime touchdown", "anytime td", "touchdown scorer",
            "first touchdown", "first td", "first-half touchdown",
            "first half touchdown", "1st half touchdown", "first half td",
            "1st half td", "1h td",
        )):
            season = usage.get("season") if isinstance(usage.get("season"), dict) else {}
            games = int(usage.get("games_available") or 0)
            position = str(usage.get("position") or "").upper()
            carries = _stat_number(season, "rushingAttempts")
            targets = _stat_number(season, "receivingTargets")
            rush_tds = _stat_number(season, "rushingTouchdowns")
            receiving_tds = _stat_number(season, "receivingTouchdowns")
            eligible = games > 0 and (
                (position == "QB" and (rush_tds >= 1 or carries / max(games, 1) >= 3))
                or (position == "RB" and (carries + targets) / max(games, 1) >= 4)
                or (position in {"WR", "TE"} and targets / max(games, 1) >= 2.5)
            )
            if eligible:
                retained.append(pick)
            else:
                gaps.append(
                    f"Removed {player} anytime-TD prop: current-season role evidence was insufficient."
                )
            continue
        component_keys = combined_stats.get(_expected_market_key(description))
        stat_key = "combinedYards" if component_keys else next(
            (key for pattern, key in stat_patterns if re.search(pattern, description)),
            None,
        )
        threshold_text = str(pick.get("play_threshold") or pick.get("bet_description") or "")
        threshold_match = re.search(r"(-?\d+(?:\.\d+)?)", threshold_text)
        if not stat_key or not threshold_match:
            gaps.append(f"Removed {player} player prop: market statistic or numeric threshold could not be validated.")
            continue
        threshold = float(threshold_match.group(1))
        games = int(usage.get("games_available") or 0)
        season = usage.get("season") if isinstance(usage.get("season"), dict) else {}
        if component_keys:
            def valid_components(stats):
                try:
                    return all(math.isfinite(float(str(stats[key]).replace(",", ""))) for key in component_keys)
                except (KeyError, TypeError, ValueError):
                    return False
            if games <= 0 or not valid_components(season):
                gaps.append(f"Removed {player} combined yards prop: ESPN did not provide all required numeric season statistics.")
                continue
            season_average = sum(_stat_number(season, key) for key in component_keys) / games
            recent = usage.get("recent") if isinstance(usage.get("recent"), list) else []
            recent_values = [
                sum(_stat_number(game.get("stats", {}), key) for key in component_keys)
                for game in recent[:5]
                if isinstance(game, dict) and isinstance(game.get("stats"), dict)
                and valid_components(game["stats"])
            ]
            display_stat_key = "combined yards"
        else:
            if games <= 0 or stat_key not in season:
                gaps.append(f"Removed {player} player prop: ESPN did not provide the required season statistic.")
                continue
            season_average = _stat_number(season, stat_key) / games
            recent = usage.get("recent") if isinstance(usage.get("recent"), list) else []
            recent_values = [
                _stat_number(game.get("stats", {}), stat_key)
                for game in recent[:5]
                if isinstance(game, dict) and isinstance(game.get("stats"), dict)
                and stat_key in game["stats"]
            ]
            display_stat_key = stat_key
        recent_average = (
            sum(recent_values) / len(recent_values) if recent_values else season_average
        )
        if any(period in description for period in ("first quarter", "1st quarter", "first qtr", "1st qtr", "first-quarter", "1q", "q1", "first half", "1st half", "first-half", "1st-half", "1h", "h1")):
            pick["confidence"] = min(int(pick.get("confidence", 5)), 5)
            pick["data_quality"] = "Limited"
            risk = str(pick.get("risk_factors") or "").strip()
            if "period split" not in risk.casefold():
                pick["risk_factors"] = (
                    "No ESPN period splits; full-game stats are context only"
                    if not risk else risk + "; no ESPN period splits"
                )
            gaps.append(
                f"{player} period-specific prop: ESPN quarter/half splits were unavailable; confidence capped at 5/10."
            )
            retained.append(pick)
            continue
        is_over = bool(re.search(r"\bover\b", description))
        is_under = bool(re.search(r"\bunder\b", description))
        # Model thresholds must stay close to demonstrated production. The
        # previous 1.75x/0.50x guard let inflated yardage targets through.
        unsupported = (
            is_over and threshold > max(season_average, recent_average, 0.1) * 1.10
        ) or (
            is_under and threshold < min(season_average, recent_average) * 0.70
        )
        if unsupported:
            gaps.append(
                f"Removed {player} {display_stat_key} prop: {threshold:g} threshold materially conflicts "
                f"with ESPN season average {season_average:.1f} and recent average {recent_average:.1f}."
            )
            continue
        retained.append(pick)
    data["picks"] = retained
    return gaps


def _filter_td_scorers_by_usage(
    data: dict[str, Any],
    player_usage: dict[str, dict[str, Any]],
) -> list[str]:
    """Require a credible current-season scoring role; quarterbacks need rushing evidence."""
    ranked = []
    gaps = []
    for scorer in data.get("touchdown_scorers", []):
        player = str(scorer.get("player") or "")
        usage = player_usage.get(_normalize_name(player))
        if not usage:
            gaps.append(f"Removed {player} TD candidate: no structured ESPN season game log was available.")
            continue
        position = str(usage.get("position") or "").upper()
        season = usage.get("season") if isinstance(usage.get("season"), dict) else {}
        games = int(usage.get("games_available") or 0)
        if games <= 0:
            gaps.append(f"Removed {player} TD candidate: ESPN season game-log sample was unavailable.")
            continue
        rush_td = _stat_number(season, "rushingTouchdowns")
        receiving_td = _stat_number(season, "receivingTouchdowns")
        carries = _stat_number(season, "rushingAttempts")
        targets = _stat_number(season, "receivingTargets")
        total_td = rush_td + receiving_td
        recent = usage.get("recent") if isinstance(usage.get("recent"), list) else []
        recent_td = 0.0
        for game in recent[:5]:
            stats = game.get("stats", {}) if isinstance(game, dict) else {}
            if not isinstance(stats, dict):
                continue
            if position == "QB":
                recent_td += _stat_number(stats, "rushingTouchdowns")
            elif position == "RB":
                recent_td += (
                    _stat_number(stats, "rushingTouchdowns")
                    + _stat_number(stats, "receivingTouchdowns")
                )
            elif position in {"WR", "TE"}:
                recent_td += _stat_number(stats, "receivingTouchdowns")
        recent_rate = recent_td / max(1, len(recent[:5]))
        if position == "QB":
            carries_per_game = carries / games
            eligible = rush_td >= 3 or (rush_td >= 2 and carries_per_game >= 3.0)
            score = (rush_td / games) * 3.0 + carries_per_game * 0.12 + recent_rate
        elif position == "RB":
            opportunities_per_game = (carries + targets) / games
            eligible = (
                (total_td >= 1 and opportunities_per_game >= 4.0)
                or opportunities_per_game >= 12.0
            )
            score = (total_td / games) * 3.0 + opportunities_per_game * 0.08 + recent_rate
        elif position in {"WR", "TE"}:
            targets_per_game = targets / games
            eligible = (
                (receiving_td >= 1 and targets_per_game >= 2.5)
                or targets_per_game >= 6.0
            )
            score = (receiving_td / games) * 3.0 + targets_per_game * 0.12 + recent_rate
        else:
            eligible = False
            score = 0.0
        if not eligible:
            gaps.append(
                f"Removed {player} TD candidate: current ESPN {position or 'position'} usage/scoring "
                "does not support an anytime-TD recommendation."
            )
            continue
        ranked.append((score, scorer))
    ranked.sort(key=lambda item: item[0], reverse=True)
    data["touchdown_scorers"] = [scorer for _, scorer in ranked[:3]]
    for rank, scorer in enumerate(data["touchdown_scorers"], 1):
        scorer["rank"] = rank
    return gaps


def _sanitize_underdog_analysis(
    data: dict[str, Any],
    team_names: tuple[str, str] | None,
    expected_underdog: str | None = None,
    expected_spread: float | None = None,
) -> list[str]:
    """Normalize or discard malformed underdog output without losing matchup analysis."""
    rows = data.get("underdog_analysis", [])
    gaps = data.get("data_gaps")
    if not isinstance(gaps, list):
        gaps = []
        data["data_gaps"] = gaps
    if not isinstance(rows, list):
        rows = []
    accepted = []
    rejection_reasons: list[str] = []
    valid_teams = {_team_key(team) for team in team_names} if team_names else None
    recommendations = {
        "bet underdog spread": "Bet underdog spread", "underdog spread": "Bet underdog spread",
        "bet the spread": "Bet underdog spread", "upset moneyline": "Upset moneyline",
        "underdog moneyline": "Upset moneyline", "moneyline upset": "Upset moneyline",
        "monitor": "Monitor", "watch": "Monitor", "pass": "Pass", "no bet": "Pass",
    }
    qualities = {"strong": "Strong", "high": "Strong", "moderate": "Moderate",
                 "medium": "Moderate", "limited": "Limited", "low": "Limited"}
    for row in rows:
        if not isinstance(row, dict):
            continue
        candidate = dict(row)
        candidate["underdog"] = str(candidate.get("underdog") or "").strip()
        candidate["spread"] = str(candidate.get("spread") or "").strip()
        if not candidate["underdog"] or not candidate["spread"]:
            rejection_reasons.append("missing underdog team or spread")
            continue
        spread_match = re.search(r"[+-]?\d+(?:\.\d+)?", candidate["spread"])
        if not spread_match or float(spread_match.group(0)) <= 0:
            rejection_reasons.append(f"invalid underdog spread value: {candidate['spread']!r}")
            continue
        if expected_spread is not None and abs(float(spread_match.group(0))) != expected_spread:
            rejection_reasons.append(
                f"spread mismatch: model supplied {candidate['spread']!r}; expected +{expected_spread:g}"
            )
            continue
        if valid_teams is not None and _team_key(candidate["underdog"]) not in valid_teams:
            rejection_reasons.append(f"team is not in matchup: {candidate['underdog']!r}")
            continue
        if expected_underdog and _team_key(candidate["underdog"]) != _team_key(expected_underdog):
            rejection_reasons.append(
                f"wrong underdog: model supplied {candidate['underdog']!r}; expected {expected_underdog!r}"
            )
            continue
        try:
            cover = float(candidate.get("cover_probability"))
            upset = float(candidate.get("upset_probability"))
        except (TypeError, ValueError):
            rejection_reasons.append("cover_probability or upset_probability is missing/non-numeric")
            continue
        if not (0 <= cover <= 100 and 0 <= upset <= cover):
            rejection_reasons.append(
                f"invalid probabilities: cover={candidate.get('cover_probability')!r}, "
                f"upset={candidate.get('upset_probability')!r}"
            )
            continue
        recommendation = str(candidate.get("recommendation") or "").strip().casefold()
        quality = str(candidate.get("evidence_quality") or "").strip().casefold()
        if recommendation not in recommendations or quality not in qualities:
            rejection_reasons.append(
                f"invalid recommendation/evidence_quality: {candidate.get('recommendation')!r}/"
                f"{candidate.get('evidence_quality')!r}"
            )
            continue
        if not str(candidate.get("rationale") or "").strip() or not str(candidate.get("risk_factors") or "").strip():
            rejection_reasons.append("rationale or risk_factors is missing")
            continue
        candidate.update({
            "cover_probability": cover, "upset_probability": upset,
            "recommendation": recommendations[recommendation],
            "evidence_quality": qualities[quality],
        })
        accepted.append(candidate)
        break
    data["underdog_analysis"] = accepted
    if not accepted:
        warning = "Underdog assessment unavailable: model output was missing, incomplete, or invalid."
        if rejection_reasons:
            warning += " Rejection detail: " + "; ".join(rejection_reasons[:3]) + "."
        if warning not in gaps:
            gaps.append(warning)
        return rejection_reasons
    return []


def _normalize_probability_percentage(value: Any) -> float:
    """Normalize model probabilities to percentage points (0-100).

    Providers sometimes return probability fractions such as 0.60 for 60%.
    The workbook displays percentage points, so convert fractional values
    before validation, reconciliation, ranking, and export.
    """
    probability = float(value)
    if 0 < probability <= 1:
        probability *= 100
    return round(probability, 1)


def _validate_analysis(
    data: dict[str, Any],
    rosters: dict[str, list[str]] | None = None,
    team_names: tuple[str, str] | None = None,
    require_underdog: bool = False,
    expected_underdog: str | None = None,
    expected_spread: float | None = None,
    require_exact_counts: bool = False,
) -> None:
    if not isinstance(data.get("summary"), str) or not isinstance(data.get("game_script"), str):
        raise RuntimeError("AI response is missing the matchup summary or game script.")
    if require_underdog or "underdog_analysis" in data:
        data.setdefault("underdog_analysis", [])
        _sanitize_underdog_analysis(
            data, team_names, expected_underdog=expected_underdog,
            expected_spread=expected_spread,
        )
    underdog_response = data.get("underdog_analysis", [])
    picks = data.get("picks")
    scorers = data.get("touchdown_scorers")
    if not isinstance(picks, list) or len(picks) > 5 or (require_exact_counts and len(picks) < 3):
        raise RuntimeError("AI response must contain at least three betting opportunities." if require_exact_counts else "AI response must contain at most five betting opportunities.")
    if not isinstance(scorers, list) or len(scorers) > 3 or (require_exact_counts and len(scorers) != 3):
        raise RuntimeError("AI response must contain exactly three touchdown candidates." if require_exact_counts else "AI response may contain at most three touchdown candidates.")
    # These are optional output sections. Treat omitted sections as empty rather
    # than rejecting otherwise valid analyses that contain picks or TD candidates.
    injury_response = data.get("injury_impact", [])

    if not isinstance(data.get("data_gaps"), list):
        data["data_gaps"] = []

    # Injury impacts are supplemental context. A provider occasionally emits
    # an unsupported direction label; discard only that row rather than
    # rejecting valid picks and the rest of the matchup analysis.
    if isinstance(injury_response, list):
        valid_injury_rows = []
        for impact in injury_response:
            if not isinstance(impact, dict):
                data["data_gaps"].append(
                    "Removed an injury/news impact because the response row was not an object."
                )
                continue
            direction = impact.get("impact_direction")
            if direction not in ("Positive", "Negative", "Mixed"):
                data["data_gaps"].append(
                    f"Removed injury/news impact for {impact.get('injured_player') or 'an unspecified player'}: "
                    f"unsupported impact direction {direction!r}; expected Positive, Negative, or Mixed."
                )
                continue
            valid_injury_rows.append(impact)
        data["injury_impact"] = valid_injury_rows
        injury_response = valid_injury_rows
    else:
        data["injury_impact"] = []
        data["data_gaps"].append(
            "Removed injury/news impacts because the response section was not a list."
        )
        injury_response = []

    # TD scorers are supplemental candidates, not the core betting analysis.
    # A malformed probability/confidence on one scorer must not erase otherwise
    # valid player props, game bets, or injury analysis. Drop only the bad row
    # and retain a visible data-gap explanation.
    valid_scorers = []
    for scorer in scorers:
        if not isinstance(scorer, dict):
            data.setdefault("data_gaps", []).append(
                "Removed a touchdown candidate because its response was not an object."
            )
            continue
        try:
            td_probability = _normalize_probability_percentage(
                scorer.get("estimated_td_probability", -1)
            )
            scorer["estimated_td_probability"] = td_probability
            td_confidence = int(scorer.get("confidence", 0))
        except (TypeError, ValueError):
            data.setdefault("data_gaps", []).append(
                f"Removed {scorer.get('player', 'a touchdown candidate')}: "
                "touchdown probability or confidence was not numeric."
            )
            continue
        if not 0 <= td_probability <= 100 or not 1 <= td_confidence <= 10:
            data.setdefault("data_gaps", []).append(
                f"Removed {scorer.get('player', 'a touchdown candidate')}: "
                f"invalid touchdown probability/confidence "
                f"({scorer.get('estimated_td_probability')!r}/"
                f"{scorer.get('confidence')!r}); expected probability 0–100 "
                "and confidence 1–10."
            )
            continue
        valid_scorers.append(scorer)
    data["touchdown_scorers"] = valid_scorers
    scorers = valid_scorers
    if require_exact_counts and len(scorers) != 3:
        raise RuntimeError(
            f"AI response must contain exactly three valid touchdown candidates after sanitization; received {len(scorers)}."
        )

    # An invalid raw underdog row is not usable analysis: only count it
    # after _sanitize_underdog_analysis has retained a valid assessment.
    # Likewise, count injury impacts only when both teams belong to this
    # matchup and the proposed beneficiary is on the stated roster (or is
    # an explicitly permitted unit-level impact).
    valid_injury_response = False
    if isinstance(injury_response, list):
        valid_team_keys = {_team_key(team) for team in team_names} if team_names else None
        roster_lookup = {
            _team_key(team): {_normalize_name(player) for player in players}
            for team, players in (rosters or {}).items()
        }
        for impact in injury_response:
            if not isinstance(impact, dict):
                continue
            subject_team = _team_key(impact.get("team", ""))
            beneficiary_team = _team_key(impact.get("affected_team", ""))
            beneficiary = _normalize_name(impact.get("affected_player", ""))
            unit_impact = beneficiary in {"teamunit", "offensiveunit", "defensiveunit", "specialteamsunit"}
            if not subject_team or not beneficiary_team or not beneficiary:
                continue
            if valid_team_keys is not None and (
                subject_team not in valid_team_keys or beneficiary_team not in valid_team_keys
            ):
                continue
            if rosters is not None and not unit_impact and beneficiary not in roster_lookup.get(beneficiary_team, set()):
                continue
            valid_injury_response = True
            break
    summary_text = " ".join((
        str(data.get("summary") or "").strip(),
        str(data.get("game_script") or "").strip(),
    ))
    summary_words = re.findall(r"\b[\w'-]+\b", summary_text)
    has_substantive_summary = (
        len(summary_words) >= 20
        and not re.search(
            r"\b(?:no supported opportunities|insufficient evidence|no data available|"
            r"unable to assess|analysis unavailable)\b",
            summary_text,
            re.IGNORECASE,
        )
    )
    if not any((picks, scorers, valid_injury_response, underdog_response, has_substantive_summary)):
        raise RuntimeError(
            "AI response contains no usable matchup analysis: recommendations, impacts, "
            "underdog assessment, summary, and game script are all empty."
        )
    for item in picks:
        probability = _normalize_probability_percentage(
            item.get("estimated_hit_probability", -1)
        )
        item["estimated_hit_probability"] = probability
        confidence = int(item.get("confidence", 0))
        if not 0 <= probability <= 100 or not 1 <= confidence <= 10:
            raise RuntimeError("AI returned an invalid pick probability or confidence.")
        if item.get("market_type") not in ("Player Prop", "Game Prop"):
            raise RuntimeError("AI returned an unsupported betting market type.")
        if item.get("data_quality") not in ("Strong", "Moderate", "Limited"):
            raise RuntimeError("AI returned an unsupported data-quality label.")
        for field in ("market_type", "player_or_team", "bet_description",
                      "market_line", "play_threshold", "statistical_rationale", "risk_factors"):
            if not item.get(field):
                raise RuntimeError(f"AI response is missing a required pick field: {field}")
        if rosters is not None and item.get("market_type") == "Player Prop":
            known_players = {
                _normalize_name(player)
                for roster in rosters.values()
                for player in roster
            }
            if not known_players or _normalize_name(item.get("player_or_team", "")) not in known_players:
                raise RuntimeError(
                    "AI suggested a player prop for someone not found on either current ESPN roster: "
                    + str(item.get("player_or_team", ""))
                )
    if require_exact_counts and len(picks) < 3:
        raise RuntimeError(
            f"AI response must contain at least three betting opportunities; received {len(picks)}."
        )
    for item in scorers:
        probability = float(item.get("estimated_td_probability", -1))
        confidence = int(item.get("confidence", 0))
        if not 0 <= probability <= 100 or not 1 <= confidence <= 10:
            raise RuntimeError("AI returned an invalid touchdown probability or confidence.")
        availability = str(item.get("availability", "")).casefold()
        if team_names is not None:
            normalized_team = _team_key(item.get("team", ""))
            matching_team = next(
                (name for name in team_names if _team_key(name) == normalized_team),
                None,
            )
            if matching_team is None:
                raise RuntimeError(
                    "AI assigned a touchdown candidate to a team outside this matchup: "
                    + str(item.get("team", ""))
                )
            if rosters is not None:
                roster = next(
                    (players for name, players in rosters.items()
                     if _team_key(name) == _team_key(matching_team)),
                    [],
                )
                roster_names = {_normalize_name(player) for player in roster}
                if not roster_names or _normalize_name(item.get("player", "")) not in roster_names:
                    raise RuntimeError(
                        "AI suggested a touchdown scorer not found on the current ESPN roster: "
                        + str(item.get("player", ""))
                    )
        # Validate matchup and roster identity before status details so callers
        # receive the most actionable error when multiple fields are invalid.
        if not availability or not item.get("availability_evidence"):
            raise RuntimeError("AI touchdown candidate is missing current availability evidence.")
        if _is_unavailable_status(availability):
            raise RuntimeError("AI included an unavailable or doubtful touchdown candidate: " + str(item.get("player", "")))
        if "questionable" in availability and confidence > 6:
            raise RuntimeError("Questionable touchdown candidates must have confidence of 6/10 or lower.")
        if "questionable" in availability and "question" not in str(item.get("risk_factors", "")).casefold():
            existing_risk = str(item.get("risk_factors", "")).strip()
            item["risk_factors"] = (
                "Questionable: availability unconfirmed"
                if not existing_risk
                else "Questionable: availability unconfirmed; " + existing_risk
            )
    injury_impacts = data.get("injury_impact")
    if not isinstance(injury_impacts, list):
        raise RuntimeError("AI injury_impact must be a list.")

    for item in injury_impacts:
        if item.get("impact_direction") not in ("Positive", "Negative", "Mixed"):
            raise RuntimeError("AI returned an unsupported injury-impact direction.")
        confidence = int(item.get("confidence", 0))
        if not 1 <= confidence <= 10:
            raise RuntimeError("AI returned an invalid injury-impact confidence.")
        for field in (
            "injured_player", "team", "availability", "affected_player",
            "affected_team", "statistical_effect", "prop_market",
            "evidence", "conditions",
        ):
            if not item.get(field):
                raise RuntimeError(
                    f"AI injury impact is missing a required field: {field}"
                )

    if not isinstance(data.get("data_gaps", []), list):
        raise RuntimeError("AI data_gaps must be a list.")
    if require_exact_counts and len(data.get("data_gaps", [])) > 4:
        raise RuntimeError("AI response may contain no more than four data gaps.")





def _is_key_defensive_absence(
    impact: dict[str, Any],
    player_usage: dict[str, dict[str, Any]],
) -> bool:
    """Return True only for a clearly high-impact defensive player, not any starter."""
    player = str(impact.get("injured_player") or "")
    usage = player_usage.get(_normalize_name(player), {})
    position = str(usage.get("position") or "").upper()
    if position not in {"LB", "ILB", "OLB", "DE", "EDGE", "DT", "NT", "CB", "S", "FS", "SS"}:
        return False
    narrative = " ".join(
        str(impact.get(field) or "")
        for field in ("statistical_effect", "evidence", "injured_player")
    ).casefold()
    if re.search(r"\b(?:all[- ]pro|pro bowl|team captain|defensive player of the year)\b", narrative):
        return True
    season = usage.get("season") if isinstance(usage.get("season"), dict) else {}
    return any((
        _stat_number(season, "sacks") >= 5.0,
        _stat_number(season, "totalTackles") >= 65,
        _stat_number(season, "interceptions") >= 3,
        _stat_number(season, "passesDefended") >= 8,
        _stat_number(season, "tacklesForLoss") >= 8,
        _stat_number(season, "quarterbackHits") >= 10,
    ))


def _is_material_offensive_absence(player_name: str, player_usage: dict[str, dict[str, Any]]) -> bool:
    """Require a documented starter-level workload before an offensive absence can drive impacts."""
    usage = player_usage.get(_normalize_name(player_name), {})
    position = str(usage.get("position") or "").upper()
    season = usage.get("season") if isinstance(usage.get("season"), dict) else {}
    games_value = (
        _stat_number(season, "gamesPlayed")
        or usage.get("games_available")
        or usage.get("games_played")
    )
    try:
        games = int(games_value or 0)
    except (TypeError, ValueError):
        games = 0
    if games <= 0:
        return False
    pass_attempts = _stat_number(season, "passingAttempts") / games
    carries = _stat_number(season, "rushingAttempts") / games
    targets = _stat_number(season, "receivingTargets") / games
    if position == "QB":
        return pass_attempts >= 12 or carries >= 3
    if position == "RB":
        return carries >= 5 or targets >= 2
    if position in {"WR", "TE"}:
        return targets >= 3
    return False


def _filter_injury_impacts(
    data: dict[str, Any],
    injury_statuses: list[dict[str, Any]],
    rosters: dict[str, list[str]] | None,
    team_names: tuple[str, str],
    player_usage: dict[str, dict[str, Any]] | None = None,
    news_evidence_text: str | None = None,
) -> list[str]:
    """Keep impacts grounded in ESPN injury reports or the supplied team-news headlines."""
    reports = {
        (_team_key(str(item.get("team") or "")),
         _normalize_name(str(item.get("player") or ""))): item
        for item in injury_statuses
        if isinstance(item, dict) and item.get("team") and item.get("player")
    }
    roster_sets = {
        _team_key(team): {_normalize_name(player) for player in players}
        for team, players in (rosters or {}).items()
    }
    team_lookup = {_team_key(team): team for team in team_names}
    retained = []
    gaps = []
    for impact in data.get("injury_impact", []):
        injured_player = str(impact.get("injured_player") or "")
        injured_team = str(impact.get("team") or "")
        affected_player = str(impact.get("affected_player") or "")
        affected_team = str(impact.get("affected_team") or "")
        injured_player_key = _normalize_name(injured_player)
        affected_player_key = _normalize_name(affected_player)
        injured_team_key = _team_key(injured_team)
        affected_team_key = _team_key(affected_team)
        if injured_player_key and injured_player_key == affected_player_key:
            gaps.append(
                f"Removed injury impact for {affected_player}: an injured player cannot be listed as their own beneficiary."
            )
            continue
        unit_impact = affected_player_key in {"teamunit", "offensiveunit", "defensiveunit", "specialteamsunit"}
        if player_usage is not None and affected_player_key not in player_usage and not unit_impact:
            gaps.append(
                f"Removed injury impact for {affected_player}: no structured game-log evidence was collected for the proposed beneficiary."
            )
            continue
        impact_type = str(impact.get("impact_type") or "Injury")
        report = reports.get((injured_team_key, injured_player_key))
        if injured_team_key not in team_lookup:
            gaps.append(f"Removed impact for {affected_player}: subject team is outside this matchup.")
            continue
        if impact_type == "Injury":
            if player_usage is not None:
                injured_usage = player_usage.get(injured_player_key)
                injured_position = str((injured_usage or {}).get("position") or "").upper()
                defensive_positions = {"LB", "ILB", "OLB", "DE", "EDGE", "DT", "NT", "CB", "S", "FS", "SS"}
                if not injured_usage:
                    gaps.append(
                        f"Removed injury impact for {injured_player}: no starter-level workload or key defensive production was established."
                    )
                    continue
                if injured_position in defensive_positions:
                    if not _is_key_defensive_absence(impact, player_usage):
                        reason = (
                            "only key defensive stars may remain as unit-level injury entries."
                            if unit_impact else
                            "no key defensive production was established for this individual impact."
                        )
                        gaps.append(f"Removed injury impact for {injured_player}: {reason}")
                        continue
                elif not _is_material_offensive_absence(injured_player, player_usage):
                    gaps.append(
                        f"Removed injury impact for {injured_player}: no starter-level workload was established."
                    )
                    continue
            if report is None:
                gaps.append(
                    f"Removed injury impact for {affected_player}: injured player/team did not match an ESPN injury report."
                )
                continue
            if not _is_unavailable_status(str(report.get("status") or "")) and \
                    "questionable" not in str(report.get("status") or "").casefold():
                gaps.append(
                    f"Removed injury impact for {affected_player}: no meaningful injury designation was verified."
                )
                continue
        elif not impact.get("evidence") or (
            news_evidence_text is not None
            and _normalize_name(affected_player) not in _normalize_name(news_evidence_text)
            and _normalize_name(injured_player) not in _normalize_name(news_evidence_text)
        ):
            gaps.append(f"Removed news impact for {affected_player}: no matching ESPN team-news evidence was found.")
            continue
        if affected_team_key not in team_lookup or (
                not unit_impact
                and _normalize_name(affected_player) not in roster_sets.get(affected_team_key, set())
        ):
            gaps.append(
                f"Removed injury impact for {affected_player}: affected player was not found on the stated team's roster."
            )
            continue
        affected_report = reports.get((affected_team_key, _normalize_name(affected_player)))
        if affected_report and _is_unavailable_status(str(affected_report.get("status") or "")):
            gaps.append(
                f"Removed injury impact for {affected_player}: ESPN lists the affected player "
                f"{affected_report.get('status')}."
            )
            continue
        if unit_impact and not _is_key_defensive_absence(impact, player_usage or {}):
            gaps.append(
                f"Removed team-unit impact for {injured_player}: only key defensive stars "
                "may remain as unit-level injury entries."
            )
            continue
        retained.append(impact)

    retained.sort(
        key=lambda item: (
            _is_key_defensive_absence(item, player_usage or {}),
            int(item.get("confidence", 0) or 0),
            _normalize_name(str(item.get("affected_player") or "")) not in {
                "teamunit", "offensiveunit", "defensiveunit", "specialteamsunit"
            },
        ),
        reverse=True,
    )
    if len(retained) > 5:
        gaps.append(
            f"Condensed injury/news impacts from {len(retained)} to the five most material entries."
        )
        retained = retained[:5]
    data["injury_impact"] = retained
    return gaps


def _research_prop_direction_is_consistent(pick: dict[str, Any]) -> bool:
    """Reject research ideas whose description and threshold recommend opposite sides."""
    description = str(pick.get("bet_description") or "")
    threshold = str(pick.get("play_threshold") or "")
    side_pattern = re.compile(r"\b(over|under)\b", re.IGNORECASE)
    description_sides = {m.group(1).casefold() for m in side_pattern.finditer(description)}
    threshold_sides = {m.group(1).casefold() for m in side_pattern.finditer(threshold)}
    if len(description_sides) > 1 or len(threshold_sides) > 1:
        return False
    return not (description_sides and threshold_sides and description_sides != threshold_sides)


def _expected_market_key(description: str) -> str | None:
    text = description.casefold()
    if any(term in text for term in ("first touchdown", "first td")):
        return "player_1st_td"
    if any(term in text for term in ("anytime touchdown", "anytime td", "touchdown scorer")):
        return "player_anytime_td"
    if re.search(r"(first quarter|1st quarter|q1).*passing yards|passing yards.*(first quarter|1st quarter|q1)", text):
        return "player_pass_yds_q1"
    patterns = (
        (r"passing, rushing and receiving yards|passing plus rushing plus receiving yards", "player_pass_rush_reception_yds"),
        (r"passing plus rushing yards|pass(?:ing)? and rushing yards", "player_pass_rush_yds"),
        (r"rushing plus receiving yards|rush(?:ing)? and receiving yards", "player_rush_reception_yds"),
        (r"passing touchdowns?", "player_pass_tds"),
        (r"passing yards?", "player_pass_yds"),
        (r"passing attempts?", "player_pass_attempts"),
        (r"completions?", "player_pass_completions"),
        (r"interceptions?", "player_pass_interceptions"),
        (r"rushing touchdowns?", "player_rush_tds"),
        (r"rushing yards?", "player_rush_yds"),
        (r"rushing attempts?|carries", "player_rush_attempts"),
        (r"receiving touchdowns?", "player_reception_tds"),
        (r"receiving yards?", "player_reception_yds"),
        (r"receptions?", "player_receptions"),
        (r"longest reception", "player_reception_longest"),
        (r"longest rush", "player_rush_longest"),
        (r"longest pass|longest completion", "player_pass_longest_completion"),
    )
    return next((key for pattern, key in patterns if re.search(pattern, text)), None)


def _quote_matches_pick(pick: dict[str, Any], quote: dict[str, Any]) -> bool:
    """Require the same player, exact market key, direction and numeric threshold."""
    if _normalize_name(str(pick.get("player_or_team") or "")) != _normalize_name(str(quote.get("player") or "")):
        return False
    expected_key = _expected_market_key(str(pick.get("bet_description") or ""))
    if not expected_key or str(quote.get("market_key") or "") != expected_key:
        return False

    description = " ".join((
        str(pick.get("bet_description") or ""),
        str(pick.get("play_threshold") or ""),
    ))
    quote_side = str(quote.get("side") or "").strip().casefold()
    if expected_key in {"player_anytime_td", "player_1st_td"}:
        return quote_side in {"yes", "over"} or str(quote.get("line") or "").strip().casefold() == "yes"

    explicit_sides = {
        match.group(1).casefold()
        for match in re.finditer(r"\b(over|under)\b", description, re.I)
    }
    # The model threshold may use a different point as a projection target,
    # but it must never reverse the side of the actual sportsbook bet.
    if len(explicit_sides) > 1:
        return False
    pick_match = re.search(r"\b(over|under)\s*(-?\d+(?:\.\d+)?)", description, re.I)
    quote_point = quote.get("point")
    if quote_point in (None, ""):
        quote_match = re.search(r"\b(over|under)\s*(-?\d+(?:\.\d+)?)", str(quote.get("line") or ""), re.I)
        if quote_match:
            quote_side = quote_match.group(1).casefold()
            quote_point = quote_match.group(2)
    if not pick_match or quote_point in (None, "") or quote_side not in {"over", "under"}:
        return False
    try:
        same_point = abs(float(pick_match.group(2)) - float(quote_point)) < 0.0001
    except (TypeError, ValueError):
        return False
    return pick_match.group(1).casefold() == quote_side and same_point


_PARTIAL_PERIOD_QUALIFIER = re.compile(
    r"(?<![a-z0-9])(?:"
    r"(?:1st|2nd|3rd|4th|first|second|third|fourth)[- ]?(?:half|quarter|qtr)"
    r"|(?:[1-4]\s*q|q\s*[1-4]|[1-2]\s*h|h\s*[1-2])"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)


def _has_partial_period_qualifier(pick: dict[str, Any]) -> bool:
    text = " ".join(
        str(pick.get(field) or "")
        for field in ("bet_description", "play_threshold", "market_line")
    )
    return bool(_PARTIAL_PERIOD_QUALIFIER.search(text))


def _filter_partial_period_player_props(data: dict[str, Any]) -> list[str]:
    """Reject period-specific player props before a full-game quote can be attached."""
    retained = []
    gaps = []
    for pick in data.get("picks", []):
        if isinstance(pick, dict) and pick.get("market_type") == "Player Prop" and _has_partial_period_qualifier(pick):
            gaps.append(
                f"Removed partial-period player prop {pick.get('bet_description')}: only full-game player markets are supported."
            )
            continue
        retained.append(pick)
    data["picks"] = retained
    return gaps


def _best_matching_quote(
    pick: dict[str, Any],
    quotes: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Select the best available price for the exact player, market, side and point."""
    if _has_partial_period_qualifier(pick):
        return None
    matches = [
        quote for quote in quotes
        if isinstance(quote, dict)
        and _quote_matches_pick(pick, quote)
        and quote.get("line") not in (None, "")
        and quote.get("price") not in (None, "")
        and quote.get("sportsbook") and quote.get("source_url")
        and quote.get("retrieved_at")
    ]
    if not matches:
        return None

    def price_score(quote: dict[str, Any]) -> tuple[float, str]:
        try:
            price = float(str(quote.get("price") or "").replace("+", ""))
        except (TypeError, ValueError):
            price = float("-inf")
        return price, str(quote.get("retrieved_at") or "")

    return max(matches, key=price_score)


def _remove_unsupported_league_rank_claims(
    data: dict[str, Any], research_text: str
) -> list[str]:
    """Remove league-ranking statements unless the exact claim appears in supplied research.

    Matchup-level team statistics do not establish league-wide rank. Requiring
    the claim sentence to be present in independent research prevents the model
    from turning a recent split or a two-team comparison into a league ranking.
    """
    rank_claim = re.compile(
        r"(?<!\w)(?:number\s+one|no\.?\s*1|#\s*1|first[- ]ranked|top[- ]ranked|"
        r"league[- ]leading|best(?:[- ]ranked)?\s+(?:pass(?:ing)?|rush|total|scoring) defense|"
        r"top\s+(?:pass(?:ing)?|rush|total|scoring) defense|"
        r"(?:leads?|leading)\s+(?:the\s+)?(?:nfl|league)\s+in\s+(?:pass(?:ing)?|rush|total|scoring) defense|"
        r"rank(?:ed)?\s+(?:#?\d{1,2}(?:st|nd|rd|th)?|first|number\s+\w+)|"
        r"\d{1,2}(?:st|nd|rd|th)\s+(?:in|for)\s+(?:the\s+)?(?:nfl|league|"
        r"pass(?:ing)? defense|rush defense|total defense|scoring defense))\b",
        re.IGNORECASE,
    )
    evidence = re.sub(r"\s+", " ", str(research_text or "")).casefold()
    gaps: list[str] = []

    def clean(value: Any) -> str:
        original = str(value or "").strip()
        if not original:
            return original
        # Do not split at the abbreviation "No." in rankings such as "No. 1 pass defense".
        sentences = re.split(r"(?<=[!?])\s+|(?<=\.)(?<!No\.)\s+", original, flags=re.IGNORECASE)
        retained = []
        for sentence in sentences:
            if rank_claim.search(sentence):
                normalized = re.sub(r"\s+", " ", sentence).casefold().strip()
                if normalized not in evidence:
                    gaps.append(
                        "Removed an unsupported league-ranking claim; the supplied research "
                        "does not explicitly establish that ranking."
                    )
                    continue
            retained.append(sentence)
        cleaned = " ".join(retained).strip()
        if original and not cleaned:
            return "The supplied matchup research does not establish a league-wide ranking."
        return cleaned

    for field in ("summary", "game_script"):
        if field in data:
            data[field] = clean(data.get(field))
    for collection, fields in (
        ("picks", ("statistical_rationale", "risk_factors")),
        ("touchdown_scorers", ("rationale", "risk_factors")),
        ("injury_impact", ("statistical_effect", "evidence", "conditions")),
    ):
        for item in data.get(collection, []) or []:
            if isinstance(item, dict):
                for field in fields:
                    if field in item:
                        item[field] = clean(item.get(field))
    return list(dict.fromkeys(gaps))


def _separate_unverified_player_props(
    data: dict[str, Any],
    research: dict[str, Any],
) -> list[str]:
    """Retain only exact sportsbook-matched player props; discard model-only/sneaky sections."""
    verified_quotes = research.get("verified_player_prop_markets", [])
    verified_quotes = verified_quotes if isinstance(verified_quotes, list) else []
    gaps = []
    actionable = []

    def mismatched_line_quote(pick: dict[str, Any]) -> dict[str, Any] | None:
        player = _normalize_name(str(pick.get("player_or_team") or ""))
        market_key = _expected_market_key(str(pick.get("bet_description") or ""))
        if not player or not market_key or market_key in {"player_anytime_td", "player_1st_td"}:
            return None
        return next((
            quote for quote in verified_quotes
            if isinstance(quote, dict)
            and _normalize_name(str(quote.get("player") or "")) == player
            and str(quote.get("market_key") or "") == market_key
            and quote.get("line") not in (None, "")
            and quote.get("price") not in (None, "")
            and quote.get("sportsbook") and quote.get("source_url")
            and quote.get("retrieved_at")
            and not _quote_matches_pick(pick, quote)
        ), None)

    for pick in data.get("picks", []):
        if not isinstance(pick, dict) or pick.get("market_type") != "Player Prop":
            gaps.append("Removed a non-player recommendation: this section accepts verified player props only.")
            continue
        if _expected_market_key(str(pick.get("bet_description") or "")) == "player_anytime_td":
            # Anytime-TD markets have their own dedicated workbook section.
            # Do not duplicate them in the general verified player-prop list.
            continue
        # Never trust a model-supplied verification flag; set it only after
        # matching the recommendation to a structured, timestamped quote.
        pick.pop("market_quote_verified", None)
        matched = _best_matching_quote(pick, verified_quotes)
        if not matched:
            mismatched = mismatched_line_quote(pick)
            if mismatched:
                quoted_point = mismatched.get("point")
                quoted_side = str(mismatched.get("side") or "").strip()
                quoted_line = (
                    f"{quoted_point} ({quoted_side})"
                    if quoted_point not in (None, "") and quoted_side
                    else mismatched.get("line")
                )
                gaps.append(
                    f"Removed {pick.get('player_or_team')} {pick.get('bet_description')}: "
                    f"the sportsbook offers {quoted_line} at {mismatched.get('sportsbook')}, "
                    "not the model's threshold; the line was not silently changed."
                )
            else:
                gaps.append(
                    f"Removed {pick.get('player_or_team')} {pick.get('bet_description')}: "
                    "no exact player, market, side, point, price and sportsbook quote was verified."
                )
            continue
        pick["market_line"] = (
            f"{matched['line']} ({matched['price']}) — {matched['sportsbook']}"
        )
        pick["market_source"] = matched["source_url"]
        pick["market_retrieved_at"] = matched["retrieved_at"]
        pick["market_quote_verified"] = True
        actionable.append(pick)

    for pick in data.get("sneaky_props", []):
        if isinstance(pick, dict) and pick.get("market_type") == "Player Prop":
            if not _best_matching_quote(pick, verified_quotes):
                gaps.append(
                    f"Removed unverified sneaky player prop for {pick.get('player_or_team')}: "
                    "no exact sportsbook market, side, line and price were found."
                )

    data["picks"] = actionable
    data["model_only_picks"] = []
    data["sneaky_props"] = []
    return gaps



def _verify_touchdown_scorers(
    data: dict[str, Any],
    research: dict[str, Any],
) -> list[str]:
    """Keep TD recommendations only when an anytime-TD sportsbook quote exists."""
    quotes = research.get("verified_player_prop_markets", [])
    quotes = [
        quote for quote in quotes
        if isinstance(quote, dict)
        and quote.get("market_key") == "player_anytime_td"
        and str(quote.get("side") or quote.get("line") or "").strip().casefold() in {"yes", "over"}
        and quote.get("price") not in (None, "")
        and quote.get("sportsbook") and quote.get("source_url")
        and quote.get("retrieved_at")
    ] if isinstance(quotes, list) else []
    retained = []
    gaps = []
    for scorer in data.get("touchdown_scorers", []):
        name = _normalize_name(str(scorer.get("player") or ""))
        matching = [
            quote for quote in quotes
            if _normalize_name(str(quote.get("player") or "")) == name
        ]
        if not matching:
            gaps.append(
                f"Removed {scorer.get('player')}: no verified anytime-touchdown sportsbook quote was supplied."
            )
            continue
        quote = max(
            matching,
            key=lambda item: (
                float(str(item.get("price") or "0").replace("+", "")),
                str(item.get("retrieved_at") or ""),
            ),
        )
        scorer["market_line"] = (
            f"Anytime TD {quote.get('line')} ({quote.get('price')}) — {quote.get('sportsbook')}"
        )
        scorer["market_source"] = quote["source_url"]
        scorer["market_retrieved_at"] = quote["retrieved_at"]
        retained.append(scorer)
    data["touchdown_scorers"] = retained
    return gaps


def _move_sneaky_game_picks(data: dict[str, Any]) -> bool:
    """Move 1Q/1H and other game-line ideas out of Sneaky Props into game-level bets."""
    sneaky = data.get("sneaky_props", [])
    if not isinstance(sneaky, list):
        return False
    moved = [item for item in sneaky if isinstance(item, dict) and item.get("market_type") == "Game Prop"]
    if not moved:
        return False
    data.setdefault("picks", []).extend(moved)
    data["sneaky_props"] = [
        item for item in sneaky
        if not isinstance(item, dict) or item.get("market_type") != "Game Prop"
    ]
    return True


def _game_market_total_points(research: dict[str, Any]) -> set[float]:
    """Read full-game total points only from timestamped ESPN pickcenter quotes."""
    totals: set[float] = set()
    for market in research.get("verified_game_markets", []) or []:
        if not isinstance(market, dict):
            continue
        total = market.get("total")
        if isinstance(total, dict):
            for side_data in total.values():
                if not isinstance(side_data, dict):
                    continue
                for phase in ("open", "close"):
                    quote = side_data.get(phase)
                    if isinstance(quote, dict) and quote.get("line") not in (None, ""):
                        try:
                            totals.add(float(quote["line"]))
                        except (TypeError, ValueError):
                            pass
        displayed = market.get("displayed_total")
        if displayed not in (None, ""):
            try:
                totals.add(float(displayed))
            except (TypeError, ValueError):
                pass
    return totals


def _filter_game_level_picks(
    data: dict[str, Any],
    game: dict[str, Any],
    research: dict[str, Any],
    team_names: tuple[str, str],
) -> list[str]:
    """Require an exact sportsbook quote or clearly label an ESPN snapshot."""
    gaps = []
    totals = _game_market_total_points(research)
    sportsbook_quotes = research.get("verified_sportsbook_game_markets", [])
    sportsbook_quotes = sportsbook_quotes if isinstance(sportsbook_quotes, list) else []
    scoreboard_line = str(game.get("Betting Line") or "")
    spread_match = re.search(r"([A-Za-z]{2,3})\s*([+-]\d+(?:\.\d+)?)", scoreboard_line)
    scoreboard_team = _team_key(spread_match.group(1)) if spread_match else ""
    scoreboard_spread = float(spread_match.group(2)) if spread_match else None

    def same_point(value: Any, expected: float) -> bool:
        try:
            return abs(float(value) - expected) < 0.001
        except (TypeError, ValueError):
            return False

    def quoted_line(quote: dict[str, Any]) -> str:
        return (
            f"{quote.get('line')} ({quote.get('price')}) — "
            f"{quote.get('sportsbook')}"
        )

    def valid_quote(quote: dict[str, Any]) -> bool:
        return bool(
            quote.get("line") and quote.get("price") not in (None, "")
            and quote.get("sportsbook") and quote.get("source_url")
            and quote.get("retrieved_at")
        )

    retained = []
    for pick in data.get("picks", []):
        if pick.get("market_type") != "Game Prop":
            retained.append(pick)
            continue
        description = " ".join(str(pick.get(field) or "") for field in (
            "bet_description", "play_threshold", "market_line"
        ))
        normalized = description.casefold()
        identity_text = " ".join(str(pick.get(field) or "") for field in (
            "bet_description", "play_threshold"
        ))

        if re.search(r"\b(?:over|under)\b.*(?:total|points)", normalized):
            pick_team = _team_key(str(pick.get("player_or_team") or ""))
            normalized_identity = _normalize_name(identity_text)

            def mentions_team(team: str) -> bool:
                if any(
                    _normalize_name(term) in normalized_identity
                    for term in (team, str(team).split()[-1])
                ):
                    return True
                return any(
                    re.search(r"\b" + abbreviation + r"\b", identity_text, re.IGNORECASE)
                    for abbreviation, canonical in _NFL_TEAM_ABBREVIATIONS.items()
                    if canonical == _team_key(team)
                )

            team_mentioned = sum(1 for team in team_names if mentions_team(team)) == 1
            if "team total" in normalized or team_mentioned or pick_team in {
                _team_key(team_names[0]), _team_key(team_names[1])
            }:
                gaps.append(
                    f"Removed ambiguous team total {pick.get('bet_description')}: the selected team requires an exact team-total quote, not a full-game total."
                )
                continue
            point_match = re.search(r"\b(?:over|under)\s*(-?\d+(?:\.\d+)?)", normalized)
            point = float(point_match.group(1)) if point_match else None
            side_match = re.search(r"\b(over|under)\b", normalized)
            side = side_match.group(1).casefold() if side_match else ""
            quote = next((
                q for q in sportsbook_quotes
                if isinstance(q, dict) and q.get("market_key") == "totals"
                and str(q.get("side") or "").casefold() == side
                and point is not None and same_point(q.get("point"), point)
                and valid_quote(q)
            ), None)
            if quote:
                pick["market_line"] = quoted_line(quote)
                pick["market_source"] = quote["source_url"]
                pick["market_retrieved_at"] = quote["retrieved_at"]
                retained.append(pick)
                continue
            if point is None or not any(abs(point - quote_total) < 0.001 for quote_total in totals):
                gaps.append(
                    f"Removed game total {pick.get('bet_description')}: no matching ESPN pickcenter total quote was supplied."
                )
                continue
            pick["market_line"] = f"ESPN pickcenter total {point:g} (timestamped quote)"
            retained.append(pick)
            continue

        if re.search(r"\b(?:1st|first)[- ]?(?:half|quarter|qtr)|\b(?:1h|1q)\b", normalized):
            pick["market_line"] = "NOT VERIFIED — PERIOD MARKET QUOTE UNAVAILABLE"
            pick["data_quality"] = "Limited"
            try:
                pick["confidence"] = min(int(pick.get("confidence", 5)), 5)
            except (TypeError, ValueError):
                pick["confidence"] = 5
            risk = str(pick.get("risk_factors") or "").strip()
            if "period market" not in risk.casefold():
                pick["risk_factors"] = (
                    "No verified 1Q/1H sportsbook quote"
                    if not risk else risk + "; no verified 1Q/1H sportsbook quote"
                )
            retained.append(pick)
            gaps.append(
                f"Retained {pick.get('bet_description')} in game-level bets only as a Limited model idea; no 1Q/1H sportsbook quote was supplied."
            )
            continue

        team_key = _team_key(str(pick.get("player_or_team") or ""))
        if "moneyline" in normalized or re.search(r"\b(?:to win|ml)\b", normalized):
            quote = next((
                q for q in sportsbook_quotes
                if isinstance(q, dict) and q.get("market_key") == "h2h"
                and _team_key(str(q.get("player") or "")) == team_key
                and valid_quote(q)
            ), None)
            if quote:
                pick["market_line"] = quoted_line(quote)
                pick["market_source"] = quote["source_url"]
                pick["market_retrieved_at"] = quote["retrieved_at"]
                retained.append(pick)
            else:
                gaps.append(
                    f"Removed unverified game moneyline {pick.get('bet_description')}: no matching sportsbook quote was supplied."
                )
            continue

        if "spread" in normalized or re.search(r"[+-]\s*\d+(?:\.\d+)?", normalized):
            pick_line_text = " ".join(str(pick.get(field) or "") for field in (
                "bet_description", "play_threshold"
            ))
            line_value_match = re.search(r"([+-]\d+(?:\.\d+)?)", pick_line_text)
            if line_value_match and team_key in {
                _team_key(team_names[0]), _team_key(team_names[1])
            }:
                point = float(line_value_match.group(1))
                quote = next((
                    q for q in sportsbook_quotes
                    if isinstance(q, dict) and q.get("market_key") == "spreads"
                    and _team_key(str(q.get("player") or "")) == team_key
                    and same_point(q.get("point"), point) and valid_quote(q)
                ), None)
                if quote:
                    pick["market_line"] = quoted_line(quote)
                    pick["market_source"] = quote["source_url"]
                    pick["market_retrieved_at"] = quote["retrieved_at"]
                    retained.append(pick)
                    continue
            if scoreboard_spread is None or not scoreboard_team or team_key not in {
                _team_key(team_names[0]), _team_key(team_names[1])
            }:
                gaps.append(f"Removed unverified game spread {pick.get('bet_description')}: scoreboard spread could not be matched.")
                continue
            expected = scoreboard_spread if team_key == scoreboard_team else -scoreboard_spread
            if not line_value_match or (
                abs(abs(float(line_value_match.group(1))) - abs(expected)) > 0.001
                or float(line_value_match.group(1)) * expected < 0
            ):
                gaps.append(f"Removed game spread {pick.get('bet_description')}: threshold conflicts with ESPN scoreboard spread.")
                continue
            pick["market_line"] = scoreboard_line + " (ESPN scoreboard)"
            retained.append(pick)
            continue

        gaps.append(
            f"Removed game-level pick {pick.get('bet_description')}: no independently verified matching market was supplied."
        )
    data["picks"] = retained
    return gaps


def _filter_partial_period_game_picks(data: dict[str, Any]) -> list[str]:
    """Remove quarter/half game markets before quote matching can normalize their labels."""
    retained = []
    gaps = []
    for pick in data.get("picks", []):
        if not isinstance(pick, dict) or pick.get("market_type") != "Game Prop":
            retained.append(pick)
            continue
        if _has_partial_period_qualifier(pick):
            gaps.append(
                f"Removed partial-game recommendation {pick.get('bet_description')}: free tier supports full-game markets only."
            )
            continue
        retained.append(pick)
    data["picks"] = retained
    return gaps


def _filter_free_tier_game_picks(data: dict[str, Any]) -> list[str]:
    """Keep at most one full-game recommendation; reject partial-game markets."""
    gaps = _filter_partial_period_game_picks(data)
    retained = []
    game_pick_kept = False
    for pick in data.get("picks", []):
        if not isinstance(pick, dict) or pick.get("market_type") != "Game Prop":
            retained.append(pick)
            continue
        if game_pick_kept:
            gaps.append(
                f"Removed additional game-level recommendation {pick.get('bet_description')}: free tier allows one full-game recommendation per matchup."
            )
            continue
        retained.append(pick)
        game_pick_kept = True
    data["picks"] = retained[:5]
    return gaps


def _remove_contradictory_period_game_picks(
    data: dict[str, Any],
    team_names: tuple[str, str],
) -> list[str]:
    """Keep one consistent spread side across full-game and period game picks."""
    picks = data.get("picks", [])

    def spread_side(item: dict[str, Any]) -> bool:
        text = " ".join(str(item.get(field) or "") for field in (
            "bet_description", "play_threshold"
        )).casefold()
        if "moneyline" in text or re.search(r"\bml\b", text):
            return False
        return "spread" in text or bool(re.search(r"[+-]\s*\d+(?:\.\d+)?", text))

    def is_period(item: dict[str, Any]) -> bool:
        text = " ".join(str(item.get(field) or "") for field in (
            "bet_description", "play_threshold"
        )).casefold()
        return bool(re.search(r"\b(?:1st|first)[- ]?(?:half|quarter|qtr)|\b(?:1h|1q)\b", text))

    spread_picks = [
        item for item in picks
        if item.get("market_type") == "Game Prop" and spread_side(item)
        and _team_key(str(item.get("player_or_team") or "")) in {
            _team_key(team_names[0]), _team_key(team_names[1])
        }
    ]
    if not spread_picks:
        return []
    full_game_picks = [item for item in spread_picks if not is_period(item)]
    anchors = full_game_picks or spread_picks
    anchor = max(
        anchors,
        key=lambda item: (
            int(item.get("confidence", 0) or 0),
            float(item.get("estimated_hit_probability", 0) or 0),
        ),
    )
    anchor_team = _team_key(str(anchor.get("player_or_team") or ""))
    gaps = []
    retained = []
    for item in picks:
        is_spread = item.get("market_type") == "Game Prop" and spread_side(item)
        team_key = _team_key(str(item.get("player_or_team") or ""))
        if is_spread and team_key in {
            _team_key(team_names[0]), _team_key(team_names[1])
        } and team_key != anchor_team:
            gaps.append(
                f"Removed contradictory spread {item.get('bet_description')}: it backs the opposite team from the highest-confidence retained spread side."
            )
            continue
        retained.append(item)
    data["picks"] = retained
    return gaps



def _deduplicate_correlated_game_picks(
    picks: list[dict[str, Any]],
    team_names: tuple[str, str],
) -> tuple[list[dict[str, Any]], bool]:
    """Keep only one same-team game pick when moneyline and spread overlap."""
    retained = list(picks)
    removed_any = False

    def team_key(value: str) -> str | None:
        normalized = _normalize_name(value)
        for team in team_names:
            team_normalized = _normalize_name(team)
            if normalized and (normalized in team_normalized or team_normalized in normalized):
                return team_normalized
        return None

    def market_kind(pick: dict[str, Any]) -> str | None:
        text = " ".join(str(pick.get(field, "")) for field in (
            "bet_description", "market_line", "play_threshold"
        )).casefold()
        if re.search(r"money\s*line|\bml\b", text):
            return "moneyline"
        if re.search(r"\bspread\b|[+-]\s*\d+(?:\.\d+)?", text):
            return "spread"
        return None

    for team in team_names:
        candidates = [
            pick for pick in retained
            if pick.get("market_type") == "Game Prop"
            and team_key(str(pick.get("player_or_team", ""))) == _normalize_name(team)
            and market_kind(pick) in {"moneyline", "spread"}
        ]
        kinds = {market_kind(pick) for pick in candidates}
        if {"moneyline", "spread"}.issubset(kinds):
            # Confidence reflects evidence reliability. If tied, keep the higher
            # probability option; never list both overlapping outcomes as separate edges.
            winner = max(
                candidates,
                key=lambda pick: (
                    int(pick.get("confidence", 0)),
                    float(pick.get("estimated_hit_probability", 0)),
                    {"Strong": 3, "Moderate": 2, "Limited": 1}.get(pick.get("data_quality"), 0),
                ),
            )
            retained = [
                pick for pick in retained
                if pick not in candidates or pick is winner
            ]
            removed_any = True

    retained.sort(key=lambda pick: (
        int(pick.get("rank", 999)),
        -int(pick.get("confidence", 0)),
        -float(pick.get("estimated_hit_probability", 0)),
    ))
    for rank, pick in enumerate(retained, 1):
        pick["rank"] = rank
    return retained, removed_any


def _underdog_format_instruction(
    expected_underdog: str | None,
    expected_spread: float | None,
) -> str:
    """Give the model a concrete, matchup-specific underdog JSON shape."""
    if not expected_underdog or expected_spread is None:
        return (
            "\nUNDERDOG FORMAT: If a numeric ESPN spread is available in the supplied "
            "line, return one underdog assessment; otherwise use an empty array.\n"
        )
    spread = f"+{expected_spread:g}"
    template = (
        '[{"underdog":"' + expected_underdog + '","spread":"' + spread
        + '","cover_probability":NUMBER,"upset_probability":NUMBER,'
        + '"recommendation":"Monitor","rationale":"SHORT EVIDENCE-BASED REASON",'
        + '"risk_factors":"SHORT RISK","evidence_quality":"Moderate"}]'
    )
    return (
        "\nUNDERDOG JSON: "
        + template
        + " Use evidence-based numeric probabilities (0-100); upset must not exceed cover. "
        "do not copy example values. "
        "\n"
    )


def _prioritize_data_gaps(gaps: list[str], limit: int = 4) -> list[str]:
    """Deduplicate and keep the most actionable quality warnings within the schema limit."""
    unique = list(dict.fromkeys(str(gap) for gap in gaps if str(gap).strip()))
    unique.sort(key=lambda gap: (
        0 if "quality shortfall" in gap.casefold() else
        1 if any(term in gap.casefold() for term in (
            "removed", "unverified", "injury", "availability", "market",
        )) else 2,
        gap.casefold(),
    ))
    return unique[:max(0, int(limit))]


def _merge_provider_analyses(
    provider_results: list[tuple[dict[str, Any], str]],
    verified_quotes: list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    """Merge independent model opinions, rewarding agreement on the same exact market."""
    if not provider_results:
        raise RuntimeError("No AI provider returned a usable analysis.")

    def quote_for_pick(pick: dict[str, Any]) -> dict[str, Any] | None:
        if pick.get("market_type") != "Player Prop":
            return None
        return _best_matching_quote(pick, verified_quotes)

    verified_counts = {
        name: sum(1 for pick in result.get("picks", []) if quote_for_pick(pick))
        for result, name in provider_results
    }
    primary_result, primary_name = max(
        provider_results,
        key=lambda pair: (
            verified_counts.get(pair[1], 0),
            len(pair[0].get("picks", [])),
            sum(int(p.get("confidence", 0) or 0) for p in pair[0].get("picks", [])),
        ),
    )

    def median(values: list[float]) -> float:
        ordered = sorted(values)
        if not ordered:
            return 0.0
        middle = len(ordered) // 2
        return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2

    def merge_recommendations(field: str, limit: int, prefer_verified: bool = False) -> list[dict[str, Any]]:
        groups: dict[tuple[Any, ...], list[tuple[dict[str, Any], str, dict[str, Any] | None]]] = {}
        for result, provider_name in provider_results:
            for raw in result.get(field, []) or []:
                if not isinstance(raw, dict):
                    continue
                pick = dict(raw)
                quote = quote_for_pick(pick) if prefer_verified else None
                if quote:
                    key = (
                        "verified", _normalize_name(str(quote.get("player") or "")),
                        str(quote.get("market_key") or ""), str(quote.get("side") or "").casefold(),
                        str(quote.get("point") if quote.get("point") is not None else ""),
                    )
                else:
                    key = (
                        str(pick.get("market_type") or ""),
                        _normalize_name(str(pick.get("player_or_team") or "")),
                        _normalize_name(str(pick.get("bet_description") or "")),
                        _normalize_name(str(pick.get("play_threshold") or "")),
                    )
                groups.setdefault(key, []).append((pick, provider_name, quote))

        merged = []
        for entries in groups.values():
            entries.sort(
                key=lambda entry: (
                    int(entry[0].get("confidence", 0) or 0),
                    float(entry[0].get("estimated_hit_probability", 0) or 0),
                ),
                reverse=True,
            )
            item = dict(entries[0][0])
            probabilities = [
                float(entry[0].get("estimated_hit_probability", 0) or 0)
                for entry in entries
            ]
            confidences = [
                float(entry[0].get("confidence", 0) or 0)
                for entry in entries
            ]
            item["estimated_hit_probability"] = round(median(probabilities), 1)
            item["confidence"] = max(1, min(10, round(median(confidences))))
            providers = list(dict.fromkeys(entry[1] for entry in entries))
            item["model_votes"] = len(providers)
            item["model_providers"] = providers
            item["model_consensus"] = f"{len(providers)}/{len(provider_results)}"
            rationale = str(item.get("statistical_rationale") or "").strip()
            item["statistical_rationale"] = (
                rationale + f" Model agreement: {len(providers)}/{len(provider_results)}."
            ).strip()
            risks = list(dict.fromkeys(
                str(entry[0].get("risk_factors") or "").strip()
                for entry in entries if str(entry[0].get("risk_factors") or "").strip()
            ))
            if len(risks) > 1:
                item["risk_factors"] = " | ".join(risks[:2])
            quote = next((entry[2] for entry in entries if entry[2]), None)
            if quote:
                item["market_line"] = (
                    f"{quote['line']} ({quote['price']}) — {quote['sportsbook']}"
                )
                item["market_source"] = quote["source_url"]
                item["market_retrieved_at"] = quote["retrieved_at"]
                item["_verified_quote"] = True
            else:
                item["_verified_quote"] = False
            merged.append(item)

        merged.sort(key=lambda item: (
            bool(item.get("_verified_quote")) if prefer_verified else False,
            int(item.get("model_votes", 0)),
            int(item.get("confidence", 0)),
            float(item.get("estimated_hit_probability", 0)),
        ), reverse=True)
        for item in merged:
            item.pop("_verified_quote", None)
        return merged[:limit]

    data = dict(primary_result)
    # Preserve all eligible candidates, with exact verified player props ranked first.
    # Keep alternatives from every provider until the independent injury and
    # usage filters have run. Capping here can strand the final list at four
    # when a top-ranked candidate is later ruled unavailable.
    data["picks"] = merge_recommendations("picks", 15, prefer_verified=True)
    data["sneaky_props"] = merge_recommendations("sneaky_props", 8, prefer_verified=True)

    scorer_groups: dict[tuple[str, str], list[tuple[dict[str, Any], str]]] = {}
    for result, provider_name in provider_results:
        for scorer in result.get("touchdown_scorers", []) or []:
            if isinstance(scorer, dict):
                key = (
                    _normalize_name(str(scorer.get("player") or "")),
                    _team_key(str(scorer.get("team") or "")),
                )
                scorer_groups.setdefault(key, []).append((dict(scorer), provider_name))
    scorers = []
    for entries in scorer_groups.values():
        entries.sort(key=lambda entry: int(entry[0].get("confidence", 0) or 0), reverse=True)
        scorer = dict(entries[0][0])
        scorer["estimated_td_probability"] = round(median([
            float(entry[0].get("estimated_td_probability", 0) or 0)
            for entry in entries
        ]), 1)
        scorer["confidence"] = max(1, min(10, round(median([
            float(entry[0].get("confidence", 0) or 0) for entry in entries
        ]))))
        scorer["model_votes"] = len({entry[1] for entry in entries})
        scorer["model_consensus"] = f"{scorer['model_votes']}/{len(provider_results)}"
        scorer["rationale"] = (
            str(scorer.get("rationale") or "").strip()
            + f" Model agreement: {scorer['model_consensus']}."
        ).strip()
        scorers.append(scorer)
    scorers.sort(key=lambda item: (
        int(item.get("model_votes", 0)), int(item.get("confidence", 0)),
        float(item.get("estimated_td_probability", 0)),
    ), reverse=True)
    data["touchdown_scorers"] = scorers[:5]

    impacts = []
    seen_impacts = set()
    gaps = []
    for result, _provider_name in provider_results:
        for impact in result.get("injury_impact", []) or []:
            if not isinstance(impact, dict):
                continue
            key = (
                _normalize_name(str(impact.get("injured_player") or "")),
                _normalize_name(str(impact.get("affected_player") or "")),
                str(impact.get("impact_type") or ""),
            )
            if key not in seen_impacts:
                seen_impacts.add(key)
                impacts.append(dict(impact))
        for gap in result.get("data_gaps", []) or []:
            if gap and str(gap) not in gaps:
                gaps.append(str(gap))
    data["injury_impact"] = impacts[:5]
    data["data_gaps"] = _prioritize_data_gaps(gaps, 4)
    data["ensemble_provider_names"] = [name for _result, name in provider_results]
    data["ensemble_primary_provider"] = primary_name
    return data, primary_name


def _analyze_research_only(game: dict[str, Any], research: dict[str, Any]) -> dict[str, Any]:
    """Build independent output first, then validate optional AI matchup discoveries."""
    college = game.get("sport") == "college"
    target = 5
    teams = (str(game["Away Team"]), str(game["Home Team"]))
    original = str(research.get("research_text") or "")
    usage = _research_player_usage(original)
    averages = _build_player_research_summary(usage, research.get("selected_player_candidates", {}))
    rows = evidence_rows(research, usage, teams)
    # Same-opponent observations already present in the sourced game logs
    # add matchup-specific evidence without a new data request.
    for row in rows:
        opponent = teams[1] if row["team"] == teams[0] else teams[0]
        row["prior_matchup"] = [g for g in usage.get(_normalize_name(row["player"]), {}).get("recent", [])
                                if isinstance(g, dict) and _normalize_name(str(g.get("opponent") or "")) == _normalize_name(opponent)]
        row["opponent"] = opponent
    weather = game_weather_context(game, research)
    stats = build_statistical_game_analysis(game, {**research, "verified_sportsbook_game_markets": []})
    provided = {"picks": historical_picks(rows, [], target=len(rows)),
                "touchdown_scorers": historical_touchdown_candidates(rows)}
    injury_gaps = _apply_independent_injury_statuses(provided, research.get("injury_statuses", []))
    prop_gaps = _filter_player_props_by_usage(provided, usage)
    prop_pool = provided["picks"]
    td_pool = provided["touchdown_scorers"]
    rest_context = research.get("starter_rest_context") or []
    def annotate_rest(item):
        player = item.get("player") or item.get("player_or_team")
        reports = [r for r in rest_reports(rest_context, item["team"], player) if r["level"] == "workload_risk"]
        if reports:
            item["rest_risk"] = True
            item["rest_sources"] = [r["url"] for r in reports]
            if "starter-rest/workload risk" not in str(item.get("risk_factors", "")).casefold():
                item["risk_factors"] = "Starter-rest/workload risk: " + " ".join(r["text"] for r in reports) + ". " + str(item.get("risk_factors", ""))
        return item
    for item in prop_pool + td_pool:
        annotate_rest(item)
    # Prefer less weather-sensitive research ideas in confirmed severe outdoor
    # conditions; do not reverse a side or manufacture a numeric adjustment.
    def weather_sensitive(pick):
        return (weather.get("adverse") and pick.get("side") == "Over" and
                pick.get("market_key") in {"player_pass_yds", "player_pass_completions",
                                          "player_reception_yds", "player_receptions"})
    prop_pool.sort(key=lambda pick: (bool(pick.get("rest_risk")), bool(weather_sensitive(pick)),
                                   pick.get("availability") == "Questionable", not pick.get("direction_mean_agrees", True)))
    for item in prop_pool + td_pool:
        risk = prop_weather_risk(weather, item.get("market_key", ""), item.get("side", ""))
        if risk:
            item["risk_factors"] += " " + risk

    scoring = []
    for team in stats["teams"]:
        bits = []
        for key, label in (("season_points_for_per_game", "season PPG"),
                           ("season_points_allowed_per_game", "season PA/G"),
                           ("last5_points_for_per_game", "last-five PPG"),
                           ("last5_points_allowed_per_game", "last-five PA/G")):
            value = team.get(key)
            if value is not None:
                bits.append(f"{value:.1f} {label}")
        if bits:
            scoring.append(f"{team['team']}: " + ", ".join(bits) + ".")
    leaders = []
    for team in teams:
        team_pick = next((p for p in prop_pool if p["team"] == team), None)
        if team_pick:
            leaders.append(f"{team_pick['player_or_team']} — {team_pick['average_per_game']}.")
        else:
            leaders.append(f"{team}: no eligible sourced player-prop record.")
    away, home = stats["projected_away_points"], stats["projected_home_points"]
    summary = f"{teams[0]} at {teams[1]}. " + " ".join(scoring)
    if away is not None and home is not None:
        summary += f" Historical scoring baseline: {teams[0]} {away:g}, {teams[1]} {home:g} (not a predicted result)."
    else:
        summary += " Team scoring data incomplete; no complete score projection."
    summary += " Player usage: " + " ".join(leaders)
    if away is None or home is None:
        script = "Game script uncertain; evaluate observed player workload without assuming a lead or deficit."
    elif abs(away - home) >= 4:
        leader, trailer = teams if away > home else teams[::-1]
        script = f"If the scoring baseline holds, {leader} may play with a lead while {trailer} may need more passing volume. Actual game script can differ."
    else:
        script = "The historical scoring baseline is relatively close; neutral-script workload may remain important for both teams."
    if weather.get("adverse"):
        script += " Adverse outdoor weather adds uncertainty to passing, receiving and scoring; see the weather section."
    elif weather.get("exposure") in {"open_sides", "retractable_unknown"}:
        script += " Weather influence depends on actual field/roof exposure."

    def validate_prop(item):
        candidate = {"picks": [item], "touchdown_scorers": []}
        _apply_independent_injury_statuses(candidate, research.get("injury_statuses", []))
        _filter_player_props_by_usage(candidate, usage)
        return bool(candidate["picks"])

    instructions, prompt, offered, facts = prepare_prompt(
        rows, prop_pool, td_pool, research, teams, stats, weather, validate_prop)
    provider_results, failures, configured = [], [], []
    if offered and research.get("ai_enabled", True):
        try:
            provider_results, failures, configured = generate_json_ensemble(
                instructions, prompt, allow_key_prompt=False, compact_research=True,
                prompt_factory=lambda _provider: (instructions, prompt),
            )
        except RuntimeError as exc:
            failures = [str(exc)]

    picks, scorers, comparison = reconcile(
        provider_results, offered, facts, prop_pool, td_pool, research, weather, validate_prop)
    for item in picks + scorers:
        annotate_rest(item)
    # Save the same deterministic baseline used for comparison, before the
    # model made any selection. This does not require a separate API run.
    baseline_picks, baseline_scorers, _ = reconcile(
        [], offered, facts, prop_pool, td_pool, research, weather, validate_prop)
    comparison["td_prop_player_overlap"] = len({_normalize_name(p["player_or_team"]) for p in picks} &
                                               {_normalize_name(p["player"]) for p in scorers})
    comparison["td_zero_recent_selected"] = sum(not p["historical_hits"] for p in scorers)
    if rest_context:
        script += " Late-season playoff/starter-rest context reviewed; reported workload changes can invalidate a normal game script."
    gaps = ["RESEARCH-ONLY MODE: sportsbook odds not requested; historical observations are not predicted probabilities or live lines."]
    if len(picks) < target or len(scorers) < 3:
        gaps.append(f"QUALITY SHORTFALL: {len(picks)}/{target} research props; {len(scorers)}/3 TD candidates. "
                    f"Eligible distinct sourced players: {sum(bool(row['markets']) for row in rows)} prop, {len(td_pool)} TD. No unsupported suggestions substituted.")
    if college:
        gaps.append("College availability and opt-outs are not fully confirmed by roster status; verify game-day reports. Receiving workload uses actual receptions when targets are unavailable.")
        if research.get("college_data_gaps"):
            gaps.append("Some college sources were unavailable: " + "; ".join(research["college_data_gaps"][:3]) + ". See source list and recheck availability.")
        summary = (str(game.get("bowl") or "College football") + ". " + ("Neutral-site game. " if game.get("neutral_site") else "") + summary)
    if failures:
        gaps.append("Optional AI matchup discovery unavailable or partially failed; independent evidence retained.")
    if weather["status"] not in {"forecast", "indoor"}:
        gaps.append("Kickoff weather/exposure not verified; see weather section.")
    # Preserve material independent injury designations rather than inventing a
    # beneficiary or a numerical workload effect without evidence.
    contingent_impacts = add_availability_contingencies(picks, scorers, rows, td_pool, validate_prop, weather)
    impacts = contingent_impacts[:5]
    contingent_names = {_normalize_name(impact["injured_player"]) for impact in contingent_impacts}
    for report in research.get("injury_statuses", []):
        if len(impacts) >= 5:
            break
        player = str(report.get("player") or "")
        if _normalize_name(player) in contingent_names:
            continue
        status = str(report.get("status") or "")
        evidence = usage.get(_normalize_name(player), {})
        position = evidence.get("position") or report.get("position")
        if position not in {"QB", "RB", "WR", "TE", "DE", "DT", "LB", "CB", "S"}:
            continue
        if not (_is_unavailable_status(status) or "questionable" in status.casefold()):
            continue
        if not evidence.get("games_available"):
            continue
        team = report.get("team") or next((t for t in teams if any(
            _normalize_name(str(c.get("name") or "")) == _normalize_name(player)
            for c in research.get("selected_player_candidates", {}).get(t, [])
        )), "")
        if team not in teams:
            continue
        impacts.append({"impact_type": "Injury designation", "injured_player": player,
                        "team": team, "availability": status,
                        "affected_player": "Role impact not quantified", "affected_team": team,
                        "impact_direction": "Availability risk", "statistical_effect": "No replacement workload assumed",
                        "prop_market": "Research only", "evidence": "Independent ESPN injury designation",
                        "confidence": 6, "conditions": "Recheck final game-day status."})
        if len(impacts) == 5:
            break
    if college:
        # Reconciliation and contingency validation can refresh availability
        # designations. Label unconfirmed college status after those checks.
        for item in picks + scorers + baseline_picks + baseline_scorers:
            if item.get("availability") == "No injury designation found":
                item["availability"] = "College game-day status unconfirmed"
                item["availability_evidence"] = "ESPN college roster and documented usage; recheck official game-day availability."
    used = [name for _, name in provider_results]
    return {
        "summary": summary, "game_script": script, "picks": [], "touchdown_scorers": [],
        "research_based_picks": picks, "research_based_touchdown_scorers": scorers,
        "injury_impact": impacts, "data_gaps": _prioritize_data_gaps(gaps + injury_gaps + prop_gaps, 5),
        "analysis_quality_status": "RESEARCH_ONLY", "analysis_version": 34,
        "starter_rest_context": rest_context,
        "research_baseline_picks": baseline_picks, "research_baseline_touchdown_scorers": baseline_scorers,
        "research_availability_contingencies": sum(bool(p.get("availability_contingency")) for p in picks + scorers),
        "research_ai_comparison": comparison,
        "research_fallback_count": sum(p["research_origin"] == "historical_fallback" for p in picks),
        "research_td_fallback_count": sum(p["research_origin"] == "historical_fallback" for p in scorers),
        "research_eligible_players": len(prop_pool), "research_eligible_td_players": len(td_pool),
        "player_research_summary": averages, "researched_player_evidence": usage,
        "selected_player_candidates": research.get("selected_player_candidates", {}),
        "team_statistics": research.get("team_statistics", {}),
        "roster_quarterbacks_by_team": research.get("roster_quarterbacks_by_team", {}),
        "confirmed_starting_qbs": research.get("confirmed_starting_qbs", {}),
        "statistical_game_analysis": stats, "game_weather": weather,
        "sources": list(research.get("sources", [])) + weather.get("sources", []),
        "independent_research": original, "odds_api_status": research.get("odds_api_status", "disabled"),
        "odds_api_usage": research.get("odds_api_usage", {}),
        "ai_provider": " + ".join(used) if used else "Historical research only",
        "ai_providers_used": used, "ai_providers_configured": configured,
        "ai_provider_failures": failures, "ai_provider_consensus": len(used),
        "research_mode": "research_only_no_sportsbook_odds",
        "research_truncated_for_prompt": False, "research_compacted_for_prompt": True,
        "research_prompt_characters": len(prompt) if offered and research.get("ai_enabled", True) else 0,
    }


def analyze_game(game: dict[str, Any], research: dict[str, Any] | None = None) -> dict[str, Any]:
    """Collect independent evidence, query every configured AI provider, and reconcile their picks."""
    research = research or collect_game_research(game)
    incentive_context = (research.get("contract_incentive_context") or {}) if incentive_week(game) else {}
    if incentive_context:
        incentive_usage = _research_player_usage(research.get("research_text",""))
        incentive_rows = evidence_rows(research,incentive_usage,(game["Away Team"],game["Home Team"]))
        incentive_context = assess_context(incentive_context,incentive_rows,incentive_usage)
        research = {**research,"contract_incentive_context":incentive_context}
    if research.get("odds_api_enabled") is False:
        return annotate_selections(_analyze_research_only(game, research),incentive_context)
    if game.get("sport") == "college":
        eligible = evidence_rows(research, _research_player_usage(research.get("research_text", "")),
                                 (game["Away Team"], game["Home Team"]))
        by_player = {_normalize_name(row["player"]): row for row in eligible}
        quotes = [q for q in research.get("verified_player_prop_markets", [])
                  if isinstance(q, dict)
                  and (row := by_player.get(_normalize_name(str(q.get("player") or ""))))
                  and (q.get("market_key") in row["markets"] or
                       q.get("market_key") == "player_anytime_td" and row.get("td"))]
        research = {**research, "verified_player_prop_markets": quotes}
        if not quotes:
            data = _analyze_research_only(game, {**research, "ai_enabled": False})
            data["data_gaps"] = ["Odds API was enabled, but no eligible college player quotes were returned; separate historical ideas are unverified."] + [gap for gap in data["data_gaps"] if not gap.startswith("RESEARCH-ONLY MODE: sportsbook odds not requested")]
            for item in data["research_based_picks"] + data["research_based_touchdown_scorers"]:
                item["market_line"] = "NOT VERIFIED — no eligible sportsbook quote received"
            data["odds_api_status"] = research.get("odds_api_status", "No eligible quotes")
            return data
    college = game.get("sport") == "college"
    target = 5
    base = Path(__file__).resolve().parent / "agents"
    instructions = (
        (base / "NFL_MATCHUP_ANALYST.md").read_text(encoding="utf-8")
        + "\n\nQUALITY REVIEW CHECKLIST\n"
        + (base / "PROBABILITY_REVIEW.md").read_text(encoding="utf-8")
        + "\n\nREQUIRED JSON OUTPUT SCHEMA (follow every required field and type exactly):\n"
        + json.dumps(ANALYSIS_SCHEMA, ensure_ascii=False, separators=(",", ":"))
    )
    if college:
        instructions = ("College football matchup analyst. Use current NCAA roster and completed game evidence only. "
                        "Never assume NFL teams or injury practices. Only select independently supplied exact sportsbook quotes; "
                        "do not invent odds, probabilities or player roles. Availability/opt-outs require game-day verification. "
                        "Return the following JSON schema: " + json.dumps(ANALYSIS_SCHEMA, separators=(",", ":")))
    matchup = f"{game['Away Team']} at {game['Home Team']}"
    team_names = (str(game["Away Team"]), str(game["Home Team"]))
    original_research = research.get("research_text", "No independent research was available.")
    # Compute and feed the same per-game averages that will be displayed in the
    # workbook, so they are part of prop selection rather than post-hoc decoration.
    player_usage = _research_player_usage(original_research)
    player_research_summary = _build_player_research_summary(
        player_usage, research.get("selected_player_candidates", {})
    )
    if player_research_summary:
        original_research += (
            "\n\nSELECTED PLAYER PER-GAME AVERAGES (season / last three games): "
            + json.dumps(player_research_summary, ensure_ascii=False, separators=(",", ":"))
        )

    user_prefix = (
        f"Analyze this upcoming {'college football' if college else 'NFL'} matchup: {matchup}. Kickoff: {game.get('Game Date (ET)', 'Not supplied')}. "
        f"ESPN line: {game.get('Betting Line', 'Unavailable')}. "
        f"Status: {game.get('Game Status', 'Not supplied')}.\n"
        "Use supplied research only; never invent stats, injuries, markets, prices, sources or dates. "
        "Do not state NFL-wide rankings (for example No. 1 pass defense) unless the supplied "
        "independent research explicitly contains that exact ranking; matchup team stats and recent "
        "splits cannot establish a league-wide rank. Omit unsupported ranking claims. "
        "Return JSON only with summary, game_script, picks, touchdown_scorers, "
        "injury_impact and data_gaps. Include all schema fields. All probability values "
        "must use percentage points from 0 to 100 (for example, 60 means 60%, not 0.60). "
        f"Only these teams: {team_names[0]} and {team_names[1]}. " +
        "Target five ranked PLAYER PROPS when at least five exact, defensible, eligible quotes are supported; " +
        "if the supplied verified markets or independent usage/availability evidence support fewer, return only that supported subset and disclose the shortfall. "
        "Evaluate the full quoted candidate pool before ranking. "
        "Every returned pick must match an exact supplied Odds API player, market, side, point, price and sportsbook quote. "
        "Do not return game-level bets, moneylines, spreads, totals, model-only leans, or unverified props in this section. "
        "Return three anytime-touchdown candidates when three verified and eligible scorers are supported; "
        "if fewer qualify, return only those supported and disclose the shortfall. Select only players whose exact names "
        "also appear in a supplied verified player_anytime_td YES quote. Do not use a TD probability "
        "as a substitute for a sportsbook market. Never invent statistics, lines, prices or sources. "
        "For Over/Under props, begin bet_description with the exact side and numeric line "
        "(for example, 'Over 50.5 rushing yards'); do not paraphrase or round the point. "
        "If no quoted prop has a defensible edge, say so explicitly; never invent or approximate "
        "a sportsbook line. Review the researched starters, usage leaders and named injury "
        "beneficiaries. Compare each exact threshold with season and last-three-game averages, "
        "opportunity volume and opponent matchup. Do not produce any game-level recommendation, "
        "moneyline, spread, total, or team-total pick. A separate deterministic statistical module "
        "calculates game-level spread and total comparisons after AI analysis. "
        "Do not add a separate underdog or upset assessment. "
        "TDs require the player's own scoring role; passing TDs do not qualify a QB. "
        "Injury/news impacts: only material offensive absences, key defensive stars and verified "
        "role/QB news; investigate named replacements without assuming inherited production. "
        "Use 'Team unit' only for an elite defensive absence. Questionable players are conditional, "
        "confidence <=6, with explicit risk; Questionable TD risk_factors must start 'Questionable:'. "
        "Exclude doubtful, out and IR; missing status is not proof of active. Prioritize dated Adam "
        "Schefter ESPN reports. Return no more than five material injury/news impacts. "
        "summary <= 90 words; game_script <= 65; statistical_rationale <= 24 words; "
         "risk_factors <= 14 words; TD rationale <= 24 words, availability_evidence <= 20 words; "
        "return no more than five material injury/news impacts; keep each explanation concise; "
        "data_gaps <= 4 short items. No commentary outside JSON.\n"
    )

    if college:
        user_prefix = user_prefix.replace("NFL-wide", "college-wide").replace("Prioritize dated Adam Schefter ESPN reports.", "Prioritize dated college team and playoff availability reports.")
        user_prefix += " College neutral-site and postseason context matters. Use only current college team identities; do not apply NFL rankings or injury rules. No game-day availability presumed."

    if research.get("market_history_summary") or research.get("role_value_watch"):
        user_prefix += (" Compare the break-even implied by exact supplied live American prices with your evidence-based estimate; "
                        "highest TD likelihood is not automatically best value. Investigate emerging workload/role changes and exact prices for alternatives. "
                        "Historical observations and saved prices are not fresh quotes or calibrated predictions; never assert positive EV from small samples. "
                        "The compact watch data below is conditional: " +
                        json.dumps([{"player":r["player"],"market":r["market"],"role":r["role"],"news":r["news"][:120]}
                                    for r in research.get("role_value_watch",[])[:4]],separators=(",",":")) +
                        " Saved history, not live: " + json.dumps(research.get("market_history_summary",[])[:3],separators=(",",":")))
    if incentive_context.get("reports"):
        user_prefix += ("\nContract incentive review: consider only matching current-team eligible exact markets, not first/period TDs. "
                        "A reported milestone does not justify a probability increase or a worse line after the milestone. "
                        "Treat reports as unconfirmed and verify availability and recent usage. Review data only: " +
                        json.dumps(compact_reports(incentive_context),ensure_ascii=False,separators=(",",":")))
    prompt_metadata: dict[str, tuple[bool, bool, int]] = {}

    def prompts_for_provider(provider_name: str) -> tuple[str, str]:
        if provider_name == "groq":
            # Leave 500 TPM tokens as a safety margin for estimation variance.
            # Keep total prompt + completion demand below the 8k TPM ceiling
            # with a larger safety margin for other requests in the rolling window.
            output_tokens = max(
                256, min(int(os.environ.get("GROQ_MAX_COMPLETION_TOKENS", "1600")), 1600)
            )
            input_token_budget = max(1000, 6500 - output_tokens - 500)
            combined_budget = int(input_token_budget * 3.5)
        else:
            combined_budget = len(instructions) + len(user_prefix) + MAX_RESEARCH_PROMPT_CHARS
        research_budget = max(
            1000, combined_budget - len(instructions) - len(user_prefix) - 48
        )
        bounded, was_truncated = _bounded_research_text(original_research, research_budget)
        prompt_metadata[provider_name] = (
            was_truncated,
            len(bounded) < len(str(original_research or "")) and not was_truncated,
            len(bounded),
        )
        return (
            instructions,
            user_prefix + "\nINDEPENDENT RESEARCH AND SOURCE MATERIAL:\n" + bounded,
        )

    rosters = research.get("rosters")
    verified_quotes = research.get("verified_player_prop_markets", [])
    verified_quotes = verified_quotes if isinstance(verified_quotes, list) else []

    def prop_quote_key(quote: dict[str, Any]) -> tuple[str, str, str, str]:
        point = quote.get("point")
        try:
            point_key = f"{float(point):.4f}" if point not in (None, "") else str(quote.get("line") or "")
        except (TypeError, ValueError):
            point_key = str(quote.get("line") or "")
        return (
            _normalize_name(str(quote.get("player") or "")),
            str(quote.get("market_key") or ""),
            str(quote.get("side") or "").casefold(),
            point_key,
        )

    usable_prop_quotes = [
        quote for quote in verified_quotes
        if isinstance(quote, dict)
        and quote.get("market_key") not in {"player_anytime_td", "player_1st_td"}
        and quote.get("player") and quote.get("market_key")
        and quote.get("line") not in (None, "")
        and quote.get("price") not in (None, "")
        and quote.get("sportsbook") and quote.get("source_url")
        and quote.get("retrieved_at")
    ]
    available_prop_keys = {prop_quote_key(quote) for quote in usable_prop_quotes}
    available_td_names = {
        _normalize_name(str(quote.get("player") or ""))
        for quote in verified_quotes
        if isinstance(quote, dict)
        and quote.get("market_key") == "player_anytime_td"
        and str(quote.get("side") or quote.get("line") or "").strip().casefold() in {"yes", "over"}
        and quote.get("price") not in (None, "")
        and quote.get("sportsbook") and quote.get("source_url")
        and quote.get("retrieved_at")
    }
    require_verified_prop_quotes = bool(available_prop_keys)
    require_verified_td_quotes = bool(available_td_names)

    def validator(result: dict[str, Any]) -> None:
        _validate_analysis(
            result, rosters=rosters, team_names=team_names,
            require_exact_counts=False,
        )
        # Reject explicit unavailable selections before accepting a provider.
        # The post-merge gate still applies availability labels and confidence caps.
        unavailable_players = {
            _normalize_name(str(report.get("player") or ""))
            for report in (research.get("injury_statuses") or [])
            if isinstance(report, dict) and report.get("player")
            and _is_unavailable_status(str(report.get("status") or ""))
        }
        for collection, field in (("picks", "player_or_team"), ("touchdown_scorers", "player")):
            for item in result.get(collection, []):
                if _normalize_name(str(item.get(field) or "")) in unavailable_players:
                    raise RuntimeError(f"{item.get(field)} is independently reported unavailable; select an eligible alternative.")
        if require_verified_prop_quotes:
            matched_keys = []
            for pick in result.get("picks", []):
                if not isinstance(pick, dict) or pick.get("market_type") != "Player Prop":
                    raise RuntimeError("The player-prop section may contain only player props.")
                if _has_partial_period_qualifier(pick):
                    raise RuntimeError("Period-specific player props are unsupported; use full-game markets only.")
                quote = _best_matching_quote(pick, verified_quotes)
                if not quote:
                    raise RuntimeError(
                        f"Player prop {pick.get('player_or_team')} — {pick.get('bet_description')} "
                        "does not match an exact supplied sportsbook quote."
                    )
                matched_keys.append(prop_quote_key(quote))
            if len(set(matched_keys)) != len(matched_keys):
                raise RuntimeError("Player props must be distinct verified market selections.")
        if require_verified_td_quotes:
            scorer_names = [
                _normalize_name(str(scorer.get("player") or ""))
                for scorer in result.get("touchdown_scorers", [])
            ]
            if len(set(scorer_names)) != len(scorer_names) or any(
                name not in available_td_names for name in scorer_names
            ):
                raise RuntimeError(
                    "Every returned touchdown candidate must be distinct and have a supplied "
                    "verified anytime-TD YES quote."
                )
    provider_results, provider_failures, configured_provider_names = generate_json_ensemble(
        instructions, user_prefix, validator=validator, prompt_factory=prompts_for_provider,
    )
    data, primary_provider = _merge_provider_analyses(provider_results, verified_quotes)
    claim_gaps = _remove_unsupported_league_rank_claims(data, original_research)
    used_provider_names = [name for _result, name in provider_results]
    provider_name = (
        used_provider_names[0]
        if len(used_provider_names) == 1
        else "ensemble: " + " + ".join(used_provider_names) if used_provider_names else "Historical research only"
    )
    used_prompt_metadata = [
        prompt_metadata[name] for name in used_provider_names if name in prompt_metadata
    ]
    research_truncated = any(item[0] for item in used_prompt_metadata)
    research_compacted = any(item[1] for item in used_prompt_metadata)
    prompt_research_characters = max((item[2] for item in used_prompt_metadata), default=0)
    injury_gaps = _apply_independent_injury_statuses(
        data, research.get("injury_statuses", [])
    )
    period_prop_gaps = _filter_partial_period_player_props(data)
    prop_gaps = _filter_player_props_by_usage(data, player_usage)
    td_market_gaps = _verify_touchdown_scorers(data, research)
    if college:
        # Quote pool was restricted before provider selection to independently eligible scoring roles.
        td_gaps = []
    else:
        td_gaps = _filter_td_scorers_by_usage(data, player_usage)
    # Include independent RSS items as well as ESPN/Schefter headlines when
    # verifying a news-driven role change; the impact still must name a player
    # present in the supplied evidence and on the current roster.
    news_evidence_text = str(
        research.get("news_evidence_text") or research.get("research_text", "")
    )
    impact_gaps = _filter_injury_impacts(
        data, research.get("injury_statuses", []), research.get("rosters"),
        team_names, player_usage=player_usage, news_evidence_text=news_evidence_text
    )
    market_gaps = (
        _separate_unverified_player_props(data, research)
    )
    game_market_gaps = _filter_partial_period_game_picks(data)
    game_market_gaps.extend(_filter_game_level_picks(data, game, research, team_names))
    game_market_gaps.extend(_filter_free_tier_game_picks(data))
    contradiction_gaps = _remove_contradictory_period_game_picks(data, team_names)
    quality_gaps = (
        claim_gaps + injury_gaps + period_prop_gaps + prop_gaps + td_gaps + td_market_gaps + impact_gaps
        + market_gaps + game_market_gaps + contradiction_gaps
    )
    if quality_gaps:
        existing_gaps = data.setdefault("data_gaps", [])
        existing_gaps.extend(quality_gaps[:max(0, 4 - len(existing_gaps))])
    # Attach season/recent per-game evidence before research-only candidates are
    # moved into their separate workbook collections.
    attach_per_game_averages(data, player_usage, _expected_market_key)
    picks = [
        pick for pick in data.get("picks", [])
        if isinstance(pick, dict)
        and pick.get("market_type") == "Player Prop"
        and bool(pick.get("market_source"))
        and bool(pick.get("market_line"))
        and pick.get("market_quote_verified") is True
        and "NOT VERIFIED" not in str(pick.get("market_line") or "")
    ][:5]
    for rank, pick in enumerate(picks, 1):
        pick["rank"] = rank
    data["picks"] = picks
    verified_td_count = len(data.get("touchdown_scorers", []))
    if (len(picks) < target or verified_td_count < 3):
        data["analysis_quality_status"] = "DEGRADED"
        shortfall = (
            f"QUALITY SHORTFALL: {len(picks)}/{target} verified player props and "
            f"{verified_td_count}/3 verified anytime-TD props survived quote, availability and usage checks. "
            "No model-only or unverified recommendations were substituted."
        )
        data.setdefault("data_gaps", []).insert(0, shortfall)
        data["data_gaps"] = list(dict.fromkeys(data["data_gaps"]))[:4]
    else:
        data["analysis_quality_status"] = "COMPLETE"
    if len(picks) >= target and verified_td_count >= 3:
        data["analysis_quality_status"] = "COMPLETE"
        if len(used_provider_names) == 1:
            remember_verified_provider(used_provider_names[0])
    data["data_gaps"] = _prioritize_data_gaps(data.get("data_gaps", []), 4)
    data["player_research_summary"] = player_research_summary
    data["analysis_version"] = 27
    data["odds_api_status"] = research.get("odds_api_status", "not_configured")
    data["odds_api_usage"] = research.get("odds_api_usage", {})
    data["selected_player_candidates"] = research.get("selected_player_candidates", {})
    data["team_statistics"] = research.get("team_statistics", {})
    data["roster_quarterbacks_by_team"] = research.get("roster_quarterbacks_by_team", {})
    data["confirmed_starting_qbs"] = research.get("confirmed_starting_qbs", {})
    data["researched_player_evidence"] = player_usage
    data["sources"] = list(research.get("sources", []))
    data["independent_research"] = original_research
    data["ai_provider"] = provider_name
    data["ai_providers_used"] = used_provider_names
    data["ai_providers_configured"] = configured_provider_names
    data["ai_provider_failures"] = provider_failures
    data["ai_provider_consensus"] = len(used_provider_names)
    data["research_mode"] = "independent_espn_plus_ai"
    data["research_truncated_for_prompt"] = research_truncated
    data["research_compacted_for_prompt"] = research_compacted
    data["research_prompt_characters"] = prompt_research_characters
    if college:
        weather = game_weather_context(game, research)
        data["game_weather"] = weather
        data["sources"].extend(weather.get("sources", []))
        for item in data["picks"] + data["touchdown_scorers"]:
            if item.get("availability") == "No injury designation found":
                item["availability"] = "College game-day status unconfirmed"
                item["availability_evidence"] = "ESPN college roster and documented usage; recheck official game-day availability."
            risk = prop_weather_risk(weather, item.get("market_key", ""), item.get("side", ""))
            if risk:
                item["risk_factors"] = str(item.get("risk_factors") or "") + " " + risk
        data["data_gaps"] = _prioritize_data_gaps(data["data_gaps"] + ["College availability/opt-outs require game-day confirmation."], 5)
    data.pop("sneaky_props", None)
    data.pop("underdog_analysis", None)
    return annotate_selections(data,incentive_context)
