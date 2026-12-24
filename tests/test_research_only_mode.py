import json
import unittest
import tempfile
from pathlib import Path
from contextlib import ExitStack
from openpyxl import load_workbook
import main
import sportsbook_odds
from unittest.mock import patch

import ai_analysis

GAME = {"Away Team": "Seattle Seahawks", "Home Team": "Philadelphia Eagles",
        "Game Date (ET)": "Sat Dec 19, 2026 05:00 PM ET", "Betting Line": "SEA +3.5",
        "Game Status": "Scheduled"}


def collector_fixture(game=GAME):
    """Real collector shape, deliberately much larger than Groq's input budget."""
    rows, sources, candidates, rosters = [], [], {}, {}
    for team in (game["Away Team"], game["Home Team"]):
        candidates[team] = []
        rosters[team] = []
        for i in range(12):
            player = f"{team} Receiver {i}"
            candidates[team].append({"name": player, "position": "WR"})
            rosters[team].append(player)
            url = f"https://site.web.api.espn.com/{team.replace(' ', '-')}/{i}"
            sources.append({"title": f"ESPN player game log — {player}", "url": url})
            log = {
                "player": player, "position": "WR", "research_reason": "Core depth-chart/roster candidate",
                "usage_and_recent_stats": {
                    "games_available": 12 if i else 0,
                    "season": {"receivingYards": str(720 + i * 12), "receptions": "60",
                               "receivingTargets": str(72 + i * 12), "receivingTouchdowns": "6"},
                    "recent": [
                        {"week": 15 - j, "opponent": "Previous opponent", "date": "2026-12-01",
                         "stats": {"receivingYards": str(75 + i + j), "receptions": "6",
                                   "receivingTargets": str(8 + i), "receivingTouchdowns": "1"},
                         "metadata": "irrelevant detail " * 40}
                        for j in range(3)
                    ],
                },
            }
            rows.append(f"ESPN CURRENT-SEASON PLAYER GAME LOGS — {team} (regular season): " + json.dumps([log]))
    text = "\n\n".join([
        "RESEARCH SOURCE INDEX\n" + "\n".join(f"- {s['title']}: {s['url']}" for s in sources)
        + "\n" + "\n".join("irrelevant source " + "x" * 200 for _ in range(70)),
        *rows,
        "ESPN CURRENT PLAYER INJURIES — " + "x" * 10000,
    ])
    return {
        "odds_api_enabled": False, "odds_api_status": "disabled",
        "research_text": text, "sources": sources,
        "selected_player_candidates": candidates, "rosters": rosters,
        "injury_statuses": [{"player": f"{game['Away Team']} Receiver 11", "status": "Out"}],
        "verified_player_prop_markets": [], "verified_sportsbook_game_markets": [],
    }


def response(picks=None, scorers=None):
    return {"summary": "Both teams feature several receivers with established season target volume and recent game logs, providing sufficient data to evaluate individual player usage.", "game_script": "Competitive game.",
            "picks": picks or [], "touchdown_scorers": scorers or [], "injury_impact": [], "data_gaps": []}


class ResearchOnlyAnalysisTests(unittest.TestCase):
    def test_compact_groq_prompt_preserves_source_linked_evidence_for_both_teams(self):
        research = collector_fixture()
        captured = {}
        def fake_generate(_instructions, _prefix, validator=None, prompt_factory=None, **kwargs):
            captured["instructions"], captured["prompt"] = prompt_factory("groq")
            result = response()
            validator(result)
            return [(result, "groq")], [], ["groq"]
        with patch.object(ai_analysis, "generate_json_ensemble", side_effect=fake_generate):
            result = ai_analysis.analyze_game(GAME, research)
        prompt = captured["prompt"]
        self.assertGreater(len(research["research_text"]), 50000)
        self.assertIn("Odds API is explicitly disabled", prompt)
        self.assertIn("model threshold", prompt)
        self.assertIn("Review both teams", prompt)
        self.assertNotIn("QUALITY REVIEW CHECKLIST", captured["instructions"])
        self.assertNotIn("Every returned pick must match an exact supplied Odds API", prompt)
        self.assertLessEqual(len(prompt) + len(captured["instructions"]), 15400)
        evidence = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"team":')]
        self.assertGreaterEqual(len(evidence), 4)
        self.assertEqual({row["team"] for row in evidence}, {GAME["Away Team"], GAME["Home Team"]})
        self.assertEqual({row["team"] for row in evidence[:2]}, {GAME["Away Team"], GAME["Home Team"]})
        for row in evidence:
            self.assertTrue(row["source"].startswith("https://site.web.api.espn.com/"))
            self.assertEqual(len(row["markets"]["player_reception_yds"][1]), 3)
            self.assertGreater(row["games"], 0)
            self.assertNotEqual(row["player"], f"{GAME['Away Team']} Receiver 11")
        self.assertTrue(result["research_compacted_for_prompt"])
        self.assertEqual(result["research_fallback_count"], 3)
        self.assertEqual(result["picks"], [])
        self.assertEqual(result["touchdown_scorers"], [])
        for pick in result["research_based_picks"]:
            self.assertFalse(pick["market_quote_verified"])
            self.assertIn("NOT VERIFIED", pick["market_line"])
            self.assertNotIn("market_source", pick)
            self.assertIsNone(pick["estimated_hit_probability"])
            self.assertIn("season", pick["average_per_game"])
            self.assertIn(pick["historical_hits"], (2, 3))

    def test_valid_ai_prop_survives_real_validation_and_gets_averages(self):
        player = f"{GAME['Away Team']} Receiver 10"
        pick = {"rank": 1, "market_type": "Player Prop", "player_or_team": player,
                "bet_description": "Over 65.5 receiving yards", "market_line": "Not verified",
                "play_threshold": "Over 65.5", "estimated_hit_probability": 58, "confidence": 6,
                "statistical_rationale": "Season and recent targets support evaluation.",
                "risk_factors": "Game script.", "data_quality": "Moderate"}
        def fake_generate(_instructions, _prefix, validator=None, prompt_factory=None, **kwargs):
            prompt_factory("groq")
            result = response([pick])
            validator(result)
            return [(result, "groq")], [], ["groq"]
        with patch.object(ai_analysis, "generate_json_ensemble", side_effect=fake_generate):
            result = ai_analysis.analyze_game(GAME, collector_fixture())
        model = result["research_based_picks"][0]
        self.assertEqual(model["player_or_team"], player)
        self.assertEqual(model["research_origin"], "ai")
        self.assertIn("70.0 season", model["average_per_game"])
        self.assertFalse(model["market_quote_verified"])
        self.assertEqual(result["research_fallback_count"], 2)
        self.assertEqual(result["picks"], [])

    def test_provider_failure_slate_has_research_props_and_no_verified_picks(self):
        # Simulate all 16 matchups and an exhausted AI-provider pool.
        with patch.object(ai_analysis, "generate_json_ensemble", side_effect=RuntimeError("Provider quota exhausted")):
            for game_index in range(16):
                game = {**GAME, "Away Team": f"Away Team {game_index}", "Home Team": f"Home Team {game_index}"}
                with self.subTest(game=game_index):
                    result = ai_analysis.analyze_game(game, collector_fixture(game))
                    self.assertEqual(len(result["research_based_picks"]), 3)
                    self.assertEqual(result["ai_providers_used"], [])
                    self.assertEqual(result["picks"], [])
                    self.assertEqual(result["research_mode"], "research_only_no_sportsbook_odds")
                    self.assertTrue(result["ai_provider_failures"])

    def test_full_research_only_slate_exports_workbook_without_odds_api(self):
        games = [{**GAME, "Away Team": f"Away Team {n}", "Home Team": f"Home Team {n}"} for n in range(16)]
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch("main.application_directory", return_value=Path(directory)))
            stack.enter_context(patch("main.fetch_scoreboard", return_value={}))
            stack.enter_context(patch("main.extract_games", return_value=(games, 2026, 16)))
            stack.enter_context(patch("main.collect_game_research", side_effect=collector_fixture))
            stack.enter_context(patch("main.ProgressWindow"))
            stack.enter_context(patch("main.show_macos_alert"))
            stack.enter_context(patch("sys.argv", ["main.py", "--no-gui", "--week", "16", "--no-odds-api"]))
            stack.enter_context(patch.object(ai_analysis, "generate_json_ensemble", side_effect=RuntimeError("AI unavailable")))
            odds = stack.enter_context(patch.object(sportsbook_odds, "_request_json"))
            preflight = stack.enter_context(patch("main.get_credit_status"))
            key_prompt = stack.enter_context(patch("main.ensure_api_key_configured"))
            self.assertEqual(main.main(), 0)
            odds.assert_not_called()
            preflight.assert_not_called()
            key_prompt.assert_not_called()
            workbook = load_workbook(Path(directory) / "NFL_Weekly_Matchups.xlsx")
            try:
                for sheet in workbook.worksheets[1:17]:
                    values = list(sheet.values)
                    research_header = next(i for i, row in enumerate(values)
                                           if "RESEARCH-BASED PLAYER PROP SUGGESTIONS" in str(row[0]))
                    for row in values[research_header + 2:research_header + 5]:
                        self.assertIn("NOT VERIFIED", row[4])
                        self.assertIn("not a prediction", row[6])
                        self.assertIn("season", row[3])
                self.assertEqual(len(list((Path(directory) / "analysis_cache").glob("*.research-only.json"))), 16)
                log = (Path(directory) / "Betting_Spreads.log").read_text()
                self.assertIn("Research prop coverage: 16/16", log)
                self.assertIn("AI analysis completed for 0 of 16", log)
            finally:
                workbook.close()

    def test_no_sources_or_no_valid_stats_never_fabricates_picks(self):
        research = collector_fixture()
        research["sources"] = []
        with patch.object(ai_analysis, "generate_json_ensemble", return_value=([(response(), "groq")], [], ["groq"])):
            result = ai_analysis.analyze_game(GAME, research)
        self.assertEqual(result["research_based_picks"], [])
        self.assertEqual(result["research_eligible_players"], 0)
        self.assertTrue(any("QUALITY SHORTFALL" in gap for gap in result["data_gaps"]))

    def test_invalid_source_or_unavailable_candidate_not_used(self):
        research = collector_fixture()
        research["injury_statuses"] = [
            {"player": row["name"], "status": "Doubtful"}
            for candidates in research["selected_player_candidates"].values()
            for row in candidates
        ]
        with patch.object(ai_analysis, "generate_json_ensemble", return_value=([(response(), "groq")], [], ["groq"])):
            result = ai_analysis.analyze_game(GAME, research)
        self.assertEqual(result["research_based_picks"], [])

    def test_missing_stat_values_are_not_zero(self):
        research = collector_fixture()
        research["research_text"] = research["research_text"].replace('"receivingTargets":', '"missingTargets":')
        with patch.object(ai_analysis, "generate_json_ensemble", return_value=([(response(), "groq")], [], ["groq"])):
            result = ai_analysis.analyze_game(GAME, research)
        self.assertEqual(result["research_based_picks"], [])


class ResearchPropDirectionTests(unittest.TestCase):
    def test_rejects_opposite_over_under_directions(self):
        self.assertFalse(ai_analysis._research_prop_direction_is_consistent({
            "bet_description": "Over 55.5 receiving yards", "play_threshold": "Under 58.5"}))

    def test_accepts_matching_directions(self):
        self.assertTrue(ai_analysis._research_prop_direction_is_consistent({
            "bet_description": "Over 55.5 receiving yards", "play_threshold": "Over 58.5"}))

    def test_accepts_numeric_threshold_without_repeated_direction(self):
        self.assertTrue(ai_analysis._research_prop_direction_is_consistent({
            "bet_description": "Over 55.5 receiving yards", "play_threshold": "55.5"}))


if __name__ == "__main__":
    unittest.main()
