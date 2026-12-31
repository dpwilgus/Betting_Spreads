import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from openpyxl import Workbook
import market_history as history
import market_value as value
from unified_plan import filter_event_ids, estimate_cost

NOW=datetime(2026,12,31,12,tzinfo=timezone.utc)
GAME={"sport":"nfl","event_id":"101","event_start_utc":(NOW+timedelta(days=1)).isoformat(),"Away Team":"Away","Home Team":"Home"}
def row(event="100",point=40.5,market="player_rush_yds",side="over",price=150,offset=-7,sport="nfl",book="Book"):
    kickoff=NOW+timedelta(days=offset)
    stamp=min(NOW-timedelta(minutes=2),kickoff-timedelta(hours=2))
    return dict(sport=sport,event_id=event,kickoff=kickoff.isoformat(),team="Away",player="Emerging Runner",market=market,side=side,
                point=point,sportsbook=book,price=price,observed_at=stamp.isoformat(),market_updated_at=stamp.isoformat(),source_url="https://example.com/market?apiKey=secret")
def fixture():
    logs=[]
    for i,(carry,yd,td) in enumerate(((14,75,1),(9,50,1),(7,46,0),(2,9,0),(1,2,0))):
        logs.append({"date":(NOW-timedelta(days=4+7*i)).isoformat(),"stats":{"rushingAttempts":carry,"rushingYards":yd,"rushingTouchdowns":td,"receivingTouchdowns":0}})
    usage={"emergingrunner":{"games_available":10,"season":{"rushingAttempts":45,"rushingYards":240,"rushingTouchdowns":2,"receivingTouchdowns":0},"recent":logs}}
    research={"rosters":{"Away":["Emerging Runner"]},"selected_player_candidates":{"Away":[{"name":"Emerging Runner","position":"RB"}]},
              "sources":[{"title":"ESPN player game log — Emerging Runner","url":"https://example.com/log"}],"odds_api_enabled":False,
              "role_news":[{"headline":"Emerging Runner steps up as starter","published":(NOW-timedelta(days=1)).isoformat(),"url":"https://example.com/news"}]}
    return research,usage

class MarketHistoryTests(unittest.TestCase):
    def test_prior_and_current_are_separate_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/"archive.db"
            r=row(); current=row("101",43.5,offset=1); college=row(sport="college")
            self.assertEqual(history.record([r,r,current,college],db=db,origin="odds_api",now=NOW),3)
            self.assertEqual(history.record([r],db=db,origin="odds_api",now=NOW),0)
            result=history.read_for_game(GAME,db,NOW)
            self.assertEqual(len(result),2)
            ref=history.reference(result,GAME,"Away","Emerging Runner","player_rush_yds","over",40.5)
            self.assertEqual(ref["prior_events"],1)
            self.assertEqual(ref["prior_line"],40.5)
            self.assertAlmostEqual(ref["prior_break_even"],.4)
            self.assertIsNone(ref["latest"]) # Different exact point
            self.assertNotIn("secret",str(result))
    def test_manual_prices_separate_and_future_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/"archive.db"
            future={**row(),"observed_at":(NOW+timedelta(hours=1)).isoformat()}
            self.assertEqual(history.record([future],db=db,origin="odds_api",now=NOW),0)
            self.assertFalse(db.exists())
            history.record([row(price=200)],db=db,origin="user_supplied",now=NOW)
            history.record([row(event="99",price=-110)],db=db,origin="odds_api",now=NOW)
            ref=history.reference(history.read_for_game(GAME,db,NOW),GAME,"Away","Emerging Runner","player_rush_yds","over",40.5)
            self.assertEqual(ref["prior_origin"],"odds_api")
            self.assertEqual(ref["prior_events"],1)
            self.assertAlmostEqual(ref["prior_break_even"],110/210)
    def test_disabled_mode_does_not_record_or_promote_saved_price(self):
        research,usage=fixture()
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/"archive.db"
            history.record([row("101",None,"player_anytime_td","yes",350,offset=1)],db=db,origin="odds_api",now=NOW)
            value.prepare_context(GAME,research,usage,db,NOW)
            watch=next(w for w in research["role_value_watch"] if w["market"]=="player_anytime_td")
            self.assertTrue(watch["emerging"])
            self.assertEqual(watch["price"],"Not verified in this run")
            self.assertIsNone(watch["break_even"])
            self.assertIn("saved this event",watch["historical_reference"])
            self.assertEqual(research["market_history_added"],0)
            wb=Workbook()
            history.workbook_sheet(wb,[GAME],[research]);value.add_sheet(wb,[GAME],[research])
            self.assertIn("Sportsbook History",wb.sheetnames)
            self.assertIn("Role & Value Watch",wb.sheetnames)
    def test_fresh_price_exact_and_questionable_or_out(self):
        research,usage=fixture()
        r=row("101",None,"player_anytime_td","yes",350,offset=1)
        research.update(odds_api_enabled=True,verified_player_prop_markets=[dict(player=r["player"],market_key=r["market"],side=r["side"],point=None,
           sportsbook=r["sportsbook"],price=r["price"],retrieved_at=r["observed_at"],market_updated_at=r["market_updated_at"],source_url=r["source_url"])])
        with tempfile.TemporaryDirectory() as tmp:
            value.prepare_context(GAME,research,usage,Path(tmp)/"archive.db",NOW)
            watch=next(w for w in research["role_value_watch"] if w["market"]=="player_anytime_td")
            self.assertAlmostEqual(watch["break_even"],100/450)
            self.assertEqual(watch["hits"],2)
            self.assertEqual(watch["sample"],5)
            research["injury_statuses"]=[{"team":"Away","player":"Emerging Runner","status":"Out"}]
            self.assertEqual(value.build_watchlist(GAME,research,usage,[],NOW),[])

class PlanTests(unittest.TestCase):
    def test_selection_exact_and_cost_bounds(self):
        self.assertEqual(filter_event_ids([GAME],"101"),[GAME])
        for bad in ("101,101","101,102","",",".join(map(str,range(17)))):
            with self.assertRaises(ValueError):filter_event_ids([GAME],bad)
        self.assertEqual(estimate_cost(3,1.5)[0],4.50)
        self.assertEqual(estimate_cost(3,1.5,paid=False)[0],0)
        with self.assertRaises(ValueError):estimate_cost(17,1.5)

if __name__=="__main__":unittest.main()
