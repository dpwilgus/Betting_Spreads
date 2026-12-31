"""Append-only pregame player-market snapshots; never a live quote provider.

Shared by the free and paid applications. Only an independent Odds API response
may enter as an API observation; explicit CSV imports are user-supplied. No
network requests, result backfill or implied future probability in this module.
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

UTC = timezone.utc
MARKETS = {"player_anytime_td", "player_pass_yds", "player_pass_attempts", "player_pass_completions",
           "player_pass_tds", "player_pass_interceptions", "player_rush_yds", "player_rush_attempts",
           "player_reception_yds", "player_receptions", "player_rush_reception_yds"}
FIELDS = ("sport", "event_id", "kickoff", "team", "player", "market", "side", "point",
          "sportsbook", "price", "observed_at", "market_updated_at", "source_url", "origin")
SCHEMA = """
CREATE TABLE IF NOT EXISTS market_snapshots (
 sport TEXT NOT NULL, event_id TEXT NOT NULL, kickoff TEXT NOT NULL,
 team TEXT NOT NULL, player TEXT NOT NULL, player_key TEXT NOT NULL,
 market TEXT NOT NULL, side TEXT NOT NULL, point TEXT NOT NULL,
 sportsbook TEXT NOT NULL, price INTEGER NOT NULL, observed_at TEXT NOT NULL,
 market_updated_at TEXT NOT NULL, source_url TEXT NOT NULL, origin TEXT NOT NULL,
 PRIMARY KEY(sport,event_id,team,player_key,market,side,point,sportsbook,observed_at,origin,price)
);
CREATE INDEX IF NOT EXISTS market_lookup ON market_snapshots(sport,team,player_key,market,side,kickoff);
"""
def key(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())

def path():
    return Path(os.environ.get("BETTING_MARKET_HISTORY_PATH") or Path.home()/".betting_spreads"/"market_history.sqlite3").expanduser()

def instant(value):
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return d.astimezone(UTC) if d.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None

def numeric(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None

def american(value):
    n = numeric(value)
    if n is None or n != int(n) or not 100 <= abs(n) <= 100000:
        return None
    return int(n)

def break_even(price):
    p = american(price)
    return (100/(p+100) if p > 0 else -p/(-p+100)) if p is not None else None

def decimal_price(price):
    p = american(price)
    return 1/break_even(p) if p is not None else None

def fmt_price(price):
    return f"{price:+d}" if isinstance(price, int) else ""

def threshold_parts(value):
    """Parse a numeric Over/Under research threshold, not an odds quote."""
    match=re.match(r"^\s*(over|under)\s+([0-9]+(?:\.[0-9]+)?)\b",str(value or ""),re.I)
    if not match:return None
    side,point=match.group(1).casefold(),numeric(match.group(2))
    return (side,point) if point is not None else None

def line_eligible(model_threshold, sportsbook_point):
    """Line-only screen: a worse line invalidates the original suggestion."""
    parsed=threshold_parts(model_threshold)
    point=numeric(sportsbook_point)
    if parsed is None or point is None:return None
    side,threshold=parsed
    return point<=threshold if side=="over" else point>=threshold

def line_rule(model_threshold):
    parsed=threshold_parts(model_threshold)
    if not parsed:return ""
    side,point=parsed
    if side=="over":
        return f"Over only if book line is {point:g} or LOWER; higher line = pass."
    return f"Under only if book line is {point:g} or HIGHER; lower line = pass."

def _safe_url(value):
    url = str(value or "")
    try:
        p = urlsplit(url)
        # Strip query strings/fragments (including potential API keys).
        return f"https://{p.netloc}{p.path}" if p.scheme == "https" and p.hostname and not p.username and not p.password else ""
    except ValueError:
        return ""

def _text(value, limit=200):
    value = str(value or "").strip()
    # Spreadsheet formula safety and bounded archive rows.
    return value if value and len(value) <= limit and not value.startswith(("=", "+", "-", "@")) and all(ord(c)>=32 for c in value) else ""

def normalize(row, *, origin, now=None):
    now = now or datetime.now(UTC)
    kickoff, observed = instant(row.get("kickoff")), instant(row.get("observed_at"))
    updated = instant(row.get("market_updated_at")) if row.get("market_updated_at") else observed
    sport, market = row.get("sport"), row.get("market")
    player, team, book = (_text(row.get(k)) for k in ("player", "team", "sportsbook"))
    event = _text(row.get("event_id"))
    side = str(row.get("side") or "").casefold()
    price, point = american(row.get("price")), numeric(row.get("point"))
    url = _safe_url(row.get("source_url"))
    if (sport not in ("nfl","college") or market not in MARKETS or not player or not team or not book
            or not event or not kickoff or not observed or not updated or not url or price is None
            or observed >= kickoff or observed > now or updated > observed
            or origin not in {"odds_api", "user_supplied"}):
        return None
    if market == "player_anytime_td":
        if side not in {"yes","no"} or row.get("point") not in (None,""):
            return None
        point = ""
    else:
        if side not in {"over","under"} or point is None or not 0 <= point <= 10000:
            return None
        point = f"{point:g}"
    return dict(sport=sport,event_id=event,kickoff=kickoff.isoformat(),team=team,
                player=player,player_key=key(player),market=market,side=side,point=point,
                sportsbook=book,price=price,observed_at=observed.isoformat(),
                market_updated_at=updated.isoformat(),source_url=url,origin=origin)

def _connect(db):
    target = Path(db)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn

def record(rows, *, db=None, origin, now=None):
    """Validate all fields; immutable de-duplication. No unsupported quote promoted."""
    valid = [normalized for row in rows if (normalized := normalize(row, origin=origin, now=now))]
    if not valid:
        return 0
    cols = (*FIELDS, "player_key")
    conn = _connect(db or path())
    try:
        with conn:
            initial = conn.total_changes
            conn.executemany(f"INSERT OR IGNORE INTO market_snapshots ({','.join(cols)}) VALUES ({','.join(':'+c for c in cols)})",valid)
            return conn.total_changes-initial
    finally:
        conn.close()

def independent_rows(game, research):
    """Map exact quote names to a single independently known current team."""
    teams = {}
    for team, players in (research.get("rosters") or {}).items():
        for name in players:
            teams.setdefault(key(name),set()).add(team)
    for team, players in (research.get("selected_player_candidates") or {}).items():
        for p in players:
            if p.get("name"):
                teams.setdefault(key(p["name"]),set()).add(team)
    output = []
    for q in research.get("verified_player_prop_markets") or []:
        if not isinstance(q,dict):
            continue
        matched = teams.get(key(q.get("player")),set())
        if len(matched)!=1 or not matched <= {game.get("Away Team"),game.get("Home Team")}:
            continue
        output.append({"sport":game.get("sport","nfl"),"event_id":game.get("event_id"),
            "kickoff":game.get("event_start_utc"),"team":next(iter(matched)),"player":q.get("player"),
            "market":q.get("market_key"),"side":q.get("side"),"point":q.get("point"),
            "sportsbook":q.get("sportsbook"),"price":q.get("price"),"observed_at":q.get("retrieved_at"),
            "market_updated_at":q.get("market_updated_at"),"source_url":q.get("source_url")})
    return output

def record_independent(game,research,db=None,now=None):
    if research.get("odds_api_enabled") is not True:
        return 0
    return record(independent_rows(game,research),db=db,origin="odds_api",now=now)

def read_for_game(game, db=None, now=None, days=100):
    """Exact sport/team and time bounds; excludes future games and observations."""
    target = Path(db or path())
    kickoff = instant(game.get("event_start_utc"))
    now = now or datetime.now(UTC)
    if not target.is_file() or not kickoff or not game.get("event_id"):
        return []
    cutoff = min(now,kickoff)
    conn = sqlite3.connect(target, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("""SELECT * FROM market_snapshots
            WHERE sport=? AND team IN (?,?) AND observed_at<? AND kickoff>=?
            AND ((event_id=? AND kickoff=?) OR (event_id<>? AND kickoff<?))
            ORDER BY observed_at DESC""",(game.get("sport","nfl"),game.get("Away Team"),game.get("Home Team"),
                  cutoff.isoformat(),(cutoff-timedelta(days=days)).isoformat(),str(game["event_id"]),
                  kickoff.isoformat(),str(game["event_id"]),cutoff.isoformat()))]
    finally:
        conn.close()

def reference(rows, game, team, player, market, side, point=None):
    """Last observation per event/book, exact point for prices; no cross-line comparison."""
    same = [r for r in rows if r["team"]==team and r["player_key"]==key(player)
            and r["market"]==market and r["side"]==side.casefold()]
    # Current-game data are saved snapshots, not verified current quotes.
    event = str(game.get("event_id"))
    # API and manual samples are never pooled. Prefer independent observations.
    prior_all = [r for r in same if r["event_id"]!=event]
    prior_origin = "odds_api" if any(r["origin"]=="odds_api" for r in prior_all) else "user_supplied"
    prior_all = [r for r in prior_all if r["origin"]==prior_origin]
    line = "" if market=="player_anytime_td" else (f"{point:g}" if point is not None else None)
    recent = {}
    for r in sorted(prior_all,key=lambda v:v["observed_at"],reverse=True):
        recent.setdefault((r["event_id"],r["sportsbook"]),r)
    # Per-event median avoids allowing book count or repeated polls to inflate sample.
    per_event = {}
    for r in recent.values():
        per_event.setdefault(r["event_id"],[]).append(r)
    line_medians = [median(float(r["point"]) for r in rr) for rr in per_event.values() if rr and rr[0]["point"]!=""]
    exact_events = {}
    for r in sorted(prior_all,key=lambda v:v["observed_at"],reverse=True):
        if line is not None and r["point"]==line:
            exact_events.setdefault((r["event_id"],r["sportsbook"]),r)
    price_events = {}
    for r in exact_events.values():
        price_events.setdefault(r["event_id"],[]).append(break_even(r["price"]))
    prices = [median(rr) for rr in price_events.values()]
    event_all = [r for r in same if r["event_id"]==event]
    current = [r for r in event_all if line is None or r["point"]==line]
    current_origin = "odds_api" if any(r["origin"]=="odds_api" for r in current) else "user_supplied"
    current = [r for r in current if r["origin"]==current_origin]
    latest = max(current,key=lambda r:r["observed_at"],default=None)
    opening = None
    if latest:
        opening = min((r for r in current if r["sportsbook"]==latest["sportsbook"] and r["point"]==latest["point"]),key=lambda r:r["observed_at"])
    event_book = [r for r in event_all if latest and r["sportsbook"]==latest["sportsbook"] and r["origin"]==latest["origin"]]
    first_line = min(event_book,key=lambda r:r["observed_at"],default=None)
    return {"prior_events":len(per_event),"prior_line":median(line_medians) if line_medians else None,
            "prior_exact_price_events":len(prices),"prior_break_even":median(prices) if prices else None,
            "prior_origin":prior_origin if per_event else None,"latest":latest,"first_same_book":opening,"first_book_line":first_line}

def compact_context(rows,game,max_items=30):
    """Bounded history for paid/verified prompts. Chronology and provenance explicit."""
    groups = {}
    for r in rows:
        groups.setdefault((r["team"],r["player"],r["market"],r["side"]),r)
    out=[]
    for (team,player,market,side), newest in groups.items():
        ref=reference(rows,game,team,player,market,side,numeric(newest["point"]))
        if not ref["prior_events"] and not ref["latest"]:
            continue
        latest=ref["latest"]
        out.append({"team":team,"player":player,"market":market,"side":side,"prior_events":ref["prior_events"],
            "prior_median_line":ref["prior_line"],"prior_exact_price_events":ref["prior_exact_price_events"],
            "prior_exact_point":newest["point"],"prior_median_break_even":ref["prior_break_even"],
            "prior_origin":ref["prior_origin"],
            "first_observed_same_book":({k:ref["first_book_line"][k] for k in ("point","price","sportsbook","observed_at","origin")} if ref["first_book_line"] else None),
            "saved_this_event":({k:latest[k] for k in ("point","price","sportsbook","observed_at","origin")} if latest else None)})
    return out[:max_items]

def workbook_sheet(workbook,games,analyses):
    """Display bounded observed snapshot ledger, with raw full history retained locally."""
    s=workbook.create_sheet("Sportsbook History")
    s.append(["PREGAME SPORTSBOOK HISTORY — SAVED OBSERVATIONS, NOT LIVE QUOTES"])
    s.append(["Automatic API snapshots and user-imported prices are provenance-separated. Prior events are not today's available lines. Prices are American odds."])
    s.append(["Matchup","League","Event ID","Kickoff UTC","Team","Player","Market","Side","Line","Book","Price","Break-even %","Observed UTC","Market updated UTC","Origin","Source","Event relation"])
    count=0
    for game,analysis in zip(games,analyses):
        rows=analysis.get("market_history_rows",[])
        for r in rows[:300]:
            s.append([f"{game.get('Away Team')} at {game.get('Home Team')}",r["sport"],r["event_id"],r["kickoff"],r["team"],r["player"],
                      r["market"],r["side"],r["point"],r["sportsbook"],fmt_price(r["price"]),round(100*break_even(r["price"]),2),
                      r["observed_at"],r["market_updated_at"],r["origin"],r["source_url"],
                      "Selected event — saved" if r["event_id"]==str(game.get("event_id")) else "Prior event"])
            count+=1
    if not count:
        s.append(["No archived prices yet. Capture them during a future verified run, or explicitly import dated prices; research mode makes no Odds API calls."])
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    s.freeze_panes="F4"; s.auto_filter.ref=f"A3:Q{max(3,s.max_row)}"
    for c in s[3]:
        c.fill=PatternFill("solid",fgColor="17365D"); c.font=Font(color="FFFFFF",bold=True)
    for i,w in enumerate([40,12,16,28,26,25,25,12,12,20,12,15,28,28,18,50,25],1):
        s.column_dimensions[get_column_letter(i)].width=w
    s.sheet_view.showGridLines=False
    s.merge_cells("A1:Q1");s.merge_cells("A2:Q2");s["A2"].alignment=Alignment(wrap_text=True)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("import","export","template"))
    parser.add_argument("csv_path",type=Path)
    args=parser.parse_args()
    if args.action=="import":
        with args.csv_path.open(newline="",encoding="utf-8-sig") as f:
            rows=list(csv.DictReader(f))
        invalid=sum(normalize(r, origin="user_supplied") is None for r in rows)
        if invalid:
            raise SystemExit(f"{invalid} invalid rows; nothing imported. Check required fields, timestamps, and American prices.")
        print(f"Imported {record(rows,origin='user_supplied')} unique USER-SUPPLIED historical observations; no API requests.")
    else:
        with args.csv_path.open("x",newline="",encoding="utf-8") as f:
            writer=csv.DictWriter(f,fieldnames=FIELDS,extrasaction="ignore"); writer.writeheader()
            if args.action=="export" and path().is_file():
                conn=sqlite3.connect(path());conn.row_factory=sqlite3.Row
                try: writer.writerows(dict(r) for r in conn.execute("SELECT * FROM market_snapshots ORDER BY observed_at"))
                finally: conn.close()
        print(args.csv_path)

if __name__=="__main__":
    main()
