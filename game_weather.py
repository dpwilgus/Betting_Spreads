"""Venue-aware, no-key kickoff weather research for the research-only workflow.

No weather reading is treated as a betting line or a calibrated probability.
Forecasts are optional and failures cannot stop the matchup analysis.
"""
from __future__ import annotations

import json
from http.client import HTTPException
import math
import re
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

import certifi

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
HOURLY = ("temperature_2m", "wind_speed_10m", "wind_gusts_10m", "rain", "showers", "snowfall")
# ESPN's indoor flag does not necessarily tell us whether a retractable roof
# will be open at kickoff. SoFi's roof is a canopy with open sides.
RETRACTABLE = ("at&t stadium", "mercedes-benz stadium", "lucas oil stadium", "state farm stadium", "nrg stadium")
OPEN_SIDES = ("sofi stadium",)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (ValueError, TypeError):
        return None


def _datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, TypeError):
        return None


def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "Betting-Spreads/3.0"})
    with urllib.request.urlopen(request, timeout=12, context=ssl.create_default_context(cafile=certifi.where())) as response:
        return json.loads(response.read().decode("utf-8"))


def preserve_game_info(info: dict | None) -> dict:
    """Keep weather and venue fields that the general ESPN tree filter drops."""
    info = info if isinstance(info, dict) else {}
    venue = info.get("venue")
    weather = info.get("weather")
    result = {}
    if isinstance(venue, dict):
        # Retain explicit false indoor/roof flags, city and state, and coordinates.
        result["venue"] = {k: venue[k] for k in (
            "id", "fullName", "name", "displayName", "indoor", "roof", "roofStatus",
            "address", "coordinates", "latitude", "longitude",
        ) if k in venue}
    if isinstance(weather, dict):
        result["weather"] = {k: weather[k] for k in (
            "displayValue", "description", "condition", "temperature", "highTemperature",
            "lowTemperature", "windSpeed", "windGust", "windGusts", "windDirection",
            "precipitation", "precipitationProbability", "date", "timestamp",
        ) if k in weather}
    return result


def _roof(venue: dict) -> str:
    name = str(venue.get("fullName") or venue.get("name") or venue.get("displayName") or "").casefold()
    roof = venue.get("roofStatus") or venue.get("roof") or ""
    if isinstance(roof, dict):
        roof = roof.get("status") or roof.get("type") or roof.get("name") or ""
    roof = str(roof).casefold()
    if any(label in roof for label in ("retractable", "unknown")) or any(stadium in name for stadium in RETRACTABLE):
        if roof in {"open", "roof open"}:
            return "outdoor"
        if roof in {"closed", "roof closed"}:
            return "indoor"
        return "retractable_unknown"
    if any(stadium in name for stadium in OPEN_SIDES):
        return "open_sides"
    if roof in {"open", "roof open", "open air", "outdoor"}:
        return "outdoor"
    if roof in {"closed", "roof closed", "fixed", "dome", "indoor"}:
        return "indoor"
    if venue.get("indoor") is True:
        return "indoor"
    if venue.get("indoor") is False:
        return "outdoor"
    return "unknown"


def _state_key(value: Any) -> str:
    # US state abbreviations as well as full state names are accepted, but a
    # similarly named city in the wrong state must never be used.
    states = {
        "az": "arizona", "ca": "california", "co": "colorado", "fl": "florida",
        "ga": "georgia", "il": "illinois", "in": "indiana", "la": "louisiana",
        "ma": "massachusetts", "md": "maryland", "mi": "michigan", "mn": "minnesota",
        "mo": "missouri", "nc": "northcarolina", "nj": "newjersey", "nv": "nevada",
        "ny": "newyork", "oh": "ohio", "pa": "pennsylvania", "tn": "tennessee",
        "tx": "texas", "wa": "washington", "wi": "wisconsin", "dc": "districtofcolumbia",
    }
    key = re.sub(r"[^a-z]", "", str(value).casefold())
    return states.get(key, key)


def _coordinates(venue: dict, fetch) -> tuple[float, float, str, str | None] | None:
    coords = venue.get("coordinates")
    coords = coords if isinstance(coords, dict) else {}
    lat = _number(coords.get("latitude", venue.get("latitude")))
    lon = _number(coords.get("longitude", venue.get("longitude")))
    if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon, "venue coordinates", None
    address = venue.get("address")
    address = address if isinstance(address, dict) else {}
    city = str(address.get("city") or "").strip()
    state = str(address.get("state") or "").strip()
    country = str(address.get("country") or "").strip()
    if not city or not state:
        return None
    # Restrict this fallback to explicitly US state identifiers. International
    # stadiums require coordinates rather than an ambiguous city match.
    if _state_key(state) not in {
        "arizona", "california", "colorado", "florida", "georgia", "illinois", "indiana",
        "louisiana", "massachusetts", "maryland", "michigan", "minnesota", "missouri",
        "northcarolina", "newjersey", "nevada", "newyork", "ohio", "pennsylvania",
        "tennessee", "texas", "washington", "wisconsin", "districtofcolumbia",
    } or (country and country.casefold() not in {"us", "usa", "united states", "united states of america"}):
        return None
    url = GEOCODING_URL + "?" + urllib.parse.urlencode({"name": city, "count": 20, "language": "en", "countryCode": "US"})
    response = fetch(url)
    for result in response.get("results") or []:
        if not isinstance(result, dict):
            continue
        if (str(result.get("name") or "").casefold() == city.casefold()
                and result.get("country_code") == "US"
                and _state_key(result.get("admin1")) == _state_key(state)):
            lat, lon = _number(result.get("latitude")), _number(result.get("longitude"))
            if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
                return lat, lon, f"city-level forecast near {city}, {state}", url
    return None


def _forecast_window(payload: dict, kickoff: datetime) -> dict:
    hourly = payload.get("hourly") or {}
    # Request UTC explicitly. Hourly timestamps are UTC but API returns them
    # without an offset; do not confuse these with local kickoff strings.
    if payload.get("utc_offset_seconds") != 0:
        return {}
    units = payload.get("hourly_units") or {}
    if any(units.get(field) not in (("mp/h", "mph") if unit == "mp/h" else (unit,)) for field, unit in {
        "temperature_2m": "°F", "wind_speed_10m": "mp/h", "wind_gusts_10m": "mp/h",
        "rain": "mm", "showers": "mm", "snowfall": "cm",
    }.items()):
        return {}
    start = kickoff.replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=4)
    indices = []
    times = hourly.get("time") or []
    for i, raw in enumerate(times):
        stamp = _datetime(str(raw) + "+00:00")
        if stamp is not None and start <= stamp < end:
            indices.append(i)
    if len(indices) != 4 or [_datetime(str(times[i]) + "+00:00") for i in indices] != [start + timedelta(hours=i) for i in range(4)]:
        return {}
    def series(key):
        values = hourly.get(key) or []
        result = [_number(values[i]) if i < len(values) else None for i in indices]
        return result if all(value is not None and (key == "temperature_2m" or value >= 0) for value in result) else []
    temperature, wind, gusts = map(series, ("temperature_2m", "wind_speed_10m", "wind_gusts_10m"))
    rain, showers, snow = map(series, ("rain", "showers", "snowfall"))
    return {
        "window_start_utc": start.isoformat(), "window_end_utc": end.isoformat(),
        "temperature_min_f": min(temperature) if temperature else None,
        "temperature_max_f": max(temperature) if temperature else None,
        "wind_max_mph": max(wind) if wind else None,
        "gust_max_mph": max(gusts) if gusts else None,
        "rain_peak_mm_per_hour": max(a + b for a, b in zip(rain, showers)) if rain and showers else None,
        "snow_peak_cm_per_hour": max(snow) if snow else None,
    }


def _impact(context: dict) -> tuple[bool, str]:
    wind = context.get("wind_max_mph")
    gust = context.get("gust_max_mph")
    rain = context.get("rain_peak_mm_per_hour")
    snow = context.get("snow_peak_cm_per_hour")
    temp = context.get("temperature_min_f")
    # These are screening heuristics, not empirically fitted adjustments.
    flags = []
    if (wind is not None and wind >= 20) or (gust is not None and gust >= 30):
        flags.append("Strong wind: deep passing, receiving-yard overs and ball placement may be less reliable")
    if rain is not None and rain >= 2.5:
        flags.append("Rain: ball security and footing may be more variable")
    if snow is not None and snow >= 0.5:
        flags.append("Snow: footing, visibility and passing efficiency may be affected")
    if temp is not None and temp <= 25:
        flags.append("Very cold conditions: ball handling and grip may be affected")
    if flags:
        return True, "; ".join(flags) + ". Qualitative caution, not a numeric adjustment."
    return False, (
        "No elevated weather flag in the available forecast fields; conditions can change."
        if any(context.get(key) is not None for key in ("wind_max_mph", "gust_max_mph", "rain_peak_mm_per_hour", "snow_peak_cm_per_hour", "temperature_min_f"))
        else "Weather measurements unavailable; no weather adjustment made."
    )


def game_weather_context(game: dict, research: dict, *, fetch=None, now=None) -> dict:
    """Determine exposure and collect an optional near-kickoff public forecast."""
    fetch = fetch or _get_json
    now = now or datetime.now(timezone.utc)
    info = research.get("game_info") or {}
    info = info if isinstance(info, dict) else {}
    scoreboard_venue = game.get("venue") if isinstance(game.get("venue"), dict) else {}
    summary_venue = info.get("venue") if isinstance(info.get("venue"), dict) else {}
    venue = {**scoreboard_venue, **summary_venue}
    # Retain the scoreboard city if the summary only supplies a stadium name.
    venue["address"] = {**(scoreboard_venue.get("address") if isinstance(scoreboard_venue.get("address"), dict) else {}), **(summary_venue.get("address") if isinstance(summary_venue.get("address"), dict) else {})}
    name = venue.get("fullName") or venue.get("name") or venue.get("displayName") or "Venue not supplied"
    exposure = _roof(venue)
    context = {"venue": str(name), "exposure": exposure, "status": "unavailable",
               "adverse": False, "sources": []}
    if exposure == "indoor":
        return {**context, "status": "indoor", "conditions": "Enclosed venue; no outdoor weather adjustment.",
                "implications": "No direct outdoor weather effect assumed."}
    if exposure == "unknown":
        return {**context, "conditions": "Roof/exposure not reported by ESPN.",
                "implications": "No weather adjustment made; verify stadium conditions."}
    prefix = {
        "outdoor": "Outdoor venue",
        "retractable_unknown": "Retractable roof; game-day roof position unconfirmed",
        "open_sides": "Covered venue with open sides; outdoor conditions may not reflect on-field exposure",
    }[exposure]
    kickoff = _datetime(game.get("event_start_utc"))
    # Never fetch current/past weather and label it a future forecast.
    if kickoff and now <= kickoff <= now + timedelta(days=7):
        try:
            location = _coordinates(venue, fetch)
            if location:
                lat, lon, basis, geocode_url = location
                url = FORECAST_URL + "?" + urllib.parse.urlencode({
                    "latitude": lat, "longitude": lon, "hourly": ",".join(HOURLY),
                    "timezone": "GMT", "temperature_unit": "fahrenheit",
                    "wind_speed_unit": "mph", "precipitation_unit": "mm",
                    "start_date": kickoff.date().isoformat(),
                    "end_date": (kickoff + timedelta(hours=4)).date().isoformat(),
                })
                forecast = _forecast_window(fetch(url), kickoff)
                if forecast and any(forecast.get(key) is not None for key in (
                    "temperature_min_f", "wind_max_mph", "gust_max_mph", "rain_peak_mm_per_hour", "snow_peak_cm_per_hour"
                )):
                    context.update(forecast)
                    context.update({"status": "forecast", "location_basis": basis,
                                    "retrieved_at_utc": now.isoformat(),
                                    "sources": [{"title": "Open-Meteo hourly kickoff weather forecast", "url": url}]})
                    if geocode_url:
                        context["sources"].append({"title": "Open-Meteo venue city geocoding", "url": geocode_url})
                    parts = []
                    if forecast["temperature_min_f"] is not None:
                        parts.append(f"{forecast['temperature_min_f']:g}–{forecast['temperature_max_f']:g}°F")
                    if forecast["wind_max_mph"] is not None:
                        parts.append(f"wind up to {forecast['wind_max_mph']:g} mph")
                    if forecast["gust_max_mph"] is not None:
                        parts.append(f"gusts up to {forecast['gust_max_mph']:g} mph")
                    if forecast["rain_peak_mm_per_hour"] is not None:
                        parts.append(f"peak rain/showers {forecast['rain_peak_mm_per_hour']:g} mm/h")
                    if forecast["snow_peak_cm_per_hour"] is not None:
                        parts.append(f"peak snowfall {forecast['snow_peak_cm_per_hour']:g} cm/h")
                    adverse, impact = _impact(context)
                    context["conditions"] = f"{prefix}; {basis}; near kickoff through approximately 3 hours after kickoff: " + (", ".join(parts) or "measurements unavailable") + "."
                    context["adverse"] = adverse and exposure == "outdoor"
                    context["implications"] = impact if exposure == "outdoor" else "If exposed: " + impact + " Confirm roof/field exposure before applying."
                    return context
        except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError):
            pass  # Public weather coverage is optional; fall back to ESPN evidence.
    snapshot = info.get("weather") or game.get("weather") or {}
    if isinstance(snapshot, dict):
        detail = snapshot.get("displayValue") or snapshot.get("description") or snapshot.get("condition")
        temp = _number(snapshot.get("temperature"))
        parts = [str(detail)[:100]] if isinstance(detail, str) and detail else []
        if temp is not None:
            parts.append(f"ESPN temperature value {temp:g} (units not supplied)")
        # A snapshot with no timestamp/units is not a kickoff forecast. Do not
        # infer mph from an unlabelled number or substitute climate averages.
        for field, label in (("windSpeed", "wind"), ("windGust", "gusts")):
            value = snapshot.get(field)
            if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)?\s*(?:mph|km/h)", value.strip(), re.I):
                parts.append(f"{label} {value}")
        if parts:
            context["status"] = "espn_snapshot"
            context["conditions"] = f"{prefix}; ESPN weather snapshot: " + ", ".join(parts) + "; forecast timing/units not confirmed."
            context["implications"] = "Kickoff wind/precipitation not verified; check a fresh forecast before applying."
            return context
    context["conditions"] = f"{prefix}; kickoff forecast unavailable."
    context["implications"] = "Weather uncertainty; no numeric adjustment made."
    return context


def prop_weather_risk(context: dict, market: str, side: str = "") -> str:
    if not context.get("adverse"):
        return ""
    if market in {"player_pass_yds", "player_reception_yds", "player_receptions", "player_pass_completions"}:
        return "Adverse outdoor forecast; passing/receiving production more weather-sensitive."
    return "Adverse outdoor forecast; footing, game script and scoring conditions may change."
