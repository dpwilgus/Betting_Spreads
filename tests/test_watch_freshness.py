import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from openpyxl import Workbook
import market_value as value

NOW=datetime(2026,12,31,18,tzinfo=timezone.utc)
GAME={"sport":"nfl","event_id":"101","event_start_utc":(NOW+timedelta(days=1)).isoformat(),
      "Away Team":"Away","Home Team":"Home"}

def fixture():
    logs=[]
    for i,(carry,yd,td) in enumerate(((14,75,1),(9,50,1),(7,46,0),(2,9,0),(1,2,0))):
        logs.append({"date":(NOW-timedelta(days=4+7*i)).isoformat(),"stats":{"rushingAttempts":carry,"rushingYards":yd,"rushingTouchdowns":td,"receivingTouchdowns":0}})
    usage={"emergingrunner":{"games_available":10,"season":{"rushingAttempts":45,"rushingYards":240,"rushingTouchdowns":2,"receivingTouchdowns":0},"recent":logs}}
    quote={"player":"Emerging Runner","market_key":"player_rush_yds","side":"over","point":40.5,
           "sportsbook":"Book","price":150,"retrieved_at":(NOW-timedelta(minutes=2)).isoformat(),
           "market_updated_at":(NOW-timedelta(minutes=3)).isoformat(),"source_url":"https://example.com/quote"}
    research={"rosters":{"Away":["Emerging Runner"]},
              "selected_player_candidates":{"Away":[{"name":"Emerging Runner","position":"RB"}]},
              "sources":[{"title":"ESPN player game log — Emerging Runner","url":"https://example.com/log"}],
              "odds_api_enabled":True,"verified_player_prop_markets":[quote]}
    return research,usage,quote

class WatchFreshnessTests(unittest.TestCase):
    def row(self,research,usage):
        return next(r for r in value.build_watchlist(GAME,research,usage,[],NOW) if r["market"]=="player_rush_yds")

    def test_missing_market_update_time_is_not_live(self):
        research,usage,quote=fixture()
        fresh=self.row(research,usage)
        self.assertEqual(fresh["basis"],"Current independent line")
        self.assertAlmostEqual(fresh["break_even"],0.4)
        quote.pop("market_updated_at")
        old=self.row(research,usage)
        self.assertEqual(old["basis"],"Saved same-event line (not current)")
        self.assertIsNone(old["break_even"])
        self.assertEqual(old["price"],"Not verified in this run")

    def test_freshness_revalidated_without_mutating_saved_rows(self):
        research,usage,_=fixture()
        original=self.row(research,usage)
        fresh=value.refresh_watchlist([original],NOW)[0]
        self.assertEqual(fresh,original)
        for clock in (NOW+timedelta(minutes=16), NOW-timedelta(minutes=3)):
            old=value.refresh_watchlist([original],clock)[0]
            self.assertEqual(old["basis"],"Saved same-event line (not current)")
            self.assertEqual(old["price"],"Not verified in this run")
            self.assertIsNone(old["break_even"])
            self.assertIsNone(old["comparison"])
            self.assertEqual(old["hits"],original["hits"])
        self.assertEqual(original["basis"],"Current independent line")
        old=dict(original);old.pop("observed_at");old.pop("market_updated_at")
        self.assertEqual(value.refresh_watchlist([old],NOW)[0]["basis"],"Saved same-event line (not current)")
        # Revalidation also checks the market timestamp, even with a fresh retrieval.
        expired={**original,"market_updated_at":(NOW-timedelta(hours=2)).isoformat()}
        self.assertIsNone(value.refresh_watchlist([expired],NOW)[0]["break_even"])

    def test_workbook_revalidates_stale_prices_in_both_views(self):
        research,usage,_=fixture()
        row=self.row(research,usage)
        workbook=Workbook()
        analysis={"role_value_watch":[row]}
        with patch.object(value,"datetime",wraps=datetime) as clock:
            clock.now.return_value=NOW+timedelta(minutes=20)
            value.write_matchup_watch(workbook.active,1,analysis,10)
            value.add_sheet(workbook,[GAME],[analysis])
        self.assertIn("Not verified in this run",workbook.active["A2"].value)
        sheet=workbook["Role & Value Watch"]
        self.assertEqual(sheet["E4"].value,"Saved same-event line (not current)")
        self.assertEqual(sheet["I4"].value,"Not verified in this run")
        self.assertIsNone(sheet["J4"].value)
        self.assertIsNone(sheet["K4"].value)

if __name__=="__main__":unittest.main()
