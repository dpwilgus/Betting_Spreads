"""Experimental NHL launcher; football entry points and storage are untouched."""
from __future__ import annotations
import argparse
from datetime import date,datetime
from pathlib import Path
import os

from unified_plan import MAX_GAMES,filter_event_ids
from nhl_research import ET,Collector,GOAL,MARKETS,fetch_nhl_games,is_pregame
from nhl_odds import OddsSession
from nhl_analysis import analyze
from nhl_history import DB_NAME,HISTORY_BOOK,archive,freeze,prior_quotes,rows,settle,write_history
from nhl_workbook import write_workbook

ROOT=Path(__file__).resolve().parent


def run(args,root=ROOT):
    root=Path(root);db=root/DB_NAME
    # Historical settlement uses public result endpoints only, never provider
    # credits. It runs automatically before new analysis and on --history-only.
    graded,failures=settle(db)
    print(f"NHL history: {graded} newly graded; {failures} result fetch failures.")
    if args.history_only:
        write_history(root/HISTORY_BOOK,rows(db))
        print(f"Saved {root/HISTORY_BOOK}; no AI or Odds API requests made.")
        return 0
    day=args.date or datetime.now(ET).date()
    games,_,_=fetch_nhl_games(day)
    games=[g for g in games if is_pregame(g)]
    if args.event_ids:
        games=filter_event_ids(games,args.event_ids)
    elif len(games)>MAX_GAMES:
        raise ValueError("More than 16 games; select explicit event IDs.")
    if not games:
        print("No eligible pregame NHL games on the selected Eastern date.")
        return 1
    ai=not args.no_ai;paid=args.paid and ai
    if paid:
        # Before requesting Odds API data, ensure a paid key is configured.
        import ai_providers
        if not ai_providers._saved_key(ai_providers.PROVIDERS["openai"]):
            raise ValueError("Paid NHL mode requires an OpenAI API key.")
    if ai and not paid:
        os.environ["AI_ALLOW_PAID"]="0"
        import ai_providers
        ai_providers.reset_provider_run_state()
    collector=Collector();odds=OddsSession(not args.no_odds_api);odds.start(len(games))
    entries=[];failed=0
    for i,g in enumerate(games,1):
        print(f"Researching NHL {i} of {len(games)}: {g['Away Team']} at {g['Home Team']}",flush=True)
        if not is_pregame(g):
            failed+=1;print("Kickoff passed; skipped.");continue
        try:
            research=collector.collect(g)
            quotes,status=odds.fetch(g,research)
            try:archive(db,g,quotes)
            except Exception as exc:research["gaps"].append(f"NHL quote archive unavailable ({type(exc).__name__}).")
            # Historical observations can anchor research thresholds only
            # after at least three distinct prior events. Never present them as
            # a current line; eligibility is still checked against current logs.
            research["prior_lines"]={}
            try:
                for player in research["players"]:
                    for market in (*MARKETS,GOAL):
                        research["prior_lines"][(player["id"],market)]=prior_quotes(
                            db,g,player["id"],market,team=player["team"])
            except Exception:
                research["gaps"].append("Historical quote anchors unavailable.")
            analysis=analyze(g,research,quotes,ai,paid)
            mode="Paid AI" if paid else "Free AI" if ai else "No AI"
            if ai and analysis["provider"]=="Independent research":
                mode+=" (research fallback)"
            for p in analysis["picks"]+analysis["goalscorers"]+analysis.get("goal_watch",[]):
                try:
                    prior=research["prior_lines"].get((p["player_id"],p["market"]),[])
                    p["prior_reference"]="; ".join(f"{q['kickoff'][:10]}: {q['side']} {q['point'] if q['point'] is not None else ''}, {q['price']:+d} {q['sportsbook']}" for q in prior[:3]) or "No earlier captured lines"
                except Exception:
                    p["prior_reference"]="Historical quote archive unavailable"
            try:freeze(db,g,analysis,mode,not args.no_odds_api)
            except Exception as exc:research["gaps"].append(f"NHL history write unavailable ({type(exc).__name__}).")
            entries.append((g,research,analysis,quotes,status))
            print(f"  {len(analysis['picks'])}/5 props, {len(analysis['goalscorers'])}/3 goalscorers; {analysis['provider']}; {status}")
            if analysis.get("option_audit"):
                audit=analysis["option_audit"]
                print(f"  Model v{analysis['model_version']}: qualifying options {audit['over']} Over / {audit['under']} Under; {audit['goals']} goal candidates.")
        except Exception as exc:
            failed+=1;print(f"  Matchup failed ({type(exc).__name__}); no guesses substituted.")
    if not entries:
        print("No NHL analyses available; existing workbook left unchanged.")
        return 1
    history=rows(db)
    output=root/("NHL_Matchups_Paid.xlsx" if paid else "NHL_Matchups.xlsx")
    write_workbook(output,entries,history,day.isoformat(),"Paid AI" if paid else "Free AI" if ai else "Independent research")
    write_history(root/HISTORY_BOOK,history)
    print(f"NHL: {len(entries)}/{len(games)} matchups exported. Saved to: {output}")
    print(f"NHL historical results: {root/HISTORY_BOOK}")
    if ai and not paid:
        from ai_providers import get_provider_usage_stats
        print("NHL provider API usage:",get_provider_usage_stats())
    if not args.no_odds_api:
        from sportsbook_odds import get_run_usage_stats
        print("NHL Odds API usage:",get_run_usage_stats())
    else:print("Odds API disabled; no requests made.")
    return int(bool(failed))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sport",choices=("nhl",),default="nhl")
    p.add_argument("--date",type=date.fromisoformat,help="Game date in Eastern time (default today)")
    p.add_argument("--event-ids",help="Comma-separated selected NHL event IDs (up to 16)")
    p.add_argument("--paid",action="store_true",help="Opt in to paid OpenAI analysis")
    p.add_argument("--no-ai",action="store_true")
    # NHL defaults to zero Odds API usage unless expressly enabled.
    mode=p.add_mutually_exclusive_group()
    mode.add_argument("--odds-api",dest="no_odds_api",action="store_false")
    mode.add_argument("--no-odds-api",dest="no_odds_api",action="store_true")
    p.set_defaults(no_odds_api=True)
    p.add_argument("--history-only",action="store_true")
    a=p.parse_args()
    if a.history_only and (a.paid or not a.no_odds_api or a.event_ids or a.date):
        p.error("--history-only cannot be combined with slate selection or paid/API options")
    if a.paid and a.no_ai:p.error("--paid and --no-ai are incompatible")
    try:return run(a)
    except (ValueError,RuntimeError,OSError) as exc:
        print(f"NHL run stopped: {exc}")
        return 1

if __name__=="__main__":raise SystemExit(main())
