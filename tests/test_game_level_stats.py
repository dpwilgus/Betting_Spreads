import unittest

from game_level_stats import build_statistical_game_analysis


class StatisticalGameAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.game = {"Away Team": "Away Team", "Home Team": "Home Team"}
        self.research = {
            "team_statistics": {
                "Away Team": {"categories": {
                    "general": [{"name": "gamesPlayed", "value": "10"}],
                    "scoring": [{"name": "pointsPerGame", "value": "24.0"}],
                    "defensive": [{"name": "pointsAllowed", "value": "225"}],
                }},
                "Home Team": {"categories": {
                    "general": [{"name": "gamesPlayed", "value": "10"}],
                    "scoring": [{"name": "pointsPerGame", "value": "21.0"}],
                    "defensive": [{"name": "pointsAllowed", "value": "250"}],
                }},
            },
            "team_recent_results": {
                "Away Team": [
                    {"team_score": 26, "opponent_score": 23} for _ in range(5)
                ],
                "Home Team": [
                    {"team_score": 19, "opponent_score": 24} for _ in range(5)
                ],
            },
            "team_ats_records": {
                "Away Team": [
                    {"label": "Overall ATS", "record": "7-3-0"},
                    {"label": "Last 5 ATS", "record": "4-1-0"},
                ],
                "Home Team": [
                    {"label": "Overall ATS", "record": "5-5-0"},
                    {"label": "Last 5 ATS", "record": "2-3-0"},
                ],
            },
            "verified_sportsbook_game_markets": [
                {
                    "market_key": "spreads", "player": "Away Team",
                    "point": 3.5, "line": "Away Team +3.5", "price": "-110",
                    "sportsbook": "DraftKings",
                },
                {
                    "market_key": "totals", "player": "Game Total",
                    "side": "Over", "point": 45.5, "price": "-110",
                    "sportsbook": "DraftKings",
                },
            ],
        }

    def test_projection_uses_season_and_last_five_form(self):
        result = build_statistical_game_analysis(self.game, self.research)
        self.assertIsNotNone(result["projected_away_points"])
        self.assertIsNotNone(result["projected_home_points"])
        self.assertAlmostEqual(
            result["projected_away_points"],
            round((0.6 * 24 + 0.4 * 26 + 0.6 * 25 + 0.4 * 24) / 2, 1),
        )
        self.assertTrue(result["teams"][0]["ats_season"].startswith("7-3-0"))
        self.assertTrue(result["teams"][0]["ats_last5"].startswith("4-1-0"))
        self.assertIn("vs", result["teams"][0]["last5_results"])

    def test_projection_discloses_one_component_fallback(self):
        self.research["team_recent_results"] = {}
        for stats in self.research["team_statistics"].values():
            del stats["categories"]["defensive"]
        result = build_statistical_game_analysis(self.game, self.research)
        self.assertEqual(result["projected_away_points"], 24)
        self.assertEqual(result["projected_home_points"], 21)
        self.assertIn("Away Team: offense only", result["methodology"])
        self.assertIn("Home Team: offense only", result["methodology"])

    def test_spread_and_total_recommendations_use_verified_market_quotes(self):
        result = build_statistical_game_analysis(self.game, self.research)
        self.assertIn("DraftKings", result["spread_market"])
        self.assertIn("DraftKings", result["total_market"])
        self.assertIn("model edge", result["spread_recommendation"])
        self.assertIsNotNone(result["total_edge_points"])

    def test_missing_market_quotes_never_creates_a_bet(self):
        self.research["verified_sportsbook_game_markets"] = []
        result = build_statistical_game_analysis(self.game, self.research)
        self.assertIn("No statistical spread recommendation", result["spread_recommendation"])
        self.assertIn("No statistical total recommendation", result["total_recommendation"])

    def test_points_allowed_total_is_always_divided_by_games(self):
        stats = self.research["team_statistics"]["Home Team"]
        stats["categories"]["general"][0]["value"] = "2"
        stats["categories"]["defensive"][0]["value"] = "17"
        result = build_statistical_game_analysis(self.game, self.research)
        self.assertEqual(result["teams"][1]["season_points_allowed_per_game"], 8.5)

    def test_split_ats_rows_are_not_mislabeled_as_season_record(self):
        self.research["team_ats_records"]["Away Team"] = [
            {"label": "Last 5 ATS", "record": "3-2-0"},
            {"label": "Home ATS", "record": "4-1-0"},
        ]
        result = build_statistical_game_analysis(self.game, self.research)
        self.assertEqual(result["teams"][0]["ats_season"], "Unavailable")
        self.assertTrue(result["teams"][0]["ats_last5"].startswith("3-2-0"))

    def test_recommendations_never_use_the_opposite_unquoted_side(self):
        self.research["verified_sportsbook_game_markets"] = [
            {"market_key": "spreads", "player": "Away Team", "point": 3.5,
             "line": "Away Team +3.5", "price": "-110", "sportsbook": "DraftKings"},
            {"market_key": "totals", "player": "Game Total", "side": "Over",
             "point": 90.5, "price": "-110", "sportsbook": "DraftKings"},
        ]
        # Force the projection to favor the Home Team and a low total. Only
        # Away +3.5 and Over 90.5 are quoted, so neither opposite side is bettable.
        self.research["team_statistics"]["Away Team"]["categories"]["scoring"][0]["value"] = "5"
        self.research["team_statistics"]["Home Team"]["categories"]["scoring"][0]["value"] = "40"
        self.research["team_recent_results"]["Away Team"] = [
            {"team_score": 5, "opponent_score": 30} for _ in range(5)
        ]
        self.research["team_recent_results"]["Home Team"] = [
            {"team_score": 40, "opponent_score": 10} for _ in range(5)
        ]
        result = build_statistical_game_analysis(self.game, self.research)
        self.assertIn("No spread edge", result["spread_recommendation"])
        self.assertIn("No total edge", result["total_recommendation"])
        self.assertNotIn("Under ", result["total_recommendation"])
        self.assertNotIn("Home Team to cover", result["spread_recommendation"])

    def test_only_one_actionable_game_level_recommendation_is_returned(self):
        self.research["verified_sportsbook_game_markets"] = [
            {"market_key": "spreads", "player": "Away Team", "point": 25.0,
             "line": "Away Team +25", "price": "-110", "sportsbook": "DraftKings"},
            {"market_key": "totals", "player": "Game Total", "side": "Over",
             "point": 10.5, "price": "-110", "sportsbook": "DraftKings"},
        ]
        result = build_statistical_game_analysis(self.game, self.research)
        actionable = [
            result["spread_recommendation"], result["total_recommendation"]
        ]
        self.assertEqual(sum("model edge" in item for item in actionable), 1)
        self.assertEqual(sum("Comparison only" in item for item in actionable), 1)

    def test_ats_display_distinguishes_no_games_from_pushes_only(self):
        from game_level_stats import _ats_display

        self.assertIn("no games recorded", _ats_display("0-0-0"))
        self.assertIn("pushes only", _ats_display("0-0-2"))

    def test_statistical_section_is_explicitly_non_ai(self):
        result = build_statistical_game_analysis(self.game, self.research)
        self.assertIn("No AI-generated game-level analysis", result["methodology"])


if __name__ == "__main__":
    unittest.main()
