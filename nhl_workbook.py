"""NHL workbook: same user-facing structure as football, separate output paths."""
from datetime import datetime,timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment,Font,PatternFill
from openpyxl.utils import get_column_letter

from nhl_odds import fresh
from nhl_history import add_history_sheet

HEADERS=["Matchup","Player","Team","Selection / research threshold","Line status","Price","Sportsbook",
         "Season avg","Last-five avg","Season hits/decisions","Recent hits/decisions","Weighted observed rate",
         "Break-even at captured price","Selection origin","Availability / risk","Previous captured lines (not current)","Game log source","Quote observed UTC",
         "Last-ten avg","Last-ten hits/decisions","Hockey opportunity & form","Research rank score (not probability)"]
WIDTHS=[36,25,23,31,30,13,22,15,15,20,20,20,20,23,54,55,49,30,16,20,80,22]


def safe(value):
    if isinstance(value,str) and value.startswith(("=","+","-","@")):
        return "'"+value
    return value


def append(sheet,values):
    sheet.append([safe(v) for v in values])
    for c in sheet[sheet.max_row]:
        c.alignment=Alignment(wrap_text=True,vertical="top")


def heading(sheet,title,columns=len(HEADERS)):
    append(sheet,[title])
    row=sheet.max_row
    sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
    cell=sheet.cell(row,1);cell.font=Font(bold=True,color="FFFFFF",size=12)
    cell.fill=PatternFill("solid",fgColor="17365D")
    sheet.row_dimensions[row].height=24


def header(sheet,labels):
    append(sheet,labels)
    for c in sheet[sheet.max_row]:
        c.font=Font(bold=True,color="FFFFFF")
        c.fill=PatternFill("solid",fgColor="365F91")
    sheet.row_dimensions[sheet.max_row].height=36


def note(sheet,text,columns=len(HEADERS),height=38):
    append(sheet,[text]);row=sheet.max_row
    sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
    sheet.row_dimensions[row].height=height


def setup(sheet,widths):
    sheet.sheet_view.showGridLines=False
    for i,w in enumerate(widths,1):
        sheet.column_dimensions[get_column_letter(i)].width=w
    sheet.freeze_panes="D3"


def opportunity_text(p):
    f=p.get("profile") or {}
    parts=[]
    if f.get("goal_sample_5") and f.get("goal_sample_10"):
        parts.append(f"Scored in {f['goal_games_5']}/{f['goal_sample_5']} last 5 and {f['goal_games_10']}/{f['goal_sample_10']} last 10 known games; {f['goals_5']} G last 5")
        parts.append(f"Goal streak: {f['goal_streak']}; point streak: {f['point_streak']}")
    if f.get("shots_5") is not None:
        parts.append(f"SOG/game: {f['shots_5']:.2f} last 5"+(f" vs {f['shots_prev5']:.2f} preceding 5" if f.get("shots_prev5") is not None else ""))
    if f.get("season_shooting_pct") is not None:
        parts.append(f"Season shooting {f['season_shooting_pct']:.1%}")
    if f.get("toi_5") is not None and f.get("toi_prev5") is not None:
        parts.append(f"TOI {f['toi_5']:.1f} vs {f['toi_prev5']:.1f} min")
    if f.get("pp_toi_5") is not None:
        parts.append(f"Recent PP TOI {f['pp_toi_5']:.1f} min")
    elif f.get("pp_points_5") is not None:
        parts.append(f"Recent PP points {f['pp_points_5']}; PP unit unconfirmed")
    if f.get("opponent_ga") is not None:
        parts.append(f"Opponent GA/game {f['opponent_ga']:.2f} recent"+(f" vs {f['opponent_season_ga']:.2f} season" if f.get("opponent_season_ga") is not None else ""))
    if f.get("opponent_shots_against") is not None:
        parts.append(f"Opponent SA/game {f['opponent_shots_against']:.1f} ({f.get('opponent_shots_games')} recent)")
    return " | ".join(parts) or p.get("legacy_context","Context unavailable")


def selection_row(sheet,game,p,now):
    q=p.get("quote") or {}
    current=bool(q and fresh(q,now))
    status="Independently captured" if current else "Expired captured line — recheck" if q else "Research-only; not a sportsbook line"
    price=q.get("price") if current else None
    append(sheet,[f"{game['Away Team']} at {game['Home Team']}",p["player"],p["team"],p["selection"],status,price,
                  q.get("sportsbook") if current else None,p["season_average"],p["recent_average"],
                  f'{p["season_hits"]}/{p["season_decisions"]}',f'{p["recent_hits"]}/{p["recent_decisions"]}',p["observed_rate"],
                  p["break_even"] if current else None,p["selection_origin"],p["availability"]+(f" | Recent TOI: {p['recent_toi']:.1f} min" if p.get("recent_toi") is not None else ""),
                  (p.get("threshold_basis","") if not q or current else "Expired captured threshold")+" | "+p.get("prior_reference","No earlier captured lines"),p["source"],q.get("observed_at"),p.get("recent10_average"),
                  f"{p['recent10_hits']}/{p['recent10_decisions']}" if "recent10_hits" in p else None,
                  opportunity_text(p),p.get("rank_score_before_price",p.get("rank_score")) if q and not current else p.get("rank_score")])
    row=sheet.max_row
    for col in (12,13):sheet.cell(row,col).number_format="0.0%"
    if current:sheet.cell(row,5).fill=PatternFill("solid",fgColor="E2F0D9")
    else:sheet.cell(row,5).fill=PatternFill("solid",fgColor="FFF2CC")
    sheet.cell(row,17).hyperlink=p["source"]
    sheet.cell(row,22).number_format="0.000"
    sheet.row_dimensions[row].height=100


def game_summary(game,research):
    form=research["form"]
    a,b=(form.get(game[k]) or {} for k in ("Away Team","Home Team"))
    if a and b:
        away=game["Away Team"];home=game["Home Team"]
        projected_a=(a["goals_for"]+b["goals_against"])/2
        projected_b=(b["goals_for"]+a["goals_against"])/2
        return (f"{away}: {a['wins']}/{a['games']} recent wins, {a['goals_for']:.2f} GF and {a['goals_against']:.2f} GA/game. "
                f"{home}: {b['wins']}/{b['games']} recent wins, {b['goals_for']:.2f} GF and {b['goals_against']:.2f} GA/game. "
                f"Simple recent-form scoring comparison: {away} {projected_a:.2f}, {home} {projected_b:.2f}; "
                "small sample, not a calibrated forecast. Starting goalies and lines require game-day confirmation.")
    return "Recent team results incomplete; no unsupported game-level projection. Starting goalies and lines require game-day confirmation."


def _unique_title(game,used):
    import re
    raw=f"{game['away_code']} at {game['home_code']}"
    title=re.sub(r"[\\/*?:\[\]]","",raw)[:31]
    base=title;idx=2
    while title in used:
        title=f"{base[:27]} {idx}";idx+=1
    used.add(title);return title


def _write_game(workbook,game,research,analysis,quotes,status,used,now):
    sheet=workbook.create_sheet(_unique_title(game,used));setup(sheet,WIDTHS)
    heading(sheet,f"{game['Away Team']} at {game['Home Team']}")
    note(sheet,f"{game['Game Date (ET)']} | {game['venue'] or 'Venue unavailable'} | {analysis['provider']} | Odds: {status}")
    heading(sheet,"GAME SUMMARY & RECENT TEAM FORM")
    note(sheet,game_summary(game,research),height=55)
    if analysis.get("ai_context"):
        note(sheet,"AI interpretation (not independently verified): "+analysis["ai_context"],height=80)
    heading(sheet,"TOP PLAYER PROPS")
    header(sheet,HEADERS)
    for p in analysis["picks"]:selection_row(sheet,game,p,now)
    if not analysis["picks"]:note(sheet,"No qualifying player props.")
    heading(sheet,"ANYTIME GOALSCORERS")
    header(sheet,HEADERS)
    for p in analysis["goalscorers"]:selection_row(sheet,game,p,now)
    if not analysis["goalscorers"]:note(sheet,"No qualifying goalscorers.")
    if analysis.get("goal_watch"):
        heading(sheet,"ADDITIONAL SCORING OPPORTUNITY WATCH")
        note(sheet,"Alternatives with recent scoring or rising shot opportunity; not additional top selections, verified value claims, or frozen history bets.")
        header(sheet,HEADERS)
        for p in analysis["goal_watch"]:selection_row(sheet,game,p,now)
    heading(sheet,"FULL-GAME MARKET SNAPSHOTS")
    header(sheet,["Market","Selection","Point","Price","Sportsbook","Observed UTC","Status"])
    game_quotes=[q for q in quotes if q["market"] in ("h2h","spreads","totals")]
    # One best price per exact market side/point. No game-level bet unless
    # independently modeled; these rows are market context only.
    distinct={}
    for q in game_quotes:
        k=(q["market"],q["team"],q["side"],q["point"])
        if k not in distinct or q["price"]>distinct[k]["price"]:distinct[k]=q
    for q in list(distinct.values())[:18]:
        current=fresh(q,now)
        append(sheet,[q["market"],q["team"] if q["market"]!="totals" else q["side"],q["point"],q["price"] if current else None,
                      q["sportsbook"] if current else None,q["observed_at"],"Independently captured" if current else "Expired; recheck"])
        sheet.row_dimensions[sheet.max_row].height=36
    if not distinct:note(sheet,"No independently captured full-game lines. No price or line substituted.")
    heading(sheet,"AVAILABILITY / INJURY WATCH")
    for injury in research["injuries"]:
        note(sheet,f"{injury['player']} ({injury['team']}): {injury['status']} — verify game-day lineup.")
    if not research["injuries"]:note(sheet,"No explicit injury designation for researched candidates; this is not confirmation of availability.")
    heading(sheet,"QUALITY AND DATA GAPS")
    note(sheet,"Over research threshold: accept only an equal or lower live line; Under: equal or higher. Price and availability still require verification. No weather adjustment is applied to indoor NHL games.")
    if analysis.get("option_audit"):
        audit=analysis["option_audit"]
        overs=sum(p["side"]=="over" for p in analysis["picks"])
        unders=sum(p["side"]=="under" for p in analysis["picks"])
        note(sheet,f"Model v{analysis.get('model_version')}: {audit['over']} qualifying Over / {audit['under']} Under options; selected {overs} Over / {unders} Under; {audit['goals']} eligible goalscorers. No directional quota.")
    for gap in research["gaps"]+analysis["notes"][:8]:note(sheet,str(gap)[:500])
    heading(sheet,"RESEARCH SOURCES")
    for url in list(dict.fromkeys(research["sources"]+analysis.get("ai_sources",[]))):
        note(sheet,url,height=24)
        if isinstance(url,str) and url.startswith("https://"):sheet.cell(sheet.max_row,1).hyperlink=url

def _legacy_research(sheet):
    """Recover only explicitly unpriced rows from the first NHL report.

    The old workbook lacks the raw opportunity features. Re-rank visible
    historical frequencies conservatively and identify them as prior research,
    not equivalent to a fresh v2 analysis. Never reconstruct verified quotes.
    """
    import re
    from nhl_analysis import RESEARCH_VOLUME
    from nhl_research import GOAL,MARKETS
    sections={"TOP PLAYER PROPS":"picks","ANYTIME GOALSCORERS":"goalscorers"}
    analysis={"picks":[],"goalscorers":[],"provider":"Legacy research snapshot"}
    for row in range(1,sheet.max_row+1):
        section=sections.get(sheet.cell(row,1).value)
        if section is None:continue
        for values in sheet.iter_rows(min_row=row+2,values_only=True):
            if len(values)<18 or not values[1] or not values[2] or not values[3]:break
            if values[4]!="Research-only; not a sportsbook line":
                return None  # Exact timestamp/quote provenance is not recoverable.
            try:
                sh,sd=map(int,str(values[9]).split("/"));rh,rd=map(int,str(values[10]).split("/"))
                season,recent=float(values[7]),float(values[8])
                if not (0<=sh<=sd and 0<=rh<=rd and sd>=5 and rd>=3 and season>=0 and recent>=0):continue
            except (ValueError,TypeError):continue
            source=str(values[16] or "")
            ident=re.fullmatch(r"https://api-web\.nhle\.com/v1/player/(\d+)/game-log/\d{8}/[23]",source)
            if not ident:continue
            selection=str(values[3])
            if section=="goalscorers" and selection.casefold()=="anytime goal scorer":
                market,field,side,point=GOAL,"goals","yes",None
                prior=.25
            else:
                match=re.fullmatch(r"(Over|Under) (\d+(?:\.\d+)?) (.+)",selection,re.I)
                if not match:continue
                pair=next(((m,f) for m,(label,f) in MARKETS.items() if label.casefold()==match[3].casefold()),None)
                if pair is None:continue
                market,field=pair;side=match[1].casefold();point=float(match[2]);prior=.5
                # Do not resurrect obvious sparse unpriced v1 unders.
                if season<RESEARCH_VOLUME[field] or sh/sd>.85:continue
            score=.6*(sh+6*prior)/(sd+6)+.4*(rh+4*prior)/(rd+4)
            # A v2 ranking may be present already; use its displayed score only
            # for an unpriced row with the exact recognized schema.
            if len(values)>=22 and isinstance(values[21],(int,float)):
                score=float(values[21])
            analysis[section].append({"player_id":ident[1],"player":values[1],"team":values[2],
                "market":market,"stat":field,"side":side,"point":point,"selection":selection,"quote":None,
                "break_even":None,"season_average":season,"recent_average":recent,"season_hits":sh,"season_decisions":sd,
                "recent_hits":rh,"recent_decisions":rd,"observed_rate":.6*sh/sd+.4*rh/rd,"rank_score":score,
                "source":source,"availability":str(values[14] or "Unconfirmed")+" | Prior capture; recheck schedule and role",
                "selection_origin":"Legacy workbook research","threshold_basis":"Prior displayed research threshold, not current",
                "legacy_context":"Prior workbook; complete opportunity inputs unavailable."})
    return {"analysis":analysis} if analysis["picks"] or analysis["goalscorers"] else None


def write_workbook(path,entries,history,day,mode):
    from nhl_research import is_pregame
    from slate_accumulation import Slate,scope_for,kickoff
    now=datetime.now(timezone.utc)
    season=entries[0][0].get("season","") if entries else ""
    state=Slate(path,scope_for("nhl",season,day,"paid" if mode=="Paid AI" else "free"),_legacy_research)
    records=[]
    for g,r,a,q,status in entries:
        # Retain only fields needed by the workbook renderer; the full logs
        # and tuple-keyed historical query map need not be stored twice.
        compact={k:r[k] for k in ("form","injuries","gaps","sources")}
        records.append({"game":g,"payload":{"research":compact,"analysis":a,"quotes":q,"status":status},
                        "failed":a.get("provider")=="Skipped after kickoff"})
    state.merge(records)
    workbook=state.workbook
    state.clear("Daily Matchups","Best Overall Bets","Historical Results")
    summary=workbook.create_sheet("Daily Matchups",0)
    setup(summary,[29,29,29,24,30,18,18,45,28,32])
    heading(summary,f"NHL MATCHUPS — {day} — accumulated slate",10)
    header(summary,["Kickoff ET","Away team","Home team","Venue","Analysis","Player props","Goalscorers","Odds status","Last generated UTC","Slate status"])
    for entry in state.entries:
        g=entry["game"];payload=entry.get("payload")
        if payload and not entry.get("legacy"):
            a=payload["analysis"]
            values=[g["Game Date (ET)"],g["Away Team"],g["Home Team"],g.get("venue"),a["provider"],len(a["picks"]),len(a["goalscorers"]),payload["status"]]
        else:
            row=entry["legacy_summary"]
            values=[row.get(k) for k in ("Kickoff ET","Away team","Home team","Venue","Analysis","Player props","Goalscorers","Odds status")]
        append(summary,values+[entry.get("captured") or "Legacy capture",state.display_status(entry)])
        summary.row_dimensions[summary.max_row].height=36
    state.render_new(lambda wb,e,used:_write_game(wb,e["game"],e["payload"]["research"],e["payload"]["analysis"],e["payload"]["quotes"],e["payload"]["status"],used,now))
    overall=workbook.create_sheet("Best Overall Bets",1);setup(overall,WIDTHS)
    heading(overall,"BEST OVERALL BETS / RESEARCH CANDIDATES")
    note(overall,"Top 10 distinct upcoming selections ranked by context-adjusted research score. Scores and historical rates are not calibrated probabilities. Earlier captured quotes require a fresh check. Research thresholds are not live lines. Legacy shortlists use available displayed historical evidence only; regenerate for v2 context."+state.legacy_warning(),height=75 if state.legacy_count else 38)
    header(overall,HEADERS)
    all_picks=[]
    for e in state.known():
        g=e["game"];a=e["payload"]["analysis"]
        if e.get("legacy"):
            start=kickoff(g)
            if not start or start<=now:continue
        elif not is_pregame(g,now):continue
        all_picks.extend((g,p) for p in a["picks"]+a["goalscorers"])
    def score(gp):
        p=gp[1]
        q=p.get("quote")
        rank=p.get("rank_score_before_price",p["rank_score"]) if q and not fresh(q,now) else p["rank_score"]
        return rank,p["season_decisions"],p["observed_rate"]
    all_picks.sort(key=score,reverse=True)
    seen=set()
    for g,p in all_picks:
        identity=(g.get("event_id") or (g["Away Team"],g["Home Team"],g["Game Date (ET)"]),p["player_id"],p["market"])
        if identity in seen:continue
        seen.add(identity);selection_row(overall,g,p,now)
        if len(seen)==10:break
    if not seen:note(overall,"No evidence-supported upcoming selections available.")
    add_history_sheet(workbook,history)
    state.save()
