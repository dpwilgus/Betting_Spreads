import unittest
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
from unittest.mock import Mock
from game_weather import game_weather_context, prop_weather_risk
from research_props import _touchdown_profile

NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
KICKOFF = NOW + timedelta(hours=12)
VENUE = {"fullName": "Example Field", "indoor": False,
         "coordinates": {"latitude": 40, "longitude": -75}}
GAME = {"event_start_utc": KICKOFF.isoformat(), "venue": VENUE}


def forecast():
    return {"utc_offset_seconds": 0,
            "hourly_units": {"temperature_2m": "°F", "wind_speed_10m": "mp/h", "wind_gusts_10m": "mp/h",
                             "rain": "mm", "showers": "mm", "snowfall": "cm"},
            "hourly": {"time": [(KICKOFF + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(4)],
                       "temperature_2m": [24, 23, 22, 21], "wind_speed_10m": [20, 25, 30, 22],
                       "wind_gusts_10m": [30, 35, 40, 35], "rain": [0, 3, 0, 0],
                       "showers": [0, 0, 0, 0], "snowfall": [0, 0, .8, 0]}}


class GameWeatherTests(unittest.TestCase):
    def test_outdoor_forecast_and_weather_risk(self):
        fetch = Mock(return_value=forecast())
        result = game_weather_context(GAME, {}, fetch=fetch, now=NOW)
        self.assertEqual(result["status"], "forecast")
        self.assertTrue(result["adverse"])
        self.assertIn("Strong wind", result["implications"])
        self.assertIn("Snow", result["implications"])
        self.assertIn("Rain", result["implications"])
        self.assertIn("Very cold", result["implications"])
        self.assertIn("weather-sensitive", prop_weather_risk(result, "player_pass_yds"))
        self.assertEqual(len(result["sources"]), 1)
        fetch.assert_called_once()

    def test_indoor_skips_forecast(self):
        fetch = Mock()
        result = game_weather_context({**GAME, "venue": {**VENUE, "indoor": True}}, {}, fetch=fetch, now=NOW)
        self.assertEqual(result["status"], "indoor")
        fetch.assert_not_called()

    def test_unknown_retractable_roof_is_conditional(self):
        fetch = Mock(return_value=forecast())
        result = game_weather_context({**GAME, "venue": {**VENUE, "fullName": "AT&T Stadium", "indoor": True}},
                                      {}, fetch=fetch, now=NOW)
        self.assertFalse(result["adverse"])
        self.assertIn("If exposed", result["implications"])

    def test_bad_or_missing_forecast_is_not_represented_as_clear_weather(self):
        payload = forecast()
        payload["hourly"]["time"][1] = payload["hourly"]["time"][0]
        result = game_weather_context(GAME, {}, fetch=Mock(return_value=payload), now=NOW)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["adverse"])
        self.assertIn("unavailable", result["conditions"])

    def test_truncated_weather_response_uses_optional_fallback(self):
        result = game_weather_context(GAME, {}, fetch=Mock(side_effect=IncompleteRead(b"{}", 1)), now=NOW)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["adverse"])

    def test_past_kickoff_is_not_a_forecast(self):
        fetch = Mock()
        result = game_weather_context(GAME, {}, fetch=fetch, now=KICKOFF + timedelta(hours=1))
        self.assertEqual(result["status"], "unavailable")
        fetch.assert_not_called()


class TouchdownEvidenceTests(unittest.TestCase):
    def test_passing_touchdowns_do_not_count_for_qb(self):
        usage = {"games_available": 10, "season": {"passingTouchdowns": 20, "rushingAttempts": 40, "rushingTouchdowns": 0},
                 "recent": [{"stats": {"passingTouchdowns": 3, "rushingAttempts": 4, "rushingTouchdowns": 0}}] * 3}
        self.assertIsNone(_touchdown_profile(usage, "QB"))
        usage["season"]["rushingTouchdowns"] = 4
        usage["recent"][0]["stats"]["rushingTouchdowns"] = 1
        self.assertIsNotNone(_touchdown_profile(usage, "QB"))

    def test_missing_td_stats_are_not_zero(self):
        usage = {"games_available": 10, "season": {"receivingTargets": 90},
                 "recent": [{"stats": {"receivingTargets": 9}}] * 3}
        self.assertIsNone(_touchdown_profile(usage, "WR"))

    def test_unreported_secondary_category_does_not_erase_documented_td_stats(self):
        usage = {"games_available": 10,
                 "season": {"receivingTargets": 80, "receivingTouchdowns": 5,
                            "rushingAttempts": 0, "rushingTouchdowns": 0},
                 "recent": [{"stats": {"receivingTargets": 8, "receivingTouchdowns": n}} for n in [1, 0, 2]]}
        td = _touchdown_profile(usage, "WR")
        self.assertEqual(td["recent_games_scored"], 2)
        self.assertEqual(td["recent_sample"], 3)
        self.assertTrue(td["partial_categories"])
        self.assertEqual(td["scoring_categories"], ["receivingTouchdowns"])

    def test_sparse_secondary_category_preserves_all_primary_games(self):
        usage = {"games_available": 10,
                 "season": {"receivingTargets": 80, "receivingTouchdowns": 5,
                            "rushingAttempts": 0, "rushingTouchdowns": 0},
                 "recent": [{"stats": {"receivingTargets": 8, "receivingTouchdowns": 1}},
                            {"stats": {"receivingTargets": 0, "receivingTouchdowns": 0,
                                       "rushingAttempts": 0, "rushingTouchdowns": 0}},
                            {"stats": {"receivingTargets": 8, "receivingTouchdowns": 2}}]}
        td = _touchdown_profile(usage, "WR")
        self.assertEqual(td["recent_games_scored"], 2)
        self.assertEqual(td["recent_sample"], 3)
        self.assertAlmostEqual(td["recent_opportunities"], 5.33)
        self.assertEqual(td["scoring_categories"], ["receivingTouchdowns"])
        self.assertEqual(td["opportunity_categories"], ["receivingTargets"])
        self.assertTrue(td["partial_categories"])
        # Complete secondary coverage still uses the combined scoring and volume.
        for item in usage["recent"]:
            item["stats"].update(rushingAttempts=1, rushingTouchdowns=1)
        td = _touchdown_profile(usage, "WR")
        self.assertEqual(td["recent_games_scored"], 3)
        self.assertEqual(td["recent_sample"], 3)
        self.assertAlmostEqual(td["recent_opportunities"], 6.33)

    def test_scoring_counts_are_documented_categories(self):
        usage = {"games_available": 10,
                 "season": {"receivingTargets": 80, "receivingTouchdowns": 5},
                 "recent": [{"stats": {"receivingTargets": 8, "receivingTouchdowns": n}} for n in [1, 0, 2]]}
        td = _touchdown_profile(usage, "WR")
        self.assertEqual(td["recent_games_scored"], 2)
        self.assertEqual(td["recent_sample"], 3)
        self.assertTrue(td["partial_categories"])
        self.assertEqual(td["season_total"], 5)
