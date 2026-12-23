import json
import unittest
from unittest.mock import patch

import ai_analysis


class ResearchOnlyAnalysisTests(unittest.TestCase):
    def test_no_odds_mode_preserves_research_suggestions_but_never_marks_them_verified(self):
        model_result = {
            "summary": "Usage supports a modest receiving-yard lean.",
            "game_script": "Competitive game with steady passing volume.",
            "picks": [{
                "rank": 1,
                "market_type": "Player Prop",
                "player_or_team": "Example Receiver",
                "bet_description": "Over 55.5 receiving yards",
                "market_line": "Not verified",
                "play_threshold": "Over 55.5",
                "estimated_hit_probability": 58,
                "confidence": 6,
                "statistical_rationale": "Season and recent target volume support the threshold.",
                "risk_factors": "Opponent coverage and game script.",
                "data_quality": "Moderate",
            }],
            "touchdown_scorers": [{
                "rank": 1,
                "player": "Example Runner",
                "team": "Seattle Seahawks",
                "availability": "No injury designation found",
                "availability_evidence": "No non-active designation appeared in ESPN injury feed.",
                "estimated_td_probability": 31,
                "confidence": 6,
                "rationale": "Current rushing workload and red-zone role support candidacy.",
                "risk_factors": "Touchdown variance.",
            }],
            "injury_impact": [],
            "data_gaps": [],
        }
        captured = {}

        def fake_generate(_instructions, _prefix, validator=None, prompt_factory=None):
            captured["instructions"], captured["prompt"] = prompt_factory("groq")
            return [(model_result, "groq")], [], ["groq"]

        game = {
            "Away Team": "Seattle Seahawks",
            "Home Team": "Philadelphia Eagles",
            "Game Date (ET)": "Sat Dec 19, 2026 05:00 PM ET",
            "Betting Line": "SEA +3.5",
            "Game Status": "Scheduled",
        }
        research = {
            "odds_api_enabled": False,
            "research_text": (
                "RESEARCH SOURCE INDEX\n"
                + "\n".join(
                    f"ESPN player game log — Candidate {index}" for index in range(24)
                )
                + "\n\n"
                + "\n\n".join(
                    f"ESPN CURRENT-SEASON PLAYER GAME LOGS — Candidate {index} (WR): "
                    + json.dumps([
                        {
                            "player": f"Candidate {index}",
                            "game": f"Game {game_number}",
                            "targets": 8 + game_number % 3,
                            "receptions": 5 + game_number % 2,
                            "receiving_yards": 55 + game_number * 4,
                            "usage_note": "Recent route participation and target share support evaluation.",
                        }
                        for game_number in range(12)
                    ])
                    for index in range(24)
                )
            ),
            "verified_player_prop_markets": [],
            "verified_sportsbook_game_markets": [],
            "selected_player_candidates": {},
            "sources": [],
        }
        patches = [
            patch.object(ai_analysis, "generate_json_ensemble", side_effect=fake_generate),
            patch.object(ai_analysis, "_research_player_usage", return_value={}),
            patch.object(ai_analysis, "_build_player_research_summary", return_value=[]),
            patch.object(ai_analysis, "_remove_unsupported_league_rank_claims", return_value=[]),
            patch.object(ai_analysis, "_apply_independent_injury_statuses", return_value=[]),
            patch.object(ai_analysis, "_filter_partial_period_player_props", return_value=[]),
            patch.object(ai_analysis, "_filter_player_props_by_usage", return_value=[]),
            patch.object(ai_analysis, "_filter_td_scorers_by_usage", return_value=[]),
            patch.object(ai_analysis, "_filter_injury_impacts", return_value=[]),
            patch.object(ai_analysis, "_filter_partial_period_game_picks", return_value=[]),
            patch.object(ai_analysis, "_filter_game_level_picks", return_value=[]),
            patch.object(ai_analysis, "_filter_free_tier_game_picks", return_value=[]),
            patch.object(ai_analysis, "_remove_contradictory_period_game_picks", return_value=[]),
        ]
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patches[9], patches[10], patches[11], patches[12]:
            result = ai_analysis.analyze_game(game, research)

        self.assertEqual(result["picks"], [])
        self.assertEqual(result["touchdown_scorers"], [])
        self.assertEqual(len(result["research_based_picks"]), 1)
        self.assertEqual(len(result["research_based_touchdown_scorers"]), 1)
        self.assertIn("NOT VERIFIED", result["research_based_picks"][0]["market_line"])
        self.assertFalse(result["research_based_picks"][0]["market_quote_verified"])
        self.assertNotIn("market_source", result["research_based_picks"][0])
        self.assertEqual(result["research_based_picks"][0]["average_per_game"], "Not available")
        self.assertEqual(result["research_based_touchdown_scorers"][0]["average_per_game"], "Not available")
        self.assertEqual(result["analysis_quality_status"], "RESEARCH_ONLY")
        self.assertIn("Odds API is explicitly disabled", captured["prompt"])
        self.assertIn("unverified research suggestion", captured["prompt"].lower())
        self.assertIn("evidence-first NFL player-prop research analyst", captured["instructions"])
        self.assertNotIn("QUALITY REVIEW CHECKLIST", captured["instructions"])
        self.assertNotIn("Every returned pick must match an exact supplied Odds API", captured["prompt"])
        self.assertIn("Review both teams", captured["prompt"])
        self.assertIn("model threshold", captured["prompt"])\n        self.assertGreater(len(captured["prompt"]), 8000)


if __name__ == "__main__":
    unittest.main()


class ResearchPropDirectionTests(unittest.TestCase):
    def test_rejects_opposite_over_under_directions(self):
        self.assertFalse(ai_analysis._research_prop_direction_is_consistent({
            "bet_description": "Over 55.5 receiving yards",
            "play_threshold": "Under 58.5",
        }))

    def test_accepts_matching_directions(self):
        self.assertTrue(ai_analysis._research_prop_direction_is_consistent({
            "bet_description": "Over 55.5 receiving yards",
            "play_threshold": "Over 58.5",
        }))

    def test_accepts_numeric_threshold_without_repeated_direction(self):
        self.assertTrue(ai_analysis._research_prop_direction_is_consistent({
            "bet_description": "Under 55.5 receiving yards",
            "play_threshold": "54.5 receiving yards",
        }))
