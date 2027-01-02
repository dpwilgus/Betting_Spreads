import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from openpyxl import Workbook
import contract_incentives as ci

NOW=datetime(2026,12,31,18,tzinfo=timezone.utc)
GAME={"sport":"nfl","week":17,"season":2026,"season_type":2,"event_start_utc":"2027-01-02T18:00Z",
      "Away Team":"Example Hawks","Home Team":"Example Bears"}
TEAM=GAME["Away Team"]
CANDIDATES={TEAM:[{"name":"Example Runner"},{"name":"Example Quarterback"}],GAME["Home Team"]:[{"name":"Example Receiver"}]}
RESULTS={TEAM:[{"date":"2026-12-27T18:00Z"}]}
def article(title,date=NOW-timedelta(hours=1),url="https://example.com/report"):
    return {"title":title,"published":date.isoformat() if date else "", "url":url}

def fixture():
    report=ci.build_reports(GAME,CANDIDATES,[article("Week 17: Example Runner needs 50 rushing yards for a $250,000 contract bonus")],RESULTS,NOW)[0]
    row={"team":TEAM,"player":"Example Runner","markets":{"player_rush_yds":(61,[65,46,70])},
         "availability":"No designation found","rest_risk":False}
    log={"games_available":10,"season":{"rushingYards":610},
         "recent":[{"stats":{"rushingYards":n}} for n in (65,46,70)]}
    context=ci.assess_context({"reports":[report],"status":"Reports found","feeds_available":2},[row],{"examplerunner":log})
    return report,row,log,context

class IncentiveTests(unittest.TestCase):
    def test_named_closing_milestone_not_contract_verification(self):
        report,_,_,context=fixture()
        self.assertEqual(report["remaining"],50)
        self.assertEqual(report["market"],"player_rush_yds")
        self.assertFalse(report["eligible"])
        self.assertTrue(context["reports"][0]["eligible"])
        self.assertEqual(context["reports"][0]["recent_reaching"],2)

    def test_stale_wrong_week_wrong_player_ambiguous_and_fantasy_rejected(self):
        for bad in (
            article("Week 16: Example Runner needs 50 rushing yards for a $250,000 bonus"),
            article("Week 17: Example Runner needs 50 rushing yards for a $250,000 bonus",NOW-timedelta(days=8)),
            article("Example Runner needs 50 rushing yards for a $250,000 bonus",NOW-timedelta(days=5)),
            article("Week 17: Unknown Runner needs 50 rushing yards for a $250,000 bonus"),
            article("Week 17: Example Runner needs 50 rushing yards and 3 catches for a $250,000 bonus"),
            article("Week 17: Example Runner needs 50 rushing yards for a fantasy bonus"),
            article("Week 17: Example Runner needs 50 rushing yards for a $250,000 bonus if the team wins"),
            article("Week 17: Example Runner needs 50 rushing yards for a $250,000 bonus",NOW+timedelta(hours=1)),
            article("Week 17: Example Runner needs 50 rushing yards for a $250,000 bonus",url="http://example.com"),
            article("Week 17: Example Runner needs 50 rushing yards for a $250,000 bonus",date=None),
            article("Week 17: Example Runner and Example Receiver needs 50 rushing yards for a $250,000 bonus"),
        ):
            self.assertFalse(ci.build_reports(GAME,CANDIDATES,[bad],RESULTS,NOW),bad)

    def test_unbound_news_requires_last_completed_team_game(self):
        a=article("Example Runner needs 50 rushing yards for a $250,000 bonus")
        self.assertFalse(ci.build_reports(GAME,CANDIDATES,[a],{},NOW))
        self.assertEqual(len(ci.build_reports(GAME,CANDIDATES,[a],RESULTS,NOW)),1)

    def test_conflicting_or_already_earned_does_not_promote(self):
        a=article("Week 17: Example Runner needs 50 rushing yards for a $250,000 bonus")
        b=article("Week 17: Example Runner needs 90 rushing yards for a $250,000 bonus",url="https://example.com/other")
        report=ci.build_reports(GAME,CANDIDATES,[a,b],RESULTS,NOW)[0]
        self.assertTrue(report["conflicting"])
        achieved=article("Week 17: Example Runner already earned his $250,000 rushing yards bonus",NOW,url="https://example.com/achieved")
        self.assertFalse(ci.build_reports(GAME,CANDIDATES,[a,achieved],RESULTS,NOW))

    def test_periods_in_roster_names_are_preserved(self):
        for name in ("Example Runner Jr.", "A.J. Runner", "A. J. Runner"):
            names={TEAM:[{"name":name}],GAME["Home Team"]:[]}
            reports=ci.build_reports(GAME,names,[article(f"Week 17: {name} needs 50 rushing yards for a $250,000 contract bonus. Other news.")],RESULTS,NOW)
            self.assertEqual([(r["player"],r["remaining"]) for r in reports],[(name,50)])

    def test_achievement_requires_same_stat_amount_and_current_scope(self):
        pending=article("Week 17: Example Runner needs 50 rushing yards for a $250,000 bonus")
        for other in (
            "Week 17: Example Runner already earned his $250,000 receiving yards bonus",
            "Week 17: Example Runner already earned his $125,000 rushing yards bonus",
            "Week 17: Example Runner already earned his $250,000 bonus",
            "Week 17: Example Runner already earned his rushing yards contract bonus",
            "Week 17: Example Runner already earned his $250,000 rushing yards bonus in the 2025 season",
            "Week 17: Example Runner already earned his $250,000 rushing yards bonus last season",
            "Week 17: Example Runner already earned his $250,000 rushing yards bonus last week",
            "Week 17: Example Runner has not yet earned his $250,000 rushing yards bonus",
        ):
            with self.subTest(other=other):
                reported=ci.build_reports(GAME,CANDIDATES,[pending,article(other,NOW)],RESULTS,NOW)
                self.assertEqual(len(reported),1)
                self.assertEqual(reported[0]["remaining"],50)
        self.assertFalse(ci.build_reports(GAME,CANDIDATES,[pending,article("Week 17: Example Runner already earned his $250k rushing yards bonus",NOW)],RESULTS,NOW))

    def test_combined_requirements_are_not_reduced_to_one_stat(self):
        for separator in ("as well as","along with",",","together with","in addition to","plus","and","or"):
            a=article(f"Week 17: Example Runner needs 50 rushing yards {separator} three catches for a $250,000 contract bonus")
            self.assertFalse(ci.build_reports(GAME,CANDIDATES,[a],RESULTS,NOW),separator)

    def test_context_does_not_allow_unavailable_unrealistic_or_wrong_market(self):
        report,row,log,_=fixture()
        for r,rr in (({**row,"availability":"Questionable"},report),({**row,"rest_risk":True},report),
                     ({**row,"markets":{}},report),(row,{**report,"remaining":200})):
            self.assertFalse(ci.assess_context({"reports":[rr]},[r],{"examplerunner":log})["reports"][0]["eligible"])
        self.assertFalse(ci.assess_context({"reports":[report]},[],{"examplerunner":log})["reports"][0]["eligible"])

    def test_own_td_and_passing_td_are_not_equivalent(self):
        a=article("Week 17: Example Quarterback needs one passing touchdown for a $100,000 contract bonus")
        b=article("Week 17: Example Runner needs one rushing touchdown for a $100,000 contract bonus")
        reports=ci.build_reports(GAME,CANDIDATES,[a,b],RESULTS,NOW)
        self.assertEqual({r["market"] for r in reports},{"player_pass_tds","player_anytime_td"})
        passing=next(r for r in reports if r["market"]=="player_pass_tds")
        self.assertFalse(ci.aligned({**passing,"eligible":True},TEAM,"Example Quarterback","player_anytime_td","yes"))

    def test_align_only_relevant_same_player_over_not_beyond_milestone(self):
        _,_,_,ctx=fixture()
        report=ctx["reports"][0]
        self.assertTrue(ci.aligned(report,TEAM,"Example Runner","player_rush_yds","Over",49.5))
        for team,player,market,side,line in ((TEAM,"Example Runner","player_rush_yds","Under",49.5),
          (TEAM,"Example Runner","player_rush_yds","Over",50.5),(TEAM,"Example Runner","player_rush_yds","Over",10.5),
          (TEAM,"Example Other","player_rush_yds","Over",49.5),
          (GAME["Home Team"],"Example Runner","player_rush_yds","Over",49.5),
          (TEAM,"Example Runner","player_reception_yds","Over",49.5)):
            self.assertFalse(ci.aligned(report,team,player,market,side,line))

    def test_annotation_preserves_line_probability_and_sheet_source(self):
        _,_,_,ctx=fixture()
        analysis={"picks":[{"player_or_team":"Example Runner","bet_description":"Over 49.5 rushing yards","team":TEAM,
                            "estimated_hit_probability":62,"market_line":"49.5 -110","market_key":"player_rush_yds"}],
                  "research_based_picks":[{"player_or_team":"Example Runner","bet_description":"Under 49.5 rushing yards","team":TEAM}]}
        ci.annotate_selections(analysis,ctx)
        pick=analysis["picks"][0]
        self.assertIn("contract_incentive",pick)
        self.assertEqual(pick["estimated_hit_probability"],62)
        self.assertEqual(pick["market_line"],"49.5 -110")
        self.assertNotIn("contract_incentive",analysis["research_based_picks"][0])
        sheet=Workbook().active
        self.assertGreater(ci.write_section(sheet,1,ctx,11),3)
        self.assertEqual(sheet["A3"].hyperlink.target,"https://example.com/report")
        self.assertIn("CONTRACT INCENTIVE",sheet["A1"].value)

    def test_bounded_feeds_only_late_nfl_and_before_kickoff(self):
        with patch.object(ci,"search_articles",return_value=([],True)) as search:
            self.assertEqual(ci.collect_context(GAME,CANDIDATES,now=NOW)["feeds_available"],2)
            self.assertEqual(search.call_count,2)
            for game in ({**GAME,"week":10},{**GAME,"sport":"college"},{**GAME,"season_type":3},
                         {**GAME,"event_start_utc":NOW.isoformat()}):
                self.assertEqual(ci.collect_context(game,CANDIDATES,now=NOW),{})
            self.assertEqual(search.call_count,2)

if __name__=="__main__":unittest.main()
