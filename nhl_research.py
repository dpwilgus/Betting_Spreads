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
MAX_SKATERS_PER_TEAM = 10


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
        values = {f:number(item.get(f)) for f in ("goals","assists","points","shots","blockedShots","powerPlayPoints")}
        # Points can be derived from two observed, complete components.
        if values["points"] is None and values["goals"] is not None and values["assists"] is not None:
            values["points"] = values["goals"]+values["assists"]
        toi=item.get("toi")
        minutes=None
        if isinstance(toi,str) and re.fullmatch(r"\d{1,2}:[0-5]\d",toi):
            m,sec=map(int,toi.split(":"));minutes=round(m+sec/60,2)
        result.setdefault(ident,{"date":played.isoformat(),"id":ident,"stats":values,"minutes":minutes})
    return sorted(result.values(),key=lambda g:(g["date"],g["id"]),reverse=True)


def _season_signal(row):
    gp = number(row.get("gamesPlayed")) or 0
    return (number(row.get("points")) or 0,number(row.get("goals")) or 0,number(row.get("shots")) or 0,gp)


def _team_form(payload, code, cutoff):
    completed = {}
    for item in payload.get("games", []):
        start = instant(item.get("startTimeUTC"))
        if (not start or start.astimezone(ET).date() >= cutoff or item.get("gameState") not in ("OFF","FINAL")
                or item.get("gameType") not in (2,3)):
            continue
        away,home = item.get("awayTeam") or {},item.get("homeTeam") or {}
        own,opp = (away,home) if away.get("abbrev")==code else (home,away) if home.get("abbrev")==code else ({},{})
        a,b = number(own.get("score")),number(opp.get("score"))
        if a is not None and b is not None:
            completed[str(item.get("id") or start.isoformat())] = (start,a,b)
    recent = sorted(completed.values(),reverse=True)[:5]
    if not recent:
        return {}
    return {"games":len(recent),"wins":sum(a>b for _,a,b in recent),"goals_for":round(mean(a for _,a,_ in recent),2),
            "goals_against":round(mean(b for _,_,b in recent),2)}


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
            current={str(p.get("id")):p for k in ("forwards","defensemen") for p in roster.get(k,[]) if p.get("id")}
            ranked=[r for r in stats.get("skaters",[]) if str(r.get("playerId")) in current and (number(r.get("gamesPlayed")) or 0)>=5]
            # Evaluate all three volume/scoring signals, not just the leading goalscorers.
            lists=[sorted(ranked,key=lambda p:(_season_signal(p)[i],_season_signal(p)[3]),reverse=True) for i in range(3)]
            candidate_ids=list(dict.fromkeys(str(r.get("playerId")) for group in zip(*lists) for r in group))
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
