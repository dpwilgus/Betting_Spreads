"""NHL quotes with the existing Odds API credential, usage ledger and reserve.

Independent client orchestration keeps football market selection untouched.
"""
from datetime import datetime,timedelta,timezone
import math
import re

import sportsbook_odds as api
from nhl_research import GOAL, MARKETS, instant, is_pregame, key

SPORT="icehockey_nhl"
GAME_MARKETS=("h2h","spreads","totals")
MAX_MARKETS=tuple(MARKETS)+(GOAL,)+GAME_MARKETS
MAX_CREDITS_PER_GAME=1+len(MAX_MARKETS)


def fresh(q,now=None):
    now=now or datetime.now(timezone.utc)
    observed,updated=instant(q.get("observed_at")),instant(q.get("market_updated_at"))
    return bool(observed and updated and now-timedelta(minutes=15)<=observed<=now
                and now-timedelta(hours=1)<=updated<=observed)


def _price(v):
    if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or int(v)!=v or not 100<=abs(v)<=100000:
        return None
    return int(v)


def _point(v):
    if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v):
        return None
    return float(v)


def matched_event(game,events):
    start=instant(game.get("event_start_utc"))
    if not start:
        return None
    names=(key(game["Away Team"]),key(game["Home Team"]))
    matches=[e for e in events if isinstance(e,dict) and e.get("sport_key")==SPORT and re.fullmatch(r"[a-zA-Z0-9_-]+",str(e.get("id") or ""))
             and (key(e.get("away_team")),key(e.get("home_team")))==names
             and instant(e.get("commence_time"))
             and abs((instant(e["commence_time"])-start).total_seconds())<=3600]
    return matches[0] if len(matches)==1 else None


def parse_quotes(payload,game,event,players,requested,now):
    # Validate returned event identity and kickoff before accepting any row.
    if not isinstance(payload,dict) or payload.get("id")!=event.get("id") or not matched_event(game,[payload]):
        return []
    roster={}
    for p in players:
        roster.setdefault(key(p["player"]),[]).append(p)
    output=[]
    for book in payload.get("bookmakers") or []:
        book_name=str(book.get("title") or book.get("key") or "").strip()
        if not book_name:
            continue
        for market in book.get("markets") or []:
            kind=market.get("key")
            if kind not in requested:
                continue
            updated=market.get("last_update")
            for outcome in market.get("outcomes") or []:
                price=_price(outcome.get("price"))
                if price is None:
                    continue
                player=str(outcome.get("description") or "").strip()
                side=str(outcome.get("name") or "").strip()
                raw_point=outcome.get("point");point=_point(raw_point)
                if kind in GAME_MARKETS:
                    if kind=="totals":
                        if side.casefold() not in {"over","under"} or point is None or point<0:
                            continue
                        team="Game total"
                    else:
                        teams=[team for team in (game["Away Team"],game["Home Team"]) if key(team)==key(side)]
                        if len(teams)!=1 or (kind=="spreads" and point is None) or (kind=="h2h" and raw_point is not None):
                            continue
                        team=teams[0]
                    player=team;pid=None
                else:
                    if kind==GOAL:
                        if player.casefold() in {"yes","no"} and side.casefold() not in {"yes","no"}:
                            player,side=side,player
                        elif not player and side.casefold() not in {"yes","no"}:
                            player,side=side,"Yes"
                        if side.casefold()!="yes" or raw_point is not None:
                            continue
                    elif side.casefold() not in {"over","under"} or point is None or point<0:
                        continue
                    matched=roster.get(key(player),[])
                    if len(matched)!=1:
                        continue
                    p=matched[0];player,team,pid=p["player"],p["team"],p["id"]
                row={"event_id":game["event_id"],"odds_event_id":event["id"],"kickoff":game["event_start_utc"],
                     "market":kind,"player":player,"player_id":pid,"team":team,"side":side.casefold(),
                     "point":point,"price":price,"sportsbook":book_name,"observed_at":now.isoformat(),
                     "market_updated_at":updated,"source_url":"https://the-odds-api.com/"}
                if fresh(row,now):
                    output.append(row)
    return output


class OddsSession:
    """One event-list request per selected NHL slate; one discovery/odds request per game."""
    def __init__(self,enabled=False):
        self.enabled=enabled
        self.events=[]
        self.remaining=None
        self.stopped=False
        self.status="disabled by user" if not enabled else "not started"

    def _request(self,path,params):
        try:
            payload,headers=api._request_json(path,params)
            try:
                api._save_quota_state(headers)
            except OSError:
                pass
            self.remaining=api._as_int(headers.get("x-requests-remaining"))
            if self.remaining is None:
                self.stopped=True
                self.status="live balance unavailable; remaining requests skipped"
            return payload
        except Exception as exc:
            # A failure could have consumed credits. No speculative retries.
            self.stopped=True
            self.status=f"request failed ({type(exc).__name__}); remaining requests skipped"
            return None

    def start(self,count):
        if not self.enabled:
            return
        api.reset_odds_api_run_state()
        if not api.get_api_key():
            self.stopped=True;self.status="no configured Odds API key";return
        status=api.get_credit_status(refresh=True)
        self.remaining=status.get("requests_remaining")
        print(f"NHL Odds API preflight: {self.remaining} remaining; up to {count*MAX_CREDITS_PER_GAME} credits for selected games; reserve {api._ODDS_API_RESERVE_CREDITS}.")
        if status.get("status")!="live" or self.remaining is None or self.remaining<=api._ODDS_API_RESERVE_CREDITS:
            self.stopped=True;self.status="balance unavailable or reserve protected";return
        events=self._request(f"/sports/{SPORT}/events",{"dateFormat":"iso"})
        if isinstance(events,list) and not self.stopped:
            self.events=events;self.status="ready"
        else:
            self.stopped=True;self.status="event discovery unavailable; no paid markets requested"

    def fetch(self,game,research):
        if not self.enabled or self.stopped:
            return [],self.status
        if not is_pregame(game):
            return [],"kickoff passed; request skipped"
        if self.remaining is None or self.remaining<=api._ODDS_API_RESERVE_CREDITS+1:
            self.stopped=True;self.status="reserve protected";return [],self.status
        event=matched_event(game,self.events)
        if event is None:
            return [],"no unique NHL event matched both teams and UTC kickoff"
        # Don't pay for a player market with no usable independent evidence.
        players=research["players"]
        usable={m for m,(_,field) in MARKETS.items() if any(
            sum(r["stats"].get(field) is not None for r in p["logs"])>=5 for p in players)}
        if any(sum(r["stats"].get("goals") is not None for r in p["logs"])>=5 for p in players):
            usable.add(GOAL)
        usable.update(GAME_MARKETS)
        path=f"/sports/{SPORT}/events/{event['id']}"
        data=self._request(path+"/markets",{"regions":"us","dateFormat":"iso"})
        if self.stopped or not isinstance(data,dict):
            return [],self.status
        if data.get("id")!=event["id"]:
            return [],"market discovery event identity mismatch"
        listed=api._available_market_keys(data)
        requested=tuple(m for m in MAX_MARKETS if m in listed and m in usable)
        if not requested:
            return [],"no supported markets listed"
        if self.remaining is None or self.remaining-len(requested)<api._ODDS_API_RESERVE_CREDITS:
            return [],"reserve protected after discovery"
        if not is_pregame(game):
            return [],"kickoff passed during discovery"
        raw=self._request(path+"/odds",{"regions":"us","dateFormat":"iso","oddsFormat":"american","markets":",".join(requested)})
        if not isinstance(raw,dict):
            return [],self.status
        now=datetime.now(timezone.utc)
        if not is_pregame(game,now):
            return [],"quote arrived after kickoff; excluded"
        quotes=parse_quotes(raw,game,event,players,requested,now)
        return quotes,"captured fresh independent quotes" if quotes else "no fresh source-matched quotes"


def break_even(price):
    p=_price(price)
    return (100/(100+p) if p>0 else -p/(100-p)) if p is not None else None
