"""NHL-only public research. No AI or sportsbook requests in this module."""
from __future__ import annotations

import json
import math
import re
import ssl
import unicodedata
from datetime import date, datetime, timezone
from statistics import mean
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import certifi

ET = ZoneInfo("America/New_York")
NHL = "https://api-web.nhle.com/v1"
INJURIES = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries"
# Canonical fields: never substitute a missing value with zero.
MARKETS = {
    "player_shots_on_goal": ("Shots on goal", "shots"),
    "player_points": ("Points", "points"),
    "player_assists": ("Assists", "assists"),
    "player_blocked_shots": ("Blocked shots", "blockedShots"),
    "player_power_play_points": ("Power-play points", "powerPlayPoints"),
}
GOAL = "player_goal_scorer_anytime"
MAX_SKATERS_PER_TEAM = 14
RECENT_BOX_LIMIT = 3


def key(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    return re.sub(r"[^a-z0-9]", "", text)


def instant(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if math.isfinite(value) and value >= 0 and int(value) == value else None


def localized(value):
    return str(value.get("default") or "") if isinstance(value, dict) else str(value or "")


def name(row):
    return " ".join(filter(None, (localized(row.get("firstName")), localized(row.get("lastName")))))


def team_name(row):
    place,common=localized(row.get("placeName")),localized(row.get("commonName"))
    return f"{place} {common}" if place and common else localized(row.get("name"))


def _get_json(url):
    request = Request(url, headers={"User-Agent":"Betting-Spreads NHL research/1.0","Accept":"application/json"})
    with urlopen(request, timeout=12, context=ssl.create_default_context(cafile=certifi.where())) as response:
        body = response.read(8_000_001)
    if len(body) > 8_000_000:
        raise ValueError("NHL public response exceeded size limit.")
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError("Unexpected NHL public response.")
    return result


def is_pregame(game, now=None):
    now = now or datetime.now(timezone.utc)
    start = instant(game.get("event_start_utc"))
    return bool(game.get("sport") == "nhl" and start and start > now
                and game.get("nhl_state") in {"FUT","PRE"}
                and game.get("schedule_state") == "OK"
                and game.get("game_type") in {2,3})


def extract_games(payload, day):
    """The schedule endpoint returns a week, not just the requested day."""
    games = []
    seen = set()
    for block in payload.get("gameWeek", []):
        for item in block.get("games", []):
            start = instant(item.get("startTimeUTC"))
            if not start or start.astimezone(ET).date() != day or item.get("gameType") not in (2,3):
                continue
            event, season = str(item.get("id") or ""), str(item.get("season") or "")
            away, home = item.get("awayTeam") or {}, item.get("homeTeam") or {}
            codes = [str(t.get("abbrev") or "") for t in (away,home)]
            names = [team_name(t) for t in (away,home)]
            if (not event.isdigit() or event in seen or not re.fullmatch(r"20\d{6}",season)
                or int(season[4:]) != int(season[:4])+1 or not all(re.fullmatch(r"[A-Z]{3}",x) for x in codes)
                or codes[0] == codes[1] or not all(names)):
                continue
            state, schedule = item.get("gameState"), item.get("gameScheduleState")
            seen.add(event)
            games.append({"sport":"nhl","event_id":event,"season":season,"game_type":item["gameType"],
                          "event_start_utc":start.isoformat(),"Game Date (ET)":start.astimezone(ET).strftime("%a %b %d, %Y %I:%M %p ET"),
                          "Away Team":names[0],"Home Team":names[1],"away_code":codes[0],"home_code":codes[1],
                          "nhl_state":state,"schedule_state":schedule,"scoreboard_state":"pre" if state in {"FUT","PRE"} and schedule=="OK" else "other",
                          "Game Status":"Scheduled" if state in {"FUT","PRE"} and schedule=="OK" else str(state or "Unknown"),
                          "venue":localized(item.get("venue")),"source_url":f"{NHL}/schedule/{day.isoformat()}"})
    return sorted(games,key=lambda g:g["event_start_utc"])


def fetch_nhl_games(day=None):
    day = day or datetime.now(ET).date()
    games = extract_games(_get_json(f"{NHL}/schedule/{day.isoformat()}"),day)
    seasons = sorted({g["season"] for g in games})
    return games, ", ".join(seasons) or "N/A", day.isoformat()


def parse_injuries(data):
    """Recognize explicit ESPN status rows; an absent row never proves active."""
    result = {}
    for team in data.get("injuries", []):
        if not isinstance(team,dict):
            continue
        team_key = key(team.get("displayName") or (team.get("team") or {}).get("displayName"))
        for injury in team.get("injuries") or []:
            player = injury.get("athlete") or {}
            status = injury.get("status")
            if isinstance(status,dict):
                status = status.get("name") or status.get("description")
            player_key = key(player.get("displayName") or player.get("fullName"))
            if player_key and status:
                result.setdefault((team_key,player_key),set()).add(str(status))
    return result


def _blocked(statuses):
    return any(re.search(r"\b(out|injured reserve|ir|day.to.day|questionable|doubtful|suspended|inactive|scratched)\b",s,re.I) for s in statuses)


def _minutes(value):
    if isinstance(value,str) and re.fullmatch(r"\d{1,2}:[0-5]\d",value):
        m,sec=map(int,value.split(":"))
        return round(m+sec/60,2)
    return None


def _log_rows(payload, cutoff, team_code=None):
    """Only prior ET calendar dates, with unique game IDs and valid stat fields."""
    result = {}
    for item in payload.get("gameLog", []):
        try:
            played = date.fromisoformat(item["gameDate"])
        except (KeyError,TypeError,ValueError):
            continue
        ident = str(item.get("gameId") or "")
        if (not ident.isdigit() or played >= cutoff or
                (team_code and item.get("teamAbbrev") and item["teamAbbrev"]!=team_code)):
            continue
        values = {f:number(item.get(f)) for f in ("goals","assists","points","shots","blockedShots","powerPlayPoints","powerPlayGoals")}
        # Points can be derived from two observed, complete components.
        if values["points"] is None and values["goals"] is not None and values["assists"] is not None:
            values["points"] = values["goals"]+values["assists"]
        result.setdefault(ident,{"date":played.isoformat(),"id":ident,"stats":values,
                                 "minutes":_minutes(item.get("toi")),
                                 "pp_minutes":_minutes(item.get("powerPlayToi") or item.get("ppToi"))})
    return sorted(result.values(),key=lambda g:(g["date"],g["id"]),reverse=True)


def _completed_games(payload, code, cutoff):
    completed = {}
    for item in payload.get("games", []):
        start = instant(item.get("startTimeUTC"))
        if (not start or start.astimezone(ET).date() >= cutoff or item.get("gameState") not in ("OFF","FINAL")
                or item.get("gameType") not in (2,3)):
            continue
        away,home = item.get("awayTeam") or {},item.get("homeTeam") or {}
        own,opp = (away,home) if away.get("abbrev")==code else (home,away) if home.get("abbrev")==code else ({},{})
        a,b = number(own.get("score")),number(opp.get("score"))
        ident=str(item.get("id") or "")
        if a is not None and b is not None and ident.isdigit():
            completed[ident] = (start,a,b)
    return sorted(((ident,*v) for ident,v in completed.items()),key=lambda row:row[1],reverse=True)


def _team_form(payload, code, cutoff):
    completed=_completed_games(payload,code,cutoff)
    recent=completed[:5]
    if not recent:
        return {}
    return {"games":len(recent),"wins":sum(a>b for _,_,a,b in recent),
            "goals_for":round(mean(a for _,_,a,_ in recent),2),
            "goals_against":round(mean(b for _,_,_,b in recent),2),
            "season_games":len(completed),
            "season_goals_for":round(mean(a for _,_,a,_ in completed),2),
            "season_goals_against":round(mean(b for _,_,_,b in completed),2),
            "last_game_date":recent[0][1].astimezone(ET).date().isoformat()}


def _box_skater_rows(box,event,code):
    """Require official final event and matching club; retain known fields only."""
    if str(box.get("id") or "")!=event or box.get("gameState") not in {"OFF","FINAL"}:
        return [],None,None
    side=next((s for s in ("awayTeam","homeTeam") if (box.get(s) or {}).get("abbrev")==code),None)
    if side is None:return [],None,None
    other="homeTeam" if side=="awayTeam" else "awayTeam"
    own,opp=box.get(side) or {},box.get(other) or {}
    grouped=(box.get("playerByGameStats") or {}).get(side) or {}
    result=[]
    for group in ("forwards","defense","defensemen"):
        for p in grouped.get(group,[]):
            ident=str(p.get("playerId") or "")
            if not ident.isdigit() or any(x["id"]==ident for x in result):continue
            result.append({"id":ident,"stats":{"goals":number(p.get("goals")),
                "assists":number(p.get("assists")),"points":number(p.get("points")),
                "shots":number(p.get("sog")),"blockedShots":number(p.get("blockedShots")),
                "powerPlayGoals":number(p.get("powerPlayGoals")),
                "powerPlayPoints":number(p.get("powerPlayPoints"))},
                "minutes":_minutes(p.get("toi")),
                "pp_minutes":_minutes(p.get("powerPlayToi") or p.get("ppToi"))})
    return result,number(own.get("sog")),number(opp.get("sog"))


def _recent_priority(rows):
    def avg(field):
        values=[x["stats"][field] for x in rows if x["stats"].get(field) is not None]
        return mean(values) if values else 0
    toi=[x["minutes"] for x in rows if x["minutes"] is not None]
    pp=[x["pp_minutes"] for x in rows if x["pp_minutes"] is not None]
    return (avg("goals")*2+avg("shots")*.35+avg("points")*.5
            + (mean(toi)/20 if toi else 0)+(mean(pp)/5 if pp else 0),
            avg("blockedShots"),avg("shots"))


def _candidate_order(ranked,recent):
    """Round-robin season production, recent opportunity and defensive role."""
    def rate(row,f):
        return (number(row.get(f)) or 0)/max(number(row.get("gamesPlayed")) or 0,1)
    lists=[sorted(ranked,key=lambda p:(rate(p,f),number(p.get("gamesPlayed")) or 0),reverse=True)
           for f in ("points","goals","shots")]
    if recent:
        latest=[r for r in ranked if str(r.get("playerId")) in recent]
        for j in (0,1,2):
            lists.insert(j*2,sorted(latest,key=lambda x:_recent_priority(recent[str(x["playerId"])])[j],reverse=True))
    ids=[]
    for i in range(max(map(len,lists),default=0)):
        for group in lists:
            if i<len(group):
                ident=str(group[i].get("playerId"))
                if ident not in ids:ids.append(ident)
    return ids


class Collector:
    def __init__(self, getter=None):
        self.getter = getter or _get_json
        self.cache = {}

    def fetch(self,url,gaps):
        if url not in self.cache:
            try:
                self.cache[url]=self.getter(url)
            except Exception as exc:
                self.cache[url]=None
                gaps.append(f"Public source unavailable: {url} ({type(exc).__name__}).")
                return {}
        if self.cache[url] is None:
            gaps.append(f"Public source unavailable earlier in this run: {url}.")
            return {}
        return self.cache[url]

    def collect(self,game,now=None):
        now=now or datetime.now(timezone.utc)
        if not is_pregame(game,now):
            raise ValueError("NHL matchup is no longer pregame.")
        cutoff=min(now.astimezone(ET).date(),instant(game["event_start_utc"]).astimezone(ET).date())
        gaps=[]; sources=[game["source_url"]];players=[];form={};injury_rows=[]
        injury_payload=self.fetch(INJURIES,gaps)
        injury_map=parse_injuries(injury_payload)
        if injury_payload:
            sources.append(INJURIES)
        season=game["season"];game_type=game["game_type"]
        for team,code in ((game["Away Team"],game["away_code"]),(game["Home Team"],game["home_code"])):
            roster_url=f"{NHL}/roster/{code}/current"
            stats_url=f"{NHL}/club-stats/{code}/{season}/{game_type}"
            team_url=f"{NHL}/club-schedule-season/{code}/{season}"
            roster=self.fetch(roster_url,gaps)
            stats=self.fetch(stats_url,gaps)
            team_schedule=self.fetch(team_url,gaps)
            sources.extend(url for url,p in ((roster_url,roster),(stats_url,stats),(team_url,team_schedule)) if p)
            form[team]=_team_form(team_schedule,code,cutoff)
            recent_box={};box_shots=[];box_allowed=[]
            for event,*_ in _completed_games(team_schedule,code,cutoff)[:RECENT_BOX_LIMIT]:
                box_url=f"{NHL}/gamecenter/{event}/boxscore"
                box=self.fetch(box_url,gaps)
                records,sf,sa=_box_skater_rows(box,event,code)
                if records:
                    sources.append(box_url)
                    for record in records:
                        recent_box.setdefault(record["id"],[]).append({**record,"event":event})
                if sf is not None and sa is not None:
                    box_shots.append(sf);box_allowed.append(sa)
            if box_shots:
                form[team].update({"shots_games":len(box_shots),"shots_for":round(mean(box_shots),2),
                                   "shots_against":round(mean(box_allowed),2)})
            current={str(p.get("id")):p for k in ("forwards","defensemen") for p in roster.get(k,[]) if p.get("id")}
            ranked=[r for r in stats.get("skaters",[]) if str(r.get("playerId")) in current and (number(r.get("gamesPlayed")) or 0)>=5]
            # Season rates are interleaved with recent boxscore production,
            # so a hot secondary scorer or shot blocker can enter the pool.
            candidate_ids=_candidate_order(ranked,recent_box)
            checked=0
            for player_id in candidate_ids:
                if checked>=MAX_SKATERS_PER_TEAM:
                    break
                if not player_id.isdigit():
                    continue
                skater=current[player_id];player=name(skater)
                if not player:
                    continue
                statuses=injury_map.get((key(team),key(player)),set()) | injury_map.get(("",key(player)),set())
                # The league feed and NHL schedule may use different franchise
                # display names. Exact player-name injury matches remain
                # conservative availability exclusions, never positive proof.
                for (_,injured_name),labels in injury_map.items():
                    if injured_name==key(player):
                        statuses |= labels
                if statuses:
                    injury_rows.append({"team":team,"player":player,"status":", ".join(sorted(statuses))})
                if _blocked(statuses):
                    continue
                checked+=1
                url=f"{NHL}/player/{player_id}/game-log/{season}/{game_type}"
                logs=_log_rows(self.fetch(url,gaps),cutoff,code)
                box_by_id={row["event"]:row for row in recent_box.get(player_id,[])}
                for row in logs:
                    box_row=box_by_id.get(row["id"])
                    if box_row:
                        for field,value in box_row["stats"].items():
                            if row["stats"].get(field) is None and value is not None:
                                row["stats"][field]=value
                        if row.get("pp_minutes") is None:
                            row["pp_minutes"]=box_row["pp_minutes"]
                if len(logs)<5:
                    continue
                age=(cutoff-date.fromisoformat(logs[0]["date"])).days
                if age>14:
                    continue
                players.append({"id":player_id,"player":player,"team":team,"position":skater.get("positionCode") or "Skater",
                                "availability":", ".join(sorted(statuses)) or "No designation found; game-day availability not confirmed" if injury_payload else "Injury feed unavailable; availability unconfirmed",
                                "logs":logs,"source":url})
                sources.append(url)
        if not players:
            gaps.append("No current roster skaters with at least five prior-date logs and recent participation.")
        gaps.append("Starting goalies and official game-day lineups are not independently confirmed; goalie-save props are omitted.")
        return {"players":players,"form":form,"injuries":injury_rows,"sources":list(dict.fromkeys(sources)),"gaps":gaps}
