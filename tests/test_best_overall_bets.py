import unittest

from main import _best_overall_bets


class BestOverallBetsTests(unittest.TestCase):
    def test_ranks_verified_player_props_across_games(self):
        games = [
            {"Away Team": "Away A", "Home Team": "Home A", "Game Date (ET)": "Sunday"},
            {"Away Team": "Away B", "Home Team": "Home B", "Game Date (ET)": "Monday"},
        ]
        analyses = [
            {"picks": [{
                "market_type": "Player Prop",
                "player_or_team": "Player A",
                "bet_description": "Anytime Touchdown",
                "market_line": "Yes (+150) — FanDuel",
                "market_source": "https://sportsbook.example/player-a",
                "market_quote_verified": True,
                "play_threshold": "Anytime",
                "estimated_hit_probability": 48,
                "confidence": 8,
                "data_quality": "Strong",
                "statistical_rationale": "Consistent red-zone role",
                "risk_factors": "Team may spread scoring",
            }]},
            {"picks": [{
                "market_type": "Player Prop",
                "player_or_team": "Player B",
                "bet_description": "Over 50.5 receiving yards",
                "market_line": "Over 50.5 (-110) — DraftKings",
                "market_source": "https://sportsbook.example/player-b",
                "market_quote_verified": True,
                "play_threshold": "Over 50.5",
                "estimated_hit_probability": 55,
                "confidence": 9,
                "data_quality": "Moderate",
                "statistical_rationale": "Line matchup advantage",
                "risk_factors": "Price not checked",
            }]},
        ]

        ranked = _best_overall_bets(games, analyses)

        self.assertEqual(len(ranked), 2)
        self.assertEqual(ranked[0]["player_or_team"], "Player B")
        self.assertEqual(ranked[0]["verification"], "Sportsbook quote verified")
        self.assertEqual(ranked[1]["player_or_team"], "Player A")
        self.assertEqual(ranked[1]["verification"], "Sportsbook quote verified")
        self.assertEqual([item["rank"] for item in ranked], [1, 2])

    def test_unmatched_model_source_is_not_treated_as_verified(self):
        games = [{"Away Team": "Away", "Home Team": "Home"}]
        pick = {
            "market_type": "Player Prop",
            "player_or_team": "Player X",
            "bet_description": "Over 40.5 receiving yards",
            "market_line": "Over 40.5 (-110) — DraftKings",
            "market_source": "https://sportsbook.example/example-only",
            "estimated_hit_probability": 55,
            "confidence": 8,
            "data_quality": "Strong",
        }
        self.assertEqual(_best_overall_bets(games, [{"picks": [pick]}]), [])

    def test_shortlist_is_capped_at_ten(self):
        games = [{"Away Team": "Away", "Home Team": "Home"}]
        picks = [{
            "market_type": "Player Prop",
            "player_or_team": f"Player {i}",
            "bet_description": f"Over {i + 10}.5 receiving yards",
            "market_line": f"Over {i + 10}.5 (-110) — DraftKings",
            "market_source": f"https://sportsbook.example/player-{i}",
            "market_quote_verified": True,
            "estimated_hit_probability": 50,
            "confidence": 5,
            "data_quality": "Moderate",
        } for i in range(12)]

        ranked = _best_overall_bets(games, [{"picks": picks}])

        self.assertEqual(len(ranked), 10)
        self.assertEqual([item["rank"] for item in ranked], list(range(1, 11)))


if __name__ == "__main__":
    unittest.main()
