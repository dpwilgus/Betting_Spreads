"""Evidence-led role/value watchlist, separate from verified recommendations."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import math
import re
from statistics import mean
from market_history import (key, instant, numeric, reference, independent_rows, normalize,
                            break_even, decimal_price, fmt_price, line_rule)

STAT_MARKETS = {
    "player_rush_yds": ("rushingYards","rushingAttempts",4,{"RB","QB"}),
    "player_rush_attempts": ("rushingAttempts","rushingAttempts",4,{"RB","QB"}),
    "player_reception_yds": ("receivingYards","receivingTargets",3,{"WR","TE","RB"}),
    "player_receptions": ("receptions","receivingTargets",3,{"WR","TE","RB"}),
    "player_pass_yds": ("passingYards","passingAttempts",15,{"QB"}),
    "player_pass_attempts": ("passingAttempts","passingAttempts",15,{"QB"}),
    "player_pass_completions": ("completions","passingAttempts",15,{"QB"}),
}
LABELS = {"player_rush_yds":"rushing yards","player_rush_attempts":"rushing attempts",
    "player_reception_yds":"receiving yards","player_receptions":"receptions",
    "player_pass_yds":"passing yards","player_pass_attempts":"passing attempts",
    "player_pass_completions":"completions","player_anytime_td":"anytime TD"}
UNAVAILABLE = re.compile(r"\b(out|doubtful|ir|pup|nfi|suspended|inactive)\b|injured reserve|physically unable",re.I)
ROLE_TERMS = re.compile(r"\b(start(?:er|ing|s|ed)?|replacement|replace[sd]?|step(?:s|ped)? up|slot|snap[s]?|target[s]?|workload|carr(?:ies|y)|opportunit(?:y|ies)|depth chart|role|suspend(?:ed|s|ion)?|opt[ -]?out|transfer|absence)\b",re.I)

def _news_date(value):
    d=instant(value)
    if d: return d
    try:
        d=parsedate_to_datetime(str(value))
        return d.astimezone(timezone.utc) if d.tzinfo else None
    except (ValueError,TypeError,OverflowError):
        return None

def _news_for(candidate, articles, cutoff):
    name=key(candidate)
    found=[]
    for article in articles:
        headline=str(article.get("headline") or article.get("title") or "")
        body=str(article.get("description") or article.get("summary") or "")
        published=_news_date(article.get("published"))
        url=str(article.get("url") or "")
        # A named, dated headline or snippet is a review cue, NOT a confirmed
        # replacement announcement or proof of future snaps.
        if (published and cutoff-timedelta(days=10)<=published<cutoff and url.startswith("https://")
                and name in key(headline+" "+body) and ROLE_TERMS.search(headline+" "+body)):
            found.append((published,headline[:180],url))
    return sorted(found,reverse=True)[:2]

def stat_series(log, field, cutoff):
    """Only dated completed log rows for this pregame cutoff. Don't turn missing into zero."""
    rows=[]
    for g in log.get("recent",[]):
        stamp=instant(g.get("date"))
        v=numeric((g.get("stats") or {}).get(field))
        if stamp and stamp<cutoff and v is not None:
            rows.append((stamp,v))
    # Separate unique dated games, preserving newest first.
    unique = {}
    for stamp, value in sorted(rows, reverse=True):
        unique.setdefault(stamp, value)
    return list(unique.values())[:5]

def _scoring_series(log,position,cutoff):
    fields=("rushingTouchdowns",) if position=="QB" else ("rushingTouchdowns","receivingTouchdowns")
    # Only select scoring categories present in every sampled game and season.
    games=[g for g in log.get("recent",[]) if instant(g.get("date")) and instant(g["date"])<cutoff]
    unique = {}
    for game in sorted(games,key=lambda g:instant(g["date"]),reverse=True):
        unique.setdefault(instant(game["date"]), game)
    games = list(unique.values())[:5]
    season=log.get("season") or {}
    available=[f for f in fields if numeric(season.get(f)) is not None
               and all(numeric((g.get("stats") or {}).get(f)) is not None for g in games)]
    if not games or not available: return [],0,False
    return [sum(numeric(g["stats"][f]) for f in available) for g in games],sum(numeric(season[f]) for f in available),len(available)==len(fields)

def _role_signal(log,field,minimum,cutoff):
    games=numeric(log.get("games_available"))
    total=numeric((log.get("season") or {}).get(field))
    recent=stat_series(log,field,cutoff)
    if not games or games<1 or total is None or total<0 or not recent or any(v<0 for v in recent):
        return None
    season=total/games
    last3=mean(recent[:3])
    previous=mean(recent[1:]) if len(recent)>1 else None
    # Recent sustained opportunity or a material latest-game increase. A one-game
    # breakout is kept separate from a multi-game trend.
    sustained=len(recent)>=3 and last3>=minimum and last3>=max(season*1.25,season+1)
    breakout=recent[0]>=minimum and previous is not None and recent[0]>=max(previous*1.5,previous+2)
    return {"season":round(season,2),"recent":round(last3,2),"latest":recent[0],
            "previous":round(previous,2) if previous is not None else None,"sustained":sustained,"breakout":breakout,
            "label":field,"sample":len(recent),"minimum":minimum}

def _is_current_quote(row, now):
    observed, updated = instant(row.get("observed_at")), instant(row.get("market_updated_at"))
    return bool(observed and updated and now-timedelta(minutes=15)<=observed<=now
                and now-timedelta(minutes=60)<=updated<=now)

def _exact_current(rows,team,player,market,side,point,now):
    expected="" if point is None else f"{point:g}"
    matches=[r for r in rows if r["team"]==team and r["player_key"]==key(player)
             and r["market"]==market and r["side"]==side and r["point"]==expected
             and _is_current_quote(r,now)]
    return max(matches,key=lambda r:decimal_price(r["price"]),default=None)

def _price_context(history,game,team,player,market,side,point,current):
    ref=reference(history,game,team,player,market,side,point)
    saved=ref["latest"]
    origin=ref["prior_origin"] or ""
    prior=(f"{ref['prior_events']} prior event(s), {origin}; median line {ref['prior_line']:g}" if ref["prior_line"] is not None
           else f"{ref['prior_events']} prior event(s), {origin}" if ref["prior_events"] else "No archived prior events")
    if ref["prior_break_even"] is not None:
        prior+=f"; {ref['prior_exact_price_events']} exact-line event(s), median break-even {100*ref['prior_break_even']:.1f}%"
    if saved:
        prior+=f"; saved this event: {saved['sportsbook']} {saved['point']} {fmt_price(saved['price'])} ({saved['origin']}, {saved['observed_at']})"
        first=ref.get("first_book_line")
        if first and first["observed_at"] != saved["observed_at"]:
            prior+=f"; first observed same book: {first['point']} {fmt_price(first['price'])} ({first['observed_at']})"
    if current:
        live=f"{current['sportsbook']} {fmt_price(current['price'])} ({current['observed_at']})"
    else:
        live="Not verified in this run"
    return live,prior,break_even(current["price"]) if current else None

def build_watchlist(game,research,usage,history,now=None):
    """Return bounded candidates, not betting advice or model probabilities.

    Current price comparisons use an independently fetched same-event exact
    selection, never an archived price or a model's prose. Market threshold
    comparisons use the observed sample only. No post-hoc threshold optimization.
    """
    from late_season import confirmed_rest, rest_risk
    now=now or datetime.now(timezone.utc)
    start=instant(game.get("event_start_utc"))
    if not start or now>=start: return []
    cutoff=min(now,start)
    # Archive normalization may use observation time as an unknown market
    # update time. Keep that fallback out of the live-price freshness check.
    current=[{**r, "market_updated_at":q.get("market_updated_at")}
             for q in independent_rows(game,research)
             if research.get("odds_api_enabled") is True and (r:=normalize(q,origin="odds_api",now=now))]
    articles=research.get("role_news") or []
    candidates=[]
    sources={key(s["title"].split(" — ",1)[1]):s["url"] for s in research.get("sources",[])
             if str(s.get("title","")).startswith("ESPN player game log — ") and str(s.get("url","")).startswith("https://")}
    roster=research.get("rosters") or {}
    statuses={}
    for r in research.get("injury_statuses",[]):
        statuses.setdefault((r.get("team"),key(r.get("player"))),[]).append(str(r.get("status","")))
    rest=research.get("starter_rest_context") or []
    for team,players in (research.get("selected_player_candidates") or {}).items():
        if team not in (game.get("Away Team"),game.get("Home Team")): continue
        names={key(p) for p in roster.get(team,[])}
        for p in players:
            player=p.get("name",""); ident=key(player); position=p.get("position")
            if ident not in names or ident not in sources or position not in {"QB","RB","WR","TE"}:
                continue
            log=usage.get(ident,{})
            if any(UNAVAILABLE.search(s) for s in statuses.get((team,ident),[])) or confirmed_rest(rest,team,player):
                continue
            if position=="QB" and not (key(research.get("confirmed_starting_qbs",{}).get(team))==ident
                 or p.get("college_qb_leader") or re.search(r"\bQB1:\s*"+re.escape(player)+r"(?:;|\.|$)",research.get("research_text",""))):
                continue
            news=_news_for(player,articles,cutoff)
            signals={}
            for market,(field,workload,minimum,positions) in STAT_MARKETS.items():
                if position not in positions: continue
                if workload=="receivingTargets" and game.get("sport")=="college" and workload not in (log.get("season") or {}):
                    workload,minimum="receptions",2
                if workload not in signals: signals[workload]=_role_signal(log,workload,minimum,cutoff)
                signal=signals[workload]
                if not signal: continue
                values=stat_series(log,field,cutoff)
                if not values: continue
                qrows=[x for x in current if x["team"]==team and x["player_key"]==ident and x["market"]==market]
                # Use a single independently captured exact current main line per
                # side, or the newest prior main line. Never optimize over all
                # alternate lines to manufacture historical hits.
                for side in ("over","under"):
                    matching=[x for x in qrows if x["side"]==side]
                    hist=[x for x in history if x["team"]==team and x["player_key"]==ident and x["market"]==market and x["side"]==side
                          and x["event_id"]!=str(game.get("event_id")) and x["origin"]=="odds_api"]
                    observed=max(matching,key=lambda x:(_is_current_quote(x,now),x["observed_at"]),default=None)
                    anchor=max(hist,key=lambda x:x["observed_at"],default=None)
                    if not observed and not anchor:
                        # No quote: a clearly model-defined threshold for growth
                        # watches only, not another primary recommendation.
                        if side!="over" or not (signal["sustained"] or signal["breakout"] or news): continue
                        season=numeric((log.get("season") or {}).get(field))
                        g=numeric(log.get("games_available"))
                        if g is None or g<1 or season is None: continue
                        point=math.floor(max(0,season/g))+.5
                        basis="Model watch threshold (not a sportsbook line)"
                    else:
                        point=numeric((observed or anchor)["point"])
                        if point is None: continue
                        basis=("Current independent line" if _is_current_quote(observed,now) else "Saved same-event line (not current)") if observed else "Prior-event archived line (not current)"
                    live=_exact_current(current,team,player,market,side,point,now)
                    hits=sum(v>point if side=="over" else v<point for v in values)
                    pushes=sum(v==point for v in values)
                    sample=len(values)-pushes
                    if sample<1: continue
                    emerging=signal["sustained"] or signal["breakout"]
                    recent_rate=hits/sample
                    if not ((emerging and side=="over" and hits>0) or (news and side=="over" and hits>0)
                            or (live and sample>=3 and hits>=2 and recent_rate>break_even(live["price"]))):
                        continue
                    candidates.append(_row(game,history,team,player,market,side,point,signal,news,sources[ident],
                        values,hits,sample,pushes,live,basis,rest_risk(rest,team,player),statuses.get((team,ident),[])))
            # TD role: only own offensive TDs count, never passing TD totals.
            td,season_td,complete=_scoring_series(log,position,cutoff)
            if not td or season_td<=0: continue
            role=max((s for s in signals.values() if s and s["recent"]>=s["minimum"]),key=lambda s:(s["sustained"] or s["breakout"],s["recent"]/s["minimum"]),default=None)
            if not role: continue
            live=_exact_current(current,team,player,"player_anytime_td","yes",None,now)
            hits=sum(x>0 for x in td)
            if (role["sustained"] or role["breakout"] or news or (live and len(td)>=3 and hits/len(td)>break_even(live["price"]))) and (hits>0 or role["sustained"]):
                r=_row(game,history,team,player,"player_anytime_td","yes",None,role,news,sources[ident],
                        td,hits,len(td),0,live,"Own offensive scoring games (not a probability)",rest_risk(rest,team,player),statuses.get((team,ident),[]))
                if not complete: r["risk"]+=" Partial TD categories; no missing TD statistic counted as zero."
                candidates.append(r)
    # Offer both scoring and non-scoring markets; ensure one observation per
    # player/market family rather than filling every slot with a superstar.
    candidates.sort(key=lambda r:(not r["conditional"],r["emerging"],bool(r["news"]),r["comparison"] is not None,
                    r["comparison"] if r["comparison"] is not None else -1,r["sample"]),reverse=True)
    output=[]; seen=set()
    for td,cap in ((True,3),(False,4)):
        group=0
        for item in candidates:
            if (item["market"]=="player_anytime_td")!=td: continue
            identity=(item["team"],item["player"],td)
            if identity in seen: continue
            output.append(item);seen.add(identity);group+=1
            if group>=cap: break
    return output

def _row(game,history,team,player,market,side,point,signal,news,source,values,hits,sample,pushes,live,basis,rest,labels):
    live_text,prior,be=_price_context(history,game,team,player,market,side,point,live)
    conditional=bool(rest or any("questionable" in s.casefold() for s in labels))
    risk="Small, selected historical sample; future role and price uncertain. This comparison is not expected value or a forecast."
    if point is not None: risk += " " + line_rule(f"{side} {point:g}")
    if conditional: risk+=" Conditional on game-day availability/workload."
    return {"team":team,"player":player,"market":market,
            "selection":f"{side.title()} {point:g} {LABELS[market]}" if point is not None else "Anytime touchdown",
            "basis":basis,"role":f"{signal['label']}: {signal['season']:g} season/game, {signal['recent']:g} recent/game, {signal['latest']:g} latest game"
                   + (" — sustained recent growth" if signal["sustained"] else " — latest-game breakout (one game)" if signal["breakout"] else ""),
            "emerging":bool(signal["sustained"] or signal["breakout"]),
            "observations":", ".join(f"{v:g}" for v in values),
            "hits":hits,"sample":sample,"pushes":pushes,"price":live_text,"break_even":be,
            "observed_at":live["observed_at"] if live else None,
            "market_updated_at":live["market_updated_at"] if live else None,
            "comparison":hits/sample-be if be is not None and sample>=3 else None,"historical_reference":prior,
            "news":" | ".join(f"{stamp.date()}: {headline}" for stamp,headline,_ in news),
            "news_sources":[url for _,_,url in news],"source":source,"conditional":conditional,"risk":risk}

def refresh_watchlist(watch, now=None):
    """Revalidate volatile price labels without altering historical samples.

    Older saved rows lack timestamps: they cannot claim current prices. Strip
    price-derived comparisons as soon as either freshness window expires.
    """
    now = now or datetime.now(timezone.utc)
    result = []
    for row in watch or []:
        item = dict(row)
        if not _is_current_quote(item, now):
            if item.get("basis") == "Current independent line":
                item["basis"] = "Saved same-event line (not current)"
            item["price"] = "Not verified in this run"
            item["break_even"] = None
            item["comparison"] = None
        result.append(item)
    return result


def write_matchup_watch(sheet, row, analysis, columns):
    """A concise per-game summary; the shared tab carries full evidence."""
    from openpyxl.styles import Alignment, Font, PatternFill
    watch = refresh_watchlist(analysis.get("role_value_watch"))
    if not watch:
        return row
    sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
    cell=sheet.cell(row,1,"EMERGING ROLE & VALUE WATCH — CONDITIONAL RESEARCH")
    cell.font=Font(color="FFFFFF",bold=True);cell.fill=PatternFill("solid",fgColor="17365D")
    row+=1
    for item in watch:
        sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
        text = (f"Watch: {item['player']} | {item['selection']} | {item['role']} | "
                f"{item['hits']}/{item['sample']} observed | {item['price']} | {item['risk']}")
        cell=sheet.cell(row,1,text)
        if item.get("source"):cell.hyperlink=item["source"]
        cell.alignment=Alignment(wrap_text=True,vertical="top")
        if item["conditional"]:cell.fill=PatternFill("solid",fgColor="FFF2CC")
        sheet.row_dimensions[row].height=48
        row+=1
    sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
    cell=sheet.cell(row,1,"See Role & Value Watch for source-linked reporting, exact price timestamps and historical comparisons. Observed rates are not predictions.")
    cell.alignment=Alignment(wrap_text=True);sheet.row_dimensions[row].height=28
    return row+2

def add_sheet(workbook,games,analyses):
    from openpyxl.styles import Alignment,Font,PatternFill
    from openpyxl.utils import get_column_letter
    s=workbook.create_sheet("Role & Value Watch")
    s.append(["ROLE & VALUE WATCH — RESEARCH CANDIDATES, NOT AUTOMATIC BETS"])
    s.append(["Recent workload growth, named reporting, historical results and exact fresh prices when available. Observed hit frequency minus break-even is descriptive only; not predictive probability or expected value."])
    s.append(["Matchup","Player","Team","Watch market","Threshold basis","Usage trend","Recent stat results","Observed hits/decisions","Live price if independently captured","Break-even %","Observed minus break-even (pp)","Historical line/price reference","Named reporting (verify)","Risk","Game log","News sources"])
    def safe(v):
        if isinstance(v,str) and v.startswith(("=","+","-","@")):return "'"+v
        return v
    for g,a in zip(games,analyses):
        for r in refresh_watchlist(a.get("role_value_watch")):
            values=[f"{g.get('Away Team')} at {g.get('Home Team')}",r["player"],r["team"],r["selection"],r["basis"],r["role"],r["observations"],
                f"{r['hits']}/{r['sample']} ({r['pushes']} push(es))",r["price"],round(r["break_even"]*100,1) if r["break_even"] is not None else None,
                round(r["comparison"]*100,1) if r["comparison"] is not None else None,r["historical_reference"],r["news"],r["risk"],r["source"]," | ".join(r["news_sources"])]
            s.append([safe(v) for v in values]);s.row_dimensions[s.max_row].height=100
            for c in s[s.max_row]:c.alignment=Alignment(wrap_text=True,vertical="top")
    if s.max_row==3:s.append(["No source-supported watch options available. No speculative player or price substituted."])
    s.merge_cells("A1:P1");s.merge_cells("A2:P2");s["A2"].alignment=Alignment(wrap_text=True);s.row_dimensions[2].height=30
    for c in s[3]:c.fill=PatternFill("solid",fgColor="17365D");c.font=Font(color="FFFFFF",bold=True)
    for i,w in enumerate([38,23,25,27,30,48,22,23,42,16,22,55,48,48,45,45],1):s.column_dimensions[get_column_letter(i)].width=w
    s.freeze_panes="D4";s.auto_filter.ref=f"A3:P{max(3,s.max_row)}";s.sheet_view.showGridLines=False

def prepare_context(game,research,usage,db=None,now=None):
    """Record and read locally; a history failure must not discard fresh analysis."""
    from market_history import record_independent,read_for_game,compact_context
    try:
        added=record_independent(game,research,db,now)
        rows=read_for_game(game,db,now)
        summary=compact_context(rows,game)
    except (OSError,ValueError,TypeError,KeyError,__import__("sqlite3").Error) as exc:
        added,rows,summary=0,[],[]
        research["market_history_warning"]=f"Market history unavailable: {type(exc).__name__}"
    research["market_event_id"]=str(game.get("event_id"))
    research["market_history_rows"]=rows
    research["market_history_summary"]=summary
    research["market_history_added"]=added
    try:
        research["role_value_watch"]=build_watchlist(game,research,usage,rows,now)
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        research["role_value_watch"]=[]
        research["market_history_warning"]=f"Role watch unavailable: {type(exc).__name__}"
    return research

def attach_output(analysis,research):
    for k in ("market_history_rows","market_history_summary","market_history_added","role_value_watch","market_history_warning"):
        if k in research: analysis[k]=research[k]
    if research.get("market_history_warning"):
        analysis.setdefault("data_gaps",[]).append(research["market_history_warning"])
    return analysis
