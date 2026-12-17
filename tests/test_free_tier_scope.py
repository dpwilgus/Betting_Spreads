import unittest

from ai_analysis import (
    ANALYSIS_SCHEMA,
    _filter_free_tier_game_picks,
    _filter_partial_period_game_picks,
    _merge_provider_analyses,
    _prioritize_data_gaps,
    _separate_unverified_player_props,
    _verify_touchdown_scorers,
    _validate_analysis,
)


class FreeTierScopeTests(unittest.TestCase):
    def test_schema_contains_only_compact_sections(self):
        properties = ANALYSIS_SCHEMA["properties"]
        self.assertNotIn("sneaky_props", properties)
        self.assertNotIn("underdog_analysis", properties)
        self.assertEqual(properties["picks"]["minItems"], 0)
        self.assertEqual(properties["picks"]["maxItems"], 5)
        self.assertEqual(properties["picks"]["items"]["properties"]["market_type"]["enum"], ["Player Prop"])
        self.assertEqual(properties["touchdown_scorers"]["minItems"], 0)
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


    def test_period_identifiers_are_removed_before_quote_normalization(self):
        for field, value in (
            ("bet_description", "H1 Texans +3.5 spread"),
            ("bet_description", "Q1 under 10.5 points"),
            ("market_line", "1H Over 44.5"),
            ("market_line", "Q1 -3.5"),
            ("play_threshold", "First-half total under 20.5"),
            ("bet_description", "2H away team -2.5"),
            ("bet_description", "H2 over 20.5"),
        ):
            pick = {
                "market_type": "Game Prop",
                "bet_description": "Over 44.5 total points",
                "play_threshold": "Over 44.5",
                "market_line": "Over 44.5 (-110) — DraftKings",
            }
            pick[field] = value
            data = {"picks": [pick]}
            gaps = _filter_partial_period_game_picks(data)
            self.assertEqual(data["picks"], [], msg=f"period leak: {field}={value}")
            self.assertEqual(len(gaps), 1)

    def test_unmarked_full_game_recommendation_is_preserved(self):
        data = {"picks": [{
            "market_type": "Game Prop",
            "bet_description": "Full game under 44.5 points",
            "market_line": "Under 44.5 (-110) — DraftKings",
        }]}
        self.assertEqual(_filter_partial_period_game_picks(data), [])
        self.assertEqual(len(data["picks"]), 1)

    def test_validator_requires_at_least_three_picks_when_exact_counts_requested(self):
        data = {
            "summary": "Summary", "game_script": "Script",
            "picks": [{
                "rank": rank, "market_type": "Player Prop",
                "player_or_team": f"Player {rank}",
                "bet_description": "Over 50.5 receiving yards",
                "market_line": "Not verified", "play_threshold": "50.5",
                "estimated_hit_probability": 55, "confidence": 6,
                "statistical_rationale": "Volume supports the line",
                "risk_factors": "Role uncertainty", "data_quality": "Limited",
            } for rank in range(1, 3)],
            "touchdown_scorers": [
                {"rank": 1, "player": "Scorer 1", "team": "Team",
                 "availability": "Active", "availability_evidence": "ESPN active roster",
                 "estimated_td_probability": 25, "confidence": 6},
                {"rank": 2, "player": "Scorer 2", "team": "Team",
                 "availability": "Active", "availability_evidence": "ESPN active roster",
                 "estimated_td_probability": 20, "confidence": 6},
                {"rank": 3, "player": "Scorer 3", "team": "Team",
                 "availability": "Active", "availability_evidence": "ESPN active roster",
                 "estimated_td_probability": 15, "confidence": 6},
            ],
            "injury_impact": [], "data_gaps": [],
        }
        with self.assertRaisesRegex(RuntimeError, "at least three"):
            _validate_analysis(data, require_exact_counts=True)
        data["picks"].append({
            "rank": 3, "market_type": "Player Prop",
            "player_or_team": "Player 3",
            "bet_description": "Over 50.5 receiving yards",
            "market_line": "Not verified", "play_threshold": "50.5",
            "estimated_hit_probability": 55, "confidence": 6,
            "statistical_rationale": "Volume supports the line",
            "risk_factors": "Role uncertainty", "data_quality": "Limited",
        })
        _validate_analysis(data, require_exact_counts=True)

    def test_validator_rejects_fewer_than_three_scorers_after_sanitization(self):
        picks = [{
            "rank": rank, "market_type": "Player Prop",
            "player_or_team": f"Player {rank}", "bet_description": "Over 50.5 receiving yards",
            "market_line": "Not verified", "play_threshold": "50.5",
            "estimated_hit_probability": 55, "confidence": 6,
            "statistical_rationale": "Volume supports the line",
            "risk_factors": "Role uncertainty", "data_quality": "Limited",
        } for rank in range(1, 6)]
        scorers = [{
            "rank": rank, "player": f"Scorer {rank}", "team": "Team",
            "availability": "Active", "availability_evidence": "ESPN active",
            "estimated_td_probability": 25 if rank < 3 else 101,
            "confidence": 6, "rationale": "Scoring role",
            "risk_factors": "Game script",
        } for rank in range(1, 4)]
        data = {
            "summary": "Summary", "game_script": "Script",
            "picks": picks, "touchdown_scorers": scorers,
            "injury_impact": [], "data_gaps": [],
        }
        with self.assertRaisesRegex(RuntimeError, "exactly three valid"):
            _validate_analysis(data, require_exact_counts=True)

    def test_ensemble_retains_five_scorer_candidates_for_post_merge_eligibility(self):
        def scorer(name, rank):
            return {
                "rank": rank, "player": name, "team": "Team",
                "estimated_td_probability": 20 + rank, "confidence": 7,
                "rationale": "Goal-line and red-zone role",
                "risk_factors": "Touchdown variance",
            }
        first = {"summary": "A", "game_script": "A", "picks": [],
                 "touchdown_scorers": [scorer("A", 1), scorer("B", 2), scorer("C", 3)],
                 "injury_impact": [], "data_gaps": []}
        second = {"summary": "B", "game_script": "B", "picks": [],
                  "touchdown_scorers": [scorer("B", 2), scorer("C", 3), scorer("D", 4)],
                  "injury_impact": [], "data_gaps": []}
        merged, _ = _merge_provider_analyses([(first, "gemini"), (second, "nvidia")], [])
        self.assertGreaterEqual(len(merged["touchdown_scorers"]), 4)
        self.assertIn("D", [item["player"] for item in merged["touchdown_scorers"]])

    def test_ensemble_data_gaps_are_deduplicated_and_capped_at_four(self):
        first = {"summary": "A", "game_script": "A", "picks": [],
                 "touchdown_scorers": [], "injury_impact": [],
                 "data_gaps": ["a", "b", "c", "d"]}
        second = {"summary": "B", "game_script": "B", "picks": [],
                  "touchdown_scorers": [], "injury_impact": [],
                  "data_gaps": ["d", "e", "f", "g"]}
        merged, _ = _merge_provider_analyses([(first, "gemini"), (second, "nvidia")], [])
        self.assertEqual(len(merged["data_gaps"]), 4)
        self.assertEqual(len(set(merged["data_gaps"])), 4)

    def test_all_final_data_gaps_are_prioritized_deduplicated_and_capped(self):
        gaps = [
            "Optional recap omitted",
            "A sportsbook market was removed as unverified",
            "Quality shortfall: only 4 of 5 picks survived",
            "Optional recap omitted",
            "Player injury status could not be confirmed",
            "One additional low-priority detail",
        ]
        result = _prioritize_data_gaps(gaps, 4)
        self.assertEqual(len(result), 4)
        self.assertEqual(len(set(result)), 4)
        self.assertTrue(result[0].startswith("Quality shortfall"))


    def test_unverified_player_props_are_removed_not_saved_as_model_only(self):
        data = {"picks": [{
            "market_type": "Player Prop",
            "player_or_team": "Example Receiver",
            "bet_description": "Over 60.5 receiving yards",
            "market_line": "Model threshold",
        }]}
        gaps = _separate_unverified_player_props(data, {"verified_player_prop_markets": []})
        self.assertEqual(data["picks"], [])
        self.assertEqual(data["model_only_picks"], [])
        self.assertTrue(any("no exact player" in gap for gap in gaps))

    def test_verified_player_prop_requires_exact_quote_and_attaches_source(self):
        quote = {
            "player": "Example Receiver", "market_key": "player_reception_yds",
            "market_type": "player", "side": "Over", "point": 60.5,
            "line": "Over 60.5", "price": "-110", "sportsbook": "DraftKings",
            "source_url": "https://the-odds-api.com/", "retrieved_at": "2026-11-29T12:00:00Z",
        }
        data = {"picks": [{
            "market_type": "Player Prop", "player_or_team": "Example Receiver",
            "bet_description": "Over 60.5 receiving yards",
            "play_threshold": "Over 60.5",
        }]}
        self.assertEqual(_separate_unverified_player_props(data, {"verified_player_prop_markets": [quote]}), [])
        self.assertEqual(len(data["picks"]), 1)
        self.assertIn("DraftKings", data["picks"][0]["market_line"])
        self.assertEqual(data["picks"][0]["market_source"], quote["source_url"])

    def test_touchdown_scorers_require_verified_anytime_td_yes_quotes(self):
        data = {"touchdown_scorers": [{"player": "Example Runner", "team": "Example Team"}]}
        gaps = _verify_touchdown_scorers(data, {"verified_player_prop_markets": []})
        self.assertEqual(data["touchdown_scorers"], [])
        self.assertTrue(any("no verified anytime-touchdown" in gap for gap in gaps))

    def test_verified_anytime_td_quote_is_attached_to_scorer(self):
        quote = {
            "player": "Example Runner", "market_key": "player_anytime_td",
            "market_type": "player", "side": "Yes", "line": "Yes",
            "price": "+250", "sportsbook": "DraftKings",
            "source_url": "https://the-odds-api.com/", "retrieved_at": "2026-11-29T12:00:00Z",
        }
        data = {"touchdown_scorers": [{"player": "Example Runner", "team": "Example Team"}]}
        self.assertEqual(_verify_touchdown_scorers(data, {"verified_player_prop_markets": [quote]}), [])
        self.assertIn("DraftKings", data["touchdown_scorers"][0]["market_line"])
        self.assertEqual(data["touchdown_scorers"][0]["market_source"], quote["source_url"])

    def test_player_props_are_not_limited_by_game_market_filter(self):
        data = {"picks": [
            {"market_type": "Player Prop", "bet_description": "Over 5.5 receptions"}
            for _ in range(5)
        ]}
        self.assertEqual(_filter_free_tier_game_picks(data), [])
        self.assertEqual(len(data["picks"]), 5)


if __name__ == "__main__":
    unittest.main()
