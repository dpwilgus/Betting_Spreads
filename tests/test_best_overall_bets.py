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


    @staticmethod
    def research_prop(player, hits=3, sample=3, **overrides):
        return {
            "market_type": "Player Prop", "player_or_team": player,
            "bet_description": "Over 50.5 receiving yards", "play_threshold": "Over 50.5",
            "historical_hits": hits, "historical_sample": sample,
            "estimated_hit_probability": None, "confidence": 4,
            "research_source": "https://espn.example/gamelog", "research_origin": "historical_fallback",
            "market_quote_verified": False, "average_per_game": "52.0 season / 62.1 last 3",
            **overrides,
        }

    @staticmethod
    def research_td(player, hits=3, sample=3, **overrides):
        return {"player": player, "team": "Home", "historical_hits": hits,
                "historical_sample": sample, "estimated_td_probability": None,
                "confidence": 4, "research_source": "https://espn.example/gamelog",
                "market_quote_verified": False, "research_origin": "ai_ranked", **overrides}

    @staticmethod
    def verified_prop(player, probability, confidence=7, **overrides):
        return {"market_type": "Player Prop", "player_or_team": player,
                "bet_description": "Over 50.5 receiving yards", "play_threshold": "Over 50.5",
                "market_quote_verified": True, "market_source": "https://sportsbook.example/player",
                "market_line": "Over 50.5 (-110) — Book", "estimated_hit_probability": probability,
                "confidence": confidence, **overrides}

    def test_research_only_includes_props_and_touchdowns_and_ranks_observed_evidence(self):
        games = [{"Away Team": "Away", "Home Team": "Home"}]
        candidates = [{"research_based_picks": [
            self.research_prop("Two of three", 2, 3),
            self.research_prop("Three of three", 3, 3),
        ], "research_based_touchdown_scorers": [
            self.research_td("One of one", 1, 1),
            self.research_td("Two of two", 2, 2),
        ]}]
        ranked = _best_overall_bets(games, candidates)
        self.assertEqual([p["player_or_team"] for p in ranked],
                         ["Three of three", "Two of two", "Two of three", "One of one"])
        self.assertEqual(ranked[1]["market_type"], "Anytime Touchdown")
        self.assertEqual(ranked[1]["origin"], "AI-ranked research")
        for p in ranked:
            self.assertIsNone(p["probability"])
            self.assertIn("not a prediction", p["historical_results"])
            self.assertIn("NOT SPORTSBOOK VERIFIED", p["verification"])
            self.assertIn("NOT VERIFIED", p["market_line"])

    def test_research_rank_lowers_questionable_and_weather_risk(self):
        games = [{"Away Team": "Away", "Home Team": "Home"}]
        p = [self.research_prop("Questionable", availability="Questionable"),
             self.research_prop("Adverse", risk_factors="Adverse outdoor forecast; passing risk"),
             self.research_prop("Normal")]
        ranked = _best_overall_bets(games, [{"research_based_picks": p}])
        self.assertEqual([r["player_or_team"] for r in ranked], ["Normal", "Adverse", "Questionable"])

    def test_verified_model_probability_precedes_confidence_and_verified_td_is_eligible(self):
        games = [{"Away Team": "Away", "Home Team": "Home"}]
        p = [self.verified_prop("High confidence", 45, 10),
             self.verified_prop("Higher likelihood", 67, 5)]
        td = {"player": "Verified TD", "market_source": "https://sportsbook.example/td",
              "market_line": "Anytime TD Yes (+120) — Book", "market_retrieved_at": "2026-12-24T12:00Z",
              "estimated_td_probability": 60, "confidence": 6}
        ranked = _best_overall_bets(games, [{"picks": p, "touchdown_scorers": [td]}])
        self.assertEqual([r["player_or_team"] for r in ranked],
                         ["Higher likelihood", "Verified TD", "High confidence"])
        self.assertEqual(ranked[1]["market_type"], "Anytime Touchdown")
        self.assertEqual(ranked[1]["probability"], 60)

    def test_mixed_mode_prefers_verified_and_deduplicates_same_pick(self):
        games = [{"Away Team": "Away", "Home Team": "Home"}]
        analyses = [{"picks": [self.verified_prop("Same player", 60)],
                     "research_based_picks": [self.research_prop("Same player"), self.research_prop("Other player")]}]
        ranked = _best_overall_bets(games, analyses)
        self.assertEqual([p["player_or_team"] for p in ranked], ["Same player", "Other player"])
        self.assertEqual(ranked[0]["verification"], "Sportsbook quote verified")
        self.assertIsNone(ranked[1]["probability"])

    def test_invalid_and_unavailable_evidence_does_not_fill_empty_slots(self):
        games = [{"Away Team": "Away", "Home Team": "Home"}]
        props = [self.research_prop("No source", research_source=""),
                 self.research_prop("Bad sample", 4, 3),
                 self.research_prop("No sample", 0, 0),
                 self.research_prop("Out", availability="Out"),
                 self.research_prop("NaN", float("nan"), 3),
                 self.research_prop("Valid")]
        verified = [self.verified_prop("Invalid probability", 102),
                    self.verified_prop("No probability", None),
                    self.verified_prop("Fake quote", 70, market_line="not verified")]
        td = {"player": "Unverified TD", "estimated_td_probability": 99, "market_line": "Yes (+125)",
              "market_source": "https://example.com"}
        ranked = _best_overall_bets(games, [{"picks": verified, "research_based_picks": props,
                                              "touchdown_scorers": [td]}])
        self.assertEqual([r["player_or_team"] for r in ranked], ["Valid"])
        self.assertEqual(_best_overall_bets([dict(games[0], **{"Game Status": "Final"})],
                                           [{"research_based_picks": props}]), [])

    def test_ai_ranked_and_no_ai_research_have_same_ten_row_cap(self):
        games = [{"Away Team": "Away", "Home Team": "Home"}]
        for origin in ("historical_fallback", "ai_ranked"):
            ranked = _best_overall_bets(games, [{"research_based_picks": [
                self.research_prop(f"Player {i}", research_origin=origin) for i in range(16)]}])
            self.assertEqual(len(ranked), 10)
            self.assertEqual([item["rank"] for item in ranked], list(range(1, 11)))


if __name__ == "__main__":
    unittest.main()
