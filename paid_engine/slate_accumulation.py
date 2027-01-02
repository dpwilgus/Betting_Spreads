"""Atomic, same-slate workbook accumulation. No networking or provider calls.

The hidden sheet stores output inputs, not API credentials, so shortlist
rebuilding never requires another research or AI run. Earlier matchup sheets
are left intact. Legacy workbooks keep their sheets even without raw inputs.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zlib
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook

META="_SlateSnapshot"
LEGACY_SHORTLIST="Legacy Best Overall Bets"
FORMAT="betting-spreads-slate-v1"
ET=ZoneInfo("America/New_York")
GLOBALS={"Weekly Matchups","Daily Matchups","Best Overall Bets","Historical Results",
         "Historical Lines","Market History","Role & Value Watch","Sportsbook Line History","Sportsbook History",META}


def scope_for(sport,season,period,mode):
    return [str(sport),str(season),str(period),str(mode)]


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fingerprint(path):
    if not path.exists():return None
    s=path.stat()
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)


def kickoff(game):
    try:
        t=datetime.fromisoformat(str(game.get("event_start_utc","")).replace("Z","+00:00"))
        if t.tzinfo:return t.astimezone(timezone.utc)
    except (ValueError,TypeError):pass
    try:
        return datetime.strptime(str(game.get("Game Date (ET)","")),"%a %b %d, %Y %I:%M %p ET").replace(tzinfo=ET).astimezone(timezone.utc)
    except (ValueError,TypeError):return None


def _name(value):
    return " ".join(str(value or "").casefold().split())


def _fallback_key(g):
    t=kickoff(g)
    return (_name(g.get("Away Team")),_name(g.get("Home Team")),t.isoformat() if t else str(g.get("Game Date (ET)") or ""))


def _same(a,b):
    a_id,b_id=str(a.get("event_id") or ""),str(b.get("event_id") or "")
    if a_id and b_id:return a_id==b_id
    ka,kb=_fallback_key(a),_fallback_key(b)
    return bool(all(ka) and ka==kb)


def _read_meta(wb):
    sheet=wb[META]
    if sheet["A1"].value!=FORMAT:raise ValueError("Workbook snapshot format is unknown; original preserved.")
    packed="".join(str(sheet.cell(r,1).value or "") for r in range(3,sheet.max_row+1))
    try:
        raw=zlib.decompress(base64.b64decode(packed,validate=True))
        if hashlib.sha256(raw).hexdigest()!=sheet["A2"].value:raise ValueError("checksum")
        data=json.loads(raw)
        if not isinstance(data["scope"],list) or not isinstance(data["entries"],list):raise ValueError("shape")
        for e in data["entries"]:
            if not isinstance(e["game"],dict) or not isinstance(e["sheet"],str) or e["sheet"] not in wb.sheetnames:
                raise ValueError("missing matchup sheet")
        return data
    except Exception as exc:
        raise ValueError("Workbook snapshot is invalid; original preserved.") from exc


def _write_meta(wb,scope,entries):
    if META in wb.sheetnames:del wb[META]
    raw=json.dumps({"scope":scope,"entries":entries},ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()
    data=base64.b64encode(zlib.compress(raw,6)).decode("ascii")
    s=wb.create_sheet(META)
    s.append([FORMAT]);s.append([hashlib.sha256(raw).hexdigest()])
    for i in range(0,len(data),28000):s.append([data[i:i+28000]])
    s.sheet_state="veryHidden"


def _legacy(wb,scope,reader=None):
    sport,season,period,mode=scope
    if sport=="nhl":
        if "Daily Matchups" not in wb.sheetnames:return None
        sheet=wb["Daily Matchups"]
        if not str(sheet["A1"].value or "").startswith(f"NHL MATCHUPS — {period} — "):return None
        header_row=2
    else:
        if "Weekly Matchups" not in wb.sheetnames:return None
        sheet=wb["Weekly Matchups"]
        if str(sheet["A2"].value)!=f"Season: {season}" or str(sheet["B2"].value) not in (f"Week: {period}",f"Slate: {period}"):return None
        title=str(sheet["A1"].value or "")
        if (sport=="college")!=("College Football" in title):return None
        header_row=4
    headers=[c.value for c in sheet[header_row]]
    entries=[]
    for values in sheet.iter_rows(min_row=header_row+1,values_only=True):
        row=dict(zip(headers,values))
        away=row.get("Away Team") or row.get("Away team")
        home=row.get("Home Team") or row.get("Home team")
        when=row.get("Game Date (ET)") or row.get("Kickoff ET")
        if not all((away,home,when)):continue
        matchup=f"{away} at {home}"
        names=[s.title for s in wb.worksheets if s.title not in GLOBALS and s.title!=LEGACY_SHORTLIST
               and (s["A1"].value==matchup or str(s["A1"].value or "").startswith(matchup+" — "))]
        if len(names)!=1:
            raise ValueError(f"Cannot safely identify legacy matchup sheet for {matchup}; original preserved.")
        g={"sport":sport,"Away Team":away,"Home Team":home,"Game Date (ET)":when,
           "Betting Line":row.get("Betting Line"),"Game Status":row.get("Game Status"),
           "away_rank":row.get("Away Rank"),"home_rank":row.get("Home Rank"),"bowl":row.get("Bowl / Playoff"),
           "venue":row.get("Venue")}
        when_utc=kickoff(g)
        if when_utc:g["event_start_utc"]=when_utc.isoformat()
        if sport=="college":
            g["scoreboard_state"]="pre" if str(g.get("Game Status") or "").casefold()=="scheduled" else "other"
        payload=reader(wb[names[0]]) if reader is not None else None
        entries.append({"game":g,"sheet":names[0],"captured":None,"legacy":True,"payload":payload,
                        "legacy_summary":row})
    if not entries:return None
    if "Best Overall Bets" in wb.sheetnames and LEGACY_SHORTLIST not in wb.sheetnames:
        wb["Best Overall Bets"].title=LEGACY_SHORTLIST
        # Label the previous snapshot explicitly rather than present as current.
        wb[LEGACY_SHORTLIST]["A1"]="OLD SHORTLIST — legacy workbook snapshot; not current"
    return entries


class Slate:
    def __init__(self,path,scope,legacy_reader=None):
        self.path=Path(path);self.scope=scope;self.before=_fingerprint(self.path)
        self.entries=[];self.new=[];self.retained_count=0
        self.workbook=None
        if self.before:
            old=load_workbook(self.path)
            try:
                if META in old.sheetnames:
                    data=_read_meta(old)
                    if data["scope"]==scope:
                        self.entries=data["entries"];self.workbook=old
                else:
                    legacy=_legacy(old,scope,legacy_reader)
                    if legacy is not None:
                        self.entries=legacy;self.workbook=old
            except Exception:
                old.close();raise
            if self.workbook is not old:old.close()
        if self.workbook is None:
            self.workbook=Workbook();self.workbook.remove(self.workbook.active)

    def merge(self,records):
        """Records are dictionaries with game/payload, and optional failed flag."""
        seen=[]
        for record in records:
            if any(_same(record["game"],g) for g in seen):
                raise ValueError("Duplicate generated matchup in run; original preserved.")
            seen.append(record["game"])
            matches=[e for e in self.entries if _same(e["game"],record["game"])]
            if len(matches)>1:raise ValueError("Ambiguous saved event identity; original workbook preserved.")
            old=matches[0] if matches else None
            if old and record.get("failed"):
                continue  # A failed or skipped refresh must not erase successful work.
            if old:
                self.entries.remove(old)
                if old["sheet"] in self.workbook.sheetnames:del self.workbook[old["sheet"]]
            new={"game":record["game"],"payload":record["payload"],"captured":_stamp(),"legacy":False,"sheet":None}
            self.entries.append(new);self.new.append((new,old["sheet"] if old else None))
        self.entries.sort(key=lambda e:(kickoff(e["game"]) or datetime.max.replace(tzinfo=timezone.utc),
                                         _fallback_key(e["game"])))
        self.retained_count=len(self.entries)-len(self.new)

    def clear(self,*names):
        for name in names:
            if name in self.workbook.sheetnames:del self.workbook[name]

    @property
    def legacy_count(self):return sum(bool(e.get("legacy") and e.get("payload") is None) for e in self.entries)

    def display_status(self,e):
        start=kickoff(e["game"])
        if start and start<=datetime.now(timezone.utc):return "Kickoff passed — retained snapshot"
        if e.get("legacy"):return "Legacy snapshot"
        return "Generated this run" if any(e is n for n,_ in self.new) else "Retained earlier snapshot"

    def known(self):
        return [e for e in self.entries if e.get("payload") is not None]

    def ranking_inputs(self):
        fresh={id(e) for e,_ in self.new}
        games=[];analyses=[]
        for e in self.known():
            games.append(e["game"])
            analyses.append({**e["payload"]["analysis"],"slate_retained":id(e) not in fresh})
        return games,analyses

    def legacy_warning(self):
        return (f" {self.legacy_count} earlier matchup tabs were preserved from an older workbook format; "
                "their complete original ranking inputs are unavailable. See Legacy Best Overall Bets, "
                "or regenerate eligible games to include them in the new shortlist." if self.legacy_count else "")

    def render_new(self,writer):
        used=set(self.workbook.sheetnames)
        for entry,old_title in self.new:
            before=set(self.workbook.sheetnames)
            writer(self.workbook,entry,used)
            names=set(self.workbook.sheetnames)-before
            if len(names)!=1:raise ValueError("Expected one matchup sheet per event; original preserved.")
            name=names.pop()
            if old_title and old_title not in self.workbook.sheetnames and old_title!=name:
                self.workbook[name].title=old_title;used.discard(name);used.add(old_title);name=old_title
            entry["sheet"]=name
        if not self.legacy_count:
            self.clear(LEGACY_SHORTLIST)

    def save(self):
        _write_meta(self.workbook,self.scope,self.entries)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        fd,tmp=tempfile.mkstemp(prefix="."+self.path.stem+"-",suffix=".xlsx",dir=self.path.parent)
        os.close(fd)
        try:
            self.workbook.save(tmp)
            self.workbook.close()
            if _fingerprint(self.path)!=self.before:
                raise RuntimeError("Workbook changed during generation; retry to merge the latest version.")
            os.replace(tmp,self.path)
        finally:
            if os.path.exists(tmp):os.unlink(tmp)
        print(f"Slate workbook: {len(self.entries)} total matchups; {self.retained_count} retained; {len(self.new)} written."
              +(f" {self.legacy_count} legacy matchup tabs retained; regenerate pregame games to include their full raw ranking inputs." if self.legacy_count else ""))
