"""Regression checks for constrained AI matchup factors and alternate thresholds."""
import unittest

from research_matchup_ai import _context, _factor_evidence, _new_prop, add_availability_contingencies
from research_props import _touchdown_profile, strong_td_form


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
        self.assertIsNotNone(_new_prop(self.row, "rey", "O", 65.5))
        for line in (20.5, 62.5, 90.5, 61, True, float("nan"), 10**1000, "60.5"):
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
                   "implications": "Passing may be affected", "sources": [{"title": "Open-Meteo hourly kickoff weather forecast", "url": "https://example.com/weather"}, {"title": "Open-Meteo venue city geocoding", "url": "https://example.com/geocoding"}]}
        facts = _context({}, ("Away", "Home"), {}, weather)
        self.assertEqual(facts["W"]["source"], "https://example.com/weather")
        self.assertIsNone(_factor_evidence(["W"], self.row, "rey", "Over", facts))
        self.assertIn("risk factor", _factor_evidence(["W"], self.row, "rey", "Under", facts)[0])
        self.assertIsNone(_factor_evidence(["W"], self.row, "td", "Over", facts))
        self.assertNotIn("W", _context({}, ("Away", "Home"), {}, {**weather, "exposure": "retractable_unknown"}))
        self.assertNotIn("W", _context({}, ("Away", "Home"), {}, {**weather, "sources": []}))

    def test_prior_matchup_evidence_is_specific_and_not_cherry_picked(self):
        row = {**self.row, "opponent": "Home", "prior_matchup": [
            {"stats": {"receivingYards": 82, "receivingTouchdowns": 1}}
        ]}
        evidence = _factor_evidence(["M"], row, "rey", "Over", {}, 62.5)
        self.assertIn("Prior sourced game(s) vs Home: 82 receiving yards", evidence[0])
        self.assertEqual(evidence[1], [self.row["source"]])
        self.assertIsNone(_factor_evidence(["M"], row, "rey", "Under", {}, 62.5))
        self.assertIsNotNone(_factor_evidence(["M"], row, "td", "Over", {}))
        row["prior_matchup"].append({"stats": {"receivingYards": 22, "receivingTouchdowns": 0}})
        self.assertIsNone(_factor_evidence(["M"], row, "rey", "Over", {}, 62.5))
        self.assertIsNone(_factor_evidence(["M"], row, "td", "Over", {}))

    def test_generic_tackle_counts_do_not_create_rushing_or_receiving_context(self):
        research = {"sources": [{"title": "ESPN statistics — Home", "url": "https://example.com/team"}],
                    "team_statistics": {"Home": {"categories": {"defensive": [
                        {"name": "tacklesForLoss", "value": "55"}, {"name": "sacks", "value": "37"},
                    ]}}}}
        facts = _context(research, ("Away", "Home"), {}, {})
        self.assertEqual(len(facts), 1)
        code = next(iter(facts))
        self.assertIsNone(_factor_evidence([code], self.row, "td", "Over", facts))
        self.assertIsNone(_factor_evidence([code], self.row, "rey", "Over", facts))

    def test_workload_and_game_script_are_direction_checked(self):
        facts = _context({}, ("Away", "Home"), {"projected_away_points": 20, "projected_home_points": 28}, {})
        self.assertIsNotNone(_factor_evidence(["U", "G"], self.row, "rey", "Over", facts))
        self.assertIsNone(_factor_evidence(["U"], self.row, "rey", "Under", facts))
        self.assertIsNone(_factor_evidence(["G"], self.row, "rey", "Under", facts))
        self.assertIsNone(_factor_evidence(["S"], self.row, "rey", "Over", facts))
        self.assertIsNone(_factor_evidence(["S"], {**self.row, "td": {**self.row["td"], "season_total": 0}}, "td", "Over", facts))
        self.assertIsNone(_factor_evidence(["U", "made-up"], self.row, "rey", "Over", facts))

    def test_explicit_scoring_zone_usage_only_when_sourced(self):
        usage = {"games_available": 10, "season": {"receivingTouchdowns": 4, "receivingTargets": 70, "redZoneTargets": 12},
                 "recent": [{"stats": {"receivingTouchdowns": 1, "receivingTargets": 8, "redZoneTargets": 2}} for _ in range(3)]}
        profile = _touchdown_profile(usage, "WR")
        self.assertEqual(profile["scoring_opportunities"], {"redZoneTargets": [1.2, 2.0]})
        row = {**self.row, "td": profile}
        self.assertIn("redZoneTargets 1.2 season / 2 recent", _factor_evidence(["Z"], row, "td", "Over", {})[0])
        self.assertIsNone(_factor_evidence(["Z"], row, "rey", "Over", {}))
        usage["recent"][0]["stats"].pop("redZoneTargets")
        profile = _touchdown_profile(usage, "WR")
        self.assertEqual(profile["scoring_opportunities"], {})
        self.assertIsNone(_factor_evidence(["Z"], {**self.row, "td": profile}, "td", "Over", {}))

    def test_weak_td_reserve_is_not_forced(self):
        subject = {**self.row, "availability": "Questionable"}
        reserve = {**self.row, "player": "Reserve Receiver", "availability": "No designation found; not confirmed active"}
        scorer = {"player": subject["player"], "team": subject["team"], "availability": "Questionable",
                  "market_key": "player_anytime_td", "risk_factors": ""}
        low_form = {"player": reserve["player"], "team": reserve["team"], "availability": "No injury designation found",
                    "market_key": "player_anytime_td", "scoring_evidence": {"season_total": 2, "season_rate": .2, "recent_games_scored": 0}}
        self.assertFalse(strong_td_form(low_form["scoring_evidence"]))
        impacts = add_availability_contingencies([], [scorer], [subject, reserve], [low_form], lambda p: True, {})
        self.assertIsNone(scorer["availability_contingency"]["reserve"])
        self.assertIn("No eligible unused", impacts[0]["affected_player"])

class ContractIncentiveFactorTests(unittest.TestCase):
    def test_compact_ai_factor_is_specific_to_eligible_player_market_and_line(self):
        from contract_incentives import aligned
        from research_matchup_ai import _context, _factor_evidence
        team="Team A"
        report={"team":team,"player":"Example Runner","remaining":50,"metric":"rushing yards",
                "market":"player_rush_yds","eligible":True,"published":"2026-12-31T17:00:00+00:00",
                "url":"https://example.com/report"}
        facts=_context({"contract_incentive_context":{"reports":[report]}},(team,"Team B"),{}, {})
        code=next(k for k,v in facts.items() if v["kind"]=="incentive")
        row={"team":team,"player":"Example Runner"}
        explanation, sources = _factor_evidence([code],row,"ry","Over",facts,49.5)
        self.assertIn("50 rushing yards",explanation)
        self.assertIn("https://example.com/report",sources)
        self.assertIsNone(_factor_evidence([code],row,"ry","Under",facts,49.5))
        self.assertIsNone(_factor_evidence([code],row,"ry","Over",facts,50.5))
        self.assertIsNone(_factor_evidence([code],row,"rey","Over",facts,49.5))
        self.assertIsNone(_factor_evidence([code],{**row,"player":"Different Runner"},"ry","Over",facts,49.5))
        self.assertFalse(_context({"contract_incentive_context":{"reports":[{**report,"eligible":False}]}},(team,"Team B"),{}, {}))
