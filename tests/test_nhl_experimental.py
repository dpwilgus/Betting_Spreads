import argparse
import json
import tempfile
import unittest
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch, Mock
from openpyxl import load_workbook

import nhl_research as r
import nhl_odds as o
import nhl_analysis as a
import nhl_history as h
import nhl_runner as runner
from unified_gui import build_commands

NOW=datetime.now(timezone.utc)
DAY=(NOW.astimezone(r.ET).date()+timedelta(days=1))
START=datetime.combine(DAY,datetime.min.time(),tzinfo=r.ET)+timedelta(hours=19)
EVENT="2026020999"
AWAY="Example Hawks";HOME="Example Bears"

def event(**kw):
    return {"id":EVENT,"season":20262027,"gameType":2,"gameState":"FUT","gameScheduleState":"OK",
            "startTimeUTC":START.astimezone(timezone.utc).isoformat(),"venue":{"default":"Example Arena"},
            "awayTeam":{"placeName":{"default":"Example"},"commonName":{"default":"Hawks"},"abbrev":"HAW"},
            "homeTeam":{"placeName":{"default":"Example"},"commonName":{"default":"Bears"},"abbrev":"BEA"},**kw}

def game():
    return r.extract_games({"gameWeek":[{"games":[event()]}]},DAY)[0]

def log(i,code="HAW",**kw):
    return {"gameId":str(2026020000+i),"gameDate":(NOW.astimezone(r.ET).date()-timedelta(days=i+1)).isoformat(),
            "teamAbbrev":code,"goals":int(i%3==0),"assists":int(i%2==0),"shots":3+i%2,"toi":"19:30","powerPlayPoints":int(i%3==0),**kw}

def player(i,team=AWAY):
    code="HAW" if team==AWAY else "BEA"
    return {"id":str(i),"player":f"Skater {i}","team":team,"position":"C","availability":"Not confirmed",
            "source":f"https://api-web.nhle.com/v1/player/{i}/game-log/20262027/2",
            "logs":r._log_rows({"gameLog":[log(j,code) for j in range(10)]},NOW.astimezone(r.ET).date(),code)}

def research():
    return {"players":[player(i,AWAY if i<6 else HOME) for i in range(1,11)],
            "form":{AWAY:{"games":5,"wins":3,"goals_for":3.4,"goals_against":2.4},
                    HOME:{"games":5,"wins":2,"goals_for":2.6,"goals_against":3.4}},
            "injuries":[],"sources":["https://example.com/source"],"gaps":[]}

def odds_event(**kw):
    return {"id":"nhl-odds","sport_key":o.SPORT,"commence_time":game()["event_start_utc"],"away_team":AWAY,"home_team":HOME,**kw}

def odds_payload():
    return {**odds_event(),"bookmakers":[{"key":"book","title":"Example Book","markets":[
        {"key":"player_shots_on_goal","last_update":(NOW-timedelta(minutes=1)).isoformat(),"outcomes":[
            {"name":"Over","description":"Skater 1","point":2.5,"price":-110}]},
        {"key":r.GOAL,"last_update":(NOW-timedelta(minutes=1)).isoformat(),"outcomes":[
            {"name":"Skater 1","description":"Yes","price":220}]},
        {"key":"player_points","last_update":None,"outcomes":[{"name":"Over","description":"Skater 1","point":0.5,"price":120}]}
    ]}]}

class ScheduleResearchTests(unittest.TestCase):
    def test_date_filter_eastern_and_unique_and_pregame(self):
        g=event();later=event(id="999",startTimeUTC=(START+timedelta(days=1)).isoformat())
        early=event(id="998",startTimeUTC=(START-timedelta(hours=20)).isoformat())
        bad=event(id="997",gameType=1)
        final=event(id="996",gameState="FINAL")
        res=r.extract_games({"gameWeek":[{"games":[g,g,later,early,bad,final]}]},DAY)
        self.assertEqual({x["event_id"] for x in res},{EVENT,"996"})
        self.assertTrue(r.is_pregame(game(),NOW))
        self.assertFalse(r.is_pregame({**game(),"schedule_state":"PPD"},NOW))
        self.assertFalse(r.is_pregame({**game(),"event_start_utc":NOW.isoformat()},NOW))

    def test_logs_exclude_today_future_trade_and_duplicates(self):
        prior=log(1)
        data={"gameLog":[prior,prior,log(2,code="OLD"),log(3,gameDate=DAY.isoformat()),log(4,goals=None,assists=None)]}
        rows=r._log_rows(data,NOW.astimezone(r.ET).date(),"HAW")
        self.assertEqual(len(rows),2)
        self.assertIsNone(rows[1]["stats"]["goals"])
        self.assertEqual(rows[0]["minutes"],19.5)

    def test_collector_uses_current_roster_and_skips_out_or_low_sample(self):
        skaters=[{"id":i,"firstName":{"default":"Skater"},"lastName":{"default":str(i)},"positionCode":"C"} for i in (1,2,3)]
        def get(url):
            if url==r.INJURIES:
                return {"injuries":[{"displayName":AWAY,"injuries":[{"athlete":{"displayName":"Skater 1"},"status":"Out"}]}]}
            if "/roster/HAW/current" in url:return {"forwards":skaters}
            if "/club-stats/HAW/" in url:return {"skaters":[{"playerId":i,"gamesPlayed":20,"points":20-i,"goals":5,"shots":50} for i in (1,2,3,99)]}
            if "/player/2/" in url:return {"gameLog":[log(j) for j in range(10)]}
            if "/player/3/" in url:return {"gameLog":[log(1)]}
            return {}
        c=r.Collector(get)
        result=c.collect(game(),NOW)
        self.assertEqual([p["id"] for p in result["players"]],["2"])
        self.assertEqual(result["injuries"][0]["status"],"Out")
        self.assertNotIn("confirmed active",result["players"][0]["availability"])

class OddsTests(unittest.TestCase):
    def test_match_requires_exact_both_teams_time_and_sport(self):
        for bad in (odds_event(sport_key="americanfootball_nfl"),odds_event(home_team="Other"),odds_event(commence_time="2025-01-01T00:00Z")):
            self.assertIsNone(o.matched_event(game(),[bad]))
        self.assertIsNone(o.matched_event(game(),[odds_event(),odds_event(id="other")]))
        self.assertEqual(o.matched_event(game(),[odds_event()])["id"],"nhl-odds")

    def test_quotes_match_roster_and_original_timestamp(self):
        props=research()["players"]
        qs=o.parse_quotes(odds_payload(),game(),odds_event(),props,o.MAX_MARKETS,NOW)
        self.assertEqual({q["market"] for q in qs},{"player_shots_on_goal",r.GOAL})
        self.assertTrue(all(q["player_id"]=="1" for q in qs))
        self.assertEqual(o.parse_quotes({**odds_payload(),"id":"wrong"},game(),odds_event(),props,o.MAX_MARKETS,NOW),[])
        self.assertFalse(o.fresh(qs[0],NOW+timedelta(minutes=16)))

    def test_disabled_makes_no_requests(self):
        with patch.object(o.api,"_request_json") as request,patch.object(o.api,"get_credit_status") as credit:
            session=o.OddsSession(False);session.start(1);self.assertEqual(session.fetch(game(),research())[0],[])
            request.assert_not_called();credit.assert_not_called()

    def test_reserve_after_discovery_prevents_paid_odds(self):
        reserve=o.api._ODDS_API_RESERVE_CREDITS
        session=o.OddsSession(True);session.events=[odds_event()];session.remaining=reserve+8
        response=({"id":"nhl-odds","bookmakers":[{"markets":[{"key":"player_shots_on_goal"},{"key":r.GOAL}]}]},{"x-requests-remaining":str(reserve+1)})
        with patch.object(o.api,"_request_json",return_value=response) as request,patch.object(o.api,"_save_quota_state"):
            self.assertEqual(session.fetch(game(),research())[0],[])
            request.assert_called_once()
            self.assertIn("/markets",request.call_args.args[0])

    def test_requested_only_listed_and_usable_markets(self):
        reserve=o.api._ODDS_API_RESERVE_CREDITS
        session=o.OddsSession(True);session.events=[odds_event()];session.remaining=reserve+20
        discovery={"id":"nhl-odds","bookmakers":[{"markets":[{"key":"player_shots_on_goal"},{"key":"player_blocked_shots"},{"key":"player_total_saves"},{"key":r.GOAL}]}]}
        headers={"x-requests-remaining":str(reserve+18)}
        with patch.object(o.api,"_request_json",side_effect=[(discovery,headers),(odds_payload(),headers)]) as request,patch.object(o.api,"_save_quota_state"):
            qs,status=session.fetch(game(),research())
        self.assertEqual(len(qs),2)
        self.assertEqual(request.call_args.args[1]["markets"],"player_shots_on_goal,"+r.GOAL)

class AnalysisTests(unittest.TestCase):
    def test_no_ai_and_no_quotes_targets_five_and_three_unique(self):
        with patch("ai_providers.generate_json_ensemble") as free,patch.object(a,"_paid_request") as paid:
            result=a.analyze(game(),research(),[],ai=False)
        free.assert_not_called();paid.assert_not_called()
        self.assertEqual(len(result["picks"]),5);self.assertEqual(len(result["goalscorers"]),3)
        self.assertTrue(all(p["quote"] is None for p in result["picks"]+result["goalscorers"]))
        self.assertEqual(len({p["player_id"] for p in result["picks"]}),5)
        self.assertTrue(all(p["market"]!=r.GOAL for p in result["picks"]))

    def test_historical_anchor_needs_three_prior_events_and_never_verifies_line(self):
        data=research()
        data["prior_lines"]={("1","player_shots_on_goal"):[{"point":2.5}]*3}
        props,_=a.build_options(data,[])
        chosen=next(p for p in props if p["player_id"]=="1" and p["market"]=="player_shots_on_goal")
        self.assertEqual(chosen["point"],2.5)
        self.assertIn("not current",chosen["threshold_basis"])
        self.assertIsNone(chosen["quote"])
        data["prior_lines"]={("1","player_shots_on_goal"):[{"point":2.5}]}
        props,_=a.build_options(data,[])
        self.assertNotEqual(next(p for p in props if p["player_id"]=="1" and p["market"]=="player_shots_on_goal")["threshold_basis"],chosen["threshold_basis"])

    def test_no_missing_fields_or_forced_candidates(self):
        empty={"players":[],"form":{}}
        result=a.analyze(game(),empty,[],ai=False)
        self.assertEqual(result["picks"],[]);self.assertEqual(result["goalscorers"],[])
        self.assertIn("Evidence shortfall",result["notes"][0])

    def test_free_ai_selects_only_known_ids_and_preserves_exact_quotes(self):
        qs=o.parse_quotes(odds_payload(),game(),odds_event(),research()["players"],o.MAX_MARKETS,NOW)
        def ai(system,prompt,validator,**kw):
            # Off-menu picks must fail locally. Select one genuine option.
            with self.assertRaises(ValueError):validator({"props":["P999"],"goalscorers":[],"context":""})
            result={"props":["P1"],"goalscorers":["G1"],"context":"Review recent production."}
            validator(result);return [(result,"groq")],[],["groq"]
        with patch("ai_providers.generate_json_ensemble",side_effect=ai) as mocked,patch.object(a,"_paid_request") as paid:
            result=a.analyze(game(),research(),qs)
        mocked.assert_called_once();paid.assert_not_called()
        self.assertEqual(result["picks"][0]["quote"]["point"],2.5)
        self.assertEqual(result["picks"][0]["quote"]["price"],-110)
        self.assertEqual(result["goalscorers"][0]["quote"]["price"],220)

    def test_paid_one_call_and_fallback(self):
        with patch.object(a,"_paid_request",return_value=({"props":["P1"],"goalscorers":["G1"],"context":"Context."},[])) as request:
            result=a.analyze(game(),research(),[],paid=True)
        request.assert_called_once()
        self.assertEqual(result["provider"],"OpenAI (paid)")
        self.assertEqual(len(result["picks"]),5)
        with patch.object(a,"_paid_request",side_effect=RuntimeError):
            result=a.analyze(game(),research(),[],paid=True)
        self.assertEqual(result["provider"],"Independent research")
        self.assertEqual(len(result["goalscorers"]),3)

    def test_paid_request_uses_isolated_schema_and_one_request(self):
        body={"status":"completed","model":"fixture","usage":{"input_tokens":100,"output_tokens":50},"output":[
            {"type":"message","content":[{"type":"output_text","text":json.dumps({"props":["P1"],"goalscorers":["G1"],"context":"Context."})}]}]}
        response=Mock()
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        response.read.return_value=json.dumps(body).encode()
        with tempfile.TemporaryDirectory() as tmp,patch("ai_providers._saved_key",return_value="fake"),patch.object(a.Path,"home",return_value=Path(tmp)),patch.object(a.urllib.request,"urlopen",return_value=response) as request:
            result,sources=a._paid_request(game(),"instructions","prompt")
            request.assert_called_once()
            payload=json.loads(request.call_args.args[0].data)
            self.assertEqual(payload["text"]["format"]["name"],"nhl_matchup_analysis")
            self.assertEqual(result["goalscorers"],["G1"])
            self.assertTrue((Path(tmp)/".betting_spreads"/"api_usage.jsonl").is_file())
            with self.assertRaisesRegex(RuntimeError,"Kickoff"):
                a._paid_request({**game(),"event_start_utc":NOW.isoformat()},"instructions","prompt")
            request.assert_called_once()

    def test_model_options_balance_teams_and_reject_duplicate_players(self):
        props,goals=a.build_options(research(),[])
        prompt,offered=a.build_prompt(game(),research(),props,goals)
        self.assertEqual({p["team"] for p in offered},{AWAY,HOME})
        rows=[p for p in offered if p["player_id"]==offered[0]["player_id"] and p["id"].startswith("P")]
        if len(rows)>1:
            with self.assertRaises(ValueError):a.validate_selection({"props":[rows[0]["id"],rows[1]["id"]],"goalscorers":[],"context":""},offered)

class HistoryAndOutputTests(unittest.TestCase):
    def test_history_freezes_first_selection_and_grades_real_stats(self):
        result=a.analyze(game(),research(),[],ai=False)
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/h.DB_NAME
            self.assertEqual(h.freeze(db,game(),result,"No AI",False,NOW),8)
            self.assertEqual(h.freeze(db,game(),result,"No AI",False,NOW),0)
            later=START.astimezone(timezone.utc)+timedelta(hours=5)
            box={"id":EVENT,"gameState":"OFF","playerByGameStats":{"awayTeam":{"forwards":[{"playerId":p["id"],"goals":1,"assists":1,"sog":4,"powerPlayPoints":1} for p in research()["players"]]}}}
            graded,failures=h.settle(db,lambda _:box,later)
            self.assertEqual(graded,8);self.assertEqual(failures,0)
            self.assertTrue(all(x["outcome"] in {"Hit","Miss","Push"} for x in h.rows(db)))
            self.assertEqual(h.settle(db,lambda _:box,later),(0,0))

    def test_missing_stats_are_review_and_push_preserved(self):
        p={"player_id":"1","stat":"shots","market":"player_shots_on_goal","side":"over","point":3}
        box={"playerByGameStats":{"awayTeam":{"forwards":[{"playerId":1,"sog":3}]}}}
        self.assertEqual(h.grade_selection(p,box),("Push",3))
        self.assertEqual(h.grade_selection(p,{}),("Review",None))

    def test_full_no_api_runner_workbook_and_history(self):
        args=argparse.Namespace(date=DAY,event_ids=EVENT,history_only=False,paid=False,no_ai=True,no_odds_api=True)
        with tempfile.TemporaryDirectory() as tmp,patch.object(runner,"fetch_nhl_games",return_value=([game()],"20262027",DAY.isoformat())),patch.object(runner,"Collector") as collector,patch.object(o.api,"_request_json") as request:
            collector.return_value.collect.return_value=research()
            self.assertEqual(runner.run(args,Path(tmp)),0)
            request.assert_not_called()
            book=load_workbook(Path(tmp)/"NHL_Matchups.xlsx")
            self.assertIn("Daily Matchups",book.sheetnames);self.assertIn("Best Overall Bets",book.sheetnames)
            self.assertIn("Historical Results",book.sheetnames)
            text=" ".join(str(c.value) for row in book["HAW at BEA"] for c in row if c.value is not None)
            self.assertIn("ANYTIME GOALSCORERS",text);self.assertIn("TOP PLAYER PROPS",text)
            self.assertNotIn("TOUCHDOWN",text);self.assertIn("Research-only; not a sportsbook line",text)
            book.close()
            self.assertEqual(len(h.rows(Path(tmp)/h.DB_NAME)),8)
            self.assertFalse((Path(tmp)/"NFL_Weekly_Matchups.xlsx").exists())

    def test_gui_routes_nhl_separately_and_preserves_football_cli(self):
        groups={"nfl":["1"],"college":["2"],"nhl":["3"]}
        commands=build_commands(groups,paid=True,ai=True,odds=True,week="17",day="2027-01-01",nhl_day="2027-01-02",top25=False)
        self.assertTrue(commands[0][1].endswith("paid_runner.py"));self.assertIn("--week",commands[0])
        self.assertTrue(commands[1][1].endswith("paid_runner.py"));self.assertIn("--all-college-games",commands[1])
        self.assertTrue(commands[2][1].endswith("nhl_runner.py"));self.assertIn("--paid",commands[2]);self.assertIn("--odds-api",commands[2])
        self.assertIn("2027-01-02",commands[2]);self.assertNotIn("--all-college-games",commands[2])
        cmd=build_commands({"nhl":["3"]},paid=False,ai=False,odds=False,nhl_day="2027-01-02")[0]
        self.assertIn("--no-ai",cmd);self.assertIn("--no-odds-api",cmd)


class ModelV2Tests(unittest.TestCase):
    def make_skater(self,i,goals,shots,points=None,pp=None,team=AWAY):
        p=player(i,team)
        # Extend the existing source-shaped fixture without pretending these
        # are observations from the user's actual two games.
        code="HAW" if team==AWAY else "BEA"
        rows=[]
        for j,(g,s) in enumerate(zip(goals,shots)):
            row=log(j,code,goals=g,shots=s,assists=0,
                    points=points[j] if points is not None else g,
                    powerPlayPoints=pp[j] if pp is not None else 0)
            rows.append(row)
        p["logs"]=r._log_rows({"gameLog":rows},NOW.astimezone(r.ET).date(),code)
        return p

    def test_unpriced_sparse_unders_dont_win_by_default(self):
        # One recent power-play point or assist after a long run of zeros
        # previously yielded a very high raw Under 0.5 ranking.
        weak=self.make_skater(1,[0]*20,[2]*20,pp=[1]+[0]*19)
        for row in weak["logs"]:
            row["stats"]["assists"]=0
        weak["logs"][0]["stats"]["assists"]=1
        strong=self.make_skater(2,[1,0]*10,[3,3,3,3,1]*4)
        data={**research(),"players":[weak,strong]}
        props,_=a.build_options(data,[])
        self.assertFalse(any(p["player_id"]=="1" and p["stat"] in {"assists","powerPlayPoints"} for p in props))
        self.assertTrue(any(p["player_id"]=="2" and p["side"]=="over" and p["stat"]=="shots" for p in props))
        self.assertTrue(all(p["quote"] is None for p in props))

    def test_credible_under_is_not_banned(self):
        p=self.make_skater(1,[0]*20,[1,1,1,1,4]*4)
        data={**research(),"players":[p]}
        props,_=a.build_options(data,[])
        self.assertTrue(any(row["stat"]=="shots" and row["side"]=="under" for row in props))
        self.assertFalse(any(row["side"]=="over" for row in props))

    def test_recent_hot_shooter_can_outrank_more_established_scorer(self):
        star=self.make_skater(1,[0,0,0,0,1]+[1,0]*10,[2]*25)
        rising=self.make_skater(2,[1,1,1,0,1,0,0,0,0,0]+[0,0,1]*5,[4,4,5,4,4]+[2]*20)
        data={**research(),"players":[star,rising]}
        _,goals=a.build_options(data,[])
        self.assertEqual(goals[0]["player_id"],"2")
        self.assertEqual(goals[0]["profile"]["goal_streak"],3)
        self.assertEqual(goals[0]["profile"]["goal_games_5"],4)
        self.assertGreater(goals[0]["profile"]["shots_5"],goals[0]["profile"]["shots_prev5"])
        self.assertGreater(star["logs"][5]["stats"]["goals"],rising["logs"][5]["stats"]["goals"])

    def test_unknown_streak_does_not_bridge_missing_game(self):
        p=self.make_skater(1,[1,None,1,1,0]+[0,1]*5,[3]*15)
        profile=a._profile(p,research())
        self.assertEqual(profile["goal_streak"],1)
        self.assertEqual(profile["goal_sample_5"],4)
        self.assertEqual(profile["goal_games_5"],3)

    def test_recent_boxscore_candidate_not_just_season_top_ten(self):
        ranked=[{"playerId":i,"gamesPlayed":30,"goals":30-i,"shots":100-i,"points":40-i} for i in range(1,21)]
        hot={"stats":{"goals":2,"shots":6,"points":3,"blockedShots":0},"minutes":21,"pp_minutes":3}
        ids=r._candidate_order(ranked,{"20":[hot,hot]})
        self.assertIn("20",ids[:r.MAX_SKATERS_PER_TEAM])
        self.assertEqual(len(ids),len(set(ids)))
        good={"id":"2026020001","gameState":"OFF","awayTeam":{"abbrev":"HAW","sog":35},"homeTeam":{"abbrev":"BEA","sog":25},
              "playerByGameStats":{"awayTeam":{"forwards":[{"playerId":20,"goals":2,"sog":6,"toi":"21:00","powerPlayToi":"03:00"}]}}}
        records,sf,sa=r._box_skater_rows(good,"2026020001","HAW")
        self.assertEqual((sf,sa),(35,25))
        self.assertEqual(records[0]["pp_minutes"],3)
        self.assertIsNone(records[0]["stats"]["blockedShots"])
        self.assertEqual(r._box_skater_rows({**good,"gameState":"LIVE"},"2026020001","HAW"),([],None,None))
        self.assertEqual(r._box_skater_rows(good,"wrong","HAW"),([],None,None))

    def test_new_model_version_preserves_frozen_baseline_and_watch_is_not_graded(self):
        result=a.analyze(game(),research(),[],ai=False)
        self.assertEqual(result["model_version"],2)
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/h.DB_NAME
            old={**result,"model_version":1}
            self.assertEqual(h.freeze(db,game(),old,"No AI",False,NOW),8)
            self.assertEqual(h.freeze(db,game(),result,"No AI",False,NOW),8)
            self.assertEqual(h.freeze(db,game(),result,"No AI",False,NOW),0)
            history=h.rows(db)
            self.assertEqual(len(history),16)
            self.assertEqual({row["strategy"] for row in history},{"No AI / research-only","No AI / research-only (v2)"})
            self.assertTrue(all(row["outcome"]=="Pending" for row in history))
            self.assertEqual(h.freeze(db,game(),{**result,"model_version":3},"No AI",False,START+timedelta(minutes=1)),0)

    def test_grading_missing_box_stat_can_use_exact_final_player_log(self):
        pick={**a.analyze(game(),research(),[],ai=False)["picks"][0],
              "player_id":"1","market":"player_power_play_points","side":"over","point":.5,"stat":"powerPlayPoints"}
        analysis={"picks":[pick],"goalscorers":[],"provider":"Independent research","model_version":2}
        later=START.astimezone(timezone.utc)+timedelta(hours=6)
        box={"id":EVENT,"gameState":"OFF","playerByGameStats":{"awayTeam":{"forwards":[{"playerId":1,"goals":1}]}}}
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/h.DB_NAME
            h.freeze(db,game(),analysis,"No AI",False,NOW)
            def getter(url):return box if "boxscore" in url else {"gameLog":[{"gameId":"other","powerPlayPoints":2},{"gameId":EVENT,"powerPlayPoints":1}]}
            self.assertEqual(h.settle(db,getter,later),(1,0))
            self.assertEqual(h.rows(db)[0]["actual"],1)
            self.assertEqual(h.rows(db)[0]["outcome"],"Hit")
