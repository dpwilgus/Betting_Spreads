import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from openpyxl import Workbook
from rebuild_shortlist import rebuild_shortlist


class ShortlistSaveTests(unittest.TestCase):
    def test_output_temporary_cannot_overwrite_source(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "result.tmp.xlsx"
            output = Path(tmp) / "result.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Weekly Matchups"
            sheet.cell(4, 1, "Game Date (ET)")
            for column, name in enumerate(("Away Team", "Home Team", "Betting Line", "Game Status"), 2):
                sheet.cell(4, column, name)
            sheet.append(["future", "Away", "Home", "", "Scheduled"])
            game = workbook.create_sheet("Matchup")
            game["A1"] = "Away at Home — Research"
            game["A3"] = "RESEARCH_ONLY"
            workbook.save(source)
            before = source.read_bytes()
            with patch("rebuild_shortlist.game_is_no_longer_pregame", return_value=False):
                rebuild_shortlist(source, output)
            self.assertEqual(source.read_bytes(), before)
            self.assertTrue(output.exists())
