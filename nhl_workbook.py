"""NHL workbook: same user-facing structure as football, separate output paths."""
from datetime import datetime,timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment,Font,PatternFill
from openpyxl.utils import get_column_letter

from nhl_odds import fresh
from nhl_history import add_history_sheet

HEADERS=["Matchup","Player","Team","Selection / research threshold","Line status","Price","Sportsbook",
         "Season avg","Last-five avg","Season hits/decisions","Recent hits/decisions","Weighted observed rate",
         "Break-even at captured price","Selection origin","Availability / risk","Previous captured lines (not current)","Game log source","Quote observed UTC"]
WIDTHS=[36,25,23,31,30,13,22,15,15,20,20,20,20,23,54,55,49,30]


def safe(value):
    if isinstance(value,str) and value.startswith(("=","+","-","@")):
        return "'"+value
    return value


def append(sheet,values):
    sheet.append([safe(v) for v in values])
    for c in sheet[sheet.max_row]:
        c.alignment=Alignment(wrap_text=True,vertical="top")


def heading(sheet,title,columns=18):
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


def note(sheet,text,columns=18,height=38):
    append(sheet,[text]);row=sheet.max_row
    sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
    sheet.row_dimensions[row].height=height


def setup(sheet,widths):
    sheet.sheet_view.showGridLines=False
    for i,w in enumerate(widths,1):
        sheet.column_dimensions[get_column_letter(i)].width=w
    sheet.freeze_panes="D3"


def selection_row(sheet,game,p,now):
    q=p.get("quote") or {}
    current=bool(q and fresh(q,now))
    status="Independently captured" if current else "Expired captured line — recheck" if q else "Research-only; not a sportsbook line"
    price=q.get("price") if current else None
    append(sheet,[f"{game['Away Team']} at {game['Home Team']}",p["player"],p["team"],p["selection"],status,price,
                  q.get("sportsbook") if current else None,p["season_average"],p["recent_average"],
                  f'{p["season_hits"]}/{p["season_decisions"]}',f'{p["recent_hits"]}/{p["recent_decisions"]}',p["observed_rate"],
                  p["break_even"] if current else None,p["selection_origin"],p["availability"]+(f" | Recent TOI: {p['recent_toi']:.1f} min" if p.get("recent_toi") is not None else ""),
                  (p.get("threshold_basis","") if not q or current else "Expired captured threshold")+" | "+p.get("prior_reference","No earlier captured lines"),p["source"],q.get("observed_at")])
    row=sheet.max_row
    for col in (12,13):sheet.cell(row,col).number_format="0.0%"
    if current:sheet.cell(row,5).fill=PatternFill("solid",fgColor="E2F0D9")
    else:sheet.cell(row,5).fill=PatternFill("solid",fgColor="FFF2CC")
    sheet.cell(row,17).hyperlink=p["source"]
    sheet.row_dimensions[row].height=64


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


def write_workbook(path,entries,history,day,mode):
    now=datetime.now(timezone.utc)
    workbook=Workbook();summary=workbook.active;summary.title="Daily Matchups"
    setup(summary,[29,29,29,24,30,18,18,45])
    heading(summary,f"NHL MATCHUPS — {day} — {mode}",8)
    header(summary,["Kickoff ET","Away team","Home team","Venue","Analysis","Player props","Goalscorers","Odds status"])
    for g,r,a,q,status in entries:
        append(summary,[g["Game Date (ET)"],g["Away Team"],g["Home Team"],g["venue"],a["provider"],len(a["picks"]),len(a["goalscorers"]),status])
        summary.row_dimensions[summary.max_row].height=36
    overall=workbook.create_sheet("Best Overall Bets");setup(overall,WIDTHS)
    heading(overall,"BEST OVERALL BETS / RESEARCH CANDIDATES")
    note(overall,"Top 10 distinct selections ranked by observed historical support, not a guaranteed or calibrated probability. Unverified thresholds are not live sportsbook lines.")
    header(overall,HEADERS)
    all_picks=[(g,p) for g,_,a,_,_ in entries for p in a["picks"]+a["goalscorers"]]
    all_picks.sort(key=lambda gp:(gp[1]["observed_rate"],gp[1]["rank_score"],gp[1]["season_decisions"]),reverse=True)
    seen=set()
    for g,p in all_picks:
        identity=(g["event_id"],p["player_id"],p["market"])
        if identity in seen:continue
        seen.add(identity);selection_row(overall,g,p,now)
        if len(seen)==10:break
    if not seen:note(overall,"No evidence-supported selections available.")
    used={s.title for s in workbook.worksheets}
    for game,research,analysis,quotes,status in entries:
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
        for gap in research["gaps"]+analysis["notes"][:8]:note(sheet,str(gap)[:500])
        heading(sheet,"RESEARCH SOURCES")
        for url in list(dict.fromkeys(research["sources"]+analysis.get("ai_sources",[]))):
            note(sheet,url,height=24)
            if isinstance(url,str) and url.startswith("https://"):sheet.cell(sheet.max_row,1).hyperlink=url
    add_history_sheet(workbook,history)
    workbook.save(path);workbook.close()
