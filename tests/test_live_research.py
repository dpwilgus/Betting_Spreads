import json
import unittest
from unittest.mock import patch

from live_research import (
    _compact_pickcenter,
    _compact_summary,
    _compact_team_stats,
    _compact_tree,
    _confirmed_starting_qb_news,
    _core_team_injuries,
    _extract_depth_chart_ids,
    _extract_recent_team_results,
    _extract_ats_summaries,
    _select_research_players,
    collect_game_research,
    reset_research_cache,
)


class LiveResearchTests(unittest.TestCase):

    def setUp(self):
        # These tests use supplied ESPN fixtures; avoid live RSS requests and
        # timing-dependent headlines. Test role/news parsing separately.
        rss = patch("live_research._collect_independent_news", return_value=([], []))
        rss.start()
        self.addCleanup(rss.stop)

    def test_dated_team_news_confirms_starting_qb_without_injury_report(self):
        result = _confirmed_starting_qb_news("Tyler Shough", [{
            "headline": "Saints name Tyler Shough to start Sunday",
            "description": "The rookie is set to start against Cincinnati.",
            "published": "2026-11-28T18:00:00Z",
            "url": "https://www.espn.com/nfl/story/example",
        }], opponent_name="Cincinnati Bengals")
        self.assertIsNotNone(result)
        self.assertEqual(result["published"], "2026-11-28T18:00:00Z")

    def test_starter_news_is_bound_to_named_quarterback_and_current_opponent(self):
        article = {
            "headline": "Mills will not be starting; Stroud will be starting",
            "description": "Stroud will start against the Bengals this Sunday.",
            "published": "2026-11-28T18:00:00Z",
        }
        self.assertIsNone(_confirmed_starting_qb_news(
            "Davis Mills", [article], opponent_name="Cincinnati Bengals"
        ))
        self.assertIsNotNone(_confirmed_starting_qb_news(
            "C.J. Stroud", [article], opponent_name="Cincinnati Bengals"
        ))
        prior_matchup = {
            "headline": "Tyler Shough will start against the Cowboys",
            "description": "The Saints face the Bengals this week.",
            "published": "2026-11-28T18:00:00Z",
        }
        self.assertIsNone(_confirmed_starting_qb_news(
            "Tyler Shough", [prior_matchup], opponent_name="Cincinnati Bengals"
        ))

    def test_injury_supersession_requires_newer_full_timestamps(self):
        from live_research import _is_newer_full_timestamp

        self.assertTrue(_is_newer_full_timestamp(
            "2026-11-30T18:00:00Z", "2026-11-30T10:00:00Z"
        ))
        self.assertFalse(_is_newer_full_timestamp(
            "2026-11-30T10:00:00Z", "2026-11-30T18:00:00Z"
        ))
        self.assertFalse(_is_newer_full_timestamp(
            "2026-11-30T18:00:00Z", "2026-11-30"
        ))

    def test_starter_news_normalizes_vs_period_and_checks_later_player_clause(self):
        article = {
            "headline": "C.J. Stroud will start. Stroud will start vs. Cowboys",
            "description": "Houston expects him to lead the offense.",
            "published": "2026-11-30T18:00:00Z",
        }
        result = _confirmed_starting_qb_news(
            "C.J. Stroud", [article], opponent_name="Dallas Cowboys"
        )
        self.assertIsNotNone(result)

    def test_recent_team_results_accept_object_shaped_espn_scores(self):
        payload = {"events": [{
            "date": "2026-11-22T18:00Z",
            "competitions": [{
                "status": {"type": {"state": "post"}},
                "competitors": [
                    {"team": {"id": "18", "displayName": "Saints"},
                     "score": {"value": "24", "displayValue": "24"}, "homeAway": "home"},
                    {"team": {"id": "4", "displayName": "Falcons"},
                     "score": {"value": "17", "displayValue": "17"}, "homeAway": "away"},
                ],
            }],
        }]}
        result = _extract_recent_team_results(payload, "18")
        self.assertEqual(result[0]["team_score"], 24)
        self.assertEqual(result[0]["opponent_score"], 17)

    def test_research_returns_candidate_and_source_metadata_even_without_event_id(self):
        result = collect_game_research({"Away Team": "Saints", "Home Team": "Bengals"})
        self.assertIn("selected_player_candidates", result)
        self.assertIn("team_statistics", result)
        self.assertIn("roster_quarterbacks_by_team", result)
        self.assertIn("confirmed_starting_qbs", result)
        self.assertIn("RESEARCH SOURCE INDEX", result["research_text"])
        self.assertIn("news_evidence_text", result)
        self.assertNotIn("ESPN CURRENT-SEASON PLAYER GAME LOGS", result["news_evidence_text"])
        self.assertTrue(any(source["url"].endswith("/scoreboard") for source in result["sources"]))

    def test_recent_team_results_extract_completed_scores_only(self):
        payload = {"events": [{
            "date": "2026-11-22T18:00Z",
            "competitions": [{
                "status": {"type": {"state": "post"}},
                "competitors": [
                    {"team": {"id": "18", "displayName": "Saints"}, "score": "24", "homeAway": "home"},
                    {"team": {"id": "4", "displayName": "Falcons"}, "score": "17", "homeAway": "away"},
                ],
            }],
        }, {
            "date": "2026-11-29T18:00Z",
            "competitions": [{
                "status": {"type": {"state": "pre"}},
                "competitors": [
                    {"team": {"id": "18", "displayName": "Saints"}, "score": "0"},
                    {"team": {"id": "4", "displayName": "Falcons"}, "score": "0"},
                ],
            }],
        }]}
        result = _extract_recent_team_results(payload, "18")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["team_score"], 24)
        self.assertEqual(result[0]["opponent_score"], 17)
        self.assertEqual(result[0]["result"], "W")

    def test_ats_summary_extractor_keeps_season_and_last_five_records(self):
        payload = {"records": [
            {"name": "Overall ATS", "summary": "7-4-0"},
            {"name": "Last 5 ATS", "summary": "3-2-0"},
        ]}
        result = _extract_ats_summaries(payload)
        self.assertEqual(result[0]["record"], "7-4-0")
        self.assertEqual(result[1]["record"], "3-2-0")

    def test_depth_chart_string_positions_preserve_true_qb1_order(self):
        roster = [
            {"id": "mills", "name": "Davis Mills", "position": "QB"},
            {"id": "stroud", "name": "C.J. Stroud", "position": "QB"},
            {"id": "marks", "name": "Woody Marks", "position": "RB"},
        ]
        depth = {"depthCharts": [{"positions": {
            "quarterback": {
                "position": "Quarterback",
                "athletes": [
                    {"rank": 1, "athlete": {"id": "stroud", "displayName": "C.J. Stroud"}},
                    {"rank": 2, "athlete": {"id": "mills", "displayName": "Davis Mills"}},
                ],
            },
            "runningBack": {
                "position": "RB",
                "athletes": [{"rank": 1, "athlete": {"id": "marks", "displayName": "Woody Marks"}}],
            },
        }}]}

        ids = _extract_depth_chart_ids(depth)
        self.assertEqual(ids["QB"], ["stroud", "mills"])
        selected = _select_research_players(roster, depth)
        quarterbacks = [player["name"] for player in selected if player["position"] == "QB"]
        self.assertEqual(quarterbacks, ["C.J. Stroud"])


    def test_compact_tree_removes_unneeded_fields_and_limits_lists(self):
        data = {
            "name": "Example",
            "irrelevant": "Remove this",
            "items": [{"name": f"Player {i}"} for i in range(12)],
        }

        result = _compact_tree(data)

        self.assertEqual(result["name"], "Example")
        self.assertNotIn("irrelevant", result)
        self.assertEqual(len(result["items"]), 8)

    def test_pickcenter_preserves_market_quotes_and_timestamp(self):
        result = _compact_pickcenter(
            {"pickcenter": [{
                "provider": {"name": "Test Sportsbook"},
                "pointSpread": {
                    "away": {
                        "open": {"line": -3.5, "odds": -110},
                        "close": {"line": -4, "odds": -115},
                    }
                },
                "total": {
                    "over": {"close": {"line": 45.5, "odds": -105}}
                },
            }]},
            "2026-11-12T04:00:00+00:00",
        )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["provider"], "Test Sportsbook")
        self.assertEqual(result[0]["spread"]["away"]["open"]["line"], -3.5)
        self.assertEqual(result[0]["spread"]["away"]["close"]["line"], -4)
        self.assertEqual(result[0]["retrieved_at_utc"], "2026-11-12T04:00:00+00:00")

    def test_summary_drops_oversized_historical_sections_before_market_data(self):
        with patch("live_research.SUMMARY_MAX_CHARS", 500):
            self._assert_oversized_summary_is_compacted()

    def _assert_oversized_summary_is_compacted(self):
        nested = {"name": "x" * 220}
        for _ in range(4):
            nested = {"name": "Recent game", "items": [nested.copy() for _ in range(8)]}
        payload = {
            "header": {
                "id": "event-1",
                "competitions": [{
                    "date": "2026-11-15T18:00Z",
                    "competitors": [
                        {"team": {"id": "1", "displayName": "Away"}},
                        {"team": {"id": "2", "displayName": "Home"}},
                    ],
                }],
            },
            "lastFiveGames": [nested.copy() for _ in range(8)],
            "againstTheSpread": [
                {"name": "ATS record", "summary": "y" * 220}
                for _ in range(8)
            ],
            "pickcenter": [{
                "provider": {"name": "Verified Book"},
                "pointSpread": {
                    "away": {"close": {"line": -3.5, "odds": -110}}
                },
            }],
        }
        result = json.loads(_compact_summary(payload, "2026-11-12T23:00:00+00:00"))

        self.assertIn("header", result)
        self.assertIn("pickcenter_markets", result)
        self.assertEqual(result["pickcenter_markets"][0]["provider"], "Verified Book")
        self.assertIn("recent_games", result["omitted_oversized_sections"])
        self.assertLessEqual(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))),
            12000,
        )

    def test_team_stats_keep_relevant_current_season_fields(self):
        result = _compact_team_stats({
            "results": {
                "stats": {
                    "displayName": "Example Team",
                    "categories": [
                        {
                            "name": "passing",
                            "stats": [
                                {"name": "completionPct", "displayValue": "65%"},
                                {"name": "passingYardsPerGame", "displayValue": "240", "rankDisplayValue": "32nd"},
                                {"name": "unneededField", "displayValue": "999"},
                            ],
                        }
                    ],
                }
            }
        })

        self.assertEqual(result["team"], "Example Team")
        self.assertEqual(
            len(result["categories"]["passing"]), 2
        )
        self.assertEqual(result["categories"]["passing"][1]["rank"], "32nd")
        self.assertNotIn(
            "unneededField",
            [item["name"] for item in result["categories"]["passing"]],
        )

    def test_core_injuries_preserve_practice_status_conflict(self):
        _core_team_injuries.cache_clear()

        responses = [
            {"items": [{"$ref": "injury-record-url"}]},
            {
                "status": "Questionable",
                "date": "2026-11-11",
                "shortComment": "Full participant in practice " + ("detail " * 80),
                "athlete": {"$ref": "athlete-url"},
                "details": {"type": "Hamstring", "location": "Leg"},
            },
            {
                "displayName": "Example Player",
                "position": {"abbreviation": "WR"},
            },
        ]

        with patch(
            "live_research._get_json",
            side_effect=responses,
        ) as get_json:
            result = _core_team_injuries("123")

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["player"], "Example Player")
        self.assertEqual(result[0]["position"], "WR")
        self.assertEqual(result[0]["status"], "Questionable")
        self.assertTrue(result[0]["practice_status_conflict"])
        self.assertEqual(len(result[0]["comment"]), 180)
        self.assertEqual(get_json.call_count, 3)

        _core_team_injuries.cache_clear()

    def test_player_research_and_injuries_precede_team_statistics(self):
        summary = {
            "header": {
                "id": "event-1",
                "competitions": [{
                    "date": "2026-11-15T18:00Z",
                    "competitors": [
                        {"team": {"id": "1", "displayName": "Away"}},
                        {"team": {"id": "2", "displayName": "Home"}},
                    ],
                }],
            },
            "injuries": [{
                "athlete": {"displayName": "Injured Player"},
                "status": "Questionable",
                "details": {"type": "Ankle"},
            }],
        }
        with patch("live_research._get_json", return_value=summary), patch(
            "live_research._team_statistics",
            side_effect=[{"team": "Away"}, {"team": "Home"}],
        ), patch(
            "live_research._team_roster_players", return_value=tuple()
        ), patch(
            "live_research._core_team_injuries",
            side_effect=[
                [{"player": "Away Player", "status": "Out"}],
                [{"player": "Home Player", "status": "Questionable"}],
            ],
        ):
            result = collect_game_research({
                "event_id": "event-1",
                "Away Team": "Away",
                "Home Team": "Home",
                "away_team_id": "1",
                "home_team_id": "2",
            })

        research = result["research_text"]
        self.assertIn("ESPN CURRENT PLAYER INJURIES", research)
        self.assertIn("ESPN CURRENT-SEASON TEAM STATISTICS", research)
        self.assertIn("ESPN GAME SUMMARY INJURY DATA", research)
        self.assertIn("MARKET DATA RULE", research)

    def test_team_statistics_are_cached_across_matchups(self):
        from live_research import _team_statistics

        _team_statistics.cache_clear()
        payload = {
            "results": {
                "stats": {
                    "displayName": "Example Team",
                    "categories": [{
                        "name": "passing",
                        "stats": [{
                            "name": "passingYardsPerGame",
                            "displayValue": "240",
                        }],
                    }],
                }
            }
        }

        with patch("live_research._get_json", return_value=payload) as get_json:
            first = _team_statistics("123")
            second = _team_statistics("123")

        self.assertEqual(first, second)
        self.assertEqual(first["team"], "Example Team")
        get_json.assert_called_once()
        _team_statistics.cache_clear()

    def test_reset_research_cache_clears_team_and_injury_data(self):
        from live_research import _team_statistics

        with patch("live_research._get_json", side_effect=[
            {"results": {"stats": {"displayName": "Team", "categories": []}}},
            {"items": []},
        ]):
            _team_statistics("123")
            _core_team_injuries("123")

        from live_research import _player_gamelog, _team_depth_chart, _team_roster_players

        self.assertEqual(_team_statistics.cache_info().currsize, 1)
        self.assertEqual(_core_team_injuries.cache_info().currsize, 1)

        reset_research_cache()

        self.assertEqual(_team_statistics.cache_info().currsize, 0)
        self.assertEqual(_team_roster_players.cache_info().currsize, 0)
        self.assertEqual(_team_depth_chart.cache_info().currsize, 0)
        self.assertEqual(_player_gamelog.cache_info().currsize, 0)
        self.assertEqual(_core_team_injuries.cache_info().currsize, 0)


    def test_roster_player_extractor_keeps_ids_and_inherited_positions(self):
        from live_research import _extract_roster_players

        players = _extract_roster_players({
            "athletes": [{
                "position": {"abbreviation": "WR"},
                "items": [
                    {"id": "101", "fullName": "Receiver One"},
                    {"id": "102", "displayName": "Receiver Two"},
                ],
            }, {
                "position": {"abbreviation": "QB"},
                "items": [{"id": "201", "fullName": "Quarterback One"}],
            }],
        })

        self.assertEqual(
            players,
            [
                {"id": "101", "name": "Receiver One", "position": "WR"},
                {"id": "102", "name": "Receiver Two", "position": "WR"},
                {"id": "201", "name": "Quarterback One", "position": "QB"},
            ],
        )

    def test_player_gamelog_joins_stat_arrays_to_recent_game_metadata(self):
        from live_research import _normalize_player_gamelog

        payload = {
            "names": ["passingYards", "passingTouchdowns", "rushingYards"],
            "labels": ["YDS", "TD", "RUSH YDS"],
            "displayNames": ["Passing Yards", "Passing TD", "Rushing Yards"],
            "events": {
                "g1": {
                    "week": 9, "gameDate": "2026-11-08", "atVs": "vs",
                    "gameResult": "W", "score": "24-17",
                    "opponent": {"displayName": "Rams"},
                },
                "g2": {
                    "week": 8, "gameDate": "2026-11-01", "atVs": "@",
                    "gameResult": "L", "score": "20-27",
                    "opponent": {"displayName": "Eagles"},
                },
            },
            "seasonTypes": [{
                "categories": [{
                    "displayName": "Regular Season Stats",
                    "events": [
                        {"eventId": "g1", "stats": ["274", "2", "35"]},
                        {"eventId": "g2", "stats": ["217", "1", "23"]},
                    ],
                    "totals": ["491", "3", "58"],
                }],
            }],
            "filters": [{"unneeded": "metadata"}],
        }
        result = _normalize_player_gamelog(payload)
        self.assertEqual(result["games_available"], 2)
        self.assertEqual(result["recent_games"][0]["opponent"], "Rams")
        self.assertEqual(result["recent_games"][0]["stats"]["passingYards"], "274")
        self.assertEqual(
            result["season_totals"]["Regular Season Stats"]["passingTouchdowns"],
            "3",
        )
        self.assertNotIn("filters", result)

    def test_player_gamelog_keeps_only_five_most_recent_games(self):
        from live_research import _normalize_player_gamelog

        events = {
            f"g{i}": {"week": i, "gameDate": f"2026-10-{i:02d}", "opponent": {"displayName": f"Team {i}"}}
            for i in range(1, 9)
        }
        payload = {
            "names": ["receivingYards"], "labels": ["YDS"],
            "displayNames": ["Receiving Yards"], "events": events,
            "seasonTypes": [{
                "categories": [{
                    "displayName": "Regular Season Stats",
                    "events": [{"eventId": f"g{i}", "stats": [str(i * 10)]} for i in range(1, 9)],
                    "totals": ["360"],
                }],
            }],
        }
        result = _normalize_player_gamelog(payload)
        self.assertEqual(len(result["recent_games"]), 5)
        self.assertEqual(result["recent_games"][0]["week"], 8)
        self.assertEqual(result["games_available"], 8)

    def test_player_gamelog_is_compacted_and_cached(self):
        from live_research import _player_gamelog

        _player_gamelog.cache_clear()
        payload = {
            "labels": ["OPP", "PASS YDS", "RUSH YDS"],
            "events": [{"name": f"Week {week}", "stats": [250, 12]} for week in range(10)],
            "news": [{"headline": "Discarded"}],
        }
        with patch("live_research._get_json", return_value=payload) as get_json:
            first = _player_gamelog("12345", 2026)
            second = _player_gamelog("12345", 2026)

        self.assertEqual(first, second)
        self.assertEqual(len(first["events"]), 6)
        self.assertNotIn("news", first)
        get_json.assert_called_once()
        _player_gamelog.cache_clear()

    def test_select_research_players_limits_to_skill_position_leaders(self):
        from live_research import _select_research_players

        roster = [
            {"id": "1", "name": "Quarterback One", "position": "QB"},
            {"id": "2", "name": "RB1", "position": "RB"},
            {"id": "3", "name": "RB2", "position": "RB"},
            {"id": "4", "name": "Wideout One", "position": "WR"},
            {"id": "5", "name": "Tight End One", "position": "TE"},
            {"id": "6", "name": "K", "position": "K"},
        ]
        self.assertEqual(
            [player["name"] for player in _select_research_players(roster)],
            ["Quarterback One", "RB1", "RB2", "Wideout One", "Tight End One"],
        )


    def test_player_usage_research_excludes_backup_quarterbacks(self):
        from live_research import _select_research_players

        roster = [
            {"id": "qb1", "name": "Starting Quarterback", "position": "QB"},
            {"id": "qb2", "name": "Backup Quarterback", "position": "QB"},
            {"id": "rb1", "name": "Starting Running Back", "position": "RB"},
        ]
        chart = {"depthCharts": [{
            "positions": {
                "QB": {"position": {"abbreviation": "QB"}, "athletes": [
                    {"rank": 1, "athlete": {"id": "qb1"}},
                    {"rank": 2, "athlete": {"id": "qb2"}},
                ]},
                "RB": {"position": {"abbreviation": "RB"}, "athletes": [
                    {"rank": 1, "athlete": {"id": "rb1"}},
                ]},
            }
        }]}
        selected = _select_research_players(roster, chart)
        names = [player["name"] for player in selected]
        self.assertIn("Starting Quarterback", names)
        self.assertNotIn("Backup Quarterback", names)

    def test_collect_research_adds_player_game_logs_and_source_links(self):
        summary = {
            "header": {
                "competitions": [{
                    "competitors": [
                        {"team": {"id": "1", "displayName": "Away"}},
                        {"team": {"id": "2", "displayName": "Home"}},
                    ]
                }]
            }
        }
        roster = (
            {"id": "101", "name": "Away QB", "position": "QB"},
            {"id": "102", "name": "Away RB", "position": "RB"},
            {"id": "103", "name": "Away WR", "position": "WR"},
            {"id": "104", "name": "Away TE", "position": "TE"},
        )
        home_roster = tuple(
            {**player, "id": str(int(player["id"]) + 100), "name": player["name"].replace("Away", "Home")}
            for player in roster
        )
        with patch("live_research._get_json", return_value=summary), patch(
            "live_research._team_roster_players",
            side_effect=[roster, home_roster],
        ), patch(
            "live_research._team_depth_chart", return_value={}
        ), patch(
            "live_research._player_gamelog",
            return_value={"events": [{"name": "Week 10", "stats": [250, 2]}]},
        ), patch(
            "live_research._team_statistics",
            side_effect=[{"team": "Away"}, {"team": "Home"}],
        ), patch(
            "live_research._core_team_injuries",
            return_value=[],
        ):
            result = collect_game_research({
                "event_id": "event-1",
                "season": 2026,  # NFL season is not the current UTC calendar year.
                "Away Team": "Away",
                "Home Team": "Home",
                "away_team_id": "1",
                "home_team_id": "2",
                "Game Date (ET)": "Sunday",
            })

        self.assertIn("ESPN CURRENT-SEASON PLAYER GAME LOGS", result["research_text"])
        self.assertIn("usage_and_recent_stats", result["research_text"])
        self.assertNotIn("season_game_log", result["research_text"])
        self.assertIn("Away QB", result["research_text"])
        self.assertIn("Home TE", result["research_text"])
        player_sources = [
            source for source in result["sources"]
            if source["title"].startswith("ESPN player game log")
        ]
        self.assertEqual(len(player_sources), 8)
        self.assertTrue(all("/gamelog?season=2026" in item["url"] for item in player_sources))


    def test_player_log_errors_are_isolated_and_remaining_players_are_attempted(self):
        reset_research_cache()
        summary = {
            "header": {
                "competitions": [{
                    "competitors": [
                        {"team": {"id": "1", "displayName": "Away"}},
                        {"team": {"id": "2", "displayName": "Home"}},
                    ]
                }]
            }
        }
        roster = tuple(
            {"id": str(i), "name": f"Player {i}", "position": pos}
            for i, pos in enumerate(("QB", "RB", "WR", "TE"), 1)
        )
        with patch("live_research._get_json", return_value=summary), patch(
            "live_research._team_roster_players",
            side_effect=[roster, roster],
        ), patch(
            "live_research._team_depth_chart", return_value={}
        ), patch(
            "live_research._player_gamelog",
            side_effect=RuntimeError("ESPN player log unavailable"),
        ) as get_gamelog, patch(
            "live_research._team_statistics",
            return_value={"team": "Team"},
        ), patch(
            "live_research._core_team_injuries",
            return_value=[],
        ):
            result = collect_game_research({
                "event_id": "event-1",
                "Away Team": "Away",
                "Home Team": "Home",
                "away_team_id": "1",
                "home_team_id": "2",
            })

        self.assertEqual(get_gamelog.call_count, 8)
        self.assertNotIn("skipped after repeated ESPN player-log errors", result["research_text"])
        self.assertEqual(result["research_text"].count('"game_log_unavailable"'), 8)
        reset_research_cache()

    def test_newer_confirmed_starting_qb_news_overrides_older_injury_status(self):
        summary = {
            "header": {
                "competitions": [{
                    "competitors": [
                        {"team": {"id": "1", "displayName": "Away"}},
                        {"team": {"id": "2", "displayName": "Home"}},
                    ]
                }]
            }
        }
        roster = (
            {"id": "10", "name": "Veteran QB", "position": "QB"},
        )
        with patch("live_research._get_json", return_value=summary), patch(
            "live_research._team_roster_players", return_value=roster
        ), patch(
            "live_research._team_depth_chart", return_value={}
        ), patch(
            "live_research._player_gamelog",
            return_value={"games_available": 1, "season_totals": {"Regular Season Stats": {}}},
        ), patch(
            "live_research._core_team_injuries",
            side_effect=[
                [{"player": "Veteran QB", "position": "QB", "status": "Out",
                  "report_date": "2026-11-12T16:00:00Z", "comment": "Older status"}],
                [],
            ],
        ), patch(
            "live_research._team_news",
            side_effect=[
                {"articles": [{
                    "headline": "Veteran QB will start against Home this Sunday",
                    "description": "Coach confirms the veteran will start against Home.",
                    "published": "2026-11-13T16:00:00Z",
                    "url": "https://example.test/qb-news",
                }]},
                {"articles": []},
            ],
        ), patch(
            "live_research._team_statistics", return_value={"team": "Team"}
        ):
            result = collect_game_research({
                "event_id": "event-1", "Away Team": "Away", "Home Team": "Home",
                "away_team_id": "1", "home_team_id": "2",
            })

        self.assertFalse(any(
            item.get("player") == "Veteran QB" for item in result["injury_statuses"]
        ))
        self.assertIn("CONFIRMED STARTING QB ROLE", result["research_text"])
        self.assertIn("Veteran QB will start against Home this Sunday", result["research_text"])
        self.assertNotIn("Older status", result["research_text"])
        self.assertIn("https://example.test/qb-news", [source["url"] for source in result["sources"]])

    def test_latest_starter_conflicting_with_date_only_out_does_not_promote_older_qb(self):
        summary = {"header": {"competitions": [{"competitors": [
            {"team": {"id": "1", "displayName": "Away"}},
            {"team": {"id": "2", "displayName": "Home"}},
        ]}]}}
        roster = (
            {"id": "10", "name": "Aaron Older", "position": "QB"},
            {"id": "11", "name": "Brett Newer", "position": "QB"},
        )
        articles = [
            {"headline": "Aaron Older will start against Home this Sunday",
             "published": "2026-11-12T16:00:00Z", "url": "https://example.test/older"},
            {"headline": "Brett Newer will start against Home this Sunday",
             "published": "2026-11-13T16:00:00Z", "url": "https://example.test/newer"},
        ]
        with patch("live_research._get_json", return_value=summary), patch(
            "live_research._team_roster_players", side_effect=[roster, ()]), patch(
            "live_research._team_depth_chart", return_value={}), patch(
            "live_research._player_gamelog", return_value={"games_available": 1}), patch(
            "live_research._core_team_injuries", side_effect=[[
                {"player": "Brett Newer", "position": "QB", "status": "Out", "report_date": "2026-11-13"}
            ], []]), patch("live_research._team_news", side_effect=[{"articles": articles}, {"articles": []}]), patch(
            "live_research._team_statistics", return_value={"team": "Team"}):
            result = collect_game_research({"event_id": "event-conflict", "Away Team": "Away", "Home Team": "Home",
                                          "away_team_id": "1", "home_team_id": "2"})
        self.assertNotIn("Away", result["confirmed_starting_qbs"])
        self.assertTrue(any(item["player"] == "Brett Newer" and item["status"] == "Out"
                            for item in result["injury_statuses"]))
        self.assertIn("STARTING QB ROLE CONFLICT — Away", result["research_text"])
        self.assertNotIn("CONFIRMED STARTING QB ROLE — Away", result["research_text"])

    def test_latest_confirmation_selected_even_when_feed_is_out_of_order(self):
        reports = [
            {"headline": "Aaron Older will start against Home", "published": "2026-11-12T16:00:00Z"},
            {"headline": "Aaron Older will start against Home", "published": "2026-11-13T18:00:00+00:00"},
        ]
        result = _confirmed_starting_qb_news("Aaron Older", reports, opponent_name="Home")
        self.assertEqual(result["published"], "2026-11-13T18:00:00+00:00")

    def test_injury_subject_uses_verified_identity_outside_roster_without_becoming_prop_candidate(self):
        summary = {"header": {"competitions": [{"competitors": [
            {"team": {"id": "1", "displayName": "Away"}},
            {"team": {"id": "2", "displayName": "Home"}},
        ]}]}}
        roster = ({"id": "12", "name": "Healthy Receiver", "position": "WR"},)
        report = {"player": "Injured Receiver", "athlete_id": "42", "position": "WR",
                  "status": "Out", "report_date": "2026-11-13"}
        with patch("live_research._get_json", return_value=summary), patch(
            "live_research._team_roster_players", side_effect=[roster, ()]), patch(
            "live_research._team_depth_chart", return_value={}), patch(
            "live_research._player_gamelog", return_value={"games_available": 4}) as logs, patch(
            "live_research._core_team_injuries", side_effect=[[report], []]), patch(
            "live_research._team_news", side_effect=[{"articles": []}, {"articles": []}]), patch(
            "live_research._team_statistics", return_value={"team": "Team"}):
            result = collect_game_research({"event_id": "event-injured", "Away Team": "Away", "Home Team": "Home",
                                           "away_team_id": "1", "home_team_id": "2", "season": 2026})
        self.assertIn("42", [call.args[0] for call in logs.call_args_list])
        self.assertNotIn("Injured Receiver", [p["name"] for p in result["selected_player_candidates"]["Away"]])
        self.assertIn("ESPN injury-subject game log — Injured Receiver", [source["title"] for source in result["sources"]])
        self.assertIn("injury-subject workload evidence only; not a prop candidate", result["research_text"])

    def test_transient_player_log_error_is_retried_once(self):
        from live_research import _fetch_player_gamelog

        with patch("live_research._player_gamelog", side_effect=[
            TimeoutError("temporary timeout"), {"games_available": 1}
        ]) as fetch, patch("live_research.time.sleep"):
            result = _fetch_player_gamelog("123", 2026)
        self.assertEqual(result, {"games_available": 1})
        self.assertEqual(fetch.call_count, 2)


    def test_depth_chart_extractor_orders_players_by_position_rank(self):
        from live_research import _extract_depth_chart_ids

        result = _extract_depth_chart_ids({
            "depthCharts": [{
                "positions": {
                    "quarterback": {
                        "position": {"abbreviation": "QB"},
                        "athletes": [
                            {"rank": 2, "athlete": {"id": "qb2"}},
                            {"rank": 1, "athlete": {"id": "qb1"}},
                        ],
                    },
                    "runningBack": {
                        "position": {"abbreviation": "RB"},
                        "athletes": [
                            {"rank": 1, "athlete": {"id": "rb1"}},
                        ],
                    },
                },
            }],
        })
        self.assertEqual(result, {"QB": ["qb1", "qb2"], "RB": ["rb1"]})

    def test_player_selection_uses_depth_chart_and_current_roster_ids(self):
        from live_research import _select_research_players

        roster = [
            {"id": "qb2", "name": "Backup QB", "position": "QB"},
            {"id": "rb1", "name": "Starting RB", "position": "RB"},
            {"id": "qb1", "name": "Starting QB", "position": "QB"},
            {"id": "wr1", "name": "Starting WR", "position": "WR"},
            {"id": "te1", "name": "Starting TE", "position": "TE"},
        ]
        chart = {
            "depthCharts": [{
                "positions": {
                    "quarterback": {
                        "position": {"abbreviation": "QB"},
                        "athletes": [
                            {"rank": 1, "athlete": {"id": "qb1"}},
                            {"rank": 2, "athlete": {"id": "qb2"}},
                        ],
                    },
                    "runningBack": {
                        "position": {"abbreviation": "RB"},
                        "athletes": [{"rank": 1, "athlete": {"id": "rb1"}}],
                    },
                    "wideReceiver": {
                        "position": {"abbreviation": "WR"},
                        "athletes": [{"rank": 1, "athlete": {"id": "wr1"}}],
                    },
                    "tightEnd": {
                        "position": {"abbreviation": "TE"},
                        "athletes": [{"rank": 1, "athlete": {"id": "te1"}}],
                    },
                },
            }],
        }
        selected = _select_research_players(roster, chart)
        self.assertEqual(
            [player["name"] for player in selected],
            ["Starting QB", "Starting RB", "Starting WR", "Starting TE"],
        )

    def test_player_selection_includes_multiple_running_backs_and_receivers(self):
        from live_research import _select_research_players

        roster = [
            {"id": "qb1", "name": "QB1", "position": "QB"},
            {"id": "rb1", "name": "RB1", "position": "RB"},
            {"id": "rb2", "name": "RB2", "position": "RB"},
            {"id": "rb3", "name": "RB3", "position": "RB"},
            {"id": "wr1", "name": "WR1", "position": "WR"},
            {"id": "wr2", "name": "WR2", "position": "WR"},
            {"id": "wr3", "name": "WR3", "position": "WR"},
            {"id": "te1", "name": "TE1", "position": "TE"},
        ]
        positions = {}
        for position, ids in {
            "QB": ["qb1"], "RB": ["rb1", "rb2", "rb3"],
            "WR": ["wr1", "wr2", "wr3"], "TE": ["te1"],
        }.items():
            positions[position.lower()] = {
                "position": {"abbreviation": position},
                "athletes": [
                    {"rank": rank, "athlete": {"id": athlete_id}}
                    for rank, athlete_id in enumerate(ids, 1)
                ],
            }
        selected = _select_research_players(
            roster, {"depthCharts": [{"positions": positions}]}
        )
        self.assertEqual(
            [player["name"] for player in selected],
            ["QB1", "RB1", "RB2", "RB3", "WR1", "WR2", "WR3", "TE1"],
        )

    def test_player_gamelog_compaction_keeps_role_relevant_usage_only(self):
        from live_research import _compact_player_gamelog

        compact = _compact_player_gamelog({
            "games_available": 5,
            "season_totals": {"Regular Season Stats": {
                "receivingTargets": "42", "receptions": "31",
                "receivingYards": "390", "receivingTouchdowns": "3",
                "rushingAttempts": "2", "rushingYards": "8",
                "passingAttempts": "0", "interceptions": "0",
                "longReception": "55",
            }},
            "recent_games": [
                {"week": week, "date": f"2026-11-{week:02d}",
                 "opponent": "Opponent", "result": "W",
                 "stats": {"receivingTargets": "8", "receptions": "6",
                           "receivingYards": "75", "receivingTouchdowns": "1",
                           "longReception": "30"}}
                for week in range(1, 6)
            ],
        }, "WR")
        self.assertEqual(compact["usage_status"], "established_volume")
        self.assertEqual(compact["season"]["receivingTargets"], "42")
        self.assertNotIn("passingAttempts", compact["season"])
        self.assertEqual(compact["recent"][0]["stats"]["longReception"], "30")
        self.assertEqual(len(compact["recent"]), 3)


    def test_summary_injuries_are_retained_when_only_one_team_has_core_injuries(self):
        summary = {
            "header": {
                "competitions": [{
                    "competitors": [
                        {"team": {"id": "1", "displayName": "Away"}},
                        {"team": {"id": "2", "displayName": "Home"}},
                    ]
                }]
            },
            "injuries": [{
                "displayName": "Summary Injury Player",
                "status": {"type": "questionable"},
            }],
        }

        core_injury = [{
            "player": "Core Injury Player",
            "status": "Out",
        }]

        with patch(
            "live_research._get_json",
            side_effect=[
                summary,
                {"results": {"stats": {"displayName": "Away", "categories": []}}},
                {"results": {"stats": {"displayName": "Home", "categories": []}}},
            ],
        ), patch(
            "live_research._team_roster_players", return_value=tuple()
        ), patch(
            "live_research._core_team_injuries",
            side_effect=[core_injury, []],
        ):
            result = collect_game_research({
                "event_id": "401873052",
                "Away Team": "Away",
                "Home Team": "Home",
                "Game Date (ET)": "Sunday",
                "Betting Line": "Unavailable",
            })

        self.assertIn("Core Injury Player", result["research_text"])
        self.assertIn("Summary Injury Player", result["research_text"])
        self.assertEqual(result["injury_statuses"][0]["player"], "Core Injury Player")
        self.assertEqual(result["injury_statuses"][0]["status"], "Out")


    def test_core_injuries_searches_beyond_first_twelve_records(self):
        _core_team_injuries.cache_clear()
        items = [{"$ref": f"active-record-{index}"} for index in range(12)]
        items.append({"$ref":"jacobs-record"})
        responses = [{"items":items}]
        responses.extend({"status":"Active"} for _ in range(12))
        responses.extend([
            {
                "status":"Out","date":"2026-11-13","shortComment":"Finger surgery",
                "athlete":{"$ref":"jacobs-athlete"},
            },
            {"displayName":"Josh Jacobs","position":{"abbreviation":"RB"}},
        ])
        with patch("live_research._get_json", side_effect=responses) as get_json:
            result = _core_team_injuries("123")
        self.assertEqual([item["player"] for item in result], ["Josh Jacobs"])
        self.assertEqual(result[0]["status"], "Out")
        self.assertEqual(get_json.call_count, 15)
        _core_team_injuries.cache_clear()


    def test_select_research_players_fills_secondary_roles_from_roster(self):
        from live_research import _select_research_players

        roster = [
            {"id":"1","name":"Quarterback One","position":"QB"},
            {"id":"2","name":"RB One","position":"RB"},
            {"id":"3","name":"RB Two","position":"RB"},
            {"id":"4","name":"WR One","position":"WR"},
            {"id":"5","name":"WR Two","position":"WR"},
            {"id":"6","name":"Tight End One","position":"TE"},
        ]
        depth = {
            "depthCharts":[{
                "positions":{
                    "QB":{"position":{"abbreviation":"QB"},"athletes":[{"rank":1,"athlete":{"id":"1"}}]},
                    "RB":{"position":{"abbreviation":"RB"},"athletes":[{"rank":1,"athlete":{"id":"2"}}]},
                    "WR":{"position":{"abbreviation":"WR"},"athletes":[{"rank":1,"athlete":{"id":"4"}}]},
                    "TE":{"position":{"abbreviation":"TE"},"athletes":[{"rank":1,"athlete":{"id":"6"}}]},
                }
            }]
        }
        selected = _select_research_players(roster, depth)
        self.assertEqual(
            [player["name"] for player in selected],
            ["Quarterback One","RB One","RB Two","WR One","WR Two","Tight End One"],
        )


    def test_placeholder_depth_chart_label_does_not_block_roster_receiver(self):
        from live_research import _select_research_players

        roster = [
            {"id":"qb","name":"Quarterback One","position":"QB"},
            {"id":"rb","name":"Running Back One","position":"RB"},
            {"id":"wr1","name":"Jordan Addison","position":"WR"},
            {"id":"wr2","name":"Justin Jefferson","position":"WR"},
            {"id":"te","name":"Tight End One","position":"TE"},
        ]
        chart = {"depthCharts":[{
            "positions":{
                "QB":{"position":{"abbreviation":"QB"},"athletes":[{"rank":1,"athlete":{"id":"qb"}}]},
                "RB":{"position":{"abbreviation":"RB"},"athletes":[{"rank":1,"athlete":{"id":"rb"}}]},
                "WR":{"position":{"abbreviation":"WR"},"athletes":[
                    {"rank":1,"athlete":{"id":"wr1"}},
                    {"rank":2,"athlete":{"id":"placeholder"}},
                ]},
                "TE":{"position":{"abbreviation":"TE"},"athletes":[{"rank":1,"athlete":{"id":"te"}}]},
            }
        }]}
        roster_with_placeholder = roster + [
            {"id":"placeholder","name":"Wide Receiver","position":"WR"}
        ]
        selected = _select_research_players(roster_with_placeholder, chart)
        self.assertIn("Justin Jefferson", [item["name"] for item in selected])
        self.assertNotIn("Wide Receiver", [item["name"] for item in selected])

    def test_compact_injury_prompt_limits_long_report_payload(self):
        from live_research import _compact_injury_prompt_reports

        reports = [
            {"player":f"Player {i}","position":"LB","status":"Out",
             "report_date":f"2026-11-{i:02d}","comment":"x"*200,
             "injury_details":{"type":"Knee"}}
            for i in range(1,12)
        ]
        compact = _compact_injury_prompt_reports(reports, limit=8)
        self.assertEqual(len(compact), 8)
        self.assertLess(len(str(compact)), len(str(reports)))
        self.assertEqual(compact[0]["player"], "Player 11")


    def test_prompt_compaction_preserves_core_evidence_and_venue(self):
        from ai_analysis import _bounded_research_text

        summary = {
            "header": {"id": "event-1"},
            "game_info": {"venue": {"fullName": "Munich Stadium"}},
            "pickcenter_markets": [{"provider": "Book", "spread": {"home": {"close": {"line": -2.5}}}}],
            "recent_games": [{"summary": "x" * 5000}],
        }
        research = "\n\n".join([
            "INDEPENDENT LIVE NFL RESEARCH",
            "ESPN MATCHUP, PLAYER, INJURY, MARKET AND RECENT-GAME DATA: "
            + json.dumps(summary),
            "ESPN CURRENT-SEASON PLAYER GAME LOGS — Away (selected): "
            + '[{"player":"Away Player","stats":"' + ("A" * 350) + '"}]',
            "ESPN CURRENT-SEASON PLAYER GAME LOGS — Home (selected): "
            + '[{"player":"Home Player","stats":"' + ("B" * 350) + '"}]',
            "ESPN CURRENT PLAYER INJURIES — Away: " + ("I" * 250),
            "ESPN RECENT TEAM NEWS — Home: " + ("N" * 250),
            "ESPN CURRENT-SEASON TEAM STATISTICS — Away: " + ("T" * 250),
            "RESEARCH SOURCE INDEX:\\n"
            "- ESPN player game log — Away Player: https://example.test/away-log\\n"
            "- ESPN player game log — Home Player: https://example.test/home-log",
        ])
        with patch("ai_analysis.MAX_RESEARCH_PROMPT_CHARS", 2500):
            prompt, truncated = _bounded_research_text(research)

        self.assertFalse(truncated)
        self.assertIn("PLAYER GAME LOGS — Away", prompt)
        self.assertIn("PLAYER GAME LOGS — Home", prompt)
        self.assertIn("CURRENT PLAYER INJURIES", prompt)
        self.assertIn("RECENT TEAM NEWS", prompt)
        self.assertIn("Munich Stadium", prompt)
        self.assertIn("pickcenter_markets", prompt)
        self.assertNotIn("recent_games", prompt)

    def test_prompt_trimming_keeps_both_teams_player_logs_before_injuries(self):
        from ai_analysis import _bounded_research_text

        research = "\n\n".join([
            "INDEPENDENT LIVE NFL RESEARCH",
            "CURRENT ESPN ACTIVE TEAM ROSTER — Minnesota Vikings: " + ("R"*2500),
            "ESPN MATCHUP, PLAYER, INJURY, MARKET AND RECENT-GAME DATA: " + ("S"*2000),
            "ESPN CURRENT-SEASON PLAYER GAME LOGS — Minnesota Vikings (selected): "
            + '[{"player":"Vikings Player","stats":"' + ("M"*5000) + '"}]',
            "ESPN CURRENT-SEASON PLAYER GAME LOGS — Green Bay Packers (selected): "
            + '[{"player":"Packers Player","stats":"' + ("G"*5000) + '"}]',
            "ESPN CURRENT-SEASON TEAM STATISTICS — Minnesota Vikings: " + ("T"*1000),
            "ESPN CURRENT PLAYER INJURIES — Minnesota Vikings: " + ("I"*4000),
            "RESEARCH SOURCE INDEX:\\n"
            "- ESPN player game log — Vikings Player: https://example.test/vikings-log\\n"
            "- ESPN player game log — Packers Player: https://example.test/packers-log",
        ])
        with patch("ai_analysis.MAX_RESEARCH_PROMPT_CHARS", 15000):
            prompt, truncated = _bounded_research_text(research)
        self.assertTrue(truncated)
        self.assertIn("PLAYER GAME LOGS — Minnesota Vikings", prompt)
        self.assertIn("PLAYER GAME LOGS — Green Bay Packers", prompt)
        self.assertNotIn("CURRENT ESPN ACTIVE TEAM ROSTER", prompt)


    def test_injury_replacement_candidates_are_added_beyond_position_caps(self):
        from live_research import _select_research_players

        roster = [
            {"id":"qb1","name":"Starter QB","position":"QB"},
            {"id":"qb2","name":"Backup QB","position":"QB"},
            {"id":"rb1","name":"RB One","position":"RB"},
            {"id":"rb2","name":"RB Two","position":"RB"},
            {"id":"rb3","name":"RB Three","position":"RB"},
            {"id":"wr1","name":"WR One","position":"WR"},
            {"id":"wr2","name":"WR Two","position":"WR"},
            {"id":"wr3","name":"WR Three","position":"WR"},
            {"id":"wr4","name":"WR Four","position":"WR"},
            {"id":"wr5","name":"WR Five","position":"WR"},
            {"id":"wr6","name":"WR Six","position":"WR"},
            {"id":"te1","name":"T.J. Hockenson","position":"TE"},
            {"id":"te2","name":"TE Two","position":"TE"},
            {"id":"te3","name":"Gavin Bartholomew","position":"TE"},
        ]
        depth = {"depthCharts":[{"positions":{
            position: {
                "position":{"abbreviation":position},
                "athletes":[{"rank":rank,"athlete":{"id":player["id"]}}
                            for rank, player in enumerate(
                                [p for p in roster if p["position"] == position], 1)],
            }
            for position in ("QB","RB","WR","TE")
        }}]}
        injuries = [{
            "player":"T.J. Hockenson","position":"TE","team":"Minnesota Vikings",
            "status":"Out",
        }]
        selected = _select_research_players(
            roster, depth, injuries, "Minnesota Vikings"
        )
        names = [item["name"] for item in selected]
        self.assertIn("Gavin Bartholomew", names)
        self.assertIn("WR Five", names)
        self.assertNotIn("WR Six", names)
        # QB1 only is researched; injury beneficiaries are added beyond
        # position caps without restoring routine backup-QB research.
        self.assertNotIn("Backup QB", names)
        self.assertEqual(len(names), 11)

    def test_injury_replacements_exclude_unavailable_players_and_stop_deep_chains(self):
        from live_research import _select_research_players

        roster = [
            {"id":"qb1","name":"QB One","position":"QB"},
            {"id":"te1","name":"TE Starter","position":"TE"},
            {"id":"te2","name":"TE Backup","position":"TE"},
            {"id":"te3","name":"TE Third","position":"TE"},
            {"id":"te4","name":"TE Fourth","position":"TE"},
            {"id":"te5","name":"TE Fifth","position":"TE"},
        ]
        chart = {"depthCharts":[{"positions":{
            "quarterback":{
                "position":{"abbreviation":"QB"},
                "athletes":[{"rank":1,"athlete":{"id":"qb1","displayName":"QB One"}}],
            },
            "tightEnd":{
                "position":{"abbreviation":"TE"},
                "athletes":[
                    {"rank":1,"athlete":{"id":"te1","displayName":"TE Starter"}},
                    {"rank":2,"athlete":{"id":"te2","displayName":"TE Backup"}},
                    {"rank":3,"athlete":{"id":"te3","displayName":"TE Third"}},
                    {"rank":4,"athlete":{"id":"te4","displayName":"TE Fourth"}},
                    {"rank":5,"athlete":{"id":"te5","displayName":"TE Fifth"}},
                ],
            },
        }}]}
        injuries = [
            {"player":"TE Starter","position":"TE","team":"Test Team","status":"Out"},
            {"player":"TE Backup","position":"TE","team":"Test Team","status":"Out"},
            {"player":"TE Third","position":"TE","team":"Test Team","status":"Injured Reserve"},
        ]

        selected = _select_research_players(roster, chart, injuries, "Test Team")
        names = [item["name"] for item in selected]

        self.assertNotIn("TE Starter", names)
        self.assertNotIn("TE Backup", names)
        self.assertNotIn("TE Third", names)
        self.assertIn("TE Fourth", names)
        self.assertNotIn("TE Fifth", names)

    def test_injury_impact_rejects_injured_player_as_own_beneficiary(self):
        from ai_analysis import _filter_injury_impacts

        data = {"injury_impact":[
            {
                "injured_player":"Jordan Addison","team":"Minnesota Vikings",
                "affected_player":"Jordan Addison","affected_team":"Minnesota Vikings",
                "impact_direction":"Mixed",
            },
            {
                "injured_player":"T.J. Hockenson","team":"Minnesota Vikings",
                "affected_player":"Gavin Bartholomew","affected_team":"Minnesota Vikings",
                "impact_direction":"Positive",
            },
        ]}
        statuses = [
            {"player":"Jordan Addison","team":"Minnesota Vikings","status":"Questionable"},
            {"player":"T.J. Hockenson","team":"Minnesota Vikings","status":"Out"},
        ]
        rosters = {"Minnesota Vikings":["Jordan Addison","Gavin Bartholomew"]}
        usage = {
            "gavinbartholomew":{"player":"Gavin Bartholomew","position":"TE"},
            "tjhockenson":{
                "player":"T.J. Hockenson","position":"TE",
                "season":{"gamesPlayed":8,"receivingTargets":40},
            },
        }
        gaps = _filter_injury_impacts(
            data, statuses, rosters, ("Minnesota Vikings","Green Bay Packers"),
            player_usage=usage,
        )
        self.assertEqual(len(data["injury_impact"]), 1)
        self.assertEqual(data["injury_impact"][0]["affected_player"], "Gavin Bartholomew")
        self.assertTrue(any("cannot be listed as their own beneficiary" in gap for gap in gaps))

    def test_injury_impact_rejects_irrelevant_backup_as_injury_cause(self):
        from ai_analysis import _filter_injury_impacts

        data = {"injury_impact":[{
            "injured_player":"Spencer Rattler","team":"New Orleans Saints",
            "affected_player":"Tyler Shough","affected_team":"New Orleans Saints",
            "impact_direction":"Positive","impact_type":"Injury",
        }]}
        statuses = [{
            "player":"Spencer Rattler","team":"New Orleans Saints",
            "status":"Out","position":"QB",
        }]
        rosters = {"New Orleans Saints":["Spencer Rattler","Tyler Shough"]}
        usage = {
            "tylershough":{
                "player":"Tyler Shough","position":"QB",
                "season":{"gamesPlayed":8,"passingAttempts":220},
            }
        }
        gaps = _filter_injury_impacts(
            data, statuses, rosters,
            ("New Orleans Saints","Cincinnati Bengals"),
            player_usage=usage,
        )
        self.assertEqual(data["injury_impact"], [])
        self.assertTrue(any("starter-level workload" in gap for gap in gaps))

    def test_team_news_compaction_preserves_headline_date_and_source(self):
        from live_research import _team_news

        _team_news.cache_clear()
        with patch("live_research._get_json", return_value={"articles":[{
            "headline":"Team acquires veteran quarterback",
            "description":"A veteran quarterback returns to the team.",
            "published":"2026-11-13T15:00:00Z",
            "links":{"web":{"href":"https://example.com/story"}},
        }]}):
            result = _team_news("123")
        _team_news.cache_clear()
        self.assertEqual(result["articles"][0]["headline"], "Team acquires veteran quarterback")
        self.assertEqual(result["articles"][0]["published"], "2026-11-13T15:00:00Z")
        self.assertEqual(result["articles"][0]["url"], "https://example.com/story")


    def test_injury_replacement_selection_finds_injured_player_missing_from_roster(self):
        from live_research import _select_research_players

        roster = [
            {"id":"te1","name":"Healthy TE One","position":"TE"},
            {"id":"te2","name":"Healthy TE Two","position":"TE"},
            {"id":"te3","name":"Gavin Bartholomew","position":"TE"},
            {"id":"te4","name":"Healthy TE Four","position":"TE"},
            {"id":"qb1","name":"QB One","position":"QB"},
        ]
        chart = {"depthCharts":[{"positions":{
            "tightEnd":{
                "position":{"abbreviation":"TE"},
                "athletes":[
                    {"rank":1,"athlete":{"id":"te1","displayName":"Healthy TE One"}},
                    {"rank":2,"athlete":{"id":"hock","displayName":"T.J. Hockenson"}},
                    {"rank":3,"athlete":{"id":"te2","displayName":"Healthy TE Two"}},
                    {"rank":4,"athlete":{"id":"te3","displayName":"Gavin Bartholomew"}},
                    {"rank":5,"athlete":{"id":"te4","displayName":"Healthy TE Four"}},
                ],
            },
            "quarterback":{
                "position":{"abbreviation":"QB"},
                "athletes":[{"rank":1,"athlete":{"id":"qb1","displayName":"QB One"}}],
            },
        }}]}
        selected = _select_research_players(
            roster, chart,
            [{"player":"T.J. Hockenson","position":"TE","status":"Out"}],
            "Minnesota Vikings",
        )
        names = [item["name"] for item in selected]
        self.assertIn("Gavin Bartholomew", names)

    def test_team_stats_keep_defensive_matchup_metrics(self):
        result = _compact_team_stats({
            "results":{"stats":{
                "displayName":"Example Defense",
                "categories":[{
                    "name":"defensive",
                    "stats":[
                        {"name":"passingYardsAllowed","displayValue":"190.2"},
                        {"name":"rushingYardsAllowed","displayValue":"98.4"},
                        {"name":"sacks","displayValue":"31"},
                        {"name":"unneededField","displayValue":"999"},
                    ],
                }],
            }},
        })
        values = {item["name"]:item["value"] for item in result["categories"]["defensive"]}
        self.assertEqual(values["passingYardsAllowed"], "190.2")
        self.assertEqual(values["rushingYardsAllowed"], "98.4")
        self.assertEqual(values["sacks"], "31")
        self.assertNotIn("unneededField", values)



    def test_defensive_research_selects_depth_chart_leaders(self):
        from live_research import _select_defensive_research_players

        roster = [
            {"id": "lb1", "name": "Leading Tackler", "position": "LB"},
            {"id": "de1", "name": "Top Pass Rusher", "position": "DE"},
            {"id": "cb1", "name": "Starting Corner", "position": "CB"},
            {"id": "lb2", "name": "Backup Linebacker", "position": "LB"},
        ]
        depth = {"depthCharts": [{"positions": {
            "linebacker": {"position": {"abbreviation": "LB"}, "athletes": [
                {"rank": 1, "athlete": {"id": "lb1"}},
                {"rank": 2, "athlete": {"id": "lb2"}},
            ]},
            "defensiveEnd": {"position": {"abbreviation": "DE"}, "athletes": [
                {"rank": 1, "athlete": {"id": "de1"}},
            ]},
            "cornerback": {"position": {"abbreviation": "CB"}, "athletes": [
                {"rank": 1, "athlete": {"id": "cb1"}},
            ]},
        }}]}
        selected = _select_defensive_research_players(roster, depth)
        names = [player["name"] for player in selected]
        self.assertEqual(names, ["Leading Tackler", "Backup Linebacker", "Top Pass Rusher", "Starting Corner"])

    def test_defensive_gamelog_compaction_keeps_tackles_sacks_and_takeaways(self):
        from live_research import _compact_player_gamelog

        compact = _compact_player_gamelog({
            "games_available": 8,
            "season_totals": {"Regular Season Stats": {
                "totalTackles": "72", "soloTackles": "43", "sacks": "5.5",
                "interceptions": "2", "passesDefended": "7",
                "tacklesForLoss": "8", "quarterbackHits": "11",
                "forcedFumbles": "1", "unneededStat": "999",
            }},
            "recent_games": [{"week": 8, "stats": {
                "totalTackles": "10", "sacks": "1", "interceptions": "1",
                "passesDefended": "2",
            }}],
        }, "LB")
        self.assertEqual(compact["season"]["totalTackles"], "72")
        self.assertEqual(compact["season"]["sacks"], "5.5")
        self.assertEqual(compact["season"]["interceptions"], "2")
        self.assertNotIn("unneededStat", compact["season"])

    def test_news_role_change_impact_does_not_require_injury_report(self):
        from ai_analysis import _filter_injury_impacts

        data = {"injury_impact": [{
            "impact_type": "Role Change",
            "injured_player": "Minnesota Vikings quarterback room",
            "team": "Minnesota Vikings",
            "availability": "Confirmed starting quarterback change",
            "affected_player": "Kirk Cousins",
            "affected_team": "Minnesota Vikings",
            "impact_direction": "Positive",
            "statistical_effect": "Starting snaps and passing volume",
            "prop_market": "Passing attempts and completions",
            "evidence": "Dated team report confirms Cousins will start",
            "confidence": 8,
            "conditions": "Subject to final active roster",
        }]}
        usage = {"kirkcousins": {"player": "Kirk Cousins", "position": "QB"}}
        gaps = _filter_injury_impacts(
            data, [], {"Minnesota Vikings": ["Kirk Cousins"]},
            ("Minnesota Vikings", "Green Bay Packers"), player_usage=usage,
        )
        self.assertEqual(len(data["injury_impact"]), 1)
        self.assertEqual(data["injury_impact"][0]["affected_player"], "Kirk Cousins")
        self.assertEqual(gaps, [])

    def test_player_prop_validation_supports_completion_sack_and_period_markets(self):
        from ai_analysis import _filter_player_props_by_usage

        data = {"picks": [
            {"market_type": "Player Prop", "player_or_team": "Quarterback One",
             "bet_description": "Over 25.5 passing completions", "play_threshold": "25.5"},
            {"market_type": "Player Prop", "player_or_team": "Defender One",
             "bet_description": "Over 0.5 sacks", "play_threshold": "0.5"},
            {"market_type": "Player Prop", "player_or_team": "Quarterback One",
             "bet_description": "Over 125.5 first-half passing yards", "play_threshold": "125.5"},
        ]}
        usage = {
            "quarterbackone": {"player": "Quarterback One", "position": "QB",
                "games_available": 10, "season": {"completions": "300", "passingYards": "2500"},
                "recent": [{"stats": {"completions": "30", "passingYards": "250"}}]},
            "defenderone": {"player": "Defender One", "position": "LB",
                "games_available": 10, "season": {"sacks": "6"},
                "recent": [{"stats": {"sacks": "1"}}]},
        }
        gaps = _filter_player_props_by_usage(data, usage)
        self.assertEqual(len(data["picks"]), 3)
        self.assertEqual(data["picks"][2]["confidence"], 5)
        self.assertEqual(data["picks"][2]["data_quality"], "Limited")
        self.assertTrue(any("period-specific prop" in gap for gap in gaps))


    def test_empty_analysis_rejects_injury_impact_from_outside_matchup(self):
        from ai_analysis import _validate_analysis

        impact = {
            "injured_player": "Unrelated Player",
            "team": "Unrelated Team",
            "availability": "Out",
            "affected_player": "Team unit",
            "affected_team": "Dallas Cowboys",
            "impact_direction": "Positive",
            "statistical_effect": "Potential usage shift",
            "prop_market": "Receiving yards",
            "evidence": "No matchup evidence",
            "confidence": 5,
            "conditions": "If role changes",
        }
        data = {
            "summary": "A matchup summary.",
            "game_script": "A game script.",
            "picks": [],
            "sneaky_props": [],
            "touchdown_scorers": [],
            "injury_impact": [impact],
            "underdog_analysis": [],
        }
        with self.assertRaisesRegex(RuntimeError, "no usable matchup analysis"):
            _validate_analysis(
                data,
                rosters={"Dallas Cowboys": ["Player One"]},
                team_names=("San Francisco 49ers", "Dallas Cowboys"),
            )

    def test_valid_matchup_injury_impact_can_stand_alone(self):
        from ai_analysis import _validate_analysis

        data = {
            "summary": "A matchup summary.",
            "game_script": "A game script.",
            "picks": [],
            "sneaky_props": [],
            "touchdown_scorers": [],
            "injury_impact": [{
                "injured_player": "Starter One",
                "team": "Dallas Cowboys",
                "availability": "Out",
                "affected_player": "Backup One",
                "affected_team": "Dallas Cowboys",
                "impact_direction": "Positive",
                "statistical_effect": "More route opportunities",
                "prop_market": "Receiving yards",
                "evidence": "ESPN injury report",
                "confidence": 6,
                "conditions": "If elevated into the starting role",
            }],
            "underdog_analysis": [],
        }
        _validate_analysis(
            data,
            rosters={"Dallas Cowboys": ["Starter One", "Backup One"]},
            team_names=("San Francisco 49ers", "Dallas Cowboys"),
        )

if __name__ == "__main__":
    unittest.main()
