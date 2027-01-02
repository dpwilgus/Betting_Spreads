import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch
from openpyxl import load_workbook

import main
from slate_accumulation import META,_read_meta

def game(i,sport):
    start=datetime.now(timezone.utc)+timedelta(days=2,hours=i)
    return {"sport":sport,"event_id":str(i),"Away Team":f"Away {i}","Home Team":f"Home {i}",
            "Game Date (ET)":start.astimezone(main.ET).strftime("%a %b %d, %Y %I:%M %p ET"),
            "event_start_utc":start.isoformat(),"Game Status":"Scheduled","Betting Line":"Unavailable",
            "independent_context_enabled":sport=="nfl"}

def analysis(label,confidence):
    return {"summary":label,"picks":[{"rank":1,"market_type":"Player Prop","player_or_team":label,
             "bet_description":"Over 40.5 receiving yards","market_line":"Over 40.5 (-110)",
             "play_threshold":"Over 40.5","estimated_hit_probability":70,"confidence":confidence}],
            "touchdown_scorers":[]}

class PaidSlateTests(unittest.TestCase):
    def check(self,sport,period):
        with tempfile.TemporaryDirectory() as tmp,patch.object(main,"application_directory",return_value=Path(tmp)):
            a,b,c=[game(i,sport) for i in (1,2,3)]
            path=main.write_workbook([a,b],[analysis("Original A",5),analysis("Original B",6)],2026,period)
            main.write_workbook([c,a],[analysis("New C",10),analysis("Revised A",8)],2026,period)
            wb=load_workbook(path)
            self.assertEqual(len(_read_meta(wb)["entries"]),3)
            self.assertEqual(wb["Weekly Matchups"].max_row,7)
            self.assertEqual([wb["Best Overall Bets"].cell(i,3).value for i in (3,4,5)],
                             ["New C","Revised A","Original B"])
            self.assertIn("earlier slate capture",wb["Best Overall Bets"]["E5"].value)
            self.assertEqual(wb[META].sheet_state,"veryHidden")
            wb.close()
            main.write_workbook([a],[{"analysis_failed":True}],2026,period)
            wb=load_workbook(path);self.assertEqual(wb["Best Overall Bets"]["C4"].value,"Revised A");wb.close()
    def test_paid_nfl(self):self.check("nfl",17)
    def test_paid_college(self):self.check("college","2027-01-02")
