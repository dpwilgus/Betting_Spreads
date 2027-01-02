#!/usr/bin/env python3
"""Download NFL matchups and generate AI-assisted, research-backed betting analysis."""

from __future__ import annotations

import hashlib
import json
import math
import re
import ssl
import sys
import tempfile
import traceback
import urllib.error
import urllib.request
from urllib.parse import urlencode
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import certifi
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
from openpyxl.utils import get_column_letter

from ai_analysis import analyze_game
from research_matchup_ai import ORIGIN_LABELS
from game_level_stats import build_statistical_game_analysis
from live_research import collect_game_research, reset_research_cache, _get_json
from research_history import DB_NAME, record_pregame, settle_pending, history_rows, summarize, summarize_by_week
from ai_providers import ensure_configured, get_provider_usage_stats, reset_provider_run_state
from sportsbook_odds import (
    fetch_event_quotes, PASS1_MARKETS, PASS2_TD_MARKETS, SUPPLEMENTAL_PLAYER_MARKETS, GAME_MARKETS,
    summarize_quotes, ensure_api_key_configured, research_supports_first_td,
    reset_odds_api_run_state, get_credit_status, get_run_usage_stats,
)
from game_selector import select_games_gui, select_sport_gui
from college_football import fetch_college_games, collect_college_research
from market_history import workbook_sheet as market_history_sheet
from market_value import prepare_context, attach_output, add_sheet as value_watch_sheet
from ai_analysis import _research_player_usage

ESPN_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
HEADERS = {"User-Agent": "Betting-Spreads/2.0 (NFL matchup analysis exporter)"}
ET = ZoneInfo("America/New_York")


def application_directory() -> Path:
    """Return the folder beside the executable (or source script)."""
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        if sys.platform == "darwin" and ".app" in str(executable):
            for parent in executable.parents:
                if parent.suffix == ".app":
                    return parent.parent
        return executable.parent
    return Path(__file__).resolve().parent


def scoreboard_url(week: int | None = None, season_year: int | None = None) -> str:
    """Build the ESPN scoreboard URL for the current slate or a requested regular-season week."""
    if week is None:
        return ESPN_URL
    today = datetime.now(ET)
    # January regular-season weeks belong to the preceding NFL season.
    year = season_year if season_year is not None else today.year - int(today.month == 1)
    # ESPN honors the season year through "dates" for weekly scoreboard
    # requests. The separate "year" parameter can be ignored and return the
    # current season even when a historical season was requested.
    query = urlencode({"dates": year, "seasontype": 2, "week": week})
    return f"{ESPN_URL}?{query}"


def fetch_scoreboard(week: int | None = None) -> dict:
    request = urllib.request.Request(scoreboard_url(week), headers=HEADERS)
    try:
        context = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Could not retrieve NFL data from ESPN: {exc}") from exc


def extract_games(data: dict) -> tuple[list[dict], object, object]:
    events = data.get("events", [])
    if not events:
        raise RuntimeError(
            "ESPN returned no games for the current scoreboard week. "
            "Try again later or check the ESPN scoreboard."
        )

    week = data.get("week", {}).get("number", "Unknown")
    season = data.get("season", {}).get("year", datetime.now(ET).year)
    games = []

    for event in events:
        competitions = event.get("competitions") or []
        if not competitions:
            continue
        competition = competitions[0]
        competitors = competition.get("competitors") or []
        home = next((team for team in competitors if team.get("homeAway") == "home"), None)
        away = next((team for team in competitors if team.get("homeAway") == "away"), None)
        if not home or not away:
            continue

        kickoff = event.get("date", "")
        try:
            kickoff_dt = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
            kickoff_text = kickoff_dt.astimezone(ET).strftime("%a %b %d, %Y %I:%M %p ET")
        except (ValueError, AttributeError):
            kickoff_text = kickoff

        odds = competition.get("odds") or event.get("odds") or []
        if isinstance(odds, dict):
            odds = [odds]
        market = odds[0] if odds else {}
        details = market.get("details", "")
        spread = market.get("spread", "")
        if not details:
            details = str(spread) if spread != "" else "Odds unavailable"

        games.append({
            "event_id": str(event.get("id", "")),
            "week": week, "season": season,
            "season_type": (data.get("season") or {}).get("type", 2),
            "event_start_utc": kickoff,
            "venue": competition.get("venue") or {},
            "weather": competition.get("weather") or event.get("weather") or {},
            "away_team_id": str(away.get("team", {}).get("id", "")),
            "home_team_id": str(home.get("team", {}).get("id", "")),
            "Game Date (ET)": kickoff_text,
            "Away Team": away.get("team", {}).get("displayName", "Away team"),
            "Home Team": home.get("team", {}).get("displayName", "Home team"),
            "Betting Line": details,
            "Game Status": event.get("status", {}).get("type", {}).get("description", ""),
        })

    if not games:
        raise RuntimeError("The ESPN response contained no usable NFL matchups.")
    return games, season, week



def game_is_no_longer_pregame(game: dict) -> bool:
    """Avoid generating pregame bets for games that are live or already finished."""
    from slate_accumulation import kickoff
    start=kickoff(game) if game.get("event_start_utc") else None
    if start is not None and start<=datetime.now(ET):
        return True
    if game.get("sport") == "college":
        # Fail closed on unknown state or a passed kickoff (even if feed is stale).
        if game.get("scoreboard_state") != "pre":
            return True
        try:
            if datetime.fromisoformat(game["event_start_utc"].replace("Z", "+00:00")) <= datetime.now(ET):
                return True
        except (KeyError, ValueError, TypeError):
            return True
    status = str(game.get("Game Status", "")).lower()
    return any(marker in status for marker in (
        "final", "completed", "in progress", "halftime", "quarter", "overtime"
    ))

def _sheet_title(game: dict, used: set[str]) -> str:
    raw = f"{game['Away Team']} @ {game['Home Team']}"
    cleaned = re.sub(r"[\\/*?:\[\]]", "", raw).strip()[:31] or "Matchup"
    candidate = cleaned
    index = 2
    while candidate in used:
        suffix = f" ({index})"
        candidate = cleaned[:31 - len(suffix)] + suffix
        index += 1
    used.add(candidate)
    return candidate


def _style_header(cell, fill="D9EAF7"):
    cell.font = Font(bold=True, color="17365D")
    cell.fill = PatternFill("solid", fgColor=fill)
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _write_matchup_sheet(workbook: Workbook, game: dict, analysis: dict, used: set[str]) -> None:
    sheet = workbook.create_sheet(_sheet_title(game, used))
    sheet.sheet_view.showGridLines = False
    navy = PatternFill("solid", fgColor="17365D")
    pale = PatternFill("solid", fgColor="D9EAF7")
    light = PatternFill("solid", fgColor="EEF3F8")
    white_bold = Font(bold=True, color="FFFFFF")
    thin_gray = Side(style="thin", color="D9E1F2")

    sheet.merge_cells("A1:K1")
    title = "Research-Only Matchup Analysis" if analysis.get("research_mode") == "research_only_no_sportsbook_odds" else "AI Betting Analysis"
    sheet["A1"] = f"{game['Away Team']} at {game['Home Team']} — {title}"
    sheet["A1"].font = Font(bold=True, size=15, color="FFFFFF")
    sheet["A1"].fill = navy
    sheet["A1"].alignment = Alignment(horizontal="center")
    sheet.row_dimensions[1].height = 28

    sheet.merge_cells("A2:K2")
    sheet["A2"] = (
        f"Kickoff: {game.get('Game Date (ET)', 'Unknown')} | "
        f"ESPN game line: {game.get('Betting Line', 'Unavailable')}"
    )
    if game.get("sport") == "college":
        sheet["A2"] = str(sheet["A2"].value) + f" | {game.get('bowl') or 'Ranked college football'}"
    sheet["A2"].font = Font(italic=True, color="17365D")
    sheet["A2"].alignment = Alignment(wrap_text=True)

    sheet.merge_cells("A3:K3")
    if analysis.get("cache_reused"):
        sheet["A3"] = (
            "CACHED ANALYSIS — research has not been refreshed for current injuries, "
            "player availability, weather, or sportsbook markets."
        )
        sheet["A3"].font = Font(italic=True, color="9C6500")
    else:
        provider = analysis.get("ai_provider", "Unknown provider")
        research_truncated = analysis.get("research_truncated_for_prompt")
        research_chars = analysis.get("research_prompt_characters")
        if research_truncated is True:
            prompt_status = f"TRUNCATED ({research_chars:,} chars)" if isinstance(research_chars, int) else "TRUNCATED"
        elif analysis.get("research_compacted_for_prompt") is True:
            prompt_status = f"COMPACTED ({research_chars:,} chars)" if isinstance(research_chars, int) else "COMPACTED"
        elif research_truncated is False:
            prompt_status = f"complete ({research_chars:,} chars)" if isinstance(research_chars, int) else "complete"
        else:
            prompt_status = "not recorded"
        odds_status = analysis.get("odds_api_status", "not recorded")
        odds_usage = analysis.get("odds_api_usage", {})
        odds_remaining = odds_usage.get("requests_remaining") if isinstance(odds_usage, dict) else None
        odds_matchup_cost = (
            odds_usage.get("credits_used_this_matchup")
            if isinstance(odds_usage, dict) else None
        )
        odds_label = f"Odds API: {odds_status}" + (
            f" ({odds_remaining} credits remaining)" if odds_remaining is not None else ""
        ) + (
            f" | matchup cost: {odds_matchup_cost} credits"
            if odds_matchup_cost is not None else ""
        )
        quality_status = analysis.get("analysis_quality_status", "UNKNOWN")
        quality_label = (
            "QUALITY DEGRADED — fewer than five verified player props or three verified TD props; review data gaps below"
            if quality_status == "DEGRADED" else f"Quality: {quality_status}"
        )
        sheet["A3"] = (
            f"{quality_label} | AI providers: {provider} | Configured: {', '.join(analysis.get('ai_providers_configured', [])) or 'unknown'} | Research: {analysis.get('research_mode', 'Not recorded')} "
            f"| {odds_label} | AI research prompt: {prompt_status} | Live sources are listed at the bottom of this sheet."
        )
        sheet["A3"].font = Font(italic=True, color="9C6500" if research_truncated is True else "526579")
    comparison = analysis.get("research_ai_comparison")
    if comparison and comparison.get("enabled"):
        sheet["A3"] = (str(sheet["A3"].value or "") +
                       f" | AI discoveries: {comparison['props_novel']}; "
                       f"offered options: {comparison.get('offered_prop_options', 0)}; "
                       f"AI-selected props/TDs: {comparison['props_ai_selected']}/{comparison['td_ai_selected']}; "
                       f"matchup-context props/TDs: {comparison['props_matchup_context_selected']}/{comparison['td_matchup_context_selected']}; "
                       f"baseline overlap: {comparison['props_baseline_overlap']} props, {comparison['td_baseline_overlap']} TDs.")
        sheet.row_dimensions[3].height = 72
    sheet["A3"].alignment = Alignment(wrap_text=True)

    sheet["A4"] = "MATCHUP SUMMARY"
    sheet["A4"].font = white_bold
    sheet["A4"].fill = navy
    sheet.merge_cells("A4:K4")
    sheet.merge_cells("A5:K6")
    sheet["A5"] = analysis.get("summary", "No summary returned.")
    sheet["A5"].alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[5].height = 38
    sheet.row_dimensions[6].height = 28

    sheet["A8"] = "EXPECTED GAME SCRIPT"
    sheet["A8"].font = white_bold
    sheet["A8"].fill = navy
    sheet.merge_cells("A8:K8")
    sheet.merge_cells("A9:K10")
    sheet["A9"] = analysis.get("game_script", "")
    sheet["A9"].alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[9].height = 40
    sheet.row_dimensions[10].height = 25

    headers = [
        "Rank", "Player / Team", "Recommended Bet",
        "Player Stat Avg/G (Season / Last 3)", "Verified Market Line",
        "Model Play Threshold", "Estimated Hit Probability", "Confidence (1–10)",
        "Statistical Rationale", "Risk Factors", "Data Quality",
    ]
    picks = analysis.get("picks", [])
    player_props = [
        pick for pick in picks
        if pick.get("market_type") == "Player Prop"
        and not re.search(r"\banytime\s+(?:touchdown|td)\b", str(pick.get("bet_description") or ""), re.IGNORECASE)
        and pick.get("market_source") and pick.get("market_line")
        and "NOT VERIFIED" not in str(pick.get("market_line") or "")
    ]

    context_headers = ["Recommendation Source", "AI-Selected Matchup Evidence", "Statistical Agreement"]
    def context_values(item):
        return [ORIGIN_LABELS.get(item.get("research_origin"), "AI-ranked research" if item.get("research_origin") == "ai_ranked" else "Independent research"),
                item.get("ai_matchup_rationale", "Independent historical evidence; no AI context used."),
                item.get("statistical_agreement", "Independent baseline/fallback")]

    def write_pick_section(start_row, title, items, empty_message, section_headers=None):
        section_headers = section_headers or headers
        sheet.cell(start_row, 1, title)
        sheet.cell(start_row, 1).font = white_bold
        sheet.cell(start_row, 1).fill = navy
        sheet.merge_cells(start_row=start_row, start_column=1, end_row=start_row, end_column=len(section_headers))
        for col, value in enumerate(section_headers, 1):
            _style_header(sheet.cell(start_row + 1, col, value))
        if not items:
            sheet.merge_cells(start_row=start_row + 2, start_column=1, end_row=start_row + 2, end_column=len(section_headers))
            sheet.cell(start_row + 2, 1, empty_message)
            sheet.cell(start_row + 2, 1).alignment = Alignment(wrap_text=True)
            return start_row + 4
        for offset, pick in enumerate(items):
            row_num = start_row + 2 + offset
            values = [
                offset + 1, pick.get("player_or_team", ""),
                pick.get("bet_description", ""), pick.get("average_per_game", ""),
                pick.get("market_line", "Not verified"), pick.get("play_threshold", ""),
                (f"{pick['historical_hits']}/{pick['historical_sample']} recent (not a prediction)"
                 if pick.get("historical_hits") is not None and pick.get("historical_sample")
                 else f"{pick['estimated_hit_probability']:.1f}%" if isinstance(pick.get("estimated_hit_probability"), (int, float)) else "Unavailable"),
                pick.get("confidence", ""), pick.get("statistical_rationale", ""),
                pick.get("risk_factors", ""), pick.get("data_quality", ""),
            ]
            if "Recommendation Source" in section_headers:
                values.extend(context_values(pick))
            if "Book Line Eligibility (price still matters)" in section_headers:
                from market_history import line_rule
                values.extend([line_rule(pick.get("play_threshold")),pick.get("threshold_basis","Model reference; no quote")])
            for col, value in enumerate(values, 1):
                cell = sheet.cell(row=row_num, column=col, value=value)
                cell.alignment = Alignment(wrap_text=True, vertical="top")
                cell.border = Border(bottom=thin_gray)
                if row_num % 2 == 0:
                    cell.fill = light
            if pick.get("availability_contingency"):
                sheet.cell(row_num, 10).fill = PatternFill("solid", fgColor="FFF2CC")
                sheet.row_dimensions[row_num].height = 185
            else:
                sheet.row_dimensions[row_num].height = 112 if len(section_headers) > len(headers) else 82
        return start_row + len(items) + 3

    first_pick_row = 12
    if analysis.get("game_weather"):
        weather = analysis["game_weather"]
        sheet.merge_cells("A12:K12")
        sheet["A12"] = "STADIUM & KICKOFF WEATHER"
        sheet["A12"].fill = navy
        sheet["A12"].font = white_bold
        sheet.merge_cells("A13:K13")
        sheet["A13"] = f"{weather.get('venue', 'Unknown venue')} — {weather.get('conditions', 'Unavailable')}"
        sheet["A13"].alignment = Alignment(wrap_text=True, vertical="top")
        sheet.row_dimensions[13].height = 40
        sheet.merge_cells("A14:K14")
        sheet["A14"] = weather.get("implications", "No weather adjustment.")
        sheet["A14"].alignment = Alignment(wrap_text=True, vertical="top")
        sheet.row_dimensions[14].height = 50
        sheet.merge_cells("A15:K15")
        sheet["A15"] = ("Forecast retrieved (UTC): " + weather["retrieved_at_utc"] if weather.get("retrieved_at_utc") else "No independently timed kickoff forecast.") + " Sources at bottom."
        sheet["A15"].alignment = Alignment(wrap_text=True)
        sheet.row_dimensions[15].height = 22
        first_pick_row = 17
    next_pick_row = write_pick_section(
        first_pick_row, "VERIFIED PLAYER PROPS (SPORTSBOOK LINE REQUIRED)", player_props,
        "No verified sportsbook player-prop lines were available for this matchup."
    )
    research_pick_headers = list(headers)
    research_pick_headers[4] = "Sportsbook Line"
    research_pick_headers[5] = "Unverified Reference Threshold"
    research_pick_headers[6] = "Model Estimate / Historical Results"
    if comparison:
        research_pick_headers.extend(context_headers)
    research_pick_headers.extend(["Book Line Eligibility (price still matters)", "Reference Basis"])
    research_pick_row = write_pick_section(
        next_pick_row + 1,
        "RESEARCH-BASED PLAYER PROP SUGGESTIONS — NOT SPORTSBOOK VERIFIED",
        analysis.get("research_based_picks", []),
        "No research-based player prop suggestions met the evidence threshold.",
        section_headers=research_pick_headers,
    )
    stats = analysis.get("statistical_game_analysis", {})
    stats_start = research_pick_row + 1
    sheet.cell(stats_start, 1, "STATISTICAL GAME-LEVEL ANALYSIS — NO AI PICKS")
    sheet.cell(stats_start, 1).font = white_bold
    sheet.cell(stats_start, 1).fill = navy
    sheet.merge_cells(start_row=stats_start, start_column=1, end_row=stats_start, end_column=11)
    methodology = stats.get("methodology") or (
        "Statistical projection unavailable: recent scoring, season averages, or sportsbook market data was incomplete."
    )
    sheet.merge_cells(
        start_row=stats_start + 1, start_column=1,
        end_row=stats_start + 1, end_column=11,
    )
    sheet.cell(stats_start + 1, 1, methodology)
    sheet.cell(stats_start + 1, 1).alignment = Alignment(wrap_text=True, vertical="top")
    stat_headers = [
        "Team", "Season PPG", "Season PA/G", "Last 5 PPG",
        "Last 5 PA/G", "ATS Season", "ATS Last 5", "Projected Points", "Last 5 Results",
    ]
    for col, value in enumerate(stat_headers, 1):
        _style_header(sheet.cell(stats_start + 3, col, value))
    stat_teams = stats.get("teams", []) if isinstance(stats, dict) else []
    projected_values = [
        stats.get("projected_away_points"), stats.get("projected_home_points")
    ] if isinstance(stats, dict) else []
    for index, team_stats in enumerate(stat_teams[:2]):
        values = [
            team_stats.get("team", ""),
            team_stats.get("season_points_for_per_game"),
            team_stats.get("season_points_allowed_per_game"),
            team_stats.get("last5_points_for_per_game"),
            team_stats.get("last5_points_allowed_per_game"),
            team_stats.get("ats_season", "Unavailable"),
            team_stats.get("ats_last5", "Unavailable"),
            projected_values[index] if index < len(projected_values) else None,
            team_stats.get("last5_results", "Unavailable"),
        ]
        for col, value in enumerate(values, 1):
            cell = sheet.cell(stats_start + 4 + index, col, value if value is not None else "Unavailable")
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(bottom=thin_gray)
    sheet.column_dimensions["I"].width = 52
    summary_row = stats_start + 7
    projected_total = stats.get("projected_total") if isinstance(stats, dict) else None
    summary_lines = [
        f"Projected score: {game.get('Away Team')} {stats.get('projected_away_points') if stats.get('projected_away_points') is not None else 'Unavailable'} — "
        f"{game.get('Home Team')} {stats.get('projected_home_points') if stats.get('projected_home_points') is not None else 'Unavailable'} | "
        f"Projected combined total: {projected_total if projected_total is not None else 'Unavailable'}",
        f"Spread: {stats.get('spread_market') or 'Unavailable'} | "
        f"Model edge: {stats.get('spread_edge_points') if stats.get('spread_edge_points') is not None else 'Unavailable'} | "
        f"Statistical read: {stats.get('spread_recommendation') or 'Unavailable'}",
        f"Total: {stats.get('total_market') or 'Unavailable'} | "
        f"Model edge: {stats.get('total_edge_points') if stats.get('total_edge_points') is not None else 'Unavailable'} | "
        f"Statistical read: {stats.get('total_recommendation') or 'Unavailable'}",
    ]
    for offset, line in enumerate(summary_lines):
        row = summary_row + offset
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=11)
        sheet.cell(row, 1, line)
        sheet.cell(row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    td_start = summary_row + len(summary_lines) + 1
    sheet.cell(td_start, 1, "ANYTIME TOUCHDOWN SCORERS")
    sheet.cell(td_start, 1).font = white_bold
    sheet.cell(td_start, 1).fill = navy
    sheet.merge_cells(start_row=td_start, start_column=1, end_row=td_start, end_column=11)
    td_headers = ["Rank", "Player", "Team", "Availability", "Availability Evidence",
        "Verified Anytime TD Market Line", "Offensive TDs/G (Season / Last 3)",
        "Estimated TD Probability", "Confidence (1–10)", "Rationale", "Risk Factors"]
    for col, value in enumerate(td_headers, 1):
        _style_header(sheet.cell(td_start + 1, col, value))
    scorers = [
        scorer for scorer in analysis.get("touchdown_scorers", [])
        if scorer.get("market_source") and scorer.get("market_line")
        and "NOT VERIFIED" not in str(scorer.get("market_line") or "")
    ]
    if not scorers:
        sheet.merge_cells(start_row=td_start + 2, start_column=1, end_row=td_start + 2, end_column=11)
        sheet.cell(td_start + 2, 1, ("No verified sportsbook touchdown quote; see separate research candidates below."
                   if game.get("sport") == "college" and analysis.get("research_based_touchdown_scorers")
                   else "No touchdown scorer met the evidence threshold."))
    for row_num, scorer in enumerate(scorers, td_start + 2):
        values = [
            scorer.get("rank", row_num - td_start - 1), scorer.get("player", ""),
            scorer.get("team", ""), scorer.get("availability", "Not verified"),
            scorer.get("availability_evidence", "No current evidence supplied"),
            scorer.get("market_line", "NOT VERIFIED — no sportsbook quote"),
            scorer.get("average_per_game", "Not available"),
            f"{scorer.get('estimated_td_probability', 0):.1f}%",
            scorer.get("confidence", ""), scorer.get("rationale", ""),
            scorer.get("risk_factors", ""),
        ]
        for col, value in enumerate(values, 1):
            cell = sheet.cell(row=row_num, column=col, value=value)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(bottom=thin_gray)
            if row_num % 2 == 0:
                cell.fill = light
        sheet.row_dimensions[row_num].height = 65

    research_scorers = analysis.get("research_based_touchdown_scorers", [])
    research_td_start = td_start + max(len(scorers), 1) + 4
    sheet.cell(research_td_start, 1, "RESEARCH-BASED TOUCHDOWN CANDIDATES — NOT SPORTSBOOK VERIFIED")
    sheet.cell(research_td_start, 1).font = white_bold
    sheet.cell(research_td_start, 1).fill = navy
    research_td_headers = list(td_headers)
    research_td_headers[5] = "Sportsbook Line"
    research_td_headers[7] = "Historical Scoring Games / Estimate"
    if comparison:
        research_td_headers.extend(context_headers)
    sheet.merge_cells(start_row=research_td_start, start_column=1, end_row=research_td_start, end_column=len(research_td_headers))
    for col, value in enumerate(research_td_headers, 1):
        _style_header(sheet.cell(research_td_start + 1, col, value))
    if not research_scorers:
        sheet.merge_cells(start_row=research_td_start + 2, start_column=1, end_row=research_td_start + 2, end_column=len(research_td_headers))
        sheet.cell(research_td_start + 2, 1, "No research-based touchdown candidates met the evidence threshold.")
    for row_num, scorer in enumerate(research_scorers, research_td_start + 2):
        values = [
            scorer.get("rank", row_num - research_td_start - 1), scorer.get("player", ""),
            scorer.get("team", ""), scorer.get("availability", "Not confirmed"),
            scorer.get("availability_evidence", "No current evidence supplied"),
            scorer.get("market_line") or "NOT VERIFIED — no sportsbook quote requested",
            scorer.get("average_per_game", "Not available"),
            (f"{scorer['historical_hits']}/{scorer['historical_sample']} recent (not a prediction)"
             if scorer.get("historical_hits") is not None and scorer.get("historical_sample")
             else f"{scorer['estimated_td_probability']:.1f}%" if isinstance(scorer.get("estimated_td_probability"), (int, float)) else "Unavailable"),
            scorer.get("confidence", ""), scorer.get("rationale", ""),
            scorer.get("risk_factors", ""),
        ]
        if comparison:
            values.extend(context_values(scorer))
        for col, value in enumerate(values, 1):
            cell = sheet.cell(row=row_num, column=col, value=value)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(bottom=thin_gray)
        if scorer.get("availability_contingency"):
            for col in (4, 11):
                sheet.cell(row_num, col).fill = PatternFill("solid", fgColor="FFF2CC")
            sheet.row_dimensions[row_num].height = 185
        else:
            sheet.row_dimensions[row_num].height = 112 if comparison else 85

    injury_start = research_td_start + max(len(research_scorers), 1) + 4
    impacts = analysis.get("injury_impact", [])
    sheet.cell(injury_start, 1, "INJURY / NEWS IMPACT ANALYSIS")
    sheet.cell(injury_start, 1).font = white_bold
    sheet.cell(injury_start, 1).fill = navy
    sheet.merge_cells(
        start_row=injury_start, start_column=1,
        end_row=injury_start, end_column=11,
    )
    injury_headers = [
        "Impact Type / Subject", "Team", "Status / Development", "Affected Player",
        "Affected Team", "Impact", "Statistical Effect", "Prop Market",
        "Evidence / Confidence", "Conditions",
    ]
    for col, value in enumerate(injury_headers, 1):
        _style_header(sheet.cell(injury_start + 1, col, value))
    if not impacts:
        sheet.merge_cells(
            start_row=injury_start + 2, start_column=1,
            end_row=injury_start + 2, end_column=10,
        )
        sheet.cell(
            injury_start + 2, 1,
            "No key injury/news impacts met the evidence threshold.",
        )
        sheet.cell(injury_start + 2, 1).alignment = Alignment(wrap_text=True)
    for row_num, impact in enumerate(impacts, injury_start + 2):
        values = [
            f"{impact.get('impact_type', 'Injury')} — {impact.get('injured_player', '')}",
            impact.get("team", ""),
            impact.get("availability", ""),
            impact.get("affected_player", ""),
            impact.get("affected_team", ""),
            impact.get("impact_direction", ""),
            impact.get("statistical_effect", ""),
            impact.get("prop_market", ""),
            f"{impact.get('evidence', '')} (Confidence: {impact.get('confidence', '')}/10)",
            impact.get("conditions", ""),
        ]
        for col, value in enumerate(values, 1):
            cell = sheet.cell(row=row_num, column=col, value=value)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(bottom=thin_gray)
            if row_num % 2 == 0:
                cell.fill = light
        if impact.get("impact_type") == "Conditional selection / injury reserve":
            sheet.cell(row_num, 3).fill = PatternFill("solid", fgColor="FFF2CC")
            sheet.row_dimensions[row_num].height = 205
        else:
            sheet.row_dimensions[row_num].height = 78

    rest_context = analysis.get("starter_rest_context") or []
    gap_row = injury_start + max(len(impacts), 1) + 4
    if rest_context:
        sheet.merge_cells(start_row=gap_row, start_column=1, end_row=gap_row, end_column=11)
        heading = sheet.cell(gap_row, 1, "LATE-SEASON PLAYOFF / STARTER WORKLOAD CONTEXT")
        heading.font, heading.fill = white_bold, navy
        row_num = gap_row + 1
        for entry in rest_context:
            for report in entry.get("reports") or [None]:
                sheet.merge_cells(start_row=row_num, start_column=1, end_row=row_num, end_column=11)
                if report:
                    text = f"{entry['team']} | {report['level'].replace('_', ' ').upper()} | {report.get('player') or 'Team'} | {report['text']}"
                    if report.get("published"):
                        text += f" | Published {report['published']}"
                    cell = sheet.cell(row_num, 1, text)
                    cell.hyperlink = report["url"]
                    if report["level"] in {"workload_risk", "confirmed_rest"}:
                        cell.fill = PatternFill("solid", fgColor="FFF2CC")
                else:
                    cell = sheet.cell(row_num, 1, f"{entry['team']}: {entry['status']}" +
                                      (" Standings unavailable." if not entry.get("standings_checked") else ""))
                cell.alignment = Alignment(wrap_text=True, vertical="top")
                sheet.row_dimensions[row_num].height = 42
                row_num += 1
        gap_row = row_num + 2

    from contract_incentives import write_section as write_incentive_section
    gap_row = write_incentive_section(sheet,gap_row,analysis.get("contract_incentive_context"),11)
    sheet.cell(gap_row, 1, "DATA LIMITATIONS")
    sheet.cell(gap_row, 1).font = white_bold
    sheet.cell(gap_row, 1).fill = navy
    sheet.merge_cells(start_row=gap_row, start_column=1, end_row=gap_row, end_column=11)
    gaps = analysis.get("data_gaps", [])
    sheet.merge_cells(start_row=gap_row + 1, start_column=1, end_row=gap_row + 2, end_column=11)
    sheet.cell(gap_row + 1, 1, "\n".join(f"• {gap}" for gap in gaps) if gaps else "No material data gaps were reported.")
    sheet.cell(gap_row + 1, 1).alignment = Alignment(wrap_text=True, vertical="top")

    from market_value import write_matchup_watch
    source_row = write_matchup_watch(sheet, gap_row + 4, analysis, 11)
    sheet.cell(source_row, 1, "RESEARCH SOURCES")
    sheet.cell(source_row, 1).font = white_bold
    sheet.cell(source_row, 1).fill = navy
    sheet.merge_cells(start_row=source_row, start_column=1, end_row=source_row, end_column=11)
    sources = analysis.get("sources", [])
    if not sources:
        sheet.cell(source_row + 1, 1, "No source URLs were returned by the research tool.")
    for offset, source in enumerate(sources, 1):
        cell = sheet.cell(source_row + offset, 1, source.get("title", source.get("url", "")))
        cell.hyperlink = source.get("url")
        cell.style = "Hyperlink"

    widths = [8, 15, 22, 30, 22, 28, 18, 16, 58, 42, 18, 18, 18, 18, 18]
    if comparison:
        widths[11:14] = [27, 70, 32]
        widths[14:16] = [36,36]
    else:
        widths[11:13]=[36,36]
    for col, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A14"


def attach_sportsbook_quotes(game: dict, research: dict, use_odds_api: bool = True) -> None:
    """Discover and attach available full-game and player markets before AI analysis."""
    research["odds_api_enabled"] = bool(use_odds_api)
    run_usage_before = get_run_usage_stats()
    if not use_odds_api:
        research["verified_player_prop_markets"] = []
        research["verified_sportsbook_game_markets"] = []
        research["odds_api_status"] = "disabled_by_user"
        research["odds_api_usage"] = {}
        research["research_text"] += (
            "\n\nODDS API MODE: DISABLED BY USER. No sportsbook odds were requested. "
            "You may offer research-based player prop and anytime-TD suggestions using "
            "the supplied player logs, usage, matchup and availability evidence only. "
            "Do not invent a sportsbook, market quote, price or current betting line. "
            "Clearly mark all suggestions as unverified research ideas."
        )
        return
    requested_markets = tuple(dict.fromkeys((*GAME_MARKETS, *PASS1_MARKETS)))
    if game.get("sport") == "college":
        requested_markets = tuple(dict.fromkeys((*requested_markets, *SUPPLEMENTAL_PLAYER_MARKETS)))
    try:
        pass1 = fetch_event_quotes(game, requested_markets)
    except Exception:
        _attach_matchup_odds_usage(research, run_usage_before, {}, {})
        raise
    quotes = list(pass1.get("quotes", []))
    pass2_status = "not_needed"
    pass2_usage = {}
    primary_player_quotes = [
        q for q in quotes
        if q.get("market_type") == "player"
        and q.get("market_key") not in {"player_anytime_td", "player_1st_td"}
    ]
    primary_selection_keys = {
        (
            str(q.get("player") or "").casefold(),
            str(q.get("market_key") or ""),
            str(q.get("point") or q.get("line") or ""),
        )
        for q in primary_player_quotes
    }
    supplemental_errors = []
    td_status = "not_needed"
    if len(primary_selection_keys) < 5 and game.get("sport") != "college":
        try:
            supplemental = fetch_event_quotes(game, SUPPLEMENTAL_PLAYER_MARKETS)
            quotes.extend(supplemental.get("quotes", []))
            pass2_status = supplemental.get("status", "unknown")
            if pass2_status != "cached":
                pass2_usage = supplemental.get("usage", {}) or pass2_usage
        except Exception as exc:
            # Supplemental markets are optional: never discard successful pass-1 quotes.
            supplemental_errors.append(
                f"player-market supplement failed: {type(exc).__name__}: {exc}"
            )
            pass2_status = "supplemental_error"
    if game.get("sport") != "college" and research_supports_first_td(research.get("research_text", "")):
        try:
            td_pass = fetch_event_quotes(game, PASS2_TD_MARKETS)
            quotes.extend(td_pass.get("quotes", []))
            td_status = td_pass.get("status", "unknown")
            if td_status != "cached":
                pass2_usage = td_pass.get("usage", {}) or pass2_usage
        except Exception as exc:
            supplemental_errors.append(
                f"first-TD market supplement failed: {type(exc).__name__}: {exc}"
            )
            td_status = "supplemental_error"

    player_quotes = [q for q in quotes if q.get("market_type") == "player"]
    game_quotes = [q for q in quotes if q.get("market_type") == "game"]
    candidate_lists = [
        [
            str(candidate.get("name") or "")
            for candidate in candidates
            if isinstance(candidate, dict) and candidate.get("name")
        ]
        for candidates in research.get("selected_player_candidates", {}).values()
    ]
    candidate_names = []
    for index in range(max((len(items) for items in candidate_lists), default=0)):
        for items in candidate_lists:
            if index < len(items):
                candidate_names.append(items[index])
    # Never broaden prop eligibility to every rostered player. Only players
    # selected from the current depth chart and role research are considered.
    candidate_names = list(dict.fromkeys(candidate_names))
    research["verified_player_prop_markets"] = player_quotes
    research["verified_sportsbook_game_markets"] = game_quotes
    available = pass1.get("available_markets", [])
    requested = pass1.get("requested_markets", [])
    market_diagnostic = (
        "ODDS API MARKET DISCOVERY: "
        f"status={pass1.get('status', 'unknown')}; "
        f"available event markets={', '.join(available) if available else 'none reported'}; "
        f"requested markets={', '.join(requested) if requested else 'none'}; "
        f"player quotes={len(player_quotes)}; game quotes={len(game_quotes)}; "
        f"discovery error={pass1.get('market_discovery_error') or 'none'}; "
        f"API message={pass1.get('message') or 'none'}."
    )
    research["research_text"] += "\n\n" + market_diagnostic
    research["research_text"] += "\n\n" + summarize_quotes(
        quotes, candidate_players=candidate_names
    )
    if pass1.get("status") != "no_api_key":
        research.setdefault("sources", []).append({
            "title": "The Odds API market discovery and live sportsbook odds",
            "url": "https://the-odds-api.com/sports-odds-data/ncaa-football-odds.html" if game.get("sport") == "college" else "https://the-odds-api.com/sports/nfl-odds.html",
        })
    research["odds_api_status"] = (
        f"Discovery: {len(available)} listed markets; "
        f"player quotes: {len(player_quotes)}; game quotes: {len(game_quotes)}; "
        f"Pass 1: {pass1.get('status', 'unknown')} "
        f"({pass1.get('message') or 'no additional status message'}); "
        f"player supplement: {pass2_status}; first-TD supplement: {td_status}; "
        f"supplement errors: {'; '.join(supplemental_errors) if supplemental_errors else 'none'}"
    )
    _attach_matchup_odds_usage(research, run_usage_before, pass1.get("usage", {}), pass2_usage)


def _attach_matchup_odds_usage(research, run_usage_before, pass1_usage, pass2_usage):
    run_usage_after = get_run_usage_stats()
    fallback_usage = pass2_usage or pass1_usage or {}
    observed_requests = (
        run_usage_after.get("requests", 0) > run_usage_before.get("requests", 0)
    )
    research["odds_api_usage"] = {
        "requests_used_this_matchup": max(
            0, run_usage_after.get("requests", 0) - run_usage_before.get("requests", 0)
        ),
        "credits_used_this_matchup": max(
            0, run_usage_after.get("credits_used", 0) - run_usage_before.get("credits_used", 0)
        ),
        "requests_remaining": (
            run_usage_after.get("requests_remaining")
            if observed_requests and run_usage_after.get("requests_remaining") is not None
            else fallback_usage.get("requests_remaining")
        ),
        "requests_used": (
            run_usage_after.get("requests_used")
            if observed_requests and run_usage_after.get("requests_used") is not None
            else fallback_usage.get("requests_used")
        ),
        "pass1_usage": pass1_usage or {},
        "supplemental_usage": pass2_usage or {},
    }


def _shortlist_number(value: object) -> float | None:
    """Never turn missing/non-finite observations into zero probabilities."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _historical_shortlist_score(hits: int, sample: int) -> float:
    """Wilson lower bound of observed hit frequency, for ranking only.

    Small samples receive less weight (e.g. 1/1 is not stronger evidence than
    3/3). This is NOT a forward-looking hit probability or a calibrated model.
    """
    rate = hits / sample
    z = 1.96
    denominator = 1 + z * z / sample
    centre = rate + z * z / (2 * sample)
    margin = z * math.sqrt((rate * (1 - rate) + z * z / (4 * sample)) / sample)
    return (centre - margin) / denominator


def _best_overall_bets(games: list[dict], analyses: list[dict], limit: int = 10) -> list[dict]:
    """Rank emitted, eligible player props and TDs in every analysis mode.

    Verified model estimates and historical observations are different kinds
    of evidence. Prefer verified candidates if both exist, then fill remaining
    slots with research-only ideas; never imply an unquoted threshold is a bet.
    """
    candidates = []
    for game, analysis in zip(games, analyses):
        if game_is_no_longer_pregame(game):
            continue
        matchup = f"{game.get('Away Team', 'Away')} at {game.get('Home Team', 'Home')}"
        game_date = game.get("Game Date (ET)", "")
        for collection, research_only, td in (
            ("picks", False, False),
            ("touchdown_scorers", False, True),
            ("research_based_picks", True, False),
            ("research_based_touchdown_scorers", True, True),
        ):
            for item in analysis.get(collection, []) or []:
                if not isinstance(item, dict) or (not td and item.get("market_type") != "Player Prop"):
                    continue
                player = str(item.get("player" if td else "player_or_team") or "").strip()
                description = "Anytime Touchdown" if td else str(item.get("bet_description") or "").strip()
                threshold = "Anytime TD (Yes)" if td else str(item.get("play_threshold") or "").strip()
                if not player or not description:
                    continue
                # Legacy verified props may lack a threshold, but still have an
                # independently matched line. Research props require a threshold.
                if research_only and not threshold:
                    continue
                availability = str(item.get("availability") or "")
                if re.search(r"\b(?:out|doubtful|inactive|suspended|ir|pup|nfi)\b|injured reserve|physically unable", availability, re.I):
                    continue
                conditional = "questionable" in availability.casefold() or bool(item.get("rest_risk") or item.get("availability_contingency"))
                risk = str(item.get("risk_factors") or "")
                weather_risk = "adverse outdoor forecast" in risk.casefold()
                confidence = _shortlist_number(item.get("confidence"))
                if confidence is not None and not 1 <= confidence <= 10:
                    confidence = None
                local_rank = _shortlist_number(item.get("rank"))
                rank_tiebreak = -local_rank if local_rank is not None and local_rank >= 1 else -999
                quality = str(item.get("data_quality") or ("Sportsbook quote verified" if not research_only else "Limited — historical only"))
                quality_score = {"Strong": 3, "Moderate": 2, "Limited": 1}.get(quality, 0)
                probability = None
                historical = ""
                if research_only:
                    source = str(item.get("research_source") or "")
                    hits = _shortlist_number(item.get("historical_hits"))
                    sample = _shortlist_number(item.get("historical_sample"))
                    if (
                        not source.startswith(("https://", "http://"))
                        or hits is None or sample is None or not hits.is_integer()
                        or not sample.is_integer() or not 0 <= hits <= sample or sample < 1
                    ):
                        continue
                    hits, sample = int(hits), int(sample)
                    historical = f"{hits}/{sample} recent ({100 * hits / sample:.1f}% observed; not a prediction)"
                    verification = "RESEARCH ONLY — NOT SPORTSBOOK VERIFIED"
                    if conditional:
                        verification += " — CONDITIONAL: confirm active/expected workload"
                    line = "NOT VERIFIED — model research threshold only" if not td else "NOT VERIFIED — no anytime-TD price"
                    origin = {**ORIGIN_LABELS, "ai_ranked": "AI-ranked research", "workbook_research": "Historical research (saved workbook)"}.get(
                        item.get("research_origin"), "Independent research")
                    # Give priority to non-conditional candidates and then to
                    # the strongest sample-size-aware observed outcomes.
                    score = (0, not conditional, _historical_shortlist_score(hits, sample),
                             not weather_risk, confidence or 0, quality_score, sample, rank_tiebreak)
                else:
                    source = str(item.get("market_source") or "")
                    line = str(item.get("market_line") or "")
                    probability = _shortlist_number(item.get("estimated_td_probability" if td else "estimated_hit_probability"))
                    # TD verification sets timestamped quote metadata rather
                    # than market_quote_verified in existing cache versions.
                    verified = (
                        (td and item.get("market_quote_verified") is not False
                         and bool(item.get("market_retrieved_at")))
                        or (not td and item.get("market_quote_verified") is True)
                    )
                    if (
                        not verified or not source.startswith(("https://", "http://"))
                        or not line or "NOT VERIFIED" in line.upper()
                        or probability is None or not 0 <= probability <= 100
                    ):
                        continue
                    verification = "Sportsbook quote verified"
                    if analysis.get("slate_retained"):
                        verification += " — earlier slate capture; refresh line and price"
                    elif analysis.get("cache_reused"):
                        verification += " — cached; refresh price"
                    origin = "Model estimate"
                    score = (1, not conditional, probability, not weather_risk,
                             confidence or 0, quality_score, 0, rank_tiebreak)
                normalized = re.sub(r"[^a-z0-9]", "", player.casefold())
                bet_key = ("anytime_td" if td or re.fullmatch(r"anytime\s+(?:touchdown|td)", description, re.I)
                           else re.sub(r"\s+", " ", description.casefold()).strip())
                candidates.append({
                    "matchup": matchup, "game_date": game_date,
                    "market_type": "Anytime Touchdown" if bet_key == "anytime_td" else "Player Prop",
                    "player_or_team": player, "bet_description": description,
                    "market_line": line, "play_threshold": threshold,
                    "probability": probability, "historical_results": historical,
                    "average_per_game": str(item.get("average_per_game") or ""),
                    "confidence": confidence, "quality": quality,
                    "verification": verification, "origin": origin, "source": source,
                    "rationale": (str(item.get("rationale" if td else "statistical_rationale") or "") +
                                  (" AI-selected context: " + item["ai_matchup_rationale"] if research_only and item.get("ai_matchup_rationale") else "")),
                    "risk_factors": risk, "conditional_research": research_only and conditional, "_score": score,
                    "_key": (game.get("event_id") or (matchup, game_date), normalized, bet_key),
                })
    candidates.sort(key=lambda item: item["_score"], reverse=True)
    result = []
    seen = set()
    for item in candidates:
        if len(result) >= max(0, limit):
            break
        if item["_key"] in seen:
            continue
        seen.add(item.pop("_key"))
        item.pop("_score")
        item["rank"] = len(result) + 1
        result.append(item)
    return result


def _write_best_overall_sheet(workbook: Workbook, games: list[dict], analyses: list[dict]) -> None:
    sheet = workbook.create_sheet("Best Overall Bets")
    sheet.sheet_view.showGridLines = False
    navy = PatternFill("solid", fgColor="17365D")
    sheet.merge_cells("A1:Q1")
    sheet["A1"] = "BEST OVERALL BETS — WEEKLY SHORTLIST"
    sheet["A1"].font = Font(bold=True, size=15, color="FFFFFF")
    sheet["A1"].fill = navy
    sheet["A1"].alignment = Alignment(horizontal="center")
    sheet.merge_cells("A2:Q2")
    sheet["A2"] = (
        "Up to 10 eligible pregame player props or anytime-TD candidates. Verified quotes: ranked by model hit estimate, "
        "with confidence/data quality as tie-breakers. Research ideas: ranked by a conservative sample-size-aware "
        "historical hit-frequency score (not a predicted probability). Questionable availability lowers priority; "
        "weather risk and within-matchup rank break ties. Verified candidates precede research ideas if both exist. "
        "No price or return is implied for unverified ideas. Over: actual line must be at or below threshold; Under: actual line must be at or above threshold. Confirm price and availability."
    )
    sheet["A2"].alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[2].height = 42
    headers = [
        "Rank", "Matchup", "Game Date (ET)", "Bet Type", "Player / Team",
        "Recommended Bet / Research Idea", "Sportsbook Line", "Model Threshold",
        "Model Estimated Hit %", "Historical Results (Not a Forecast)", "Season / Recent Avg/G",
        "Confidence", "Verification", "Ranking Basis", "Statistical Rationale", "Risk Factors", "Evidence Source",
    ]
    for col, header in enumerate(headers, 1):
        _style_header(sheet.cell(4, col, header))
    sheet.row_dimensions[4].height = 32
    picks = _best_overall_bets(games, analyses, limit=10)
    if not picks:
        sheet.merge_cells("A5:Q5")
        sheet["A5"] = "No eligible, evidence-backed pregame recommendations were returned. No unsupported rows were substituted."
        sheet["A5"].alignment = Alignment(wrap_text=True)
    for row_num, pick in enumerate(picks, 5):
        from market_history import line_rule
        risk = str(pick["risk_factors"] or "")
        rule = line_rule(pick["play_threshold"])
        if rule and rule not in risk and "NOT SPORTSBOOK VERIFIED" in str(pick["verification"]).upper():
            risk += " " + rule + " Verify exact line and price."
        values = [
            pick["rank"], pick["matchup"], pick["game_date"], pick["market_type"],
            pick["player_or_team"], pick["bet_description"], pick["market_line"],
            pick["play_threshold"], pick["probability"] if pick["probability"] is not None else "Not estimated",
            pick["historical_results"], pick["average_per_game"], pick["confidence"],
            pick["verification"], pick["origin"], pick["rationale"], risk, "View source",
        ]
        for col, value in enumerate(values, 1):
            cell = sheet.cell(row_num, col, value)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if row_num % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="F1F5FA")
        if pick["probability"] is not None:
            sheet.cell(row_num, 9).number_format = '0.0"%"'
        sheet.cell(row_num, 17).hyperlink = pick["source"]
        sheet.cell(row_num, 17).style = "Hyperlink"
        if pick.get("conditional_research"):
            sheet.cell(row_num, 13).fill = PatternFill("solid", fgColor="FFF2CC")
            sheet.cell(row_num, 16).fill = PatternFill("solid", fgColor="FFF2CC")
            sheet.row_dimensions[row_num].height = 185
        else:
            sheet.row_dimensions[row_num].height = 145 if "AI-selected context:" in pick["rationale"] else 88
    widths = [8, 30, 24, 22, 23, 34, 35, 23, 22, 33, 28, 13, 32, 24, 52, 48, 18]
    for col, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "C5"
    if picks:
        sheet.auto_filter.ref = f"A4:Q{4 + len(picks)}"


def _write_history_sheet(workbook: Workbook, rows: list[dict], standalone: bool = False) -> None:
    sheet = workbook.active if standalone else workbook.create_sheet("Historical Results")
    sheet.title = "Historical Results"
    sheet.sheet_view.showGridLines = False
    sheet.append(["RESEARCH RESULTS — FROZEN PREGAME THRESHOLDS"])
    sheet.merge_cells("A1:K1")
    sheet["A1"].font = Font(bold=True, size=15, color="FFFFFF")
    sheet["A1"].fill = PatternFill("solid", fgColor="17365D")
    sheet.append(["Observed threshold hit rate = hits / (hits + misses), not a sportsbook win rate, profit, or forecast. "
                  "Pushes, voids, pending, unresolved and conditional-role reviews are excluded. "
                  "Paired baseline is frozen from the same AI run; standalone baseline is reported separately."])
    sheet.merge_cells("A2:K3")
    sheet["A2"].alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[2].height = 42
    summary_headers = ["Strategy", "Analysis version", "Market", "Hits", "Misses", "Pushes", "Voids",
                       "Conditional review", "Unresolved", "Pending", "Observed hit rate"]
    for col, label in enumerate(summary_headers, 1):
        _style_header(sheet.cell(4, col, label))
    summary = summarize(rows)
    for values in summary:
        sheet.append(values)
        sheet.cell(sheet.max_row, 11).number_format = "0.0%"
    if not summary:
        sheet.append(["No pregame snapshots recorded yet. Results will populate after eligible games finish."])
        sheet.merge_cells(start_row=5, start_column=1, end_row=5, end_column=11)
    if rows:
        sheet.append([])
        sheet.append(["WEEKLY PERFORMANCE BY STRATEGY"])
        sheet.append(["Season", "Week", *summary_headers])
        for cell in sheet[sheet.max_row]:
            _style_header(cell)
        for values in summarize_by_week(rows):
            sheet.append(values)
            sheet.cell(sheet.max_row, 13).number_format = "0.0%"
    sheet.append([])
    sheet.append(["FROZEN SELECTIONS AND FINAL RESULTS"])
    sheet.append(["Season", "Week", "Matchup", "Kickoff UTC", "Captured UTC", "Version", "Strategy",
                  "Rank", "Player", "Research selection", "Observed stat", "Result", "Conditional",
                  "Origin", "Research evidence", "Final result evidence", "Last graded UTC"])
    for cell in sheet[sheet.max_row]:
        _style_header(cell)
    for row in rows:
        sheet.append([row["season"], row["week"], row["matchup"], row["kickoff"], row["captured"],
                      row["version"], row["strategy"], row["rank"], row["player"], row["description"],
                      row["actual"], row["outcome"], "Yes" if row["conditional"] else "No",
                      row["origin"], "View research", "View final boxscore" if row["result_source"] else "",
                      row["graded_at"] or ""])
        sheet.cell(sheet.max_row, 15).hyperlink = row["source"]
        sheet.cell(sheet.max_row, 15).style = "Hyperlink"
        if row["result_source"]:
            sheet.cell(sheet.max_row, 16).hyperlink = row["result_source"]
            sheet.cell(sheet.max_row, 16).style = "Hyperlink"
    for row in sheet.iter_rows(min_row=5):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    for col, width in enumerate([25, 16, 38, 28, 28, 14, 22, 18, 24, 36, 19, 26, 14, 28, 18, 20, 28], 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A5"


def write_workbook(games: list[dict], analyses: list[dict], season: object, week: object,
                   history: list[dict] | None = None) -> Path:
    college = bool(games and games[0].get("sport") == "college")
    output = application_directory() / ("CFB_Matchups.xlsx" if college else "NFL_Weekly_Matchups.xlsx")
    from slate_accumulation import Slate, scope_for
    def recover_research(sheet):
        if "RESEARCH_ONLY" not in str(sheet["A3"].value or ""):
            return None  # Do not reconstruct verified quote metadata from display text.
        from rebuild_shortlist import _workbook_research_analysis
        analysis=_workbook_research_analysis(sheet)
        candidates=analysis["research_based_picks"]+analysis["research_based_touchdown_scorers"]
        if candidates and all(p.get("research_source") and p.get("historical_hits") is not None and p.get("historical_sample") for p in candidates):
            return {"analysis":analysis}
        return None
    state=Slate(output,scope_for("college" if college else "nfl",season,week,"free"),recover_research)
    state.merge([{"game":g,"payload":{"analysis":a},
                  "failed":game_is_no_longer_pregame(g) or a.get("ai_provider")=="Unavailable" or a.get("analysis_failed") is True}
                 for g,a in zip(games,analyses)])
    workbook=state.workbook
    state.clear("Weekly Matchups","Best Overall Bets","Sportsbook History","Role & Value Watch")
    if history is not None:state.clear("Historical Results")
    sheet=workbook.create_sheet("Weekly Matchups",0)
    sheet.sheet_view.showGridLines = False
    sheet.append(["College Football Matchups" if college else "NFL Weekly Matchups"])
    sheet.append([
        f"Season: {season}", f"Slate: {week}" if college else f"Week: {week}",
        f"Updated: {datetime.now(ET).strftime('%Y-%m-%d %I:%M %p ET')}",
    ])
    sheet.append([])
    headers = ["Game Date (ET)", "Away Team", "Home Team", "Betting Line", "Game Status"]
    if college:
        headers += ["Away Rank", "Home Rank", "Bowl / Playoff"]
    headers += ["Last generated UTC", "Slate status"]
    sheet.append(headers)
    for entry in state.entries:
        game=entry["game"]
        values = [game.get(header, "") for header in headers[:5]]
        if college:
            values += [game.get("away_rank"), game.get("home_rank"), game.get("bowl")]
        values += [entry.get("captured") or "Legacy capture",state.display_status(entry)]
        sheet.append(values)

    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
    sheet["A1"].font = Font(bold=True, size=16, color="FFFFFF")
    sheet["A1"].fill = PatternFill("solid", fgColor="17365D")
    sheet["A1"].alignment = Alignment(horizontal="center")
    for cell in sheet[2]:
        cell.font = Font(bold=True, color="17365D")
    for cell in sheet[4]:
        _style_header(cell)
    for row in sheet.iter_rows(min_row=5):
        for cell in row:
            cell.alignment = Alignment(vertical="center", wrap_text=True)
    for col, width in enumerate([27, 24, 24, 24, 22] + ([12, 12, 58] if college else []) + [28,32], 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A5"
    sheet.auto_filter.ref = f"A4:{get_column_letter(len(headers))}{sheet.max_row}"

    state.render_new(lambda wb,e,used:_write_matchup_sheet(wb,e["game"],e["payload"]["analysis"],used))
    games,analyses=state.ranking_inputs()

    if history is not None:
        _write_history_sheet(workbook, history)
    _write_best_overall_sheet(workbook, games, analyses)
    market_history_sheet(workbook, games, analyses)
    value_watch_sheet(workbook, games, analyses)
    if state.legacy_count:
        overall=workbook["Best Overall Bets"]
        cell=overall["A2"]
        cell.value=str(cell.value or "")+state.legacy_warning()
        overall.row_dimensions[cell.row].height=90
    state.save()
    return output


def show_macos_alert(title: str, message: str) -> None:
    """Show a native macOS completion/error dialog for the double-click app."""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return
    import subprocess
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_message = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display dialog "{safe_message}" with title "{safe_title}" buttons {{"OK"}} default button "OK"'
    subprocess.run(["osascript", "-e", script], check=False)



class ProgressWindow:
    """Small macOS progress window so the one-click app does not appear idle."""

    def __init__(self, total: int):
        self.root = None
        self.label = None
        self.bar = None
        if sys.platform != "darwin" or not getattr(sys, "frozen", False):
            return
        try:
            import tkinter as tk
            from tkinter import ttk
            self.root = tk.Tk()
            self.root.title("Betting Spreads")
            self.root.geometry("440x105")
            self.root.resizable(False, False)
            self.label = tk.Label(
                self.root, text=f"Preparing research for {total} matchups...",
                anchor="w", padx=14, pady=12
            )
            self.label.pack(fill="x")
            self.bar = ttk.Progressbar(self.root, maximum=total, mode="determinate")
            self.bar.pack(fill="x", padx=14, pady=(0, 14))
            self.root.update()
        except Exception:
            self.root = None

    def update(self, index: int, total: int, matchup: str) -> None:
        if self.root is not None:
            try:
                self.label.config(text=f"Researching {index} of {total}: {matchup}")
                self.bar["value"] = index - 1
                self.root.update_idletasks()
                self.root.update()
            except Exception:
                self.close()

    def close(self) -> None:
        if self.root is not None:
            try:
                self.root.destroy()
            except Exception:
                pass
            self.root = None

def _analysis_cache_path(game: dict, research_only: bool = False) -> Path:
    """Stable local cache key for a specific matchup and kickoff."""
    from market_history import instant
    kickoff = instant(game.get("event_start_utc"))
    if game.get("event_id") and kickoff:
        identity = json.dumps([game.get("sport","nfl"), str(game["event_id"]), kickoff.isoformat()], separators=(",",":"))
    else:
        # Only legacy rows lacking a normalized event identity use the old key.
        identity = "|".join((
            str(game.get("Away Team", "")),
            str(game.get("Home Team", "")),
            str(game.get("Game Date (ET)", "")),
        ))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    filename = f"{digest}.research-only.json" if research_only else f"{digest}.json"
    return application_directory() / ("college_analysis_cache" if game.get("sport") == "college" else "analysis_cache") / filename


def _save_cached_analysis(game: dict, analysis: dict) -> None:
    path = _analysis_cache_path(game, research_only=analysis.get("research_mode") == "research_only_no_sportsbook_odds")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        payload = json.dumps(analysis, ensure_ascii=False, indent=2)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def _cached_analysis_is_complete(cached: dict | None) -> bool:
    """Only reuse versioned cache entries that contain at least one usable analysis section."""
    if not isinstance(cached, dict) or cached.get("analysis_version") != 27:
        return False
    picks = cached.get("picks")
    scorers = cached.get("touchdown_scorers")
    structurally_complete = (
        isinstance(picks, list)
        and len(picks) >= 5
        and all(
            isinstance(item, dict)
            and item.get("market_type") == "Player Prop"
            and item.get("market_source")
            and item.get("market_line")
            and item.get("market_quote_verified") is True
            and "NOT VERIFIED" not in str(item.get("market_line") or "").upper()
            for item in picks
        )
        and isinstance(scorers, list)
        and len(scorers) == 3
        and all(
            isinstance(item, dict)
            and item.get("market_source")
            and item.get("market_line")
            and "NOT VERIFIED" not in str(item.get("market_line") or "").upper()
            for item in scorers
        )
        and isinstance(cached.get("statistical_game_analysis"), dict)
        and cached.get("analysis_quality_status") == "COMPLETE"
        and isinstance(cached.get("player_research_summary"), list)
        and bool(cached.get("ai_provider"))
    )
    if not structurally_complete:
        return False
    usable_sections = (
        "picks", "touchdown_scorers", "injury_impact",
    )
    return any(
        isinstance(cached.get(section), list) and bool(cached[section])
        for section in usable_sections
    )


def _load_cached_analysis(game: dict) -> dict:
    path = _analysis_cache_path(game)
    if not path.is_file():
        raise FileNotFoundError(
            f"No saved AI analysis exists for {game['Away Team']} at {game['Home Team']}. "
            "Run a normal update once to generate and cache it."
        )
    analysis = json.loads(path.read_text(encoding="utf-8"))
    if not _cached_analysis_is_complete(analysis):
        raise ValueError(
            "The saved analysis is outdated or incomplete for the current free-tier format. "
            "Run a normal update without --reuse-cache to refresh it."
        )
    gaps = list(analysis.get("data_gaps", []))
    gaps.append(
        "CACHED ANALYSIS: This research was reused without an AI API call. "
        "Player availability, injuries, weather, usage, and sportsbook markets have not been refreshed."
    )
    analysis["data_gaps"] = gaps
    analysis["cache_reused"] = True
    return analysis



def filter_sunday_games(games: list[dict], enabled: bool = True) -> list[dict]:
    """Keep games whose kickoff date is Sunday in US Eastern time."""
    if not enabled:
        return games
    sunday_games = []
    for game in games:
        kickoff = str(game.get("event_start_utc") or "").strip()
        try:
            kickoff_dt = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
            is_sunday = kickoff_dt.astimezone(ET).weekday() == 6
        except (ValueError, AttributeError):
            is_sunday = str(game.get("Game Date (ET)", "")).strip().casefold().startswith("sun")
        if is_sunday:
            sunday_games.append(game)
    if not sunday_games:
        raise ValueError("No Sunday games were found in the selected NFL week.")
    return sunday_games


def filter_requested_matchup(games: list[dict], arguments: list[str]) -> list[dict]:
    """Optionally limit an update to one named matchup for focused testing."""
    if "--matchup" not in arguments:
        return games
    index = arguments.index("--matchup")
    if index + 1 >= len(arguments) or arguments[index + 1].startswith("--"):
        raise ValueError('Use --matchup "Away Team at Home Team" to select one game.')
    requested = arguments[index + 1].strip().casefold()
    requested_sides = [
        side.strip() for side in requested.split(" at ", maxsplit=1)
    ]

    def team_matches(requested_team: str, full_team: str) -> bool:
        """Allow a nickname or city portion as well as the full team name."""
        normalized_team = full_team.casefold().strip()
        return bool(requested_team) and (
            requested_team in normalized_team or normalized_team in requested_team
        )

    matches = []
    for game in games:
        away = str(game.get("Away Team", "")).casefold()
        home = str(game.get("Home Team", "")).casefold()
        if len(requested_sides) == 2:
            is_match = (
                team_matches(requested_sides[0], away)
                and team_matches(requested_sides[1], home)
            )
        else:
            matchup = f"{away} at {home}"
            is_match = requested in matchup
        if is_match:
            matches.append(game)
    if not matches:
        available = ", ".join(
            f"{game['Away Team']} at {game['Home Team']}" for game in games
        )
        raise ValueError(
            f"No matchup matched {arguments[index + 1]!r}. Available games: {available}"
        )
    return matches


def requested_week(arguments: list[str]) -> int | None:
    """Read an optional --week N selector without confusing it with --matchup."""
    if "--week" not in arguments:
        return None
    index = arguments.index("--week")
    if index + 1 >= len(arguments) or arguments[index + 1].startswith("--"):
        raise ValueError("Use --week 1 through 18 to select an NFL regular-season week.")
    try:
        week = int(arguments[index + 1])
    except ValueError as exc:
        raise ValueError("The --week value must be an integer from 1 through 18.") from exc
    if not 1 <= week <= 18:
        raise ValueError("The --week value must be an integer from 1 through 18.")
    return week


def estimate_odds_api_max_credits(games: list[dict]) -> int:
    """Worst-case upper bound including discovery for each of the three odds passes."""
    # Pass 1, optional player supplement, and optional first-TD pass each
    # perform their own /markets discovery request before fetching odds.
    per_game = (
        3 + len(GAME_MARKETS) + len(PASS1_MARKETS)
        + len(SUPPLEMENTAL_PLAYER_MARKETS) + len(PASS2_TD_MARKETS)
    )
    return sum(1 for game in games if not game_is_no_longer_pregame(game)) * per_game


def main() -> int:
    reset_odds_api_run_state()
    reset_provider_run_state()
    reset_research_cache()
    log_path = application_directory() / "Betting_Spreads.log"
    try:
        command_args = list(sys.argv[1:])
        if (not command_args or command_args == ["--gui"]) and not getattr(sys, "frozen", False):
            from unified_gui import launch
            launch()
            return 0
        college = False
        day = None
        cfp_only = "--cfp-only" in command_args
        top25_only = "--all-college-games" not in command_args
        if cfp_only and not top25_only:
            raise ValueError("--cfp-only and --all-college-games are mutually exclusive.")
        if "--sport" in command_args:
            index = command_args.index("--sport")
            if index + 1 >= len(command_args) or command_args[index+1] not in {"nfl", "college"}:
                raise ValueError("Use --sport nfl or --sport college.")
            college = command_args[index+1] == "college"
        elif not command_args:
            sport, day, top25_only, no_odds_gui, no_ai_gui = select_sport_gui()
            college = sport == "college"
            if no_odds_gui:
                command_args.append("--no-odds-api")
            if no_ai_gui:
                command_args.append("--no-ai")
        if "--date" in command_args:
            index = command_args.index("--date")
            if index + 1 >= len(command_args):
                raise ValueError("Use --date YYYY-MM-DD.")
            day = date.fromisoformat(command_args[index+1])
        if not college and (day or cfp_only or not top25_only):
            raise ValueError("--date, --cfp-only and --all-college-games require --sport college.")
        if college:
            log_path = application_directory() / "College_Football.log"
            if any(f in command_args for f in ("--week", "--sunday-only", "--history-only", "--reuse-cache", "--refresh-incomplete")):
                raise ValueError("College mode uses --date/--cfp-only and fresh research; NFL week/history/cache flags are not supported.")
        if "--history-only" in command_args:
            db = application_directory() / DB_NAME
            settled, errors = settle_pending(db, _get_json)
            rows = history_rows(db)
            output = application_directory() / "NFL_Research_History.xlsx"
            workbook = Workbook()
            _write_history_sheet(workbook, rows, standalone=True)
            workbook.save(output)
            print(f"Research history: {len(rows)} frozen selections; {settled} newly graded; {errors} result requests failed.")
            for season, week, strategy, version, market, hits, misses, pushes, voids, conditional, unresolved, pending, rate in summarize_by_week(rows):
                if market == "All":
                    rate_text = f"{rate:.1%}" if rate is not None else "not yet available"
                    print(f"Season {season} Week {week} | {strategy} (v{version}): "
                          f"{hits} hits, {misses} misses, {pushes} pushes, {voids} voids, "
                          f"{conditional} conditional reviews, {unresolved} unresolved, {pending} pending; hit rate {rate_text}")
            print(f"Saved to: {output}\nNo AI or Odds API requests made.")
            return 0
        reuse_cache = "--reuse-cache" in sys.argv[1:]
        refresh_incomplete = "--refresh-incomplete" in sys.argv[1:]
        selected_week = requested_week(sys.argv[1:])
        if reuse_cache and "--no-odds-api" in sys.argv[1:]:
            raise ValueError("--reuse-cache cannot be combined with --no-odds-api; run fresh research to generate unverified suggestions.")
        no_ai = "--no-ai" in command_args
        if no_ai and "--no-odds-api" not in command_args:
            raise ValueError("--no-ai requires --no-odds-api.")
        if college:
            games, season, week = fetch_college_games(day, cfp_only, top25_only=top25_only)
        else:
            data = fetch_scoreboard(week=selected_week)
            games, season, week = extract_games(data)
            games = filter_sunday_games(games, "--sunday-only" in command_args)
        games = filter_requested_matchup(games, command_args)
        if "--event-ids" in command_args:
            from unified_plan import filter_event_ids, pregame_event
            index = command_args.index("--event-ids")
            if index + 1 >= len(command_args):
                raise ValueError("--event-ids requires a comma-separated selection.")
            games = filter_event_ids(games, command_args[index+1])
            if any(not pregame_event(g) for g in games):
                raise ValueError("A selected event is no longer pregame; refresh the selection.")
        if not sys.argv[1:] or not any(flag in sys.argv[1:] for flag in ('--matchup', '--week', '--sunday-only', '--reuse-cache', '--refresh-incomplete', '--no-gui', '--no-odds-api', '--date', '--cfp-only', '--all-college-games')):
            games = select_games_gui(games)
        use_odds_api = "--no-odds-api" not in command_args
        if not reuse_cache:
            if use_odds_api:
                ensure_configured()
            cli_mode = any(
                flag in command_args
                for flag in ("--matchup", "--week", "--sunday-only", "--refresh-incomplete", "--no-gui", "--no-odds-api")
            )
            if use_odds_api:
                ensure_api_key_configured(use_gui=not cli_mode)
            else:
                print("The Odds API disabled by --no-odds-api; research-only prop suggestions will be used.", flush=True)
        odds_preflight = (
            get_credit_status(refresh=True)
            if use_odds_api and not reuse_cache else
            {"status": "disabled" if not use_odds_api else "not_checked"}
        )
        estimated_odds_max = estimate_odds_api_max_credits(games) if use_odds_api else 0
        if use_odds_api and odds_preflight.get("status") == "live":
            remaining = odds_preflight.get("requests_remaining")
            reserve = int(__import__('os').environ.get('ODDS_API_RESERVE_CREDITS', '25'))
            print(
                f"Odds API credit monitor: {remaining if remaining is not None else 'unknown'} credits remaining; "
                f"conservative maximum for this slate: {estimated_odds_max}; "
                f"{reserve} credits protected as reserve.",
                flush=True,
            )
        elif use_odds_api and odds_preflight.get("status") == "stale_or_unavailable":
            print("Odds API credit monitor could not refresh live balance: " + str(odds_preflight.get("message", "unknown")), flush=True)
        analyses = []
        failures = []
        history_db = application_directory() / DB_NAME if not use_odds_api and not college else None
        recorded = 0
        history_warning = ""
        progress_window = ProgressWindow(len(games))
        try:
            for index, game in enumerate(games, 1):
                matchup = f"{game['Away Team']} at {game['Home Team']}"
                progress_window.update(index, len(games), matchup)
                if game_is_no_longer_pregame(game):
                    analyses.append({
                        "summary": "This game is already live or completed. Pregame recommendations were intentionally skipped.",
                        "game_script": "",
                        "picks": [],
                        "touchdown_scorers": [],
                        "data_gaps": ["No pregame betting analysis is generated after kickoff."],
                        "sources": [],
                    })
                    continue
                if sys.stdout is not None:
                    print(f"Researching {index} of {len(games)}: {matchup}", flush=True)
                research = None
                try:
                    if reuse_cache:
                        analysis = _load_cached_analysis(game)
                    elif refresh_incomplete:
                        cache_path = _analysis_cache_path(game)
                        cached = json.loads(cache_path.read_text(encoding="utf-8")) if use_odds_api and cache_path.is_file() else None
                        is_complete = use_odds_api and _cached_analysis_is_complete(cached)
                        if is_complete:
                            analysis = _load_cached_analysis(game)
                        else:
                            research = collect_college_research(game) if college else collect_game_research(game)
                            try:
                                attach_sportsbook_quotes(game, research, use_odds_api=use_odds_api)
                            except Exception as odds_exc:
                                research["verified_player_prop_markets"] = []
                                research["verified_sportsbook_game_markets"] = []
                                research["odds_api_status"] = f"unavailable: {odds_exc}"
                                research["research_text"] += f"\n\nTHE ODDS API UNAVAILABLE: {odds_exc}. Do not claim sportsbook quotes are verified."
                            if no_ai:
                                research["ai_enabled"] = False
                            analysis = analyze_game(game, prepare_context(game, research, _research_player_usage(research.get("research_text", ""))))
                    else:
                        research = collect_college_research(game) if college else collect_game_research(game)
                        try:
                            attach_sportsbook_quotes(game, research, use_odds_api=use_odds_api)
                        except Exception as odds_exc:
                            research["verified_player_prop_markets"] = []
                            research["verified_sportsbook_game_markets"] = []
                            research["odds_api_status"] = f"unavailable: {odds_exc}"
                            research["research_text"] += f"\n\nTHE ODDS API UNAVAILABLE: {odds_exc}. Do not claim sportsbook quotes are verified."
                        if no_ai:
                            research["ai_enabled"] = False
                        analysis = analyze_game(game, prepare_context(game, research, _research_player_usage(research.get("research_text", ""))))
                    if research:
                        attach_output(analysis, research)
                        analysis["statistical_game_analysis"] = build_statistical_game_analysis(
                            game, research
                        )
                        analysis["team_statistics"] = research.get("team_statistics", {})
                        analysis["team_recent_results"] = research.get("team_recent_results", {})
                        analysis["team_ats_records"] = research.get("team_ats_records", {})
                        analysis["verified_sportsbook_game_markets"] = research.get(
                            "verified_sportsbook_game_markets", []
                        )
                        _save_cached_analysis(game, analysis)
                    analyses.append(analysis)
                    if history_db is not None and not analysis.get("cache_reused"):
                        try:
                            recorded += record_pregame(history_db, game, analysis, season, week)
                        except Exception as history_exc:
                            history_warning = f"History snapshot unavailable: {history_exc}"
                except Exception as exc:
                    failures.append(f"{matchup}: {exc}")
                    fallback_analysis = {
                        "summary": (
                            "AI analysis was unavailable. Independent NFL research was collected "
                            "where possible; see the research evidence and source links below."
                            if research else
                            "AI research could not be completed and no independent research was available."
                        ),
                        "game_script": "No AI-generated game script is available for this matchup.",
                        "picks": [],
                        "touchdown_scorers": [],
                        "data_gaps": [str(exc)],
                        "sources": list(research.get("sources", [])) if research else [],
                        "independent_research": research.get("research_text", "") if research else "",
                        "ai_provider": "Unavailable",
                        "research_mode": "independent_research_only" if research else "unavailable",
                    }
                    if research:
                        if research.get("contract_incentive_context"):
                            fallback_analysis["contract_incentive_context"] = research["contract_incentive_context"]
                        fallback_analysis["statistical_game_analysis"] = build_statistical_game_analysis(
                            game, research
                        )
                    analyses.append(fallback_analysis)
        finally:
            progress_window.close()

        history = None
        settled = history_errors = 0
        if history_db is not None:
            try:
                settled, history_errors = settle_pending(history_db, _get_json)
                history = history_rows(history_db)
            except Exception as history_exc:
                history_warning = f"History refresh unavailable: {history_exc}"
        output = write_workbook(games, analyses, season, week, history=history)
        success_count = (len(games) - len(failures) if use_odds_api and not college else
                         sum(bool(a.get("ai_providers_used")) for a in analyses))
        message = (
            f"{'College Football' if college else 'NFL'} Season {season}, {'Slate' if college else 'Week'} {week}\n"
            f"{len(games)} matchups exported.\n"
            f"AI analysis completed for {success_count} of {len(games)} games.\n"
            + ("Cached analysis reused; no AI API calls were made.\n" if reuse_cache else
               "Only missing/incomplete cache entries were refreshed; complete entries were reused.\n" if refresh_incomplete else
               ("Fresh independent research completed with The Odds API disabled; prop suggestions are unverified.\n" if not use_odds_api else
                "Fresh independent research and AI analysis completed; results were saved to the local cache.\n"))
            + f"\nSaved to:\n{output}"
        )
        if not use_odds_api:
            if history is not None:
                message += (f"\n\nHistorical tracker: {recorded} new frozen pregame selections; "
                            f"{settled} newly graded; {len(history)} total selections; {history_errors} result requests failed."
                            " Paired AI/baseline results are separate from standalone no-AI results.")
            if history_warning:
                message += "\n" + history_warning
            pregame = [(game, analysis) for game, analysis in zip(games, analyses)
                       if not game_is_no_longer_pregame(game)]
            target = 5
            covered = sum(len(a.get("research_based_picks") or []) >= target for _, a in pregame)
            td_covered = sum(len(a.get("research_based_touchdown_scorers") or []) >= 3 for _, a in pregame)
            complete = sum(len(a.get("research_based_picks") or []) >= target and len(a.get("research_based_touchdown_scorers") or []) >= 3 for _, a in pregame)
            fallback_games = sum(bool(a.get("research_fallback_count") or a.get("research_td_fallback_count")) for _, a in pregame)
            message += (f"\n\nResearch prop coverage: {covered}/{len(pregame)} pregame matchups with at least {target} props"
                        f" ({fallback_games} received historical fallback ideas)."
                        f"\nResearch TD coverage: {td_covered}/{len(pregame)} pregame matchups with 3 TD candidates."
                        f"\nComplete research coverage: {complete}/{len(pregame)} pregame matchups.")
            sides = [str(p.get("play_threshold") or "").split(" ", 1)[0].casefold()
                     for _, a in pregame for p in a.get("research_based_picks", [])]
            message += f"\nResearch prop sides: {sides.count('over')} Over, {sides.count('under')} Under; no forced balance."
            rest_entries = [entry for _, a in pregame for entry in a.get("starter_rest_context", [])]
            if rest_entries:
                confirmed_rest_count = sum(r["level"] == "confirmed_rest" for e in rest_entries for r in e["reports"])
                workload_risk_count = sum(r["level"] == "workload_risk" for e in rest_entries for r in e["reports"])
                message += (f"\nLate-season review: {len(rest_entries)//2} pregame matchups checked; "
                            f"{confirmed_rest_count} named nonparticipation reports; {workload_risk_count} workload-risk reports. "
                            "Clinching a playoff berth alone does not imply rest.")
            conditional_count = sum(a.get("research_availability_contingencies", 0) for _, a in pregame)
            if conditional_count:
                message += (f"\nAvailability contingencies: {conditional_count} questionable or rest-risk player/market selections marked conditional; "
                            "eligible separate reserves or an explicit no-reserve warning are listed in the workbook.")
            comparisons = [a["research_ai_comparison"] for _, a in pregame
                           if a.get("research_ai_comparison", {}).get("enabled")]
            if comparisons:
                totals = {key: sum(c.get(key, 0) for c in comparisons) for key in (
                    "props_submitted", "props_validated", "props_rejected", "props_ai_selected",
                    "props_novel", "props_baseline_overlap", "props_matchup_context_selected", "td_submitted", "td_validated",
                    "td_rejected", "td_ai_selected", "td_baseline_overlap", "td_matchup_context_selected",
                    "offered_prop_options", "offered_alternative_options", "offered_new_market_options", "offered_context_prop_options",
                    "offered_td_options", "offered_context_td_options", "td_prop_player_overlap", "td_zero_recent_selected",
                    "novel_market_count", "novel_threshold_count", "invalid_factor_references")}
                message += (f"\nAI matchup discovery: {totals['props_validated']}/{totals['props_submitted']} submitted props validated; "
                            f"{totals['props_ai_selected']} selected, {totals['props_novel']} new market/threshold ideas; "
                            f"{totals['novel_market_count']} new player markets, {totals['novel_threshold_count']} alternate thresholds; "
                            f"{totals['props_matchup_context_selected']} with contextual factors; "
                            f"{totals['props_baseline_overlap']} final prop selections overlap with baseline. "
                            f"TDs: {totals['td_validated']}/{totals['td_submitted']} validated, "
                            f"{totals['td_ai_selected']} AI-selected, {totals['td_matchup_context_selected']} with contextual factors, "
                            f"{totals['td_baseline_overlap']} baseline overlap. "
                            "Agreement and novelty do not measure predictive accuracy.")
                message += (f"\nAI option audit: {totals['offered_prop_options']} player-prop options; "
                            f"{totals['offered_alternative_options']} alternatives ({totals['offered_new_market_options']} different player-market options), "
                            f"{totals['offered_context_prop_options']} with applicable matchup factors; "
                            f"{totals['offered_td_options']} TD options; invalid optional factor references omitted: "
                            f"{totals['invalid_factor_references']}.")
                message += (f"\nIndependent TD audit: {totals['offered_context_td_options']}/{totals['offered_td_options']} offered with matchup context; "
                            f"{totals['td_prop_player_overlap']} TD selections also appear in player props; "
                            f"{totals['td_zero_recent_selected']} TD selections with zero recent scoring games.")
                reasons = {}
                for comparison in comparisons:
                    for reason, count in comparison.get("rejection_reasons", {}).items():
                        reasons[reason] = reasons.get(reason, 0) + count
                if reasons:
                    message += "\nAI proposal rejections: " + "; ".join(f"{reason}={n}" for reason, n in sorted(reasons.items()))
            for game, analysis in pregame:
                count = len(analysis.get("research_based_picks") or [])
                td_count = len(analysis.get("research_based_touchdown_scorers") or [])
                weather_status = (analysis.get("game_weather") or {}).get("status", "unavailable")
                message += (f"\n  {game['Away Team']} at {game['Home Team']}: {count} research props; {td_count} TD candidates; weather: {weather_status}"
                            + (" — evidence/analysis shortfall" if count < target or td_count < 3 else ""))
                comparison = analysis.get("research_ai_comparison", {})
                if comparison.get("enabled"):
                    message += (f"; offered/validated/selected/novel props: {comparison.get('offered_prop_options', 0)}/"
                                f"{comparison.get('props_validated', 0)}/{comparison.get('props_ai_selected', 0)}/"
                                f"{comparison.get('props_novel', 0)}; context props: {comparison.get('props_matchup_context_selected', 0)}")
        provider_usage = get_provider_usage_stats()
        usage_lines = []
        for provider_name, stats in sorted(provider_usage.items()):
            usage_line = (
                f"{provider_name}: {stats['requests']} request(s), "
                f"{stats['prompt_characters']:,} prompt characters"
            )
            if stats["prompt_tokens"] or stats["completion_tokens"]:
                usage_line += (
                    f", {stats['prompt_tokens']:,} input tokens, "
                    f"{stats['completion_tokens']:,} output tokens"
                )
            usage_lines.append(usage_line)
        usage_report = "\n".join(usage_lines) or "No AI provider requests were made."
        configured_names = sorted({
            name for analysis in analyses
            for name in analysis.get("ai_providers_configured", [])
        })
        used_names = sorted({
            name for analysis in analyses
            for name in analysis.get("ai_providers_used", [])
        })
        provider_failures = [
            failure
            for analysis in analyses
            for failure in analysis.get("ai_provider_failures", [])
        ]
        provider_summary = (
            f"Configured: {', '.join(configured_names) or 'none recorded'}\n"
            f"Used: {', '.join(used_names) or 'none recorded'}"
        )
        if provider_failures:
            provider_summary += "\nProvider fallback notices (individual attempts; see completed matchup counts): " + " | ".join(provider_failures)
        message += f"\n\nAI provider ensemble:\n{provider_summary}\n\nProvider API usage:\n{usage_report}"
        odds_usage = get_run_usage_stats()
        message += (
            "\n\nOdds API credit monitor:\n"
            f"Preflight status: {odds_preflight.get('status', 'not checked')}\n"
            f"Credits remaining (preflight): {odds_preflight.get('requests_remaining', 'unknown')}\n"
            f"Conservative maximum estimate for selected slate: {estimated_odds_max}\n"
            f"API requests this run: {odds_usage.get('requests', 0)}\n"
            f"Credits charged this run (from x-requests-last): {odds_usage.get('credits_used', 0)}\n"
            f"Latest reported remaining: {odds_usage.get('requests_remaining', 'unknown')}\n"
            f"Protected reserve: {int(__import__('os').environ.get('ODDS_API_RESERVE_CREDITS', '25'))} "
            "credits (configurable with ODDS_API_RESERVE_CREDITS)."
            if use_odds_api else
            "\n\nOdds API credit monitor: disabled by user (--no-odds-api)."
        )
        if failures:
            message += f"\n\n{len(failures)} matchup analyses failed. See {log_path.name}."
        log_path.write_text(message + ("\n\n" + "\n".join(failures) if failures else "") + "\n", encoding="utf-8")
        if sys.stdout is not None:
            print(message)
        show_macos_alert("Betting Spreads updated", message)
        return 0
    except Exception as exc:
        details = f"Update failed: {exc}\n\n{traceback.format_exc()}"
        log_path.write_text(details, encoding="utf-8")
        if sys.stderr is not None:
            print(details, file=sys.stderr)
        show_macos_alert("Betting Spreads — update failed", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
