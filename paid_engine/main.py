#!/usr/bin/env python3
"""Download NFL matchups and generate AI-assisted, research-backed betting analysis."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import ssl
import sqlite3
import sys
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import certifi
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
from openpyxl.utils import get_column_letter

from ai_analysis import analyze_game, get_api_key
from game_selector import select_games_gui
from paid_context import ContextCollector
from game_weather import _get_json
from market_history import read_for_game, compact_context, workbook_sheet as market_history_sheet
from market_value import add_sheet as value_watch_sheet
from paid_history import (DB_NAME as PAID_HISTORY_DB, WORKBOOK_NAME as PAID_HISTORY_WORKBOOK,
                          add_history_sheet, history_rows, record_pregame, settle_pending,
                          summarize as summarize_history, write_history_workbook)

ESPN_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
HEADERS = {"User-Agent": "Betting-Spreads/2.0 (NFL matchup analysis exporter)"}
ET = ZoneInfo("America/New_York")


def _safe_print(*args, **kwargs) -> None:
    """Best-effort console output; a closed pipe must not interrupt analysis."""
    try:
        print(*args, **kwargs)
    except (BrokenPipeError, OSError, ValueError):
        pass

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


def fetch_scoreboard(week: int | None = None, season: int | None = None) -> dict:
    url = ESPN_URL
    if week is not None:
        # January regular-season games belong to the previous calendar year's season.
        season = season if season is not None else datetime.now(ET).year - (datetime.now(ET).month == 1)
        url += "?" + urllib.parse.urlencode({"dates": season, "seasontype": 2, "week": week})
    request = urllib.request.Request(url, headers=HEADERS)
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
            "Game Date (ET)": kickoff_text,
            "event_start_utc": kickoff,
            "event_id": event.get("id"),
            "away_team_id": away.get("team", {}).get("id"),
            "home_team_id": home.get("team", {}).get("id"),
            "away_team_abbreviation": away.get("team", {}).get("abbreviation"),
            "home_team_abbreviation": home.get("team", {}).get("abbreviation"),
            "season": season, "week": week,
            "season_type": (event.get("season") or data.get("season") or {}).get("type"),
            "venue": competition.get("venue") or {},
            "scoreboard_url": ESPN_URL,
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
    status = str(game.get("Game Status", "")).lower()
    # A stale scoreboard must not trigger a paid request after scheduled kickoff.
    from late_season import parse_time
    kickoff = parse_time(game.get("event_start_utc"))
    return (kickoff is not None and datetime.now(ET) >= kickoff) or any(marker in status for marker in (
        "final", "completed", "in progress", "halftime", "quarter", "overtime",
        "cancelled", "canceled", "postponed"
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

    sheet.merge_cells("A1:J1")
    sheet["A1"] = f"{game['Away Team']} at {game['Home Team']} — AI Betting Analysis"
    sheet["A1"].font = Font(bold=True, size=15, color="FFFFFF")
    sheet["A1"].fill = navy
    sheet["A1"].alignment = Alignment(horizontal="center")
    sheet.row_dimensions[1].height = 28

    sheet.merge_cells("A2:J2")
    sheet["A2"] = (
        f"Kickoff: {game.get('Game Date (ET)', 'Unknown')} | "
        f"ESPN game line: {game.get('Betting Line', 'Unavailable')}"
    )
    sheet["A2"].font = Font(italic=True, color="17365D")
    sheet["A2"].alignment = Alignment(wrap_text=True)

    if analysis.get("cache_reused"):
        sheet.merge_cells("A3:J3")
        sheet["A3"] = (
            "CACHED ANALYSIS — research has not been refreshed for current injuries, "
            "player availability, weather, or sportsbook markets."
        )
        sheet["A3"].font = Font(italic=True, color="9C6500")
        sheet["A3"].alignment = Alignment(wrap_text=True)

    sheet["A4"] = "MATCHUP SUMMARY"
    sheet["A4"].font = white_bold
    sheet["A4"].fill = navy
    sheet.merge_cells("A4:J4")
    sheet.merge_cells("A5:J6")
    sheet["A5"] = analysis.get("summary", "No summary returned.")
    sheet["A5"].alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[5].height = 38
    sheet.row_dimensions[6].height = 28

    sheet["A8"] = "EXPECTED GAME SCRIPT"
    sheet["A8"].font = white_bold
    sheet["A8"].fill = navy
    sheet.merge_cells("A8:J8")
    sheet.merge_cells("A9:J10")
    sheet["A9"] = analysis.get("game_script", "")
    sheet["A9"].alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[9].height = 40
    sheet.row_dimensions[10].height = 25

    sheet["A12"] = "TOP BETTING OPPORTUNITIES"
    sheet["A12"].font = white_bold
    sheet["A12"].fill = navy
    sheet.merge_cells("A12:J12")
    headers = [
        "Rank", "Type", "Player / Team", "Recommended Bet", "Verified Market Line",
        "Model Play Threshold", "Estimated Hit Probability", "Confidence (1–10)",
        "Statistical Rationale", "Risk Factors",
    ]
    for col, value in enumerate(headers, 1):
        cell = sheet.cell(row=13, column=col, value=value)
        _style_header(cell)
    picks = analysis.get("picks", [])
    if not picks:
        sheet.merge_cells("A14:J14")
        sheet["A14"] = "No bets met the analyst's evidence threshold for this matchup."
        sheet["A14"].alignment = Alignment(wrap_text=True)
    for row_num, pick in enumerate(picks, 14):
        values = [
            pick.get("rank", row_num - 13), pick.get("market_type", ""),
            pick.get("player_or_team", ""), pick.get("bet_description", ""),
            pick.get("market_line", "Not verified"), pick.get("play_threshold", ""),
            f"{pick.get('estimated_hit_probability', 0):.1f}%",
            pick.get("confidence", ""), pick.get("statistical_rationale", ""),
            pick.get("risk_factors", ""),
        ]
        for col, value in enumerate(values, 1):
            cell = sheet.cell(row=row_num, column=col, value=value)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(bottom=thin_gray)
            if row_num % 2 == 0:
                cell.fill = light
        sheet.row_dimensions[row_num].height = 82

    td_start = max(16, 14 + len(picks) + 2)
    sheet.cell(td_start, 1, "ANYTIME TOUCHDOWN SCORERS")
    sheet.cell(td_start, 1).font = white_bold
    sheet.cell(td_start, 1).fill = navy
    sheet.merge_cells(start_row=td_start, start_column=1, end_row=td_start, end_column=7)
    td_headers = ["Rank", "Player", "Team", "Estimated TD Probability", "Confidence (1–10)", "Rationale", "Risk Factors", "Independent price (if captured)", "Break-even", "Price source"]
    for col, value in enumerate(td_headers, 1):
        _style_header(sheet.cell(td_start + 1, col, value))
    scorers = analysis.get("touchdown_scorers", [])
    if not scorers:
        sheet.merge_cells(start_row=td_start + 2, start_column=1, end_row=td_start + 2, end_column=7)
        sheet.cell(td_start + 2, 1, "No touchdown scorer met the evidence threshold.")
    for row_num, scorer in enumerate(scorers, td_start + 2):
        values = [
            scorer.get("rank", row_num - td_start - 1), scorer.get("player", ""),
            scorer.get("team", ""), f"{scorer.get('estimated_td_probability', 0):.1f}%",
            scorer.get("confidence", ""), scorer.get("rationale", ""),
            scorer.get("risk_factors", ""), scorer.get("independent_price", "Not independently captured"),
            (f"{scorer['independent_price_break_even']:.1f}%" if scorer.get("independent_price_break_even") is not None else ""),
            scorer.get("independent_price_source", ""),
        ]
        for col, value in enumerate(values, 1):
            cell = sheet.cell(row=row_num, column=col, value=value)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(bottom=thin_gray)
            if row_num % 2 == 0:
                cell.fill = light
        sheet.row_dimensions[row_num].height = 65

    gap_row = td_start + max(len(scorers), 1) + 4
    sheet.cell(gap_row, 1, "DATA LIMITATIONS")
    sheet.cell(gap_row, 1).font = white_bold
    sheet.cell(gap_row, 1).fill = navy
    sheet.merge_cells(start_row=gap_row, start_column=1, end_row=gap_row, end_column=10)
    gaps = analysis.get("data_gaps", [])
    sheet.merge_cells(start_row=gap_row + 1, start_column=1, end_row=gap_row + 2, end_column=10)
    sheet.cell(gap_row + 1, 1, "\n".join(f"• {gap}" for gap in gaps) if gaps else "No material data gaps were reported.")
    sheet.cell(gap_row + 1, 1).alignment = Alignment(wrap_text=True, vertical="top")

    for key, title in EXTRA_SECTIONS:
        sheet.append([])
        sheet.append([title])
        row = sheet.max_row
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=10)
        sheet.cell(row, 1).font = white_bold
        sheet.cell(row, 1).fill = navy
        sheet.append(headers)
        for cell in sheet[sheet.max_row]:
            _style_header(cell)
        for pick in analysis.get(key, []):
            sheet.append([pick.get("rank"), pick.get("market_type"), pick.get("player_or_team"),
                          pick.get("bet_description"), pick.get("market_line"), pick.get("play_threshold"),
                          pick.get("estimated_hit_probability"), pick.get("confidence"),
                          pick.get("statistical_rationale"), pick.get("risk_factors")])
            for cell in sheet[sheet.max_row]:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            sheet.row_dimensions[sheet.max_row].height = 82
        if not analysis.get(key):
            sheet.append(["No evidence-backed candidates returned."])

    sheet.append([])
    sheet.append(["TOP INJURY / NEWS IMPACT"])
    row = sheet.max_row
    sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=10)
    sheet.cell(row, 1).font = white_bold
    sheet.cell(row, 1).fill = navy
    news_keys = ("player", "team", "development", "affected_players_or_units",
                 "analytical_impact", "status", "reported_at", "source_url")
    sheet.append(["Player", "Team", "Development", "Affected players / units",
                  "Analytical impact", "Status", "Reported", "Source"])
    for cell in sheet[sheet.max_row]:
        _style_header(cell)
    for item in analysis.get("injury_news_impact", []):
        sheet.append([item.get(key, "") for key in news_keys])
        for cell in sheet[sheet.max_row]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.row_dimensions[sheet.max_row].height = 100
        url = item.get("source_url", "")
        if url.startswith(("https://", "http://")):
            sheet.cell(sheet.max_row, 8).hyperlink = url
    if not analysis.get("injury_news_impact"):
        sheet.append(["No top-impact news returned, or older cached analysis."])

    if "independent_context" in analysis:
        context = analysis.get("independent_context") or {}
        row = sheet.max_row + 2
        sheet.cell(row, 1, "INDEPENDENT WEATHER AND STARTER-REST EVIDENCE")
        sheet.cell(row, 1).font = white_bold
        sheet.cell(row, 1).fill = navy
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=10)
        weather = context.get("weather") or {}
        lines = ["As of: " + str(context.get("as_of", "Unavailable")),
                 "Weather: " + str(weather.get("conditions", "Unavailable")),
                 str(weather.get("implications", ""))]
        for team in context.get("starter_rest", []):
            lines.append(str(team["team"]) + ": " + str(team["status"]))
            for report in team.get("reports", []):
                lines.append(f"{report['level']}: {report['player']} — {report['text']} ({report['published'] or 'standings snapshot'})")
        for line in lines:
            row += 1
            sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=10)
            sheet.cell(row, 1, line).alignment = Alignment(wrap_text=True, vertical="top")
            sheet.row_dimensions[row].height = 42

    from market_value import write_matchup_watch
    from contract_incentives import write_section as write_incentive_section
    next_row = write_incentive_section(sheet,sheet.max_row+2,analysis.get("contract_incentive_context"),10)
    source_row = write_matchup_watch(sheet, next_row, analysis, 10)
    sheet.cell(source_row, 1, "RESEARCH SOURCES")
    sheet.cell(source_row, 1).font = white_bold
    sheet.cell(source_row, 1).fill = navy
    sheet.merge_cells(start_row=source_row, start_column=1, end_row=source_row, end_column=10)
    sources = analysis.get("sources", []) + (analysis.get("independent_context") or {}).get("sources", [])
    if not sources:
        sheet.cell(source_row + 1, 1, "No source URLs were returned by the research tool.")
    for offset, source in enumerate(sources, 1):
        cell = sheet.cell(source_row + offset, 1, source.get("title", source.get("url", "")))
        cell.hyperlink = source.get("url")
        cell.style = "Hyperlink"

    widths = [8, 15, 22, 30, 22, 28, 18, 16, 58, 42]
    for col, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A14"


EXTRA_SECTIONS = (
    ("sneaky_props", "SNEAKY PROPS"),
    ("game_level_bets", "GAME-LEVEL BETS"),
    ("upset_watch", "UNDERDOG / UPSET WATCH"),
)

def write_overall(workbook, games, analyses):
    sheet = workbook.create_sheet("Best Overall Bets")
    sheet.append(["Research shortlist — confidence ranking, not expected value"])
    sheet.append(["Matchup", "Section", "Player / Team", "Bet", "Reported market line",
                  "Model probability (%)", "Confidence", "Rationale", "Risks"])
    for cell in sheet[2]:
        _style_header(cell)
    candidates = []
    seen = set()
    for game, analysis in zip(games, analyses):
        if game_is_no_longer_pregame(game) or analysis.get("cache_reused"):
            continue
        matchup = f"{game['Away Team']} at {game['Home Team']}"
        for key, title in (("picks", "Top opportunities"),) + EXTRA_SECTIONS:
            for pick in analysis.get(key, []):
                line = str(pick.get("market_line", "")).strip()
                if not line or any(x in line.lower() for x in ("not verified", "unverified", "unavailable", "unknown")):
                    continue
                identity = (matchup, str(pick.get("player_or_team", "")).lower(), str(pick.get("bet_description", "")).lower())
                if identity in seen:
                    continue
                seen.add(identity)
                candidates.append([matchup, title, pick.get("player_or_team"), pick.get("bet_description"),
                                   line+(" — earlier slate capture; refresh" if analysis.get("slate_retained") else ""),
                                   pick.get("estimated_hit_probability", 0), pick.get("confidence", 0),
                                   pick.get("statistical_rationale"), pick.get("risk_factors")])
    candidates.sort(key=lambda row: (row[6], row[5]), reverse=True)
    for row in candidates[:10]:
        sheet.append(row)
        for cell in sheet[sheet.max_row]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.row_dimensions[sheet.max_row].height = 75
    if not candidates:
        sheet.append(["No fresh candidates with reported market lines."])
    for col, width in enumerate([40, 24, 24, 35, 25, 20, 15, 55, 45], 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A3"

def write_workbook(games: list[dict], analyses: list[dict], season: object, week: object, history: list[dict] | None = None) -> Path:
    college = bool(games and games[0].get("sport") == "college")
    experimental = any(game.get("independent_context_enabled") for game in games)
    output = application_directory() / ("CFB_Matchups_Paid.xlsx" if college else "NFL_Weekly_Matchups_Context.xlsx" if experimental else "NFL_Weekly_Matchups.xlsx")
    from slate_accumulation import Slate, scope_for
    def recover_reported(sheet):
        # Paid's shortlist uses displayed reported lines, confidence and
        # estimate, not reconstructed independent quote verification.
        if "CACHED ANALYSIS" in str(sheet["A3"].value or ""):
            return {"analysis":{"cache_reused":True}}
        sections={"TOP BETTING OPPORTUNITIES":"picks", **{title:key for key,title in EXTRA_SECTIONS}}
        analysis={}
        for row in range(1,sheet.max_row+1):
            key=sections.get(sheet.cell(row,1).value)
            if not key:continue
            candidates=[]
            for values in sheet.iter_rows(min_row=row+2,max_col=10,values_only=True):
                if not isinstance(values[0],int):break
                try:
                    probability=float(str(values[6]).rstrip("%"))
                    confidence=float(values[7])
                except (ValueError,TypeError):continue
                if not (0<=probability<=100 and 1<=confidence<=10):continue
                candidates.append({"rank":values[0],"market_type":values[1],"player_or_team":values[2],
                                   "bet_description":values[3],"market_line":values[4],"play_threshold":values[5],
                                   "estimated_hit_probability":probability,"confidence":confidence,
                                   "statistical_rationale":values[8],"risk_factors":values[9]})
            analysis[key]=candidates
        return {"analysis":analysis} if analysis else None
    state=Slate(output,scope_for("college" if college else "nfl",season,week,"paid"),recover_reported)
    state.merge([{"game":g,"payload":{"analysis":a},
                  "failed":game_is_no_longer_pregame(g) or a.get("ai_provider")=="Unavailable" or a.get("analysis_failed") is True}
                 for g,a in zip(games,analyses)])
    workbook=state.workbook
    state.clear("Weekly Matchups","Best Overall Bets","Sportsbook History","Role & Value Watch")
    if history is not None:state.clear("Historical Results")
    sheet=workbook.create_sheet("Weekly Matchups",0)
    sheet.sheet_view.showGridLines = False
    sheet.append(["College Football Matchups — Paid" if college else "NFL Weekly Matchups"])
    sheet.append([
        f"Season: {season}", f"Slate: {week}" if college else f"Week: {week}",
        f"Updated: {datetime.now(ET).strftime('%Y-%m-%d %I:%M %p ET')}",
    ])
    sheet.append([])
    headers = ["Game Date (ET)", "Away Team", "Home Team", "Betting Line", "Game Status", "Last generated UTC", "Slate status"]
    sheet.append(headers)
    for entry in state.entries:
        game=entry["game"]
        sheet.append([game.get(header, "") for header in headers[:5]] + [entry.get("captured") or "Legacy capture",state.display_status(entry)])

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
    for col, width in enumerate([27, 24, 24, 24, 22,28,32], 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A5"
    sheet.auto_filter.ref = f"A4:{get_column_letter(len(headers))}{sheet.max_row}"

    state.render_new(lambda wb,e,used:_write_matchup_sheet(wb,e["game"],e["payload"]["analysis"],used))
    games,analyses=state.ranking_inputs()

    write_overall(workbook, games, analyses)
    if history is not None:
        add_history_sheet(workbook, history)
    market_history_sheet(workbook, games, analyses)
    value_watch_sheet(workbook, games, analyses)
    if state.legacy_count:
        overall=workbook["Best Overall Bets"]
        cell=overall["A1"]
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

def _analysis_cache_path(game: dict) -> Path:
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
    if game.get("independent_context_enabled"):
        identity += "|independent-context-v1"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return application_directory() / ("college_paid_cache" if game.get("sport") == "college" else "analysis_cache") / f"{digest}.json"


def _save_cached_analysis(game: dict, analysis: dict) -> None:
    path = _analysis_cache_path(game)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_cached_analysis(game: dict) -> dict:
    path = _analysis_cache_path(game)
    if not path.is_file():
        raise FileNotFoundError(
            f"No saved AI analysis exists for {game['Away Team']} at {game['Home Team']}. "
            "Run a normal update once to generate and cache it."
        )
    analysis = json.loads(path.read_text(encoding="utf-8"))
    gaps = list(analysis.get("data_gaps", []))
    gaps.append(
        "CACHED ANALYSIS: This research was reused without an OpenAI API call. "
        "Player availability, injuries, weather, usage, and sportsbook markets have not been refreshed."
    )
    analysis["data_gaps"] = gaps
    analysis["cache_reused"] = True
    return analysis



WEEKLY_RESEARCH_CACHE_VERSION = 1
WEEKLY_RESEARCH_TTL_HOURS = 36


def _weekly_research_cache_path(season: object, week: object, weekly_slate: list[dict]) -> Path:
    """Key shared research to the season/week and full slate identity, not selected games."""
    games = sorted(
        (
            str(game.get("Away Team", "")),
            str(game.get("Home Team", "")),
            str(game.get("event_start_utc", "")),
        )
        for game in weekly_slate
    )
    identity = json.dumps(
        {"season": str(season), "week": str(week), "games": games},
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return application_directory() / "weekly_research_cache" / f"{digest}.json"


def _weekly_research_is_usable(
    research: object, season: object, week: object,
    response_sources: list[dict] | None = None,
) -> bool:
    """Reject incomplete, unprovenanced, or internally inconsistent shared evidence."""
    if not isinstance(research, dict) or research.get("verified") is not True:
        return False
    if str(research.get("season")) != str(season) or str(research.get("week")) != str(week):
        return False
    if not str(research.get("as_of", "")).strip() or not str(research.get("slate_observations", "")).strip():
        return False
    urls = research.get("source_urls")
    if not isinstance(urls, list) or not urls or not all(str(url).startswith(("https://", "http://")) for url in urls):
        return False
    if response_sources is not None:
        cited_urls = {str(source.get("url")) for source in response_sources if isinstance(source, dict)}
        if not set(urls).issubset(cited_urls):
            return False
    outcomes = research.get("underdog_outcomes")
    if not isinstance(outcomes, dict):
        return False
    keys = (
        "games_with_decided_underdog_result", "underdog_wins", "underdog_losses",
        "underdog_pushes", "games_with_decided_spread", "underdog_covers",
        "underdog_fails_to_cover", "spread_pushes",
    )
    values = [outcomes.get(key) for key in keys]
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in values):
        return False
    outright_games, wins, losses, pushes, spread_games, covers, misses, spread_pushes = values
    if outright_games <= 0 or spread_games <= 0:
        return False
    if wins + losses != outright_games or covers + misses != spread_games:
        return False
    for key in ("outright_win_rate", "cover_rate"):
        value = outcomes.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 100:
            return False
    if abs(outcomes["outright_win_rate"] - (wins / outright_games * 100)) > 1.1:
        return False
    if abs(outcomes["cover_rate"] - (covers / spread_games * 100)) > 1.1:
        return False
    return True


def _load_weekly_research(season: object, week: object, weekly_slate: list[dict]) -> dict | None:
    path = _weekly_research_cache_path(season, week, weekly_slate)
    if not path.is_file():
        return None
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached.get("cache_version") != WEEKLY_RESEARCH_CACHE_VERSION:
            return None
        generated_at = datetime.fromisoformat(cached["generated_at"])
        if generated_at.tzinfo is None:
            return None
        age = datetime.now(generated_at.tzinfo) - generated_at
        if age < timedelta(0) or age > timedelta(hours=WEEKLY_RESEARCH_TTL_HOURS):
            return None
        research = cached.get("weekly_research")
        if not _weekly_research_is_usable(research, season, week):
            return None
        return research
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _save_weekly_research(
    season: object, week: object, weekly_slate: list[dict], research: dict,
    response_sources: list[dict] | None = None,
) -> bool:
    if not _weekly_research_is_usable(research, season, week, response_sources):
        return False
    path = _weekly_research_cache_path(season, week, weekly_slate)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "cache_version": WEEKLY_RESEARCH_CACHE_VERSION,
            "generated_at": datetime.now(ET).isoformat(),
            "season": season,
            "week": week,
            "weekly_research": research,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except OSError:
        return False


def validate_manifest(manifest):
    from market_history import instant
    from datetime import timezone
    now = datetime.now(timezone.utc)
    timestamp = instant(manifest.get("created_at"))
    sport = manifest.get("sport")
    games = manifest.get("games")
    if sport not in {"nfl", "college"} or not timestamp or not now-timedelta(hours=2) <= timestamp <= now or not isinstance(games, list) or not 1 <= len(games) <= 16:
        raise ValueError("Invalid or stale selected-slate manifest; no paid requests made.")
    top25_only = manifest.get("top25_only", True)
    if not isinstance(top25_only, bool) or (sport != "college" and not top25_only):
        raise ValueError("Invalid college ranking filter; no paid requests made.")
    ids = set()
    normalized_games = []
    season, week = manifest["season"], manifest["week"]
    if sport == "nfl" and (not str(season).isdigit() or not str(week).isdigit()):
        raise ValueError("Invalid NFL season/week metadata; no paid requests made.")
    for g in games:
        if not isinstance(g, dict):
            raise ValueError("Invalid game metadata; no paid requests made.")
        kickoff = instant(g.get("event_start_utc"))
        event = str(g.get("event_id") or "")
        if (not event.isdigit() or event in ids or g.get("sport", "nfl") != sport or not kickoff
            or kickoff <= now or game_is_no_longer_pregame(g)
            or not g.get("Away Team") or not g.get("Home Team")):
            raise ValueError("Invalid or no-longer-pregame event; no paid requests made.")
        if sport == "college" and (g.get("scoreboard_state") != "pre" or (top25_only and not any(type(g.get(k)) is int and 1<=g[k]<=25 for k in ("away_rank","home_rank")))):
            raise ValueError("College event must be pregame and include a ranked team when Top 25 filtering is enabled.")
        if sport == "nfl":
            for field, expected in (("season", season), ("week", week)):
                if field in g and str(g[field]) != str(expected):
                    raise ValueError("Conflicting NFL season/week metadata; no paid requests made.")
            g = {**g, "season": season, "week": week}
        ids.add(event)
        normalized_games.append(g)
    return normalized_games, season, week, manifest.get("weekly_slate") or []

def main() -> int:
    log_path = application_directory() / "Betting_Spreads.log"
    try:
        parser = argparse.ArgumentParser()
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--reuse-cache", action="store_true")
        modes.add_argument("--refresh-incomplete", action="store_true")
        modes.add_argument("--history-only", action="store_true", help="Grade prior paid snapshots using ESPN results; no AI calls.")
        parser.add_argument("--no-gui", action="store_true")
        parser.add_argument("--slate-file", type=Path, help="Selected pregame slate from the unified launcher.")
        parser.add_argument("--independent-context", action="store_true",
                            help="Experiment: add public weather and starter-rest evidence; separate workbook/cache.")
        parser.add_argument("--matchup", help="Analyze one exact Away Team at Home Team to limit API usage.")
        parser.add_argument("--week", type=int, choices=range(1, 19), help="Select a regular-season week.")
        parser.add_argument("--season", type=int, help="NFL season year, requires --week (January games are the previous season).")
        parser.add_argument("--max-ai-requests", type=int, help="Maximum new paid analysis attempts in this run; no token/quality reduction.")
        args = parser.parse_args()
        if args.season is not None and args.week is None:
            parser.error("--season requires --week")
        if args.max_ai_requests is not None and args.max_ai_requests < 0:
            parser.error("--max-ai-requests must be nonnegative")
        history_path = application_directory() / PAID_HISTORY_DB
        history_output = application_directory() / PAID_HISTORY_WORKBOOK
        if args.history_only:
            graded, result_failures = settle_pending(history_path, _get_json)
            rows = history_rows(history_path)
            write_history_workbook(history_output, rows)
            _safe_print(f"Paid research history: {len(rows)} frozen selections; {graded} newly graded; {result_failures} result requests failed.")
            for row in summarize_history(rows):
                if row[4] == "All":
                    rate = f"{row[-1]:.1%}" if row[-1] is not None else "N/A"
                    _safe_print(f"Season {row[0]} Week {row[1]} | {row[2]} ({row[3]}): {row[5]} hits, {row[6]} misses; observed hit rate {rate}")
            _safe_print(f"Saved to: {history_output}\nNo AI or Odds API requests made.")
            return 0
        reuse_cache = args.reuse_cache
        refresh_incomplete = args.refresh_incomplete
        selected_season = args.season
        if args.week is not None and selected_season is None:
            today = datetime.now(ET)
            selected_season = today.year - int(today.month == 1)
        college = False
        if args.slate_file:
            if args.week or args.season or args.matchup or args.reuse_cache or args.refresh_incomplete:
                parser.error("--slate-file cannot be combined with separate game/cache selection")
            manifest = json.loads(args.slate_file.read_text(encoding="utf-8"))
            games, season, week, weekly_slate = validate_manifest(manifest)
            college = manifest["sport"] == "college"
        else:
            data = fetch_scoreboard(args.week, selected_season) if args.week is not None else fetch_scoreboard()
            games, season, week = extract_games(data)
            if args.week is not None and (str(week) != str(args.week) or str(season) != str(selected_season)):
                raise RuntimeError("ESPN returned a different season/week than requested; no paid calls made.")
            weekly_slate = [{key: game.get(key) for key in ("Away Team", "Home Team", "Betting Line", "Game Status", "event_start_utc")} for game in games]
        games = [game for game in games if not game_is_no_longer_pregame(game)]
        if args.matchup:
            games = [game for game in games if f"{game['Away Team']} at {game['Home Team']}".casefold() == args.matchup.strip().casefold()]
            if not games:
                raise RuntimeError("No upcoming matchup matches --matchup.")
        for game in games:
            game["weekly_slate"] = weekly_slate
            if args.independent_context:
                game["independent_context_enabled"] = True
        collector = ContextCollector() if args.independent_context and not reuse_cache and not college else None
        weekly_research = None if reuse_cache or college else _load_weekly_research(season, week, weekly_slate)
        weekly_research_attempted = college or weekly_research is not None
        if not games:
            raise RuntimeError("No upcoming games are available.")
        if not args.no_gui:
            games = select_games_gui(games)
        api_key = None  # avoid requesting credentials if every cache entry is reused or capped
        ai_attempts = 0
        history_added = 0
        history_warnings = []
        analyses = []
        failures = []

        def fresh_analysis(game, collect_weekly_research):
            nonlocal api_key, ai_attempts, history_added
            if game_is_no_longer_pregame(game):
                raise RuntimeError("Kickoff has passed; no paid request made.")
            if args.max_ai_requests is not None and ai_attempts >= args.max_ai_requests:
                raise RuntimeError("Paid request cap reached; no AI request made for this matchup.")
            if api_key is None:
                api_key = get_api_key()
            extra = {"independent_context": collector.collect(game)} if collector else {}
            if game_is_no_longer_pregame(game):
                raise RuntimeError("Kickoff passed during context research; no paid request made.")
            ai_attempts += 1  # count attempts, including failed requests
            result = analyze_game(game, api_key, weekly_research=weekly_research,
                                  collect_weekly_research=collect_weekly_research, **extra)
            try:
                if not college:
                    history_added += record_pregame(history_path, game, result, season, week)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
                history_warnings.append(f"Could not freeze {game['Away Team']} at {game['Home Team']}: {exc}")
            context = game.get("value_context") or {}
            try:
                result["market_history_rows"] = read_for_game(game)
                result["market_history_summary"] = compact_context(result["market_history_rows"], game)
            except (OSError, sqlite3.Error, ValueError):
                result.setdefault("data_gaps", []).append("Local market history unavailable.")
            from market_value import refresh_watchlist
            result["role_value_watch"] = refresh_watchlist(context.get("role_value_watch"))
            if context.get("market_history_warning"):
                result.setdefault("data_gaps", []).append(context["market_history_warning"])
            return result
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
                    _safe_print(f"Researching {index} of {len(games)}: {matchup}", flush=True)
                try:
                    if reuse_cache:
                        analysis = _load_cached_analysis(game)
                    elif refresh_incomplete:
                        cache_path = _analysis_cache_path(game)
                        cached = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else None
                        is_complete = (
                            cached is not None
                            and len(cached.get("picks", [])) == 5
                            and len(cached.get("touchdown_scorers", [])) == 3
                            and all(isinstance(cached.get(key), list) for key, _ in EXTRA_SECTIONS)
                            and len(cached.get("game_level_bets", [])) == 4
                            and 1 <= len(cached.get("sneaky_props", [])) <= 3
                            and any(re.search(r"\b(?:first|1st)\s+(?:(?:team|half)\s+)?(?:touchdown|td)\b", str(p.get("bet_description", "")), re.I) for p in cached.get("sneaky_props", []))
                            and len(cached.get("upset_watch", [])) == 1
                            and isinstance(cached.get("injury_news_impact"), list)
                            and all("no recommendation" not in str(p.get("bet_description", "")).lower() for p in cached.get("game_level_bets", []))
                        )
                        if is_complete:
                            analysis = _load_cached_analysis(game)
                        else:
                            collect_weekly_research = weekly_research is None and not weekly_research_attempted
                            if collect_weekly_research:
                                weekly_research_attempted = True
                            analysis = fresh_analysis(game, collect_weekly_research)
                            if collect_weekly_research:
                                candidate_research = analysis.get("weekly_research")
                                if _save_weekly_research(season, week, weekly_slate, candidate_research, analysis.get("sources", [])):
                                    weekly_research = candidate_research
                            _save_cached_analysis(game, analysis)
                    else:
                        collect_weekly_research = weekly_research is None and not weekly_research_attempted
                        if collect_weekly_research:
                            weekly_research_attempted = True
                        analysis = fresh_analysis(game, collect_weekly_research)
                        if collect_weekly_research:
                            candidate_research = analysis.get("weekly_research")
                            if _save_weekly_research(season, week, weekly_slate, candidate_research, analysis.get("sources", [])):
                                weekly_research = candidate_research
                        _save_cached_analysis(game, analysis)
                    analyses.append(analysis)
                except Exception as exc:
                    failures.append(f"{matchup}: {exc}")
                    analyses.append({
                        "analysis_failed": True,
                        "summary": "AI research could not be completed or no cached analysis was available.",
                        "game_script": "",
                        "picks": [],
                        "touchdown_scorers": [],
                        "data_gaps": [str(exc)],
                        "sources": [],
                    })
        finally:
            progress_window.close()

        rows = None
        history_graded = result_failures = 0
        try:
            if not college:
                history_graded, result_failures = settle_pending(history_path, _get_json)
                rows = history_rows(history_path)
                write_history_workbook(history_output, rows)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
            history_warnings.append(f"Paid history export/settlement: {exc}")
        output = write_workbook(games, analyses, season, week, history=rows)
        success_count = sum(bool(analysis.get("api_usage") or analysis.get("cache_reused")) for analysis in analyses)
        message = (
            f"{'College Football' if college else 'NFL'} Season {season}, {'Slate' if college else 'Week'} {week}\n"
            f"{len(games)} matchups exported.\n"
            f"AI analysis completed for {success_count} of {len(games)} games.\n"
            + ("Cached analysis reused; no OpenAI API calls were made.\n" if reuse_cache else
               "Only missing/incomplete cache entries were refreshed; complete entries were reused.\n" if refresh_incomplete else
               "Fresh AI research completed; results were saved to the local cache.\n")
            + f"\nSaved to:\n{output}"
        )
        message += f"\nNew paid analysis attempts: {ai_attempts}"
        if rows is not None:
            message += f"\nPaid history: {history_added} new selections; {history_graded} newly graded; {result_failures} result requests failed.\nSaved: {history_output}"
        if history_warnings:
            message += "\nPaid history warnings: " + "; ".join(history_warnings)
        if failures:
            message += f"\n\n{len(failures)} matchup analyses failed or skipped. See Betting_Spreads.log."
        log_path.write_text(message + ("\n\n" + "\n".join(failures) if failures else "") + "\n", encoding="utf-8")
        if sys.stdout is not None:
            _safe_print(message)
        show_macos_alert("Betting Spreads updated", message)
        return 0
    except Exception as exc:
        details = f"Update failed: {exc}\n\n{traceback.format_exc()}"
        log_path.write_text(details, encoding="utf-8")
        if sys.stderr is not None:
            _safe_print(details, file=sys.stderr)
        show_macos_alert("Betting Spreads — update failed", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
