"""Prepare only selected games, then run paid engine. Odds API is opt-in."""
import argparse
import json
import subprocess
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from main import (fetch_scoreboard, extract_games, game_is_no_longer_pregame,
                  attach_sportsbook_quotes, collect_game_research, collect_college_research,
                  fetch_college_games, _research_player_usage)
from market_value import prepare_context
from contract_incentives import assess_context
from research_props import evidence_rows
from market_history import independent_rows
from game_weather import game_weather_context
from unified_plan import filter_event_ids, pregame_event
from sportsbook_odds import ensure_api_key_configured, reset_odds_api_run_state

def run(args):
    if args.sport == "college":
        games, season, week = fetch_college_games(args.date, args.cfp_only, top25_only=not args.all_college_games)
    else:
        games, season, week = extract_games(fetch_scoreboard(args.week))
    weekly = [{k:g.get(k) for k in ("Away Team","Home Team","Betting Line","Game Status","event_start_utc")} for g in games]
    games = filter_event_ids(games, args.event_ids)
    if any(not pregame_event(g) for g in games):
        raise RuntimeError("Selected event no longer pregame; refresh before spending credits.")
    reset_odds_api_run_state()
    if args.odds_api:
        ensure_api_key_configured(use_gui=False)
    for game in games:
        if game_is_no_longer_pregame(game) or not pregame_event(game):
            raise RuntimeError("Selected event no longer pregame; refresh before spending credits.")
        print(f"Preparing independent context: {game['Away Team']} at {game['Home Team']}", flush=True)
        try:
            research = collect_college_research(game) if args.sport=="college" else collect_game_research(game)
        except Exception as exc:
            research = {"research_text":"","market_history_warning":f"Independent context unavailable: {type(exc).__name__}"}
        try:
            attach_sportsbook_quotes(game,research,use_odds_api=args.odds_api)
        except Exception as exc:
            research["market_history_warning"] = f"Odds context unavailable: {type(exc).__name__}"
        usage = _research_player_usage(research.get("research_text",""))
        prepare_context(game,research,usage)
        context = {k:research.get(k) for k in ("market_history_rows","market_history_summary","role_value_watch","market_history_warning")}
        if research.get("contract_incentive_context"):
            context["contract_incentive_context"] = assess_context(research["contract_incentive_context"],
                evidence_rows(research,usage,(game["Away Team"],game["Home Team"])),usage)
        context["captured_quotes"] = independent_rows(game,research) if args.odds_api and research.get("odds_api_enabled") is True else []
        context["odds_api_enabled"] = args.odds_api
        try:
            context["weather"] = game_weather_context(game,research)
        except Exception:
            context["weather"] = {"status":"unavailable"}
        context["role_news"] = (research.get("role_news") or [])[:8]
        game["value_context"] = context
    manifest = {"sport":args.sport,"season":season,"week":week,"created_at":datetime.now(timezone.utc).isoformat(),
                "games":games,"weekly_slate":weekly,"top25_only":not args.all_college_games}
    engine = Path(__file__).resolve().parent / "paid_engine" / "main.py"
    if not engine.is_file():raise RuntimeError("Paid engine missing from this checkout.")
    with tempfile.TemporaryDirectory(prefix="football-slate-") as tmp:
        file = Path(tmp)/"slate.json"
        file.write_text(json.dumps(manifest,ensure_ascii=False),encoding="utf-8")
        cmd = [sys.executable,str(engine),"--no-gui","--slate-file",str(file),"--max-ai-requests",str(len(games))]
        if args.sport=="nfl":cmd.append("--independent-context")
        return subprocess.call(cmd,cwd=engine.parent)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sport",choices=("nfl","college"),required=True)
    p.add_argument("--event-ids",required=True)
    p.add_argument("--week",type=int)
    p.add_argument("--date",type=date.fromisoformat)
    college_filter=p.add_mutually_exclusive_group()
    college_filter.add_argument("--cfp-only",action="store_true")
    college_filter.add_argument("--all-college-games",action="store_true")
    p.add_argument("--odds-api",action="store_true")
    args=p.parse_args()
    if (args.sport=="nfl" and (args.date or args.cfp_only or args.all_college_games)) or (args.sport=="college" and args.week):
        p.error("Use --week for NFL; --date/--cfp-only/--all-college-games for college.")
    return run(args)

if __name__=="__main__":raise SystemExit(main())
