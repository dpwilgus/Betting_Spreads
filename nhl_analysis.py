"""Evidence-led NHL research options and optional AI ranking by exact option ID."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import ssl
from statistics import mean,median
import urllib.request

import certifi
from nhl_research import GOAL, MARKETS, is_pregame
from nhl_odds import fresh, break_even

MODEL_VERSION=2
PROP_TARGET=5
GOAL_TARGET=3
MIN_VOLUME={"shots":1.0,"points":.25,"assists":.2,"blockedShots":.75,"powerPlayPoints":.15}
# Unpriced ideas need evidence of a genuine regularly relevant market. These
# are conservative heuristic gates, not claims about sportsbook availability.
RESEARCH_VOLUME={"shots":1.5,"points":.45,"assists":.35,"blockedShots":1.0,"powerPlayPoints":.25}
SYSTEM=("You are an evidence-led NHL matchup analyst. Select only supplied candidate IDs. "
        "Each candidate is a complete player, market, side and threshold with independent logs. "
        "Compare recent five/ten game production, streaks, shot volume, ice time, opponent/team form, role and price where supplied. "
        "Never invent a player, price, line, availability or statistic. Historical frequencies "
        "are not calibrated probabilities. Do not favor trivial low-opportunity unders; consider actual role and comparable line. Prefer distinct players, do not force counts or a side. "
        "Anytime goal scorer is a separate category (own goal, not assist or shootout goal).")
OUTPUT=("Return JSON only: {\"props\":[\"P1\"],\"goalscorers\":[\"G1\"],\"context\":\"brief matchup interpretation\"}. "
        "Select up to five props and three different goalscorers; do not select contradictory sides. "
        "Use the best evidence even when the baseline was similar; avoid choosing a longer price just because it is long.")


def _series(player,field):
    recent=[r["stats"].get(field) for r in player["logs"][:5]]
    season=[r["stats"].get(field) for r in player["logs"]]
    # Only known stat values. Do not replace a missing one or cherry-pick
    # older rows to make up the recent sample.
    return [v for v in season if v is not None],[v for v in recent if v is not None]


def _sample(values,side,point):
    if side=="yes":
        return sum(v>=1 for v in values),len(values),0
    push=sum(v==point for v in values)
    return sum(v>point if side=="over" else v<point for v in values),len(values)-push,push


def _known(logs,field):
    return [r["stats"][field] for r in logs if r["stats"].get(field) is not None]


def _avg(values):
    return round(mean(values),3) if values else None


def _streak(logs,field):
    count=0
    for row in logs:
        value=row["stats"].get(field)
        if value is None or value<=0:break
        count+=1
    return count


def _profile(p,research):
    logs=p["logs"];five=logs[:5];ten=logs[:10];previous=logs[5:10]
    paired=[(row["stats"]["goals"],row["stats"]["shots"]) for row in logs
            if row["stats"].get("goals") is not None and row["stats"].get("shots") is not None
            and row["stats"]["goals"]<=row["stats"]["shots"]]
    # Stabilized conversion proxy; not an NHL league-average claim. It
    # shrinks small samples toward an explicit 10% heuristic assumption.
    shots=sum(s for _,s in paired);scored=sum(g for g,_ in paired)
    season_conversion=(scored/shots) if shots else None
    conversion=(scored+2)/(shots+20) if paired else None
    s5=_known(five,"shots");s10=_known(ten,"shots")
    opp=next((v for team,v in research.get("form",{}).items() if team!=p["team"]),{}) or {}
    own=research.get("form",{}).get(p["team"],{}) or {}
    goals5=_known(five,"goals");goals10=_known(ten,"goals")
    pp5=_known(five,"powerPlayPoints")
    minutes5=[r["minutes"] for r in five if r.get("minutes") is not None]
    minutes_prev=[r["minutes"] for r in previous if r.get("minutes") is not None]
    pp_minutes=[r["pp_minutes"] for r in five if r.get("pp_minutes") is not None]
    shot_proxy=None
    if conversion is not None and len(s5)>=3 and len(s10)>=5:
        shot_proxy=1-math.exp(-(.6*mean(s5)+.4*mean(s10))*conversion)
    return {"goals_5":sum(goals5),"goals_10":sum(goals10),"goal_games_5":sum(v>0 for v in goals5),
            "goal_games_10":sum(v>0 for v in goals10),"goal_sample_5":len(goals5),"goal_sample_10":len(goals10),
            "goal_streak":_streak(logs,"goals"),"point_streak":_streak(logs,"points"),
            "shots_5":_avg(s5) if len(s5)>=3 else None,"shots_10":_avg(s10) if len(s10)>=5 else None,
            "shots_prev5":_avg(_known(previous,"shots")) if len(_known(previous,"shots"))>=3 else None,
            "season_shooting_pct":round(season_conversion,4) if season_conversion is not None else None,
            "shot_goal_proxy":round(shot_proxy,4) if shot_proxy is not None else None,
            "toi_5":_avg(minutes5) if len(minutes5)>=3 else None,"toi_prev5":_avg(minutes_prev) if len(minutes_prev)>=3 else None,
            "pp_toi_5":_avg(pp_minutes) if len(pp_minutes)>=3 else None,
            "pp_points_5":sum(pp5) if len(pp5)>=3 else None,
            "opponent_ga":opp.get("goals_against"),"opponent_season_ga":opp.get("season_goals_against"),
            "opponent_shots_against":opp.get("shots_against"),"opponent_shots_for":opp.get("shots_for"),
            "opponent_shots_games":opp.get("shots_games"),"opponent_games":opp.get("games"),
            "own_gf":own.get("goals_for"),"own_season_gf":own.get("season_goals_for")}


def _limit(value,cap):
    return max(-cap,min(cap,value))


def _context_adjustment(profile,field,side):
    # Modest direction-specific context; recent team form is small-sample.
    sign=-1 if side=="under" else 1
    adjustment=0.0
    if field in {"goals","points","assists","powerPlayPoints"} and (profile["opponent_games"] or 0)>=3:
        a,b=profile["opponent_ga"],profile["opponent_season_ga"]
        if a is not None and b is not None:
            adjustment+=_limit((a-b)*.025,.035)
    if field in {"goals","points","assists"} and profile["own_gf"] is not None and profile["own_season_gf"] is not None:
        adjustment+=_limit((profile["own_gf"]-profile["own_season_gf"])*.012,.02)
    if (profile["opponent_shots_games"] or 0)>=3 and field in {"shots","goals","blockedShots"}:
        volume=profile["opponent_shots_for"] if field=="blockedShots" else profile["opponent_shots_against"]
        # 30 is an explicit neutral heuristic, not a claimed league average.
        if volume is not None:adjustment+=_limit((volume-30)*.004,.025)
    if field in {"shots","goals"} and profile["shots_5"] is not None and profile["shots_prev5"] is not None:
        adjustment+=_limit((profile["shots_5"]-profile["shots_prev5"])*.025,.04)
    if profile["toi_5"] is not None and profile["toi_prev5"] is not None:
        adjustment+=_limit((profile["toi_5"]-profile["toi_prev5"])*.012,.035)
    return sign*_limit(adjustment,.07)


def _research_market_ok(field,season,recent10,point,side,profile):
    # A near-zero stat can look almost certain to go under a fabricated 0.5
    # line. With neither a current nor historical line, demand a meaningful
    # role and a nontrivial season distribution around the one model anchor.
    if mean(season)<RESEARCH_VOLUME[field] or len(recent10)<5:
        return False
    if sum(v>0 for v in season)/len(season)<.25:
        return False
    if field=="powerPlayPoints" and (
        profile["pp_toi_5"] is None or profile["pp_toi_5"]<1.0
    ) and (mean(season)<.35 or sum(v>0 for v in recent10)<3):
        return False
    sh,sd,_=_sample(season,side,point)
    return sd>=5 and .5<=sh/sd<=.85


def _candidate(p,market,label,field,side,point,quote=None,*,profile=None,anchored=False):
    profile=profile or _profile(p,{})
    season,recent=_series(p,field)
    recent10=_known(p["logs"][:10],field)
    if len(season)<5 or len(recent)<3 or len(recent10)<5:
        return None
    if market==GOAL:
        if not any(v>0 for v in season) or not (any(v>0 for v in recent10) or mean(season)>=.2):
            return None
        if profile["shots_5"] is None or profile["shots_5"]<1.0 or profile["shot_goal_proxy"] is None:
            return None
    elif max(mean(season),mean(recent))<MIN_VOLUME[field]:
        return None
    elif not quote and not anchored and not _research_market_ok(field,season,recent10,point,side,profile):
        return None
    sh,sd,sp=_sample(season,side,point);rh,rd,rp=_sample(recent,side,point)
    th,td,tp=_sample(recent10,side,point)
    if sd<5 or rd<3 or td<5:
        return None
    if market!=GOAL and (sh/sd<.5 or rh/rd<.6 or th/td<.5):
        return None
    rate=.6*sh/sd+.4*rh/rd
    be=break_even(quote["price"]) if quote else None
    # Recent-ten and earlier-season samples are nonoverlapping for ranking.
    old_hits,old_decisions,_=_sample(_known(p["logs"][10:],field),side,point)
    prior=.25 if market==GOAL else .5
    older=(old_hits+6*prior)/(old_decisions+6)
    latest=(th+4*prior)/(td+4)
    support=.48*older+.52*latest if old_decisions else latest
    if market==GOAL:
        # Shot-based opportunity stabilizes scoring streaks and gives rising
        # secondary scorers a path into the top three. Streak is capped.
        score=.65*support+.35*profile["shot_goal_proxy"]+min(profile["goal_streak"],3)*.012
    else:
        score=support
        # More directly observed volume metrics receive a small reliability
        # preference; this is not a forced market mix or directional quota.
        if field in {"shots","blockedShots"}:score+=.025
        if field=="powerPlayPoints" and not quote and not anchored:score-=.035
    score+=_context_adjustment(profile,field,side)
    score_before_price=score
    if be is not None:
        # Captured price matters, but empirical frequencies and this ranking
        # heuristic are not calibrated win probabilities or expected value.
        score+=.22*_limit(support-be,.5)
    return {"recent_toi":profile["toi_5"],"player_id":p["id"],"player":p["player"],"team":p["team"],"position":p["position"],
            "market":market,"stat":field,"side":side,"point":point,
            "selection":f"{side.title()} {point:g} {label.lower()}" if point is not None else "Anytime goal scorer",
            "season_average":round(mean(season),2),"recent_average":round(mean(recent),2),
            "season_hits":sh,"season_decisions":sd,"season_pushes":sp,"recent_hits":rh,"recent_decisions":rd,"recent_pushes":rp,
            "recent10_hits":th,"recent10_decisions":td,"recent10_average":round(mean(recent10),2),
            "recent_values":recent,"observed_rate":round(rate,4),"rank_score":round(score,4),
            "profile":profile,"model_version":MODEL_VERSION,"rank_score_before_price":round(score_before_price,4),
            "quote":quote,"break_even":be,"availability":p["availability"],"source":p["source"]}


def _best_line(quotes,anchor):
    if not quotes:
        return None
    # Compare the most commonly observed main line, not dozens of alternate
    # points. Exact same-point book prices can be compared.
    counts=Counter((q["point"],q["sportsbook"]) for q in quotes)
    books=Counter(point for point,_ in counts)
    point=max(books,key=lambda p:(books[p],-abs(p-anchor)) if p is not None else (books[p],0))
    return max((q for q in quotes if q["point"]==point),key=lambda q:q["price"])


def build_options(research,quotes,now=None):
    now=now or datetime.now(timezone.utc)
    live=[q for q in quotes if fresh(q,now)]
    props=[];goals=[]
    for p in research["players"]:
        profile=_profile(p,research)
        for market,(label,field) in MARKETS.items():
            season,recent=_series(p,field)
            if len(season)<5 or len(recent)<3:
                continue
            recent10=_known(p["logs"][:10],field)
            if len(recent10)<5:continue
            model_anchor=math.floor(.65*mean(season)+.35*mean(recent10))+.5
            if field in {"shots","blockedShots"}:
                model_anchor=max(1.5 if field=="shots" else .5,model_anchor)
            prior=(research.get("prior_lines") or {}).get((p["id"],market),[])
            prior_points=[q["point"] for q in prior if q.get("point") is not None]
            anchor=median(prior_points) if len(prior_points)>=3 else model_anchor
            basis="Median prior-event captured line (not current)" if len(prior_points)>=3 else "Season/recent model threshold"
            rows=[q for q in live if q.get("player_id")==p["id"] and q["team"]==p["team"] and q["market"]==market]
            ideas=[]
            for side in ("over","under"):
                quote=_best_line([q for q in rows if q["side"]==side],anchor)
                point=quote["point"] if quote else anchor
                item=_candidate(p,market,label,field,side,point,quote,profile=profile,anchored=len(prior_points)>=3)
                if item:
                    item["threshold_basis"]="Exact current independent line" if quote else basis
                    ideas.append(item)
            # One side per player/market. Prefer an eligible exact quote;
            # otherwise retain a clearly unverified model threshold.
            if ideas:
                props.append(max(ideas,key=lambda r:(bool(r["quote"]),r["rank_score"])))
        rows=[q for q in live if q.get("player_id")==p["id"] and q["team"]==p["team"] and q["market"]==GOAL and q["side"]=="yes"]
        item=_candidate(p,GOAL,"Anytime goal scorer","goals","yes",None,_best_line(rows,0),profile=profile)
        if item:
            item["threshold_basis"]="Exact current independent price" if item["quote"] else "Own goals in prior games"
            goals.append(item)
    order=lambda r:(bool(r["quote"]),r["rank_score"],r["recent_average"])
    props.sort(key=order,reverse=True);goals.sort(key=order,reverse=True)
    # Preserve full bounded candidate set for baseline; menu is team-balanced,
    # with a non-leading candidate pool for AI to choose from.
    for i,p in enumerate(props,1):p["id"]=f"P{i}"
    for i,p in enumerate(goals,1):p["id"]=f"G{i}"
    return props,goals


def choose(options,count,requested=()):
    result=[];seen=set()
    by_id={p["id"]:p for p in options}
    # Exact eligible quotes first; never silently replace a verified pick with
    # an unverified one merely because the model selected it.
    for verified in (True,False):
        for ident in requested:
            p=by_id.get(ident)
            if p and bool(p["quote"])==verified and p["player_id"] not in seen and len(result)<count:
                result.append({**p,"selection_origin":"AI-selected"});seen.add(p["player_id"])
        for p in options:
            if bool(p["quote"])==verified and p["player_id"] not in seen and len(result)<count:
                result.append({**p,"selection_origin":"Independent research"});seen.add(p["player_id"])
    return result


def _balanced(options,teams,cap):
    groups=[[p for p in options if p["team"]==team] for team in teams]
    output=[]
    for i in range(max(map(len,groups),default=0)):
        for group in groups:
            if i<len(group):
                output.append(group[i])
                if len(output)>=cap:return output
    return output


def build_prompt(game,research,props,goals,paid=False):
    teams=(game["Away Team"],game["Home Team"])
    # Keep the same option caps. Send each player's expanded context once
    # rather than inflating free-provider prompts with repeated profiles.
    offered=_balanced(props,teams,32 if paid else 24)+_balanced(goals,teams,14 if paid else 10)
    def compact(p):
        q=p["quote"]
        return [p["id"],p["player_id"],p["selection"],p["season_average"],p["recent_values"],
                f'{p["season_hits"]}/{p["season_decisions"]}', f'{p["recent_hits"]}/{p["recent_decisions"]}',
                p["observed_rate"],q["price"] if q else None,round(p["break_even"],3) if q else None,
                p["threshold_basis"],[p["recent10_hits"],p["recent10_decisions"],p["recent10_average"]]]
    profiles={}
    for p in offered:
        f=p["profile"]
        profiles[p["player_id"]]=[p["player"],p["team"],
            [f["goal_games_5"],f["goal_sample_5"]],[f["goal_games_10"],f["goal_sample_10"]],
            f["goal_streak"],f["point_streak"],f["shots_5"],f["shots_prev5"],f["season_shooting_pct"],
            f["toi_5"],f["toi_prev5"],f["pp_toi_5"]]
    text=(f"{teams[0]} at {teams[1]}, kickoff {game['Game Date (ET)']}. "
          f"Team recent completed form: {json.dumps(research['form'],separators=(',',':'))}. "
          "All supplied players are current-roster recent participants, not confirmed game-day starters. "
          "Player profiles keyed by player ID: [name, team, goal games/known games last 5 and last 10, goal streak, point streak, shots/game last 5/prior 5, season shooting fraction, TOI last 5/prior 5, PP TOI last 5]. "
          "Profiles: "+json.dumps(profiles,ensure_ascii=False,separators=(",",":"))+"\n"
          "Options: [option ID, player ID, exact selection, season avg, last-five observed stats, "
          "season hits/decisions, recent hits/decisions, weighted observed hit rate, current exact American price or null, break-even or null, threshold basis, [last-ten hits, decisions, avg]]. "
          "Data: "+json.dumps([compact(p) for p in offered],ensure_ascii=False,separators=(",",":"))+"\n"+OUTPUT)
    if paid:
        text+=" Use fresh web research for likely starting goaltenders, lineup/scratch news and matchup-specific special-teams context; note uncertainty. Context should be concise, only sourced findings or clearly qualified inference; never promote a reported web price to independently verified."
    return text,offered


def validate_selection(result,offered):
    if not isinstance(result,dict) or not isinstance(result.get("context"),str) or len(result["context"])>900:
        raise ValueError("AI must return the requested ID lists and concise context.")
    allowed={p["id"]:p for p in offered}
    for field,prefix,cap in (("props","P",PROP_TARGET),("goalscorers","G",GOAL_TARGET)):
        ids=result.get(field)
        if not isinstance(ids,list) or len(ids)>cap or any(not isinstance(i,str) or i not in allowed or not i.startswith(prefix) for i in ids):
            raise ValueError("AI chose an unsupported ID or too many selections.")
        if len(set(ids))!=len(ids) or len({allowed[i]["player_id"] for i in ids})!=len(ids):
            raise ValueError("AI selections must name distinct players in each category.")


def _paid_request(game,system,prompt):
    """One Responses request per still-pregame selected matchup, no retries."""
    import ai_providers
    key=ai_providers._saved_key(ai_providers.PROVIDERS["openai"])
    if not key:
        raise RuntimeError("OpenAI key not configured.")
    schema={"type":"object","additionalProperties":False,"properties":{
        "props":{"type":"array","items":{"type":"string"},"maxItems":PROP_TARGET},
        "goalscorers":{"type":"array","items":{"type":"string"},"maxItems":GOAL_TARGET},
        "context":{"type":"string"}},"required":["props","goalscorers","context"]}
    model=os.environ.get("BETTING_OPENAI_MODEL","gpt-6-astra")
    payload={"model":model,"reasoning":{"effort":"low"},"tools":[{"type":"web_search"}],"tool_choice":"auto",
             "include":["web_search_call.action.sources"],
             "text":{"format":{"type":"json_schema","name":"nhl_matchup_analysis","strict":True,"schema":schema}},
             "input":[{"role":"system","content":system},{"role":"user","content":prompt}],
             "max_output_tokens":2400}
    request=urllib.request.Request("https://api.openai.com/v1/responses",data=json.dumps(payload).encode(),
                                   headers={"Authorization":f"Bearer {key}","Content-Type":"application/json"},method="POST")
    context=ssl.create_default_context(cafile=certifi.where())
    if not is_pregame(game):
        raise RuntimeError("Kickoff passed; no paid AI request made.")
    with urllib.request.urlopen(request,timeout=180,context=context) as response:
        result=json.loads(response.read())
    usage=result.get("usage") or {};items=result.get("output") or []
    ledger=Path.home()/".betting_spreads"/"api_usage.jsonl"
    try:
        ledger.parent.mkdir(parents=True,exist_ok=True)
        with ledger.open("a",encoding="utf-8") as f:
            f.write(json.dumps({"sport":"nhl","event_id":game["event_id"],"recorded_at":datetime.now(timezone.utc).isoformat(),
                                "model":result.get("model",model),"response_status":result.get("status"),
                                "input_tokens":usage.get("input_tokens"),"output_tokens":usage.get("output_tokens"),
                                "web_search_call_items":sum(i.get("type")=="web_search_call" for i in items)})+"\n")
    except OSError:
        pass
    print("NHL OpenAI usage:",json.dumps(usage))
    if result.get("status")!="completed":
        raise RuntimeError("Paid NHL response incomplete; independent research retained.")
    text=[];sources=[]
    for item in items:
        if item.get("type")=="message":
            for part in item.get("content",[]):
                if part.get("type")=="output_text":
                    text.append(part.get("text",""))
        if item.get("type")=="web_search_call":
            for source in (item.get("action") or {}).get("sources",[]):
                url=source.get("url")
                if isinstance(url,str) and url.startswith("https://"):
                    sources.append(url)
    return json.loads("".join(text)),list(dict.fromkeys(sources))[:20]


def analyze(game,research,quotes,ai=True,paid=False):
    props,goals=build_options(research,quotes)
    baseline_props=choose(props,PROP_TARGET);baseline_goals=choose(goals,GOAL_TARGET)
    final_props,final_goals=baseline_props,baseline_goals
    provider="Independent research";ai_context="";ai_sources=[];notes=[]
    if ai and (props or goals):
        try:
            if not is_pregame(game):
                raise RuntimeError("Kickoff passed; AI request skipped.")
            prompt,offered=build_prompt(game,research,props,goals,paid)
            validator=lambda r:validate_selection(r,offered)
            if paid:
                result,ai_sources=_paid_request(game,SYSTEM,prompt);validator(result);provider="OpenAI (paid)"
            else:
                import ai_providers
                # Never silently use a paid provider in free mode, even if the
                # caller set the football opt-in environment variable.
                os.environ["AI_ALLOW_PAID"]="0"
                results,failures,_=ai_providers.generate_json_ensemble(SYSTEM,prompt,validator=validator,
                                                          allow_key_prompt=False,compact_research=True)
                result,provider=results[0];notes.extend(failures)
            final_props=choose(props,PROP_TARGET,result["props"])
            final_goals=choose(goals,GOAL_TARGET,result["goalscorers"])
            ai_context=result["context"][:900]
        except Exception as exc:
            notes.append(f"AI selection unavailable ({type(exc).__name__}); independent research retained.")
    if len(final_props)<PROP_TARGET or len(final_goals)<GOAL_TARGET:
        notes.append(f"Evidence shortfall: {len(final_props)}/5 props, {len(final_goals)}/3 goalscorers. No unsupported selections added.")
    if not is_pregame(game):
        return {"picks":[],"goalscorers":[],"baseline_picks":[],"baseline_goalscorers":[],
                "provider":"Skipped after kickoff","notes":["Kickoff passed before analysis completed."],"ai_context":"","ai_sources":[]}
    selected={p["player_id"] for p in final_goals}
    watch=[p for p in goals if p["player_id"] not in selected and
           (p["profile"]["goal_games_5"]>=2 or p["profile"]["goal_streak"]>=1 or
            (p["profile"]["shots_5"] is not None and p["profile"]["shots_prev5"] is not None
             and p["profile"]["shots_5"]>=p["profile"]["shots_prev5"]+.5))]
    # This is a watchlist, not extra top selections or frozen bets.
    watch=sorted(watch,key=lambda p:(p["profile"]["goal_games_5"],
                                    p["profile"]["goal_streak"],p["rank_score"]),reverse=True)[:3]
    return {"picks":final_props,"goalscorers":final_goals,"baseline_picks":baseline_props,"baseline_goalscorers":baseline_goals,
            "goal_watch":[{**p,"selection_origin":"Scoring opportunity watch"} for p in watch],
            "provider":provider,"notes":notes,"ai_context":ai_context,"ai_sources":ai_sources,
            "model_version":MODEL_VERSION,
            "option_audit":{"over":sum(p["side"]=="over" for p in props),
                            "under":sum(p["side"]=="under" for p in props),
                            "goals":len(goals)}}
