import unittest

from ai_analysis import ANALYSIS_SCHEMA, _filter_free_tier_game_picks


class FreeTierScopeTests(unittest.TestCase):
    def test_schema_contains_only_compact_sections(self):
        properties = ANALYSIS_SCHEMA["properties"]
        self.assertNotIn("sneaky_props", properties)
        self.assertNotIn("underdog_analysis", properties)
        self.assertEqual(properties["picks"]["minItems"], 5)
        self.assertEqual(properties["picks"]["maxItems"], 5)
        self.assertEqual(properties["touchdown_scorers"]["minItems"], 3)
        self.assertEqual(properties["touchdown_scorers"]["maxItems"], 3)
        self.assertEqual(properties["injury_impact"]["maxItems"], 5)
        self.assertEqual(properties["data_gaps"]["maxItems"], 4)

    def test_only_one_full_game_recommendation_survives(self):
        data = {"picks": [
            {"market_type": "Player Prop", "bet_description": "Over 72.5 receiving yards"},
            {"market_type": "Game Prop", "bet_description": "Full game under 44.5 points"},
            {"market_type": "Game Prop", "bet_description": "Home team moneyline"},
        ]}
        gaps = _filter_free_tier_game_picks(data)
        self.assertEqual(len(data["picks"]), 2)
        self.assertIn("Full game under 44.5", data["picks"][1]["bet_description"])
        self.assertEqual(len(gaps), 1)
        self.assertIn("allows one full-game recommendation", gaps[0])

    def test_first_half_and_first_quarter_game_recommendations_are_removed(self):
        for description in (
            "Away team 1H -2.5 spread",
            "First quarter under 10.5 points",
            "First-half total under 20.5",
        ):
            data = {"picks": [{"market_type": "Game Prop", "bet_description": description}]}
            gaps = _filter_free_tier_game_picks(data)
            self.assertEqual(data["picks"], [])
            self.assertEqual(len(gaps), 1)

    def test_player_props_are_not_limited_by_game_market_filter(self):
        data = {"picks": [
            {"market_type": "Player Prop", "bet_description": "Over 5.5 receptions"}
            for _ in range(5)
        ]}
        self.assertEqual(_filter_free_tier_game_picks(data), [])
        self.assertEqual(len(data["picks"]), 5)


if __name__ == "__main__":
    unittest.main()
