import unittest
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
from unittest.mock import Mock
from game_weather import game_weather_context, prop_weather_risk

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

