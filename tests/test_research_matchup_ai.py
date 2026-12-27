"""Regression checks for constrained AI matchup factors and alternate thresholds."""
import unittest

from research_matchup_ai import _context, _factor_evidence, _new_prop


class ResearchMatchupEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.row = {"player": "Example Receiver", "team": "Away", "position": "WR",
                    "games": 12, "source": "https://example.com/player", "reason": "Core candidate",
                    "markets": {"player_reception_yds": (60., [70., 73., 76.]),
                                "player_receptions": (5., [6., 7., 8.])},
                    "workload": {"receivingTargets": (7., [9., 10., 11.])},
                    "td": {"season_total": 4, "season_opportunities": 7., "recent_opportunities": 10.,
                           "scoring_categories": ["receivingTouchdowns"]}}

    def test_alternate_threshold_requires_halfpoint_near_baseline_and_no_easier_line(self):
        self.assertIsNotNone(_new_prop(self.row, "rey", "O", 62.5))
        for line in (20.5, 59.5, 90.5, 61, True, float("nan"), 10**1000, "60.5"):
            with self.subTest(line=str(line)[:50]):
                self.assertIsNone(_new_prop(self.row, "rey", "O", line))
        self.assertIsNone(_new_prop(self.row, "rec", "U", 5.5))
        self.assertIsNone(_new_prop(self.row, "py", "O", 60.5))

    def test_injury_must_have_source_and_relevant_teammate_or_opponent(self):
        research = {"injury_statuses": [{"team": "Away", "player": "Other Receiver", "position": "WR", "status": "Out"},
                                       {"team": "Away", "player": "Other QB", "position": "QB", "status": "Out"},
                                       {"team": "Home", "player": "Other Corner", "position": "CB", "status": "Questionable"}],
                    "sources": [{"title": "ESPN Core API player injuries — Away", "url": "https://example.com/injuries"}]}
        facts = _context(research, ("Away", "Home"), {}, {})
        self.assertEqual(len(facts), 2)
        good = next(k for k, f in facts.items() if f["player"] == "Other Receiver")
        wrong = next(k for k, f in facts.items() if f["player"] == "Other QB")
        self.assertIn("conditional", _factor_evidence([good], self.row, "rey", "Over", facts)[0])
        self.assertIsNone(_factor_evidence([wrong], self.row, "rey", "Over", facts))
        self.assertIsNone(_factor_evidence([good], {**self.row, "player": "Other Receiver"}, "rey", "Over", facts))

    def test_outdoor_weather_is_risk_not_unconditional_positive_prediction(self):
        weather = {"status": "forecast", "exposure": "outdoor", "adverse": True, "conditions": "High wind",
                   "implications": "Passing may be affected", "sources": [{"url": "https://example.com/weather"}]}
        facts = _context({}, ("Away", "Home"), {}, weather)
        self.assertIsNone(_factor_evidence(["W"], self.row, "rey", "Over", facts))
        self.assertIn("risk factor", _factor_evidence(["W"], self.row, "rey", "Under", facts)[0])
        self.assertIsNone(_factor_evidence(["W"], self.row, "td", "Over", facts))
        self.assertNotIn("W", _context({}, ("Away", "Home"), {}, {**weather, "exposure": "retractable_unknown"}))
        self.assertNotIn("W", _context({}, ("Away", "Home"), {}, {**weather, "sources": []}))

    def test_workload_and_game_script_are_direction_checked(self):
        facts = _context({}, ("Away", "Home"), {"projected_away_points": 20, "projected_home_points": 28}, {})
        self.assertIsNotNone(_factor_evidence(["U", "G"], self.row, "rey", "Over", facts))
        self.assertIsNone(_factor_evidence(["U"], self.row, "rey", "Under", facts))
        self.assertIsNone(_factor_evidence(["G"], self.row, "rey", "Under", facts))
        self.assertIsNone(_factor_evidence(["S"], self.row, "rey", "Over", facts))
        self.assertIsNone(_factor_evidence(["S"], {**self.row, "td": {**self.row["td"], "season_total": 0}}, "td", "Over", facts))
        self.assertIsNone(_factor_evidence(["U", "made-up"], self.row, "rey", "Over", facts))
