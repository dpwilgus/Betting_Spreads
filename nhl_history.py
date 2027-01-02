"""Separate NHL pregame history and line archive, with official boxscore grading."""
from __future__ import annotations
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import sqlite3

from nhl_research import NHL,GOAL,MARKETS,instant,is_pregame,number,_get_json
from nhl_odds import fresh

DB_NAME="nhl_research_history.sqlite3"
HISTORY_BOOK="NHL_Research_History.xlsx"


@contextmanager
def connect(path):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=10)
    db.row_factory=sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS frozen (
      event TEXT NOT NULL, strategy TEXT NOT NULL, kickoff TEXT NOT NULL, matchup TEXT NOT NULL,
      recorded_at TEXT NOT NULL, selections TEXT NOT NULL, PRIMARY KEY(event,strategy)
    );
    CREATE TABLE IF NOT EXISTS results (
      event TEXT NOT NULL, strategy TEXT NOT NULL, ordinal INTEGER NOT NULL,
      outcome TEXT NOT NULL, actual INTEGER, updated_at TEXT NOT NULL,
      PRIMARY KEY(event,strategy,ordinal)
    );
    CREATE TABLE IF NOT EXISTS quotes (
      event TEXT NOT NULL, player TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL,
      point TEXT NOT NULL, book TEXT NOT NULL, observed TEXT NOT NULL, data TEXT NOT NULL,
      PRIMARY KEY(event,player,market,side,point,book,observed)
    );
    """)
    try:
        with db:
            yield db
    finally:
        db.close()


def archive(path,game,quotes,now=None):
    now=now or datetime.now(timezone.utc)
    if not is_pregame(game,now):
        return 0
    valid=[q for q in quotes if q.get("event_id")==game["event_id"] and fresh(q,now)]
    with connect(path) as db:
        before=db.total_changes
        db.executemany("INSERT OR IGNORE INTO quotes VALUES (?,?,?,?,?,?,?,?)",[
            (q["event_id"],str(q.get("player_id") or q["player"]),q["market"],q["side"],
             str(q["point"]),q["sportsbook"],q["observed_at"],json.dumps(q,ensure_ascii=False))
            for q in valid])
        return db.total_changes-before


def prior_quotes(path,game,player_id,market,now=None,team=None):
    """Historical reference only, with exact sport/event and pregame boundaries."""
    now=now or datetime.now(timezone.utc)
    if not Path(path).exists():
        return []
    with connect(path) as db:
        rows=db.execute("SELECT data FROM quotes WHERE event<>? AND player=? AND market=? ORDER BY observed DESC LIMIT 500",
                        (game["event_id"],str(player_id),market)).fetchall()
    result=[];seen=set()
    start=instant(game["event_start_utc"])
    for row in rows:
        q=json.loads(row["data"])
        kickoff,observed=instant(q.get("kickoff")),instant(q.get("observed_at"))
        if (not start or not kickoff or not observed or not observed<kickoff<min(now,start)
                or kickoff<min(now,start)-timedelta(days=90) or q["event_id"] in seen
                or (team and q.get("team")!=team)):
            continue
        seen.add(q["event_id"]);result.append(q)
        if len(result)>=5:break
    return result


def freeze(path,game,analysis,mode,odds,now=None):
    now=now or datetime.now(timezone.utc)
    if not is_pregame(game,now):
        return 0
    # Old unversioned strategy records are model v1. Keep them immutable
    # while allowing a genuinely new model to freeze a pregame comparison.
    version=analysis.get("model_version",1)
    suffix=f" (v{version})" if version!=1 else ""
    strategy=f"{mode} / {'Odds API' if odds else 'research-only'}{suffix}"
    groups={strategy:analysis["picks"]+analysis["goalscorers"]}
    if analysis["provider"] not in ("Independent research","Skipped after kickoff"):
        groups[f"Paired baseline / {strategy}"]=analysis["baseline_picks"]+analysis["baseline_goalscorers"]
    with connect(path) as db:
        added=0
        for strategy,picks in groups.items():
            if not picks:
                continue
            clean=[]
            for p in picks:
                row=dict(p)
                if row.get("quote") and not fresh(row["quote"],now):
                    row["quote_status_at_freeze"]="expired"
                else:
                    row["quote_status_at_freeze"]="verified" if row.get("quote") else "unverified"
                clean.append(row)
            cursor=db.execute("INSERT OR IGNORE INTO frozen VALUES (?,?,?,?,?,?)",
                         (game["event_id"],strategy,game["event_start_utc"],f"{game['Away Team']} at {game['Home Team']}",now.isoformat(),json.dumps(clean,ensure_ascii=False)))
            if cursor.rowcount:
                added+=len(clean)
        return added


def _player_box_rows(p,box):
    groups=box.get("playerByGameStats") or {}
    return [row for team in ("awayTeam","homeTeam")
            for group in ("forwards","defense","defensemen")
            for row in (groups.get(team) or {}).get(group,[])
            if str(row.get("playerId"))==str(p["player_id"])]


def grade_selection(p,box,log_actual=None):
    # The official box score is the only grading source. Missing stats/player
    # are unresolved, not an assumed zero, win, loss, or sportsbook void.
    found=_player_box_rows(p,box)
    if len(found)!=1:
        return "Review",None
    row=found[0]
    field=p["stat"]
    actual=number(row.get("sog" if field=="shots" else field))
    if actual is None and field=="points":
        g,a=number(row.get("goals")),number(row.get("assists"))
        if g is not None and a is not None:actual=g+a
    if actual is None:
        actual=number(log_actual)
    if actual is None:
        return "Review",None
    if p["market"]==GOAL:
        return ("Hit" if actual>=1 else "Miss"),actual
    if p["side"] not in {"over","under"} or p["point"] is None:
        return "Review",None
    if actual==p["point"]:
        return "Push",actual
    hit=actual>p["point"] if p["side"]=="over" else actual<p["point"]
    return ("Hit" if hit else "Miss"),actual


def settle(path,getter=None,now=None):
    getter=getter or _get_json;now=now or datetime.now(timezone.utc)
    if not Path(path).exists():return 0,0
    with connect(path) as db:
        frozen=db.execute("SELECT * FROM frozen").fetchall()
        settled={(r["event"],r["strategy"],r["ordinal"]) for r in db.execute("SELECT * FROM results WHERE outcome IN ('Hit','Miss','Push')")}
    cache={};log_cache={};updates=[];failures=0
    for group in frozen:
        event=group["event"];kickoff=instant(group["kickoff"])
        if not kickoff or kickoff>=now:
            continue
        pending=[(i,p) for i,p in enumerate(json.loads(group["selections"]),1) if (event,group["strategy"],i) not in settled]
        if not pending:continue
        if event not in cache:
            try:
                cache[event]=getter(f"{NHL}/gamecenter/{event}/boxscore")
            except Exception:
                cache[event]={};failures+=1
        box=cache[event]
        if str(box.get("id") or "")!=event or box.get("gameState") not in {"OFF","FINAL"}:
            continue
        for i,p in pending:
            outcome,actual=grade_selection(p,box)
            # Some official boxscores omit individual power-play/blocked
            # shot statistics. Match the exact completed event in that
            # player's official season log, never infer a missing zero.
            if (outcome=="Review" and len(_player_box_rows(p,box))==1
                    and len(event)==10 and event.isdigit() and event[4:6] in {"02","03"}
                    and str(p.get("player_id","")).isdigit() and p.get("stat") in
                    {field for _,field in MARKETS.values()}|{"goals"}):
                season=f"{event[:4]}{int(event[:4])+1}"
                url=f"{NHL}/player/{p['player_id']}/game-log/{season}/{int(event[4:6])}"
                if url not in log_cache:
                    try:log_cache[url]=getter(url)
                    except Exception:log_cache[url]={};failures+=1
                matched=[r for r in log_cache[url].get("gameLog",[]) if str(r.get("gameId"))==event]
                if len(matched)==1:
                    value=number(matched[0].get(p["stat"]))
                    outcome,actual=grade_selection(p,box,value)
            updates.append((event,group["strategy"],i,outcome,actual,now.isoformat()))
    if updates:
        with connect(path) as db:
            db.executemany("INSERT OR REPLACE INTO results VALUES (?,?,?,?,?,?)",updates)
    return sum(r[3] in ("Hit","Miss","Push") for r in updates),failures


def rows(path):
    if not Path(path).exists():return []
    with connect(path) as db:
        outcomes={(r["event"],r["strategy"],r["ordinal"]):dict(r) for r in db.execute("SELECT * FROM results")}
        output=[]
        for group in db.execute("SELECT * FROM frozen ORDER BY kickoff,strategy"):
            for i,p in enumerate(json.loads(group["selections"]),1):
                resolved=outcomes.get((group["event"],group["strategy"],i),{})
                output.append({**p,"event":group["event"],"strategy":group["strategy"],"kickoff":group["kickoff"],
                               "matchup":group["matchup"],"outcome":resolved.get("outcome","Pending"),"actual":resolved.get("actual")})
    return output


def add_history_sheet(workbook,history):
    from openpyxl.styles import Font,PatternFill
    from openpyxl.utils import get_column_letter
    sheet=workbook.create_sheet("Historical Results")
    sheet.append(["Strategy","Hits","Misses","Pushes","Review / pending","Observed hit rate"])
    groups=defaultdict(list)
    for r in history:groups[r["strategy"]].append(r["outcome"])
    for strategy,outcomes in sorted(groups.items()):
        h,m=outcomes.count("Hit"),outcomes.count("Miss")
        sheet.append([strategy,h,m,outcomes.count("Push"),outcomes.count("Review")+outcomes.count("Pending"),h/(h+m) if h+m else None])
        sheet.cell(sheet.max_row,6).number_format="0.0%"
    sheet.append([])
    breakdown_header=sheet.max_row+1
    sheet.append(["Strategy / model","Market","Direction","Hits","Misses","Pushes","Review / pending","Hit rate","Sample note"])
    breakdown=defaultdict(list)
    for r in history:breakdown[(r["strategy"],r.get("market","Unknown"),r.get("side","Unknown"))].append(r["outcome"])
    for (strategy,market,side),outcomes in sorted(breakdown.items()):
        h,m=outcomes.count("Hit"),outcomes.count("Miss")
        sheet.append([strategy,market,side,h,m,outcomes.count("Push"),outcomes.count("Review")+outcomes.count("Pending"),
                      h/(h+m) if h+m else None,"Small sample; no calibration" if h+m<30 else "Descriptive only"])
        sheet.cell(sheet.max_row,8).number_format="0.0%"
    sheet.append([])
    header=sheet.max_row+1
    sheet.append(["Kickoff UTC","Matchup","Strategy","Player","Selection","Captured price","Price at freeze","Outcome","Actual"])
    for r in history:
        q=r.get("quote") or {}
        values=[r["kickoff"],r["matchup"],r["strategy"],r["player"],r["selection"],q.get("price"),
                r.get("quote_status_at_freeze"),r["outcome"],r["actual"]]
        sheet.append(["'"+v if isinstance(v,str) and v.startswith(("=","+","-","@")) else v for v in values])
    for line in (1,breakdown_header,header):
        for c in sheet[line]:c.font=Font(color="FFFFFF",bold=True);c.fill=PatternFill("solid",fgColor="17365D")
    for i,w in enumerate([35,40,45,26,28,18,20,18,14],1):sheet.column_dimensions[get_column_letter(i)].width=w
    sheet.freeze_panes="A2"


def write_history(path,history):
    from openpyxl import Workbook
    workbook=Workbook();workbook.remove(workbook.active)
    add_history_sheet(workbook,history)
    workbook.save(path);workbook.close()
