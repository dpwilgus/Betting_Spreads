import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook,load_workbook
import main
from slate_accumulation import Slate,META,_read_meta,scope_for
from nhl_workbook import write_workbook as nhl_write
from tests.test_nhl_experimental import game as hockey_game,research as hockey_research
import nhl_analysis

NOW=datetime.now(timezone.utc)
def game(i,sport="nfl",start=None):
    t=start or NOW+timedelta(days=2,hours=i)
    return {"sport":sport,"event_id":str(i),"Away Team":f"Away {i}","Home Team":f"Home {i}",
            "Game Date (ET)":t.astimezone(main.ET).strftime("%a %b %d, %Y %I:%M %p ET"),
            "event_start_utc":t.isoformat(),"Game Status":"Scheduled","scoreboard_state":"pre","Betting Line":"Unavailable"}

def picks(label,prob):
    return {"picks":[{"rank":1,"market_type":"Player Prop","player_or_team":label,"bet_description":"Over 50.5 receiving yards",
                      "market_line":"Over 50.5 (-110) — Book","market_quote_verified":True,
                      "market_source":"https://example.com/quote","play_threshold":"Over 50.5",
                      "estimated_hit_probability":prob,"confidence":6,"data_quality":"Moderate"}],
            "summary":label,"touchdown_scorers":[]}

class FootballAccumulationTests(unittest.TestCase):
    def check_sport(self,sport,period):
        with tempfile.TemporaryDirectory() as tmp,patch.object(main,"application_directory",return_value=Path(tmp)):
            a,b,c=[game(i,sport) for i in (1,2,3)]
            path=main.write_workbook([a,b],[picks("Original A",55),picks("Original B",65)],2026,period)
            wb=load_workbook(path)
            preserved=wb["Away 2 @ Home 2"]["A1"].value
            wb["Away 2 @ Home 2"]["Z99"]="Manual note to preserve"
            wb.save(path);wb.close()
            main.write_workbook([c,a],[picks("New C",90),picks("Regenerated A",80)],2026,period)
            wb=load_workbook(path)
            self.assertEqual(len(_read_meta(wb)["entries"]),3)
            self.assertEqual(wb["Away 2 @ Home 2"]["A1"].value,preserved)
            self.assertEqual(wb["Away 2 @ Home 2"]["Z99"].value,"Manual note to preserve")
            self.assertEqual(wb["Weekly Matchups"].max_row,7)
            self.assertEqual([wb["Best Overall Bets"].cell(i,5).value for i in (5,6,7)],
                             ["New C","Regenerated A","Original B"])
            self.assertIn("earlier slate capture",wb["Best Overall Bets"]["M7"].value)
            self.assertEqual(wb[META].sheet_state,"veryHidden")
            self.assertFalse(any("Original A" in str(cell.value) for row in wb["Away 1 @ Home 1"] for cell in row))
            wb.close()
            # A failed rerun of a previously successful matchup cannot erase it.
            main.write_workbook([a],[{"ai_provider":"Unavailable","summary":"Failed"}],2026,period)
            wb=load_workbook(path)
            self.assertEqual(wb["Best Overall Bets"]["E6"].value,"Regenerated A")
            wb.close()
            next_period=period+1 if isinstance(period,int) else "2027-01-03"
            main.write_workbook([a],[picks("New slate",60)],2026,next_period)
            wb=load_workbook(path)
            self.assertEqual(len(_read_meta(wb)["entries"]),1)
            self.assertNotIn("Away 2 @ Home 2",wb.sheetnames)
            wb.close()

    def test_nfl_same_week_merge_replace_rerank_and_new_week(self):
        self.check_sport("nfl",17)

    def test_college_same_date_merge_replace_rerank_and_new_day(self):
        self.check_sport("college","2027-01-02")

    def test_started_game_kept_but_not_on_current_shortlist(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(main,"application_directory",return_value=Path(tmp)):
            a,b=game(1),game(2)
            path=main.write_workbook([a],[picks("Already started",99)],2026,17)
            wb=load_workbook(path);data=_read_meta(wb)
            from slate_accumulation import _write_meta
            data["entries"][0]["game"]["event_start_utc"]=(NOW-timedelta(hours=1)).isoformat()
            _write_meta(wb,data["scope"],data["entries"]);wb.save(path);wb.close()
            main.write_workbook([b],[picks("Upcoming",50)],2026,17)
            wb=load_workbook(path)
            self.assertIn("Away 1 @ Home 1",wb.sheetnames)
            self.assertEqual(wb["Best Overall Bets"]["E5"].value,"Upcoming")
            self.assertIsNone(wb["Best Overall Bets"]["E6"].value)
            wb.close()

    def test_legacy_same_slate_retains_tabs_and_discloses_unavailable_raw_input(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(main,"application_directory",return_value=Path(tmp)):
            a,b=game(1),game(2)
            path=main.write_workbook([a],[picks("Legacy",99)],2026,17)
            wb=load_workbook(path);del wb[META];wb.save(path);wb.close()
            main.write_workbook([b],[picks("New",70)],2026,17)
            wb=load_workbook(path)
            self.assertIn("Away 1 @ Home 1",wb.sheetnames)
            self.assertIn("Legacy Best Overall Bets",wb.sheetnames)
            self.assertIn("original ranking inputs are unavailable",wb["Best Overall Bets"]["A2"].value)
            self.assertEqual(wb["Weekly Matchups"].max_row,6)
            wb.close()

class HockeyAccumulationTests(unittest.TestCase):
    def test_same_day_replace_and_combined_shortlist(self):
        g1=hockey_game();g2={**g1,"event_id":"2026020888","away_code":"FOX","home_code":"CAT","Away Team":"Example Foxes","Home Team":"Example Cats"}
        r1=hockey_research();r2=hockey_research()
        for i,p in enumerate(r2["players"]):p["team"]=g2["Away Team"] if i<5 else g2["Home Team"]
        r2["form"]={}
        a1=nhl_analysis.analyze(g1,r1,[],ai=False);a2=nhl_analysis.analyze(g2,r2,[],ai=False)
        for p in a2["picks"]:p["rank_score"]=.99
        day=g1["Game Date (ET)"][:15]
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"NHL_Matchups.xlsx"
            nhl_write(path,[(g1,r1,a1,[],"disabled")],[],day,"Independent research")
            wb=load_workbook(path);wb["HAW at BEA"]["Z99"]="Preserve";wb.save(path);wb.close()
            nhl_write(path,[(g2,r2,a2,[],"disabled")],[],day,"Free AI")
            wb=load_workbook(path)
            self.assertEqual(wb["Daily Matchups"].max_row,4)
            self.assertEqual(wb["HAW at BEA"]["Z99"].value,"Preserve")
            self.assertIn("Foxes",wb["Best Overall Bets"]["A4"].value)
            self.assertEqual(len(_read_meta(wb)["entries"]),2)
            wb.close()
            nhl_write(path,[(g1,r1,a1,[],"disabled")],[],day,"Independent research")
            wb=load_workbook(path)
            self.assertEqual(len(_read_meta(wb)["entries"]),2)
            self.assertIsNone(wb["HAW at BEA"]["Z99"].value)
            wb.close()

class StorageSafetyTests(unittest.TestCase):
    def test_corrupt_snapshot_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.xlsx"
            scope=scope_for("nfl",2026,17,"free")
            state=Slate(path,scope);state.workbook.create_sheet("Summary")
            state.merge([{"game":game(1),"payload":{"analysis":{}}}])
            state.render_new(lambda w,e,u:w.create_sheet("Match"))
            state.save()
            wb=load_workbook(path);wb[META]["A2"]="wrong";wb.save(path);wb.close()
            original=path.read_bytes()
            with self.assertRaises(ValueError):Slate(path,scope)
            self.assertEqual(path.read_bytes(),original)

if __name__=="__main__":unittest.main()
