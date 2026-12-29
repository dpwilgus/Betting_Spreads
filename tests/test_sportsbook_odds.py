import unittest
import io
from http.client import IncompleteRead
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

import sportsbook_odds


class OddsApiMarketTests(unittest.TestCase):
    def test_pass1_includes_anytime_touchdown_market(self):
        self.assertIn("player_anytime_td", sportsbook_odds.PASS1_MARKETS)

    def test_pass2_excludes_markets_we_will_not_bet(self):
        forbidden = {
            "player_sacks",
            "player_solo_tackles",
            "player_tackles_assists",
            "player_kicking_points",
            "player_field_goals",
        }
        self.assertTrue(forbidden.isdisjoint(sportsbook_odds.PASS2_MARKETS))
        self.assertIn("h2h_q1", sportsbook_odds.PASS2_MARKETS)
        self.assertIn("spreads_h1", sportsbook_odds.PASS2_MARKETS)
        self.assertIn("totals_h1", sportsbook_odds.PASS2_MARKETS)

    def test_unsupported_longest_rush_market_is_not_requested(self):
        self.assertNotIn("player_rush_longest", sportsbook_odds.SUPPLEMENTAL_PLAYER_MARKETS)
        self.assertNotIn("player_rush_longest", sportsbook_odds.PASS2_MARKETS)
        self.assertIn("player_pass_rush_yds", sportsbook_odds.SUPPLEMENTAL_PLAYER_MARKETS)

    def test_pass2_includes_first_touchdown_scorer(self):
        self.assertIn("player_1st_td", sportsbook_odds.PASS2_MARKETS)
        self.assertEqual(sportsbook_odds.PASS2_TD_MARKETS, ("player_1st_td",))

    def test_first_td_market_is_labeled_and_parsed(self):
        event = {
            "id": "odds-event-first-td",
            "bookmakers": [{
                "key": "fanduel",
                "title": "FanDuel",
                "markets": [{
                    "key": "player_1st_td",
                    "outcomes": [{
                        "name": "Yes",
                        "description": "Jordan Addison",
                        "price": 650,
                    }],
                }],
            }],
        }
        quotes = sportsbook_odds._parse_quotes(
            event, "2026-11-14T15:01:00+00:00"
        )
        self.assertEqual(quotes[0]["market"], "first touchdown scorer")
        self.assertEqual(quotes[0]["player"], "Jordan Addison")
        self.assertEqual(quotes[0]["price"], "+650")

    def test_first_td_fetch_requires_researched_scoring_role(self):
        no_role = (
            'ESPN CURRENT-SEASON PLAYER GAME LOGS — Team: '
            '[{"player":"Receiver","position":"WR","season_game_log":'
            '{"games_available":8,"season_totals":{"Regular Season Stats":'
            '{"receivingTargets":"20","receivingTouchdowns":"0"}}}}]'
        )
        strong_role = (
            'ESPN CURRENT-SEASON PLAYER GAME LOGS — Team: '
            '[{"player":"Receiver","position":"WR","season_game_log":'
            '{"games_available":8,"season_totals":{"Regular Season Stats":'
            '{"receivingTargets":"64","receivingTouchdowns":"5"}}}}]'
        )
        self.assertFalse(sportsbook_odds.research_supports_first_td(no_role))
        self.assertTrue(sportsbook_odds.research_supports_first_td(strong_role))

    def test_parse_anytime_td_quote_preserves_player_book_and_price(self):
        event = {
            "id": "odds-event-1",
            "bookmakers": [{
                "key": "draftkings",
                "title": "DraftKings",
                "markets": [{
                    "key": "player_anytime_td",
                    "last_update": "2026-11-14T15:00:00Z",
                    "outcomes": [{
                        "name": "Yes",
                        "description": "Gavin Bartholomew",
                        "price": 250,
                    }],
                }],
            }],
        }
        quotes = sportsbook_odds._parse_quotes(
            event, "2026-11-14T15:01:00+00:00"
        )
        self.assertEqual(len(quotes), 1)
        quote = quotes[0]
        self.assertEqual(quote["player"], "Gavin Bartholomew")
        self.assertEqual(quote["market"], "anytime touchdown")
        self.assertEqual(quote["line"], "Yes")
        self.assertEqual(quote["price"], "+250")
        self.assertEqual(quote["sportsbook"], "DraftKings")

    def test_parse_anytime_td_when_player_is_in_outcome_name(self):
        event = {
            "id": "odds-event-2",
            "bookmakers": [{
                "key": "fanduel",
                "title": "FanDuel",
                "markets": [{
                    "key": "player_anytime_td",
                    "outcomes": [{
                        "name": "Gavin Bartholomew",
                        "description": "Yes",
                        "price": 275,
                    }],
                }],
            }],
        }
        quotes = sportsbook_odds._parse_quotes(
            event, "2026-11-14T15:01:00+00:00"
        )
        self.assertEqual(quotes[0]["player"], "Gavin Bartholomew")
        self.assertEqual(quotes[0]["line"], "Yes")
        self.assertEqual(quotes[0]["price"], "+275")

    def test_parse_full_game_moneyline_spread_and_total_quotes(self):
        event = {
            "id": "odds-game-lines",
            "bookmakers": [{
                "key": "draftkings", "title": "DraftKings",
                "markets": [
                    {"key": "h2h", "outcomes": [
                        {"name": "Baltimore Ravens", "price": -190},
                    ]},
                    {"key": "spreads", "outcomes": [
                        {"name": "Los Angeles Chargers", "point": 4.5, "price": -110},
                    ]},
                    {"key": "totals", "outcomes": [
                        {"name": "Under", "point": 47.5, "price": -105},
                    ]},
                ],
            }],
        }
        quotes = sportsbook_odds._parse_quotes(event, "2026-11-16T16:00:00+00:00")
        by_market = {quote["market_key"]: quote for quote in quotes}
        self.assertEqual(by_market["h2h"]["player"], "Baltimore Ravens")
        self.assertEqual(by_market["spreads"]["line"], "Los Angeles Chargers +4.5")
        self.assertEqual(by_market["spreads"]["market_type"], "game")
        self.assertEqual(by_market["totals"]["line"], "Under 47.5")
        self.assertEqual(by_market["totals"]["player"], "Game Total")

    def test_event_market_discovery_limits_odds_request_to_listed_markets(self):
        game = {
            "Away Team": "Los Angeles Chargers",
            "Home Team": "Baltimore Ravens",
            "event_start_utc": "2026-11-16T01:15:00Z",
        }
        events = [{
            "id": "event-verified-markets",
            "away_team": "Los Angeles Chargers",
            "home_team": "Baltimore Ravens",
            "commence_time": "2026-11-16T01:15:00Z",
        }]
        discovery = {
            "bookmakers": [{
                "key": "draftkings",
                "markets": [
                    {"key": "h2h"}, {"key": "spreads"},
                    {"key": "player_pass_yds"}, {"key": "player_anytime_td"},
                ],
            }],
        }
        odds = {
            "id": "event-verified-markets",
            "bookmakers": [{
                "key": "draftkings", "title": "DraftKings",
                "markets": [
                    {"key": "h2h", "outcomes": [
                        {"name": "Baltimore Ravens", "price": -190},
                    ]},
                    {"key": "spreads", "outcomes": [
                        {"name": "Los Angeles Chargers", "point": 4.5, "price": -110},
                    ]},
                    {"key": "player_pass_yds", "outcomes": [
                        {"name": "Over", "description": "Justin Herbert", "point": 205.5, "price": -115},
                    ]},
                ],
            }],
        }
        responses = [
            (events, {}),
            (discovery, {}),
            (odds, {"x-requests-used": "4", "x-requests-remaining": "199", "x-requests-last": "3"}),
        ]
        with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
             patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None), \
             patch.object(sportsbook_odds, "_known_remaining_credits", return_value=100), \
             patch.object(sportsbook_odds, "_ODDS_API_RESERVE_CREDITS", 0), \
             patch.object(sportsbook_odds, "_save_quota_state"), \
             patch.object(sportsbook_odds, "_save_cache", side_effect=OSError("disk full")), \
             patch.object(sportsbook_odds, "_request_json", side_effect=responses) as request:
            result = sportsbook_odds.fetch_event_quotes(
                game,
                ("h2h", "spreads", "totals", "player_pass_yds", "player_anytime_td"),
            )
        self.assertEqual(request.call_count, 3)
        requested = request.call_args_list[2].args[1]["markets"]
        self.assertEqual(requested, "h2h,spreads,player_pass_yds,player_anytime_td")
        self.assertEqual(len(result["quotes"]), 3)
        self.assertIn("cache_persistence_warning", result)
        self.assertEqual(result["requested_markets"], [
            "h2h", "spreads", "player_pass_yds", "player_anytime_td",
        ])
        self.assertEqual(
            len([quote for quote in result["quotes"] if quote["market_type"] == "game"]),
            2,
        )
        self.assertEqual(
            len([quote for quote in result["quotes"] if quote["market_type"] == "player"]),
            1,
        )

    def test_reserve_check_after_market_discovery_avoids_odds_request(self):
        game = {
            "event_id": "event-after-discovery-reserve",
            "Away Team": "Seattle Seahawks",
            "Home Team": "Philadelphia Eagles",
            "event_start_utc": "2026-12-19T22:00:00Z",
        }
        events = [{
            "id": "event-after-discovery-reserve",
            "away_team": "Seattle Seahawks",
            "home_team": "Philadelphia Eagles",
            "commence_time": "2026-12-19T22:00:00Z",
        }]
        discovery = {"bookmakers": [{
            "key": "draftkings",
            "markets": [{"key": "h2h"}, {"key": "player_pass_yds"}],
        }]}
        responses = [
            (events, {}),
            (discovery, {
                "x-requests-remaining": "16",
                "x-requests-used": "84",
                "x-requests-last": "1",
            }),
        ]
        with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
             patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None), \
             patch.object(sportsbook_odds, "_known_remaining_credits", side_effect=[30, 16]), \
             patch.object(sportsbook_odds, "_ODDS_API_RESERVE_CREDITS", 15), \
             patch.object(sportsbook_odds, "_save_quota_state"), \
             patch.object(sportsbook_odds, "_request_json", side_effect=responses) as request:
            result = sportsbook_odds.fetch_event_quotes(game, ("h2h", "player_pass_yds"))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(result["status"], "reserve_protected")
        self.assertEqual(result["usage"]["requests_remaining"], 16)

    def test_quote_summary_combines_sides_and_uses_best_book_price(self):
        quotes = [
            {
                "player": "Justin Herbert", "market": "passing yards",
                "market_key": "player_pass_yds", "market_type": "player",
                "side": "Over", "line": "Over 205.5", "point": 205.5,
                "price": "-115", "sportsbook": "DraftKings",
                "retrieved_at": "2026-11-16T17:00:00+00:00",
            },
            {
                "player": "Justin Herbert", "market": "passing yards",
                "market_key": "player_pass_yds", "market_type": "player",
                "side": "Over", "line": "Over 205.5", "point": 205.5,
                "price": "-105", "sportsbook": "FanDuel",
                "retrieved_at": "2026-11-16T17:00:00+00:00",
            },
            {
                "player": "Justin Herbert", "market": "passing yards",
                "market_key": "player_pass_yds", "market_type": "player",
                "side": "Under", "line": "Under 205.5", "point": 205.5,
                "price": "-110", "sportsbook": "DraftKings",
                "retrieved_at": "2026-11-16T17:00:00+00:00",
            },
        ]
        summary = sportsbook_odds.summarize_quotes(quotes)
        self.assertIn("Over 205.5 -105@FanDuel", summary)
        self.assertIn("Under 205.5 -110@DraftKings", summary)
        self.assertEqual(summary.count("Justin Herbert | passing yards"), 1)

    def test_out_of_usage_credits_short_circuits_remaining_matchups(self):
        game = {
            "event_id": "event-after-quota",
            "Away Team": "Seattle Seahawks",
            "Home Team": "Philadelphia Eagles",
            "event_start_utc": "2026-12-19T22:00:00Z",
        }
        sportsbook_odds.reset_odds_api_run_state()
        error_body = b'{"error_code":"OUT_OF_USAGE_CREDITS","message":"usage quota reached"}'
        http_error = urllib.error.HTTPError(
            "https://api.the-odds-api.com/v4/sports/americanfootball_nfl/events",
            401, "Unauthorized", {}, io.BytesIO(error_body),
        )
        try:
            with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
                 patch.object(sportsbook_odds.urllib.request, "urlopen", side_effect=http_error):
                with self.assertRaisesRegex(RuntimeError, "OUT_OF_USAGE_CREDITS"):
                    sportsbook_odds._request_json(
                        "/sports/americanfootball_nfl/events", {"dateFormat": "iso"}
                    )

            with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
                 patch.object(sportsbook_odds, "_request_json") as request:
                result = sportsbook_odds.fetch_event_quotes(game)

            request.assert_not_called()
            self.assertEqual(result["status"], "quota_exhausted")
            self.assertIn("Remaining matchup requests are skipped", result["message"])
        finally:
            sportsbook_odds.reset_odds_api_run_state()


    def test_preflight_exhaustion_never_starts_events_request(self):
        sportsbook_odds.reset_odds_api_run_state()
        def exhausted():
            sportsbook_odds._ODDS_API_QUOTA_EXHAUSTED_REASON = "OUT_OF_USAGE_CREDITS"
            return None
        try:
            with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
                 patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None), \
                 patch.object(sportsbook_odds, "_known_remaining_credits", side_effect=exhausted), \
                 patch.object(sportsbook_odds, "_request_json") as request:
                result = sportsbook_odds.fetch_event_quotes({"event_id": "quota"})
            self.assertEqual(result["status"], "quota_exhausted")
            request.assert_not_called()
        finally:
            sportsbook_odds.reset_odds_api_run_state()

    def test_unknown_balance_skips_paid_requests(self):
        with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
             patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None), \
             patch.object(sportsbook_odds, "_known_remaining_credits", return_value=None), \
             patch.object(sportsbook_odds, "_request_json") as request:
            result = sportsbook_odds.fetch_event_quotes({"event_id": "unknown"})
        self.assertEqual(result["status"], "balance_unavailable")
        request.assert_not_called()

    def test_reserve_protection_skips_odds_requests(self):
        game = {
            "event_id": "event-reserve",
            "Away Team": "Seattle Seahawks",
            "Home Team": "Philadelphia Eagles",
            "event_start_utc": "2026-12-19T22:00:00Z",
        }
        with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
             patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None), \
             patch.object(sportsbook_odds, "_known_remaining_credits", return_value=12), \
             patch.object(sportsbook_odds, "_ODDS_API_RESERVE_CREDITS", 25), \
             patch.object(sportsbook_odds, "_request_json") as request:
            result = sportsbook_odds.fetch_event_quotes(game)
        request.assert_not_called()
        self.assertEqual(result["status"], "reserve_protected")
        self.assertEqual(result["usage"]["requests_remaining"], 12)

    def test_credit_preflight_uses_free_sports_endpoint_and_reads_headers(self):
        headers = {
            "x-requests-remaining": "375",
            "x-requests-used": "125",
            "x-requests-last": "0",
        }
        with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
             patch.object(sportsbook_odds, "_request_json", return_value=([], headers)) as request, \
             patch.object(sportsbook_odds, "_save_quota_state") as save:
            result = sportsbook_odds.get_credit_status(refresh=True)
        request.assert_called_once_with("/sports/")
        save.assert_called_once_with(headers)
        self.assertEqual(result["status"], "live")
        self.assertEqual(result["requests_remaining"], 375)
        self.assertEqual(result["requests_used"], 125)

    def test_quota_exhaustion_during_market_discovery_does_not_retry_odds_request(self):
        game = {
            "event_id": "event-discovery-quota",
            "Away Team": "Seattle Seahawks",
            "Home Team": "Philadelphia Eagles",
            "event_start_utc": "2026-12-19T22:00:00Z",
        }
        events = [{
            "id": "event-discovery-quota",
            "away_team": "Seattle Seahawks",
            "home_team": "Philadelphia Eagles",
            "commence_time": "2026-12-19T22:00:00Z",
        }]
        sportsbook_odds.reset_odds_api_run_state()
        calls = []

        def request(path, params=None):
            calls.append(path)
            if path.endswith("/events"):
                return events, {}
            sportsbook_odds._ODDS_API_QUOTA_EXHAUSTED_REASON = (
                "The Odds API usage quota is exhausted (OUT_OF_USAGE_CREDITS)."
            )
            raise RuntimeError("OUT_OF_USAGE_CREDITS")

        try:
            with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
                 patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None), \
                 patch.object(sportsbook_odds, "_known_remaining_credits", return_value=100), \
                 patch.object(sportsbook_odds, "_ODDS_API_RESERVE_CREDITS", 0), \
                 patch.object(sportsbook_odds, "_save_quota_state"), \
                 patch.object(sportsbook_odds, "_request_json", side_effect=request):
                result = sportsbook_odds.fetch_event_quotes(game)
            self.assertEqual(len(calls), 2)
            self.assertTrue(calls[1].endswith("/markets"))
            self.assertEqual(result["status"], "quota_exhausted")
        finally:
            sportsbook_odds.reset_odds_api_run_state()

    def test_failed_market_discovery_requires_fresh_balance_before_fallback(self):
        game = {"Away Team": "Seattle Seahawks", "Home Team": "Philadelphia Eagles",
                "event_start_utc": "2026-12-19T22:00:00Z"}
        events = [{"id": "event", "away_team": "Seattle Seahawks", "home_team": "Philadelphia Eagles",
                   "commence_time": "2026-12-19T22:00:00Z"}]
        for status, expected, count in [
                ({"status": "live", "requests_remaining": 26}, "reserve_protected", 2),
                ({"status": "stale_or_unavailable", "requests_remaining": 100}, "balance_unavailable", 2),
                ({"status": "live", "requests_remaining": 100}, "fetched", 3)]:
            with self.subTest(status=status), \
                 patch.object(sportsbook_odds, "_BALANCE_REQUIRES_REFRESH", False), \
                 patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
                 patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None), \
                 patch.object(sportsbook_odds, "_known_remaining_credits", return_value=100), \
                 patch.object(sportsbook_odds, "_ODDS_API_RESERVE_CREDITS", 25), \
                 patch.object(sportsbook_odds, "get_credit_status", return_value=status) as refresh, \
                 patch.object(sportsbook_odds, "_save_quota_state"), \
                 patch.object(sportsbook_odds, "_save_cache", side_effect=OSError("disk full")), \
                 patch.object(sportsbook_odds, "_request_json", side_effect=[(events, {}), IncompleteRead(b"{}", 1), ({}, {})]) as request:
                result = sportsbook_odds.fetch_event_quotes(game, ("h2h", "spreads"))
                self.assertEqual(result["status"], expected)
                self.assertEqual(request.call_count, count)
                refresh.assert_called_once_with(refresh=True)
                if expected == "fetched":
                    self.assertIn("cache_persistence_warning", result)

    def test_charged_truncated_response_records_headers_and_usage(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {"X-Requests-Remaining": "36", "X-Requests-Used": "64", "X-Requests-Last": "1"}
        response.read.side_effect = IncompleteRead(b"{}", 1)
        with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
             patch.object(sportsbook_odds.urllib.request, "urlopen", return_value=response), \
             patch.object(sportsbook_odds, "_save_quota_state") as save, \
             patch.object(sportsbook_odds, "_RUN_USAGE", {"requests": 0, "credits_used": 0}):
            with self.assertRaises(IncompleteRead):
                sportsbook_odds._request_json("/sports/americanfootball_nfl/events/event/markets")
            self.assertEqual(sportsbook_odds.get_run_usage_stats()["credits_used"], 1)
            self.assertEqual(sportsbook_odds.get_run_usage_stats()["requests_remaining"], 36)
            save.assert_called_once_with({"x-requests-remaining": "36", "x-requests-used": "64", "x-requests-last": "1"})

    def test_uncertain_balance_never_uses_old_cached_preflight(self):
        with patch.object(sportsbook_odds, "_BALANCE_REQUIRES_REFRESH", True), \
             patch.object(sportsbook_odds, "get_credit_status", return_value={"status": "stale_or_unavailable", "requests_remaining": 100}), \
             patch.object(sportsbook_odds, "_load_quota_state") as old:
            self.assertIsNone(sportsbook_odds._known_remaining_credits())
            old.assert_not_called()

    def test_event_matching_uses_both_teams(self):
        game = {
            "Away Team": "Green Bay Packers",
            "Home Team": "Chicago Bears",
            "event_start_utc": "2026-11-15T18:00:00Z",
        }
        events = [{
            "id": "event-1",
            "away_team": "Green Bay Packers",
            "home_team": "Chicago Bears",
            "commence_time": "2026-11-15T18:00:00Z",
        }, {
            "id": "event-2",
            "away_team": "Chicago Bears",
            "home_team": "Green Bay Packers",
            "commence_time": "2026-11-15T18:00:00Z",
        }]
        match = sportsbook_odds._find_event(game, events)
        self.assertEqual(match["id"], "event-1")


    def test_live_preflight_balance_survives_quota_state_persistence_failure(self):
        headers = {
            "x-requests-remaining": "17",
            "x-requests-used": "83",
            "x-requests-last": "0",
        }
        with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
             patch.object(sportsbook_odds, "_request_json", return_value=([], headers)), \
             patch.object(sportsbook_odds, "_save_quota_state", side_effect=OSError("read-only")):
            result = sportsbook_odds.get_credit_status(refresh=True)
        self.assertEqual(result["status"], "live")
        self.assertEqual(result["requests_remaining"], 17)
        self.assertIn("persistence_warning", result)

    def test_stale_in_memory_balance_forces_a_fresh_preflight(self):
        original = sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS
        original_at = sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS_AT
        try:
            sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS = 99
            sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS_AT = (
                datetime.now(timezone.utc) - timedelta(hours=2)
            )
            with patch.object(sportsbook_odds, "_load_quota_state", return_value={}), \
                 patch.object(sportsbook_odds, "get_credit_status",
                              return_value={"status": "live", "requests_remaining": 17}) as refresh:
                self.assertEqual(sportsbook_odds._known_remaining_credits(), 17)
            refresh.assert_called_once_with(refresh=True)
        finally:
            sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS = original
            sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS_AT = original_at

    def test_latest_events_balance_blocks_paid_market_discovery(self):
        game = {
            "event_id": "event-latest-balance",
            "Away Team": "Seattle Seahawks",
            "Home Team": "Philadelphia Eagles",
            "event_start_utc": "2026-12-19T22:00:00Z",
        }
        events = [{
            "id": "event-latest-balance",
            "away_team": "Seattle Seahawks",
            "home_team": "Philadelphia Eagles",
            "commence_time": "2026-12-19T22:00:00Z",
        }]
        with patch.object(sportsbook_odds, "get_api_key", return_value="test-key"), \
             patch.object(sportsbook_odds, "_load_fresh_cache", return_value=None), \
             patch.object(sportsbook_odds, "_known_remaining_credits", return_value=100), \
             patch.object(sportsbook_odds, "_ODDS_API_RESERVE_CREDITS", 25), \
             patch.object(sportsbook_odds, "_save_quota_state"), \
             patch.object(sportsbook_odds, "_request_json",
                          return_value=(events, {"x-requests-remaining": "25"})) as request:
            result = sportsbook_odds.fetch_event_quotes(game)
        request.assert_called_once()
        self.assertEqual(result["status"], "reserve_protected")
        self.assertEqual(result["usage"]["x-requests-remaining"], "25")


if __name__ == "__main__":
    unittest.main()

class OddsApiKeyPromptTests(unittest.TestCase):
    def test_cli_prompt_is_used_when_gui_is_disabled(self):
        from unittest.mock import patch

        with patch.object(sportsbook_odds, "get_api_key", return_value=""), \
             patch.object(sportsbook_odds, "_prompt_for_api_key_cli", return_value=True) as prompt:
            self.assertTrue(sportsbook_odds.ensure_api_key_configured(use_gui=False))
        prompt.assert_called_once_with()

    def test_existing_key_skips_prompt(self):
        from unittest.mock import patch

        with patch.object(sportsbook_odds, "get_api_key", return_value="already-set"), \
             patch.object(sportsbook_odds, "_prompt_for_api_key_cli") as prompt:
            self.assertTrue(sportsbook_odds.ensure_api_key_configured(use_gui=False))
        prompt.assert_not_called()



class QuotaPersistenceFailureTests(unittest.TestCase):
    def test_live_balance_is_retained_when_quota_state_write_fails(self):
        original = sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS
        original_at = sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS_AT
        try:
            sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS = None
            sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS_AT = None
            with patch.object(sportsbook_odds, "_quota_state_path", return_value=__import__("pathlib").Path("/quota-state-test.json")), \
                 patch.object(sportsbook_odds.Path, "mkdir", side_effect=OSError("read-only filesystem")):
                with self.assertRaisesRegex(OSError, "read-only"):
                    sportsbook_odds._save_quota_state({
                        "x-requests-remaining": "17",
                        "x-requests-used": "83",
                        "x-requests-last": "1",
                    })
            with patch.object(sportsbook_odds, "_load_quota_state", return_value={}):
                self.assertEqual(sportsbook_odds._known_remaining_credits(), 17)
        finally:
            sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS = original
            sportsbook_odds._LAST_KNOWN_REMAINING_CREDITS_AT = original_at
