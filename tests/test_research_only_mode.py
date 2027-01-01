import json
import unittest
import tempfile
from pathlib import Path
from contextlib import ExitStack, redirect_stdout
import io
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
                                   "receivingTargets": str(10 + i), "receivingTouchdowns": "1"},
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
        "game_info": {"venue": {"fullName": "Example Dome", "indoor": True}},
        "team_recent_results": {team: [{"team_score": 24, "opponent_score": 20, "opponent": "Opponent", "result": "W"}] * 5 for team in candidates},
    }


def response(picks=None, scorers=None):
    return {"summary": "Both teams feature several receivers with established season target volume and recent game logs, providing sufficient data to evaluate individual player usage.", "game_script": "Competitive game.",
            "picks": picks or [], "touchdown_scorers": scorers or [], "injury_impact": [], "data_gaps": []}


class ResearchOnlyAnalysisTests(unittest.TestCase):
    def test_late_season_incentive_is_an_eligible_compact_option_and_not_a_probability(self):
        game={**GAME,"week":17,"season_type":2,"event_start_utc":"2027-01-02T18:00Z"}
        research=collector_fixture(game)
        player=f"{GAME['Away Team']} Receiver 4"
        research["contract_incentive_context"]={"status":"Reported, not verified","feeds_available":2,"reports":[{
            "team":GAME["Away Team"],"player":player,"market":"player_receptions","stat":"receptions",
            "metric":"receptions","remaining":6,"published":"2026-12-31T17:00:00+00:00",
            "url":"https://example.com/incentive","report":"Needs six receptions for reported contract bonus","eligible":False}]}
        def select(_instructions,_prefix,**kwargs):
            system,prompt=kwargs["prompt_factory"]("groq")
            self.assertLessEqual(len(system)+len(prompt),6650)
            records=[json.loads(line) for line in prompt.splitlines() if line.startswith("{")]
            code=next(r["factor"] for r in records if r.get("factor","").startswith("C"))
            record=next(r for r in records if r.get("player")==player and "o" in r)
            option=next(o for o in record["o"] if o[1:4]==["rec","O",5.5] and code in o[-1])
            return [({"picks":[{"id":option[0],"factors":[code]}],"touchdown_scorers":[]},"groq")],[],["groq"]
        with patch.object(ai_analysis,"generate_json_ensemble",side_effect=select) as provider:
            result=ai_analysis.analyze_game(game,research)
        provider.assert_called_once()
        pick=result["research_based_picks"][0]
        self.assertEqual(pick["player_or_team"],player)
        self.assertIn("Reported contract incentive",pick["statistical_rationale"])
        self.assertIsNone(pick["estimated_hit_probability"])
        self.assertEqual(len(result["research_based_picks"]),5)
        self.assertEqual(len(result["research_based_touchdown_scorers"]),3)
        self.assertTrue(result["contract_incentive_context"]["reports"][0]["eligible"])
        with patch.object(ai_analysis,"generate_json_ensemble") as provider:
            baseline=ai_analysis.analyze_game(game,{**research,"ai_enabled":False})
        provider.assert_not_called()
        self.assertTrue(baseline["contract_incentive_context"]["reports"][0]["eligible"])
        self.assertEqual(len(baseline["research_based_picks"]),5)


    def test_compact_groq_prompt_preserves_source_linked_evidence_for_both_teams(self):
        research = collector_fixture()
        captured = {}
        def fake_generate(_instructions, _prefix, validator=None, prompt_factory=None, **kwargs):
            captured["instructions"], captured["prompt"] = prompt_factory("groq")
            result = response()
            if validator: validator(result)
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
        self.assertLessEqual(len(prompt) + len(captured["instructions"]), 6650)
        evidence = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":')]
        self.assertGreaterEqual(len(evidence), 6)
        self.assertEqual({row["team"] for row in evidence}, {GAME["Away Team"], GAME["Home Team"]})
        self.assertEqual({row["team"] for row in evidence if row["id"] in {"P1", "P2"}}, {GAME["Away Team"], GAME["Home Team"]})
        self.assertTrue(any(row.get("td") for row in evidence))
        self.assertTrue(all({"rey", "rec"} <= {o[1] for o in row["o"]} for row in evidence if "o" in row))
        self.assertTrue(all(row["id"].startswith("T") and "o" not in row for row in evidence if "td" in row))
        self.assertTrue(all(row["id"].startswith("P") and "td" not in row for row in evidence if "o" in row))
        for row in evidence:
            self.assertNotEqual(row["player"], f"{GAME['Away Team']} Receiver 11")
        self.assertEqual(len(result["research_based_touchdown_scorers"]), 3)
        self.assertTrue(all(row["research_source"].startswith("https://site.web.api.espn.com/") for row in result["research_based_touchdown_scorers"]))
        self.assertTrue(result["research_compacted_for_prompt"])
        self.assertEqual(result["research_fallback_count"], 5)
        self.assertEqual(result["picks"], [])
        self.assertEqual(result["touchdown_scorers"], [])
        for pick in result["research_based_picks"]:
            self.assertFalse(pick["market_quote_verified"])
            self.assertIn("NOT VERIFIED", pick["market_line"])
            self.assertNotIn("market_source", pick)
            self.assertIsNone(pick["estimated_hit_probability"])
            self.assertIn("season", pick["average_per_game"])
            self.assertIn(pick["historical_hits"], (2, 3))

    def test_ai_discovers_alternate_market_and_rejects_invalid_proposals(self):
        captured = {}
        def fake_generate(_instructions, _prefix, validator=None, prompt_factory=None, **kwargs):
            _, prompt = prompt_factory("groq")
            evidence = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":')]
            prop = next(row for row in evidence if "o" in row)
            td = next(row for row in evidence if row.get("td"))
            captured.update(prop=prop["player"], td=td["player"])
            return [({"picks": [
                {"id": next(o[0] for o in prop["o"] if o[1:4] == ["rec", "O", 5.5]), "factors": ["U"]},
                {"id": "P999z", "factors": ["U"]},
                {"id": prop["id"], "market": "rec", "threshold": 999.5, "factors": ["U"]}],
                "touchdown_scorers": [{"id": td["id"], "factors": ["S"]},
                                     {"id": "P999", "factors": ["S"]}]}, "groq")], [], ["groq"]
        research = collector_fixture()
        baseline = ai_analysis.analyze_game(GAME, {**research, "ai_enabled": False})
        with patch.object(ai_analysis, "generate_json_ensemble", side_effect=fake_generate) as provider:
            result = ai_analysis.analyze_game(GAME, research)
        provider.assert_called_once()
        model = result["research_based_picks"][0]
        self.assertEqual(model["player_or_team"], captured["prop"])
        self.assertEqual(model["research_origin"], "ai_matchup_discovery")
        self.assertEqual(model["bet_description"], "Over 5.5 receptions")
        self.assertNotEqual(model["bet_description"], baseline["research_based_picks"][0]["bet_description"])
        self.assertIn("Workload trend", model["ai_matchup_rationale"])
        self.assertIsNone(model["estimated_hit_probability"])
        self.assertIn("season", model["average_per_game"])
        self.assertFalse(model["market_quote_verified"])
        self.assertEqual(result["research_fallback_count"], 4)
        self.assertEqual(result["research_based_touchdown_scorers"][0]["player"], captured["td"])
        self.assertEqual(len(result["research_based_touchdown_scorers"]), 3)
        self.assertEqual(result["picks"], [])
        self.assertTrue(result["summary"])
        self.assertTrue(result["game_script"])
        comparison = result["research_ai_comparison"]
        self.assertEqual(comparison["props_novel"], 1)
        self.assertEqual(comparison["props_validated"], 1)
        self.assertEqual(comparison["props_rejected"], 2)
        self.assertEqual(comparison["td_validated"], 1)

    def test_matchup_factors_require_source_correct_opponent_and_supported_role(self):
        research = collector_fixture()
        away, home = GAME["Away Team"], GAME["Home Team"]
        for team in (away, home):
            research["sources"].append({"title": f"ESPN statistics — {team}", "url": "https://example.com/team"})
        research["team_statistics"] = {team: {"categories": {"defensive": [{"name": "passingYardsAllowed", "value": "3000"}]}} for team in (away, home)}
        def fake_generate(_instructions, _prefix, **kwargs):
            _, prompt = kwargs["prompt_factory"]("groq")
            records = [json.loads(line) for line in prompt.splitlines() if line.startswith("{")]
            factors = {r["factor"]: r for r in records if "factor" in r}
            opp = next(k for k, f in factors.items() if home in f["fact"])
            own = next(k for k, f in factors.items() if away in f["fact"])
            players = [r for r in records if "o" in r and r["team"] == away]
            def pick(player, factor):
                return {"id": next(o[0] for o in player["o"] if o[1:4] == ["rec", "O", 5.5]), "factors": [factor]}
            return [({"picks": [pick(players[0], opp), pick(players[1], own), pick(players[2], "D999")],
                      "touchdown_scorers": []}, "groq")], [], ["groq"]
        with patch.object(ai_analysis, "generate_json_ensemble", side_effect=fake_generate):
            result = ai_analysis.analyze_game(GAME, research)
        self.assertEqual(result["research_ai_comparison"]["props_validated"], 3)
        self.assertEqual(result["research_ai_comparison"]["props_rejected"], 0)
        self.assertEqual(result["research_ai_comparison"]["invalid_factor_references"], 2)
        self.assertEqual(result["research_ai_comparison"]["props_matchup_context_selected"], 1)
        self.assertIn(home, result["research_based_picks"][0]["ai_matchup_rationale"])
        self.assertEqual(result["research_based_picks"][0]["ai_context_sources"], ["https://example.com/team"])
        self.assertEqual(result["research_based_picks"][1]["ai_context_sources"], [])
        self.assertNotIn(away, result["research_based_picks"][1]["ai_matchup_rationale"])

    def test_ai_agreement_is_not_mislabeled_discovery(self):
        def fake_generate(_instructions, _prefix, **kwargs):
            _, prompt = kwargs["prompt_factory"]("groq")
            player = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":"P'))
            option = next(o for o in player["o"] if o[1] == "rey")
            return [({"picks": [{"id": option[0], "factors": ["U"]}],
                      "touchdown_scorers": []}, "groq")], [], ["groq"]
        with patch.object(ai_analysis, "generate_json_ensemble", side_effect=fake_generate):
            result = ai_analysis.analyze_game(GAME, collector_fixture())
        self.assertEqual(result["research_based_picks"][0]["research_origin"], "ai_matchup_agreement")
        self.assertEqual(result["research_ai_comparison"]["props_novel"], 0)

    def test_provider_failure_slate_has_research_props_and_no_verified_picks(self):
        # Simulate all 16 matchups and an exhausted AI-provider pool.
        with patch.object(ai_analysis, "generate_json_ensemble", side_effect=RuntimeError("Provider quota exhausted")):
            for game_index in range(16):
                game = {**GAME, "Away Team": f"Away Team {game_index}", "Home Team": f"Home Team {game_index}"}
                with self.subTest(game=game_index):
                    result = ai_analysis.analyze_game(game, collector_fixture(game))
                    self.assertEqual(len(result["research_based_picks"]), 5)
                    self.assertEqual(len(result["research_based_touchdown_scorers"]), 3)
                    self.assertIn(game["Away Team"], result["summary"])
                    self.assertTrue(result["game_script"])
                    self.assertIn("Historical scoring baseline", result["summary"])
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
            stack.enter_context(patch("sys.argv", ["main.py", "--no-gui", "--week", "16", "--no-odds-api", "--no-ai"]))
            provider = stack.enter_context(patch.object(ai_analysis, "generate_json_ensemble", side_effect=RuntimeError("AI unavailable")))
            odds = stack.enter_context(patch.object(sportsbook_odds, "_request_json"))
            preflight = stack.enter_context(patch("main.get_credit_status"))
            key_prompt = stack.enter_context(patch("main.ensure_api_key_configured"))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main.main(), 0)
            provider.assert_not_called()
            odds.assert_not_called()
            preflight.assert_not_called()
            key_prompt.assert_not_called()
            workbook = load_workbook(Path(directory) / "NFL_Weekly_Matchups.xlsx")
            try:
                for sheet in workbook.worksheets[1:17]:
                    values = list(sheet.values)
                    research_header = next(i for i, row in enumerate(values)
                                           if "RESEARCH-BASED PLAYER PROP SUGGESTIONS" in str(row[0]))
                    self.assertTrue(sheet["A5"].value)
                    self.assertTrue(sheet["A9"].value)
                    self.assertTrue(any("STADIUM & KICKOFF WEATHER" in str(row[0]) for row in values))
                    self.assertIn("Enclosed venue", sheet["A13"].value)
                    td_header = next(i for i, row in enumerate(values) if "RESEARCH-BASED TOUCHDOWN CANDIDATES" in str(row[0]))
                    for row in values[td_header + 2:td_header + 5]:
                        self.assertIn("NOT VERIFIED", row[5])
                        self.assertIn("not a prediction", row[7])
                    for row in values[research_header + 2:research_header + 7]:
                        self.assertIn("NOT VERIFIED", row[4])
                        self.assertIn("not a prediction", row[6])
                        self.assertIn("season", row[3])
                shortlist = workbook["Best Overall Bets"]
                self.assertEqual(shortlist.max_row, 14)
                for index, row in enumerate(shortlist.iter_rows(min_row=5, max_row=14), 1):
                    self.assertEqual(row[0].value, index)
                    self.assertEqual(row[8].value, "Not estimated")
                    self.assertIn("not a prediction", row[9].value)
                    self.assertIn("NOT SPORTSBOOK VERIFIED", row[12].value)
                    self.assertTrue(row[16].hyperlink.target.startswith("https://"))
                self.assertEqual(len(list((Path(directory) / "analysis_cache").glob("*.research-only.json"))), 16)
                log = (Path(directory) / "Betting_Spreads.log").read_text()
                self.assertIn("Research prop coverage: 16/16", log)
                self.assertIn("Research TD coverage: 16/16", log)
                self.assertIn("Complete research coverage: 16/16", log)
                self.assertIn("AI analysis completed for 0 of 16", log)
                from rebuild_shortlist import rebuild_shortlist
                original = Path(directory) / "NFL_Weekly_Matchups.xlsx"
                before = original.read_bytes()
                rebuilt = Path(directory) / "NFL_Weekly_Matchups_Shortlist.xlsx"
                self.assertEqual(rebuild_shortlist(original, rebuilt), 10)
                self.assertEqual(original.read_bytes(), before)
                replay = load_workbook(rebuilt)
                try:
                    self.assertEqual(replay["Best Overall Bets"].max_row, 14)
                    self.assertIn("Historical research (saved workbook)", replay["Best Overall Bets"]["N5"].value)
                finally:
                    replay.close()
                with self.assertRaises(ValueError):
                    rebuild_shortlist(original, original)

            finally:
                workbook.close()

    def test_ai_slate_workbook_has_new_props_context_and_complete_fallback(self):
        games = [{**GAME, "Away Team": f"Away Team {n}", "Home Team": f"Home Team {n}"} for n in range(16)]
        def with_context(game):
            research = collector_fixture(game)
            teams = (game["Away Team"], game["Home Team"])
            research["team_statistics"] = {}
            for team in teams:
                research["sources"].append({"title": f"ESPN statistics — {team}", "url": f"https://example.com/{team.replace(' ', '-')}"})
                research["team_statistics"][team] = {"categories": {"defensive": [{"name": "passingYardsAllowed", "value": "3000"}]}}
            return research

        def discover(_instructions, _prefix, **kwargs):
            _, prompt = kwargs["prompt_factory"]("groq")
            players = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":')]
            choices = [next(o for o in p["o"] if o[1:4] == ["rec", "O", 5.5]) for p in [r for r in players if "o" in r][:3]]
            return [({"picks": [{"id": o[0], "factors": o[-1][:3]} for o in choices],
                      "touchdown_scorers": [{"id": p["id"], "factors": ["S"]} for p in players if p.get("td")][:3]},
                     "groq")], [], ["groq"]
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch("main.application_directory", return_value=Path(directory)))
            stack.enter_context(patch("main.fetch_scoreboard", return_value={}))
            stack.enter_context(patch("main.extract_games", return_value=(games, 2026, 16)))
            stack.enter_context(patch("main.collect_game_research", side_effect=with_context))
            stack.enter_context(patch("main.ProgressWindow"))
            stack.enter_context(patch("main.show_macos_alert"))
            stack.enter_context(patch("sys.argv", ["main.py", "--no-gui", "--week", "16", "--no-odds-api"]))
            provider = stack.enter_context(patch.object(ai_analysis, "generate_json_ensemble", side_effect=discover))
            odds = stack.enter_context(patch.object(sportsbook_odds, "_request_json"))
            preflight = stack.enter_context(patch("main.get_credit_status"))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main.main(), 0)
            self.assertEqual(provider.call_count, 16)
            odds.assert_not_called()
            preflight.assert_not_called()
            workbook = load_workbook(Path(directory) / "NFL_Weekly_Matchups.xlsx")
            try:
                for sheet in workbook.worksheets[1:17]:
                    rows = list(sheet.values)
                    section = next(i for i, row in enumerate(rows) if "RESEARCH-BASED PLAYER PROP SUGGESTIONS" in str(row[0]))
                    self.assertEqual(rows[section+1][11], "Recommendation Source")
                    pick = rows[section+2]
                    self.assertEqual(pick[2], "Over 5.5 receptions")
                    self.assertEqual(pick[11], "AI-discovered research")
                    self.assertIn("Workload trend", pick[12])
                    self.assertIn("passing defense", pick[12])
                    self.assertIn("matchup-context props/TDs: 3/", sheet["A3"].value)
                    self.assertIn("New market/threshold", pick[13])
                    self.assertEqual([row[0] for row in rows[section+2:section+7]], [1,2,3,4,5])
                    td_section = next(i for i, row in enumerate(rows) if "RESEARCH-BASED TOUCHDOWN CANDIDATES" in str(row[0]))
                    self.assertEqual([row[0] for row in rows[td_section+2:td_section+5]], [1,2,3])
                    self.assertTrue(all(str(row[11]).startswith("AI") for row in rows[td_section+2:td_section+5]))
                    self.assertIn("AI discoveries: 3", sheet["A3"].value)
                self.assertEqual(workbook["Best Overall Bets"].max_row, 14)
                self.assertTrue(any(str(row[13]).startswith("AI") for row in list(workbook["Best Overall Bets"].values)[4:]))
            finally:
                workbook.close()
            log = (Path(directory) / "Betting_Spreads.log").read_text()
            self.assertIn("AI analysis completed for 16 of 16", log)
            self.assertIn("48 new market/threshold ideas", log)
            self.assertIn("AI option audit:", log)
            self.assertIn("48 new player markets", log)
            self.assertIn("48 with contextual factors", log)
            self.assertIn("Complete research coverage: 16/16", log)

    def test_questionable_star_has_conditional_prop_and_td_reserves_in_workbook(self):
        away, home = GAME["Away Team"], GAME["Home Team"]
        subject, already_selected, reserve = (f"{home} Receiver {i}" for i in (11, 10, 7))
        for with_reserve in (True, False):
            with self.subTest(with_reserve=with_reserve):
                research = collector_fixture()
                indices = {home: [11, 10, 9, 8] + ([7] if with_reserve else []), away: [10, 9, 8, 7]}
                research["selected_player_candidates"] = {
                    team: [c for c in research["selected_player_candidates"][team]
                           if c["name"] in {f"{team} Receiver {i}" for i in indices[team]}]
                    for team in indices
                }
                research["injury_statuses"] += [
                    {"player": f"{home} Receiver {i}", "team": home, "position": "WR", "status": status}
                    for i, status in ((11, "Questionable"), (9, "Questionable"), (8, "Out"))
                ]
                # An under remains conditional: no participation is not a win.
                lines = research["research_text"].splitlines()
                for i, line in enumerate(lines):
                    if line.startswith("ESPN CURRENT-SEASON PLAYER GAME LOGS") and f'"player": "{subject}"' in line:
                        marker = line.index(": [")
                        records = json.loads(line[marker+2:])
                        for j, game in enumerate(records[0]["usage_and_recent_stats"]["recent"]):
                            game["stats"]["receivingYards"] = str(60 + j)
                        lines[i] = line[:marker+2] + json.dumps(records)
                research["research_text"] = "\n".join(lines)

                def select(_instructions, _prefix, **kwargs):
                    _, prompt = kwargs["prompt_factory"]("groq")
                    rows = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":')]
                    chosen = [next(p for p in rows if p["player"] == name and "o" in p)
                              for name in (subject, already_selected, f"{away} Receiver 10", f"{away} Receiver 9", f"{away} Receiver 8")]
                    options = [next(o for o in p["o"] if o[1] == "rey" and o[2] == ("U" if i == 0 else "O"))
                               for i, p in enumerate(chosen)]
                    return [({"picks": [{"id": o[0], "factors": []} for o in options],
                              "touchdown_scorers": [{"id": next(t["id"] for t in rows if t["player"] == p["player"] and "td" in t), "factors": ["S"]} for p in chosen[:3]]}, "groq")], [], ["groq"]

                with patch.object(ai_analysis, "generate_json_ensemble", side_effect=select) as provider:
                    result = ai_analysis.analyze_game(GAME, research)
                provider.assert_called_once()
                self.assertEqual(result["research_availability_contingencies"], 2)
                self.assertEqual(result["picks"], [])
                self.assertEqual(result["touchdown_scorers"], [])
                for key, name_field in (("research_based_picks", "player_or_team"),
                                        ("research_based_touchdown_scorers", "player")):
                    selected = result[key]
                    self.assertEqual(len(selected), 5 if key == "research_based_picks" else 3)
                    conditional = selected[0]
                    self.assertEqual(conditional[name_field], subject)
                    self.assertIn("If out/inactive, discard", conditional["risk_factors"])
                    plan = conditional["availability_contingency"]
                    if key == "research_based_picks":
                        self.assertIn("An absent player is not an under hit", plan["note"])
                    if with_reserve:
                        backup = plan["reserve"]
                        self.assertEqual(backup["player"], reserve)
                        self.assertEqual(backup["team"], home)
                        self.assertNotIn(reserve, [p[name_field] for p in selected])
                        self.assertFalse(backup["market_quote_verified"])
                        self.assertTrue(backup["research_source"].startswith("https://site.web.api.espn.com/"))
                        self.assertIn("Reserve if out", conditional["risk_factors"])
                    else:
                        self.assertIsNone(plan["reserve"])
                        self.assertIn("No eligible unused same-team reserve", conditional["risk_factors"])
                impact = result["injury_impact"][0]
                self.assertEqual(impact["injured_player"], subject)
                self.assertIn("Already selected: " + already_selected, impact["statistical_effect"])
                if with_reserve:
                    self.assertIn(result["research_based_picks"][0]["availability_contingency"]["reserve"]["description"], impact["prop_market"])
                    self.assertIn("Anytime TD", impact["prop_market"])
                    with tempfile.TemporaryDirectory() as directory, patch("main.application_directory", return_value=Path(directory)):
                        path = main.write_workbook([GAME], [result], 2026, 16)
                        workbook = load_workbook(path)
                        try:
                            sheet = workbook.worksheets[1]
                            rows = list(sheet.values)
                            prop_idx = next(i for i, row in enumerate(rows) if "RESEARCH-BASED PLAYER PROP SUGGESTIONS" in str(row[0]))
                            td_idx = next(i for i, row in enumerate(rows) if "RESEARCH-BASED TOUCHDOWN CANDIDATES" in str(row[0]))
                            self.assertIn("Reserve if out", rows[prop_idx+2][9])
                            self.assertIn("Reserve if out", rows[td_idx+2][10])
                            shortlist = list(workbook["Best Overall Bets"].values)[4:]
                            self.assertEqual(len(shortlist), 8)
                            conditional_rows = [row for row in shortlist if row[4] == subject]
                            self.assertEqual(len(conditional_rows), 2)
                            self.assertTrue(all("CONDITIONAL" in row[12] and "Reserve if out" in row[15] for row in conditional_rows))
                        finally:
                            workbook.close()

    def test_no_ai_questionable_selections_are_also_conditional(self):
        research = collector_fixture()
        away, home = GAME["Away Team"], GAME["Home Team"]
        for team in (away, home):
            names = {f"{team} Receiver {i}" for i in ([10] if team == away else [10, 11])}
            research["selected_player_candidates"][team] = [
                candidate for candidate in research["selected_player_candidates"][team] if candidate["name"] in names
            ]
        subject = f"{home} Receiver 11"
        research["injury_statuses"].append({"player": subject, "team": home, "status": "Questionable", "position": "WR"})
        research["ai_enabled"] = False
        with patch.object(ai_analysis, "generate_json_ensemble") as provider:
            result = ai_analysis.analyze_game(GAME, research)
        provider.assert_not_called()
        for key, name_field in (("research_based_picks", "player_or_team"), ("research_based_touchdown_scorers", "player")):
            self.assertEqual(len(result[key]), 3)
            conditional = next(p for p in result[key] if p[name_field] == subject)
            self.assertIsNone(conditional["availability_contingency"]["reserve"])
            self.assertIn("If out/inactive, discard", conditional["risk_factors"])
        self.assertEqual(result["research_availability_contingencies"], 2)

    def test_separate_td_menu_uses_scoring_context_and_not_prop_player_ids(self):
        research = collector_fixture()
        for team in (GAME["Away Team"], GAME["Home Team"]):
            research["sources"].append({"title": f"ESPN recent game results — {team}", "url": f"https://example.com/{team.replace(' ', '-')}"})
        def select(_instructions, _prefix, **kwargs):
            instructions, prompt = kwargs["prompt_factory"]("groq")
            self.assertLessEqual(len(instructions) + len(prompt), 6500)
            self.assertLess(prompt.index("INDEPENDENT TD MENU"), prompt.index("PLAYER PROP MENU"))
            evidence = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":')]
            props, tds = [r for r in evidence if "o" in r], [r for r in evidence if "td" in r]
            self.assertGreaterEqual(len(tds), 3)
            self.assertGreaterEqual(len(props), 3)
            self.assertTrue(all(t["id"].startswith("T") and "o" not in t for t in tds))
            self.assertTrue(all(p["id"].startswith("P") and "td" not in p for p in props))
            selected = tds[-3:]
            return [({"picks": [{"id": p["o"][0][0], "factors": []} for p in props[:3]],
                      "touchdown_scorers": [{"id": t["id"], "factors": [next(f for f in t["tf"] if f.startswith("F"))]} for t in selected]},
                     "groq")], [], ["groq"]
        with patch.object(ai_analysis, "generate_json_ensemble", side_effect=select) as provider:
            result = ai_analysis.analyze_game(GAME, research)
        provider.assert_called_once()
        self.assertEqual(result["research_ai_comparison"]["td_validated"], 3)
        self.assertEqual(result["research_ai_comparison"]["td_matchup_context_selected"], 3)
        self.assertGreaterEqual(result["research_ai_comparison"]["offered_context_td_options"], 3)
        self.assertTrue(all("scoring environment" in s["ai_matchup_rationale"] or "points-allowed context" in s["ai_matchup_rationale"]
                            for s in result["research_based_touchdown_scorers"]))
        self.assertEqual(len(result["research_baseline_picks"]), 5)
        self.assertEqual(len(result["research_baseline_touchdown_scorers"]), 3)

    def test_reported_rest_excludes_named_player_and_flags_team_workload(self):
        research = collector_fixture()
        away, home = GAME["Away Team"], GAME["Home Team"]
        subject, risky = f"{home} Receiver 11", f"{home} Receiver 10"
        research["starter_rest_context"] = [{"team": home, "status": "Sourced reports available", "reports": [
            {"level": "confirmed_rest", "player": subject, "url": "https://example.com/rest",
             "text": f"{subject} will rest in Week 16", "published": "2026-12-18T13:00:00Z"},
            {"level": "workload_risk", "player": risky, "url": "https://example.com/risk",
             "text": f"{risky} may have limited snaps in Week 16", "published": "2026-12-18T13:00:00Z"}
        ]}]
        # Only three eligible players remain, so the risky selection is used
        # conditionally rather than pretending normal availability.
        for team, indices in ((away, [10]), (home, [11, 10, 9])):
            research["selected_player_candidates"][team] = [
                c for c in research["selected_player_candidates"][team] if c["name"] in {f"{team} Receiver {i}" for i in indices}]
        research["ai_enabled"] = False
        with patch.object(ai_analysis, "generate_json_ensemble") as provider:
            result = ai_analysis.analyze_game(GAME, research)
        provider.assert_not_called()
        for collection, field in (("research_based_picks", "player_or_team"), ("research_based_touchdown_scorers", "player")):
            selections = result[collection]
            self.assertEqual(len(selections), 3)
            self.assertNotIn(subject, [s[field] for s in selections])
            pick = next(s for s in selections if s[field] == risky)
            self.assertTrue(pick["rest_risk"])
            self.assertIn("CONDITIONAL", pick["risk_factors"])
            self.assertIn("may have limited snaps", pick["risk_factors"])
            self.assertIsNone(pick["availability_contingency"]["reserve"])
        with tempfile.TemporaryDirectory() as directory, patch("main.application_directory", return_value=Path(directory)):
            workbook = load_workbook(main.write_workbook([GAME], [result], 2026, 16))
            try:
                self.assertTrue(any("LATE-SEASON PLAYOFF / STARTER WORKLOAD CONTEXT" in str(c.value) for c in workbook.worksheets[1]["A"]))
                self.assertTrue(any(c.hyperlink and c.hyperlink.target == "https://example.com/rest" for c in workbook.worksheets[1]["A"]))
                shortlist = list(workbook["Best Overall Bets"].values)[4:]
                self.assertTrue(all("CONDITIONAL" in str(p[12]) for p in shortlist if p[4] == risky))
            finally:
                workbook.close()

    def test_main_records_paired_history_in_workbook_without_second_ai_request(self):
        from research_history import history_rows, DB_NAME
        game = {**GAME, "event_id": "1234567", "event_start_utc": "2099-12-27T18:00:00Z",
                "away_team_id": "1", "home_team_id": "2"}
        def select(_instructions, _prefix, **kwargs):
            _, prompt = kwargs["prompt_factory"]("groq")
            evidence = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":')]
            return [({"picks": [{"id": r["o"][0][0], "factors": []} for r in evidence if "o" in r][:3],
                      "touchdown_scorers": [{"id": r["id"], "factors": ["S"]} for r in evidence if "td" in r][:3]},
                     "groq")], [], ["groq"]
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch("main.application_directory", return_value=Path(directory)))
            stack.enter_context(patch("main.fetch_scoreboard", return_value={}))
            stack.enter_context(patch("main.extract_games", return_value=([game], 2099, 16)))
            stack.enter_context(patch("main.collect_game_research", side_effect=collector_fixture))
            stack.enter_context(patch("main.ProgressWindow"))
            stack.enter_context(patch("main.show_macos_alert"))
            stack.enter_context(patch("sys.argv", ["main.py", "--no-gui", "--week", "16", "--no-odds-api"]))
            provider = stack.enter_context(patch.object(ai_analysis, "generate_json_ensemble", side_effect=select))
            odds = stack.enter_context(patch.object(sportsbook_odds, "_request_json"))
            result_fetch = stack.enter_context(patch("main._get_json"))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main.main(), 0)
            provider.assert_called_once()
            odds.assert_not_called()
            result_fetch.assert_not_called()
            rows = history_rows(Path(directory) / DB_NAME)
            self.assertEqual(len(rows), 16)
            self.assertEqual({row["strategy"] for row in rows}, {"AI-assisted", "Paired baseline"})
            self.assertTrue(all(row["outcome"] == "Pending" for row in rows))
            workbook = load_workbook(Path(directory) / "NFL_Weekly_Matchups.xlsx")
            try:
                self.assertIn("Historical Results", workbook.sheetnames)
                self.assertTrue(any(row[0] == "AI-assisted" for row in workbook["Historical Results"].values))
            finally:
                workbook.close()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main.main(), 0)
            self.assertEqual(len(history_rows(Path(directory) / DB_NAME)), 16)

    def test_no_sources_or_no_valid_stats_never_fabricates_picks(self):
        research = collector_fixture()
        research["sources"] = []
        with patch.object(ai_analysis, "generate_json_ensemble", return_value=([(response(), "groq")], [], ["groq"])):
            result = ai_analysis.analyze_game(GAME, research)
        self.assertEqual(result["research_based_picks"], [])
        self.assertEqual(result["research_eligible_players"], 0)
        self.assertEqual(result["research_based_touchdown_scorers"], [])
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

    def test_no_ai_never_calls_provider(self):
        research = collector_fixture()
        research["ai_enabled"] = False
        with patch.object(ai_analysis, "generate_json_ensemble") as provider:
            result = ai_analysis.analyze_game(GAME, research)
        provider.assert_not_called()
        self.assertEqual(len(result["research_based_picks"]), 5)
        self.assertEqual(len(result["research_based_touchdown_scorers"]), 3)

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
