"""The Odds API client: secure key storage, quota-aware caching, and NFL quote parsing.

No browser automation or sportsbook scraping is used.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import certifi
import keyring

SERVICE_NAME = "Betting Spreads"
ACCOUNT_NAME = "the_odds_api_key"
BASE_URL = "https://api.the-odds-api.com/v4"
SPORT_KEY = "americanfootball_nfl"
GAME_MARKETS = ("h2h", "spreads", "totals")

# An exhausted plan quota is terminal for the current slate run. Reset at
# application-run start; never spend more requests retrying every matchup.
_ODDS_API_QUOTA_EXHAUSTED_REASON: str | None = None
# In-memory balance survives quota-state file write failures during this process.
_LAST_KNOWN_REMAINING_CREDITS: int | None = None
_LAST_KNOWN_REMAINING_CREDITS_AT: datetime | None = None
# A failed paid request without a fresh balance must not authorize another.
_BALANCE_REQUIRES_REFRESH = False
_ODDS_API_RESERVE_CREDITS = max(0, int(os.environ.get("ODDS_API_RESERVE_CREDITS", "25")))
_RUN_USAGE: dict[str, Any] = {
    "requests": 0, "credits_used": 0, "requests_last": 0,
    "requests_remaining": None, "requests_used": None,
}


def reset_odds_api_run_state() -> None:
    """Clear per-run quota exhaustion and usage state before a new slate is researched."""
    global _ODDS_API_QUOTA_EXHAUSTED_REASON
    _ODDS_API_QUOTA_EXHAUSTED_REASON = None
    _RUN_USAGE.update({
        "requests": 0, "credits_used": 0, "requests_last": 0,
        "requests_remaining": None, "requests_used": None,
    })


def get_run_usage_stats() -> dict[str, Any]:
    """Return a copy of the API usage observed during this application run."""
    return dict(_RUN_USAGE)


def get_credit_status(refresh: bool = True) -> dict[str, Any]:
    """Read live subscription quota headers using the free /sports endpoint."""
    if not get_api_key():
        return {"status": "no_api_key", "requests_remaining": None}
    if refresh:
        try:
            _payload, headers = _request_json("/sports/")
        except Exception as exc:
            cached = _load_quota_state(max_age_hours=1)
            return {
                "status": "stale_or_unavailable",
                "requests_remaining": cached.get("requests_remaining"),
                "requests_used": cached.get("requests_used"),
                "checked_at": cached.get("updated_at"),
                "message": str(exc),
            }
        checked_at = datetime.now(timezone.utc)
        persistence_error = None
        try:
            _save_quota_state(headers)
        except OSError as exc:
            persistence_error = str(exc)
        result = {
            "status": "live",
            "requests_remaining": _as_int(headers.get("x-requests-remaining")),
            "requests_used": _as_int(headers.get("x-requests-used")),
            "requests_last": _as_int(headers.get("x-requests-last")),
            "checked_at": checked_at.isoformat(timespec="seconds"),
        }
        if persistence_error:
            result["persistence_warning"] = persistence_error
        return result
    cached = _load_quota_state()
    return {
        "status": "cached" if cached else "unavailable",
        "requests_remaining": cached.get("requests_remaining"),
        "requests_used": cached.get("requests_used"),
        "checked_at": cached.get("updated_at"),
    }


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None

# Pass 1: core player markets. Anytime TD is deliberately included.
PASS1_MARKETS = (
    "player_pass_yds",
    "player_pass_tds",
    "player_pass_attempts",
    "player_pass_completions",
    "player_rush_yds",
    "player_rush_attempts",
    "player_receptions",
    "player_reception_yds",
    "player_anytime_td",
)

# Pass 2: only targeted, evidence-supported markets. Defensive player props
# (sacks/tackles) are intentionally absent; those remain ESPN research inputs.
PASS2_TD_MARKETS = ("player_1st_td",)

# Additional full-game player markets fetched only when the primary feed does
# not contain enough distinct verified selections for the three-pick target.
SUPPLEMENTAL_PLAYER_MARKETS = (
    "player_pass_interceptions",
    "player_rush_tds",
    "player_reception_tds",
    "player_reception_longest",
    "player_pass_longest_completion",
    "player_pass_rush_yds",
    "player_rush_reception_yds",
    "player_pass_rush_reception_yds",
)

PASS2_MARKETS = (
    "player_pass_interceptions",
    "player_rush_tds",
    "player_reception_tds",
    "player_reception_longest",
    "player_pass_longest_completion",
    "player_pass_rush_yds",
    "player_rush_reception_yds",
    "player_pass_rush_reception_yds",
    "player_pass_yds_q1",
    "player_1st_td",
    "h2h_q1",
    "spreads_q1",
    "totals_q1",
    "h2h_h1",
    "spreads_h1",
    "totals_h1",
)

MARKET_LABELS = {
    "h2h": "full-game moneyline",
    "spreads": "full-game spread",
    "totals": "full-game total",
    "player_pass_yds": "passing yards",
    "player_pass_tds": "passing touchdowns",
    "player_pass_attempts": "passing attempts",
    "player_pass_completions": "completions",
    "player_pass_interceptions": "passing interceptions",
    "player_rush_yds": "rushing yards",
    "player_rush_attempts": "rushing attempts",
    "player_receptions": "receptions",
    "player_reception_yds": "receiving yards",
    "player_reception_tds": "receiving touchdowns",
    "player_rush_tds": "rushing touchdowns",
    "player_anytime_td": "anytime touchdown",
    "player_1st_td": "first touchdown scorer",
    "player_reception_longest": "longest reception",
    "player_pass_longest_completion": "longest pass completion",
    "player_rush_longest": "longest rush",
    "player_pass_rush_yds": "passing plus rushing yards",
    "player_rush_reception_yds": "rushing plus receiving yards",
    "player_pass_rush_reception_yds": "passing, rushing and receiving yards",
    "player_pass_yds_q1": "first quarter passing yards",
    "h2h_q1": "first quarter moneyline",
    "spreads_q1": "first quarter spread",
    "totals_q1": "first quarter total",
    "h2h_h1": "first half moneyline",
    "spreads_h1": "first half spread",
    "totals_h1": "first half total",
}


def get_api_key() -> str:
    value = os.environ.get("THE_ODDS_API_KEY", "").strip()
    if value:
        return value
    try:
        return (keyring.get_password(SERVICE_NAME, ACCOUNT_NAME) or "").strip()
    except Exception:
        return ""


def save_api_key(value: str) -> None:
    value = str(value or "").strip()
    if not value:
        raise ValueError("The Odds API key cannot be blank.")
    keyring.set_password(SERVICE_NAME, ACCOUNT_NAME, value)


def _prompt_for_api_key_cli() -> bool:
    """Prompt visibly in Terminal when the application is running in CLI mode."""
    import getpass
    import sys

    if not sys.stdin or not sys.stdin.isatty():
        print(
            "The Odds API key is not configured. Set THE_ODDS_API_KEY or run "
            "the application interactively to configure it. Continuing without "
            "verified sportsbook quotes.",
            file=sys.stderr,
        )
        return False

    print(
        "The Odds API key is not configured. The key will be stored securely "
        "in your OS credential store, not in this project or workbook."
    )
    try:
        value = getpass.getpass(
            "Paste The Odds API key (press Enter to continue without odds): "
        ).strip()
    except (EOFError, KeyboardInterrupt):
        print("\nContinuing without verified sportsbook quotes.")
        return False

    if not value:
        print("Continuing without verified sportsbook quotes.")
        return False
    try:
        save_api_key(value)
    except Exception as exc:
        print(f"Could not save The Odds API key: {exc}", file=sys.stderr)
        return False
    print("The Odds API key was saved securely.")
    return True


def ensure_api_key_configured(use_gui: bool = True) -> bool:
    """Prompt for the Odds API key using a GUI or a visible Terminal prompt."""
    if get_api_key():
        return True
    if not use_gui:
        return _prompt_for_api_key_cli()

    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.title("Configure The Odds API")
        root.geometry("560x210")
        root.resizable(False, False)
        root.attributes("-topmost", True)
        tk.Label(
            root,
            text=("Paste your The Odds API key. It will be stored in macOS Keychain "
                  "or Windows Credential Manager, not in this project or workbook. "
                  "Leave it blank to continue without verified sportsbook quotes."),
            wraplength=510, justify="left",
        ).pack(padx=18, pady=(18, 12), anchor="w")
        entry = tk.Entry(root, show="*", width=68)
        entry.pack(padx=18, fill="x")
        result = {"configured": False}

        def save() -> None:
            value = entry.get().strip()
            if not value:
                messagebox.showwarning("API key required", "Paste the key or choose Continue without odds.", parent=root)
                return
            try:
                save_api_key(value)
            except Exception as exc:
                messagebox.showerror("Could not save API key", str(exc), parent=root)
                return
            result["configured"] = True
            root.destroy()

        buttons = tk.Frame(root)
        buttons.pack(pady=18)
        tk.Button(buttons, text="Save key securely", command=save).pack(side="left", padx=6)
        tk.Button(buttons, text="Continue without odds", command=root.destroy).pack(side="left", padx=6)
        root.mainloop()
        return bool(result["configured"] or get_api_key())
    except Exception as exc:
        import sys
        print(
            f"Could not open the API-key window ({exc}). Falling back to Terminal.",
            file=sys.stderr,
        )
        return _prompt_for_api_key_cli()


def _cache_dir() -> Path:
    # Keep writable app data outside a packaged .app/.exe bundle.
    return Path.home() / ".betting_spreads" / "odds_cache"


def _quota_state_path() -> Path:
    return _cache_dir() / "quota_state.json"


def _load_quota_state(max_age_hours: int | None = None) -> dict[str, Any]:
    try:
        state = json.loads(_quota_state_path().read_text(encoding="utf-8"))
        updated = datetime.fromisoformat(state.get("updated_at", ""))
        if max_age_hours is not None and datetime.now(timezone.utc) - updated > timedelta(hours=max_age_hours):
            return {}
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _known_remaining_credits() -> int | None:
    if _BALANCE_REQUIRES_REFRESH:
        refreshed = get_credit_status(refresh=True)
        return _as_int(refreshed.get("requests_remaining")) if refreshed.get("status") == "live" else None
    global _LAST_KNOWN_REMAINING_CREDITS, _LAST_KNOWN_REMAINING_CREDITS_AT
    now = datetime.now(timezone.utc)
    if (_LAST_KNOWN_REMAINING_CREDITS is not None
            and _LAST_KNOWN_REMAINING_CREDITS_AT is not None
            and now - _LAST_KNOWN_REMAINING_CREDITS_AT <= timedelta(hours=1)):
        return _LAST_KNOWN_REMAINING_CREDITS
    state = _load_quota_state(max_age_hours=1)
    persisted = _as_int(state.get("requests_remaining"))
    if persisted is not None:
        return persisted
    # A stale in-memory observation must not authorize a paid request.
    refreshed = get_credit_status(refresh=True)
    return _as_int(refreshed.get("requests_remaining"))


def _save_quota_state(headers: dict[str, str]) -> None:
    global _LAST_KNOWN_REMAINING_CREDITS, _LAST_KNOWN_REMAINING_CREDITS_AT, _BALANCE_REQUIRES_REFRESH
    remaining = headers.get("x-requests-remaining")
    used = headers.get("x-requests-used")
    last = headers.get("x-requests-last")
    if remaining in (None, "") and used in (None, "") and last in (None, ""):
        return
    remaining_value = _as_int(remaining)
    # Update the safety-critical in-memory balance before attempting disk I/O.
    # If the cache directory is read-only/full, reserve checks still use live headers.
    if remaining_value is not None:
        _LAST_KNOWN_REMAINING_CREDITS = remaining_value
        _LAST_KNOWN_REMAINING_CREDITS_AT = datetime.now(timezone.utc)
        _BALANCE_REQUIRES_REFRESH = False
    path = _quota_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "requests_remaining": remaining_value,
        "requests_used": _as_int(used),
        "requests_last": _as_int(last),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _cache_path(key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return _cache_dir() / f"{digest}.json"


def _request_json(path: str, params: dict[str, str] | None = None) -> tuple[Any, dict[str, str]]:
    api_key = get_api_key()
    if not api_key:
        raise RuntimeError("The Odds API key is not configured.")
    query = urllib.parse.urlencode(params or {})
    url = f"{BASE_URL}{path}" + (f"?{query}" if query else "")
    request = urllib.request.Request(
        url,
        headers={
            "x-api-key": api_key,
            "User-Agent": "Betting-Spreads/1.0 (documented odds API client)",
            "Accept": "application/json",
        },
    )
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            headers = {k.lower(): v for k, v in response.headers.items()}
            _RUN_USAGE["requests"] += 1
            last_cost = _as_int(headers.get("x-requests-last")) or 0
            _RUN_USAGE["requests_last"] = last_cost
            _RUN_USAGE["credits_used"] += last_cost
            _RUN_USAGE["requests_remaining"] = _as_int(headers.get("x-requests-remaining"))
            _RUN_USAGE["requests_used"] = _as_int(headers.get("x-requests-used"))
            # A charged response may have valid quota headers even if its body
            # is truncated or malformed. Preserve them before attempting JSON.
            try:
                body = json.loads(response.read().decode("utf-8"))
            except Exception:
                try:
                    _save_quota_state(headers)
                except OSError:
                    pass
                raise
            return body, headers
    except urllib.error.HTTPError as exc:
        global _ODDS_API_QUOTA_EXHAUSTED_REASON
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        if exc.code == 401 and "OUT_OF_USAGE_CREDITS" in detail:
            _ODDS_API_QUOTA_EXHAUSTED_REASON = (
                "The Odds API usage quota is exhausted (OUT_OF_USAGE_CREDITS). "
                "Remaining matchup requests are skipped for this run."
            )
        if exc.code == 429:
            raise RuntimeError(
                "The Odds API quota/rate limit was reached (HTTP 429). No further odds requests were attempted."
            ) from exc
        if exc.code in (401, 403):
            raise RuntimeError(
                f"The Odds API rejected the key or plan permissions (HTTP {exc.code}): {detail}"
            ) from exc
        raise RuntimeError(f"The Odds API request failed (HTTP {exc.code}): {detail}") from exc


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _event_cache_key(event_id: str, markets: tuple[str, ...]) -> str:
    return f"{event_id}|us|american|{','.join(markets)}"


def _load_fresh_cache(key: str, max_age_minutes: int = 5) -> dict[str, Any] | None:
    path = _cache_path(key)
    if not path.is_file():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        saved = datetime.fromisoformat(record["cached_at"])
        if datetime.now(timezone.utc) - saved <= timedelta(minutes=max_age_minutes):
            return record
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _save_cache(key: str, record: dict[str, Any]) -> None:
    path = _cache_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def _find_event(game: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any] | None:
    away = _norm(game.get("Away Team", ""))
    home = _norm(game.get("Home Team", ""))
    try:
        target = datetime.fromisoformat(str(game.get("event_start_utc", "")).replace("Z", "+00:00"))
    except ValueError:
        target = None
    candidates = []
    for event in events:
        if _norm(event.get("away_team", "")) != away or _norm(event.get("home_team", "")) != home:
            continue
        try:
            kickoff = datetime.fromisoformat(str(event.get("commence_time", "")).replace("Z", "+00:00"))
            delta = abs((kickoff - target).total_seconds()) if target else 0
        except ValueError:
            delta = 0
        if delta <= 8 * 3600:
            candidates.append((delta, event))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


def _parse_quotes(event_data: dict[str, Any], retrieved_at: str) -> list[dict[str, Any]]:
    """Normalize player props and full-game sportsbook markets."""
    quotes: list[dict[str, Any]] = []
    event_id = str(event_data.get("id") or "")
    for bookmaker in event_data.get("bookmakers", []) or []:
        book_name = str(bookmaker.get("title") or bookmaker.get("key") or "Unknown sportsbook")
        book_key = str(bookmaker.get("key") or "")
        for market in bookmaker.get("markets", []) or []:
            market_key = str(market.get("key") or "")
            label = MARKET_LABELS.get(market_key, market_key.replace("_", " "))
            updated = str(market.get("last_update") or retrieved_at)
            for outcome in market.get("outcomes", []) or []:
                side = str(outcome.get("name") or "").strip()
                description = str(outcome.get("description") or "").strip()
                point = outcome.get("point")
                price = outcome.get("price")
                if price in (None, ""):
                    continue

                if market_key in GAME_MARKETS:
                    if market_key == "totals":
                        player = "Game Total"
                        if side.casefold() not in {"over", "under"} or point in (None, ""):
                            continue
                        line = f"{side} {point}"
                    else:
                        player = side
                        if not player:
                            continue
                        if market_key == "spreads":
                            if point in (None, ""):
                                continue
                            try:
                                line = f"{player} {float(point):+g}"
                            except (TypeError, ValueError):
                                continue
                        else:
                            line = player
                    quote_type = "game"
                else:
                    player = description
                    # Some yes/no scorer feeds put the player in name and Yes/No in description.
                    if market_key in {"player_anytime_td", "player_tds", "player_1st_td", "player_last_td"}:
                        if player.casefold() in {"yes", "no", "over", "under"} and side.casefold() not in {"yes", "no", "over", "under"}:
                            player, side = side, player
                        elif not player and side.casefold() not in {"yes", "no", "over", "under"}:
                            player, side = side, "Yes"
                    if not player:
                        continue
                    line = (
                        f"{side} {point}" if point not in (None, "") else
                        side if side else "Yes"
                    )
                    quote_type = "player"

                quotes.append({
                    "player": player,
                    "market": label,
                    "market_key": market_key,
                    "market_type": quote_type,
                    "side": side,
                    "line": line,
                    "point": point,
                    "price": f"{int(price):+d}" if isinstance(price, (int, float)) else str(price),
                    "sportsbook": book_name,
                    "sportsbook_key": book_key,
                    "source_url": "https://the-odds-api.com/",
                    "event_id": event_id,
                    "retrieved_at": retrieved_at,
                    "market_updated_at": updated,
                })
    return quotes


def _available_market_keys(payload: Any) -> set[str]:
    """Extract currently listed market keys from the free event-markets endpoint."""
    if not isinstance(payload, dict):
        return set()
    bookmakers = payload.get("bookmakers") or []
    if not isinstance(bookmakers, list):
        return set()
    return {
        str(market.get("key") or "")
        for bookmaker in bookmakers if isinstance(bookmaker, dict)
        for market in (bookmaker.get("markets") or [])
        if isinstance(market, dict) and market.get("key")
    }


def fetch_event_quotes(
    game: dict[str, Any],
    markets: tuple[str, ...] = PASS1_MARKETS,
    refresh: bool = False,
) -> dict[str, Any]:
    """Discover listed markets first, then fetch only available quotes for one matchup."""
    global _BALANCE_REQUIRES_REFRESH
    if not get_api_key():
        return {"quotes": [], "status": "no_api_key", "usage": {}}
    sport_key = "americanfootball_ncaaf" if game.get("sport") == "college" else SPORT_KEY
    cache_key = _event_cache_key(str(game.get("event_id") or ""), markets)
    if sport_key != SPORT_KEY:
        cache_key = sport_key + "|" + cache_key
    cached = None if refresh else _load_fresh_cache(cache_key)
    if cached:
        return {**cached, "status": "cached"}
    if _ODDS_API_QUOTA_EXHAUSTED_REASON:
        return {
            "quotes": [], "status": "quota_exhausted",
            "message": _ODDS_API_QUOTA_EXHAUSTED_REASON,
            "usage": {"requests_remaining": _LAST_KNOWN_REMAINING_CREDITS},
        }
    remaining_before_request = _known_remaining_credits()
    if _ODDS_API_QUOTA_EXHAUSTED_REASON:
        return {"quotes": [], "status": "quota_exhausted",
                "message": _ODDS_API_QUOTA_EXHAUSTED_REASON,
                "usage": {"requests_remaining": _LAST_KNOWN_REMAINING_CREDITS}}
    if remaining_before_request is None:
        return {"quotes": [], "status": "balance_unavailable",
                "message": "Odds API request skipped because the credit balance could not be established.",
                "usage": {"requests_remaining": None}}
    if remaining_before_request <= _ODDS_API_RESERVE_CREDITS + 1:
        return {
            "quotes": [], "status": "reserve_protected",
            "message": (
                f"Odds API request skipped to preserve the configured "
                f"{_ODDS_API_RESERVE_CREDITS}-credit reserve, including the one-credit "
                f"market-discovery request; last known balance was {remaining_before_request} credits."
            ),
            "usage": {"requests_remaining": remaining_before_request},
        }

    events, event_headers = _request_json(
        f"/sports/{sport_key}/events",
        {"dateFormat": "iso"},
    )
    # Use the newest quota observation before paid market discovery.
    try:
        _save_quota_state(event_headers)
    except OSError:
        pass  # The in-memory balance was updated before persistence was attempted.
    event_remaining = _as_int(event_headers.get("x-requests-remaining"))
    if event_remaining is not None and event_remaining <= _ODDS_API_RESERVE_CREDITS + 1:
        return {
            "quotes": [], "status": "reserve_protected",
            "message": (f"Market discovery skipped to preserve the configured "
                        f"{_ODDS_API_RESERVE_CREDITS}-credit reserve; "
                        f"the latest events response reports {event_remaining} credits."),
            "usage": event_headers,
        }
    event = _find_event(game, events if isinstance(events, list) else [])
    if not event:
        return {
            "quotes": [], "status": "event_not_matched",
            "message": "No matching The Odds API event was found for this ESPN matchup.",
            "usage": event_headers,
        }

    event_id = str(event.get("id") or "")
    discovery_error = ""
    discovery_headers: dict[str, str] = {}
    try:
        available_payload, discovery_headers = _request_json(
            f"/sports/{sport_key}/events/{event_id}/markets",
            {"regions": "us", "dateFormat": "iso"},
        )
        try:
            _save_quota_state(discovery_headers)
        except OSError:
            pass  # The live in-memory quota remains usable.
        available = _available_market_keys(available_payload)
    except Exception as exc:
        if _ODDS_API_QUOTA_EXHAUSTED_REASON:
            return {
                "quotes": [], "status": "quota_exhausted",
                "event_id": event_id,
                "message": _ODDS_API_QUOTA_EXHAUSTED_REASON,
                "usage": {"requests_remaining": _LAST_KNOWN_REMAINING_CREDITS},
            }
        if sport_key != SPORT_KEY:
            return {"quotes": [], "status": "market_discovery_unavailable",
                    "message": "College markets could not be established; no speculative odds request made.",
                    "usage": {"requests_remaining": _LAST_KNOWN_REMAINING_CREDITS}}
        # Preserve the original request path if market discovery is temporarily
        # unavailable, but make the fallback explicit in the returned status.
        available = set(markets)
        discovery_error = f"{type(exc).__name__}: {exc}"
        # Discovery may have consumed credits even though no usable body was
        # received. Never authorize the fallback from a cached pre-discovery
        # observation; require a successful free balance preflight.
        _BALANCE_REQUIRES_REFRESH = True
        status = get_credit_status(refresh=True)
        fresh_remaining = _as_int(status.get("requests_remaining"))
        if _ODDS_API_QUOTA_EXHAUSTED_REASON:
            return {"quotes": [], "status": "quota_exhausted", "event_id": event_id,
                    "message": _ODDS_API_QUOTA_EXHAUSTED_REASON,
                    "usage": {"requests_remaining": _LAST_KNOWN_REMAINING_CREDITS}}
        if status.get("status") != "live" or fresh_remaining is None:
            return {"quotes": [], "status": "balance_unavailable", "event_id": event_id,
                    "message": "Odds request skipped: live balance unavailable after failed market discovery.",
                    "usage": {"requests_remaining": None}, "market_discovery_error": discovery_error}
    else:
        fresh_remaining = None

    requested = tuple(market for market in markets if market in available)
    if not requested:
        remaining = _LAST_KNOWN_REMAINING_CREDITS
        return {
            "quotes": [], "status": "no_requested_markets_listed",
            "event_id": event_id, "available_markets": sorted(available),
            "requested_markets": [],
            "message": "The event-markets endpoint listed no requested player/game markets.",
            "usage": {"requests_remaining": remaining},
            "market_discovery_error": discovery_error,
        }

    remaining = fresh_remaining if fresh_remaining is not None else _known_remaining_credits()
    if _ODDS_API_QUOTA_EXHAUSTED_REASON:
        return {"quotes": [], "status": "quota_exhausted", "event_id": event_id,
                "message": _ODDS_API_QUOTA_EXHAUSTED_REASON,
                "usage": {"requests_remaining": _LAST_KNOWN_REMAINING_CREDITS}}
    if remaining is None:
        return {"quotes": [], "status": "balance_unavailable", "event_id": event_id,
                "message": "Odds API odds request skipped because the credit balance could not be established.",
                "usage": {"requests_remaining": None}}
    estimated_odds_cost = len(requested)  # one US region; unique returned markets cost one credit each
    if (
        remaining is not None
        and remaining - estimated_odds_cost < _ODDS_API_RESERVE_CREDITS
    ):
        return {
            "quotes": [], "status": "reserve_protected",
            "event_id": event_id, "available_markets": sorted(available),
            "requested_markets": list(requested),
            "message": (
                f"Odds request skipped: up to {estimated_odds_cost} credits would breach "
                f"the {_ODDS_API_RESERVE_CREDITS}-credit reserve. "
                f"{remaining} credits remain after market discovery."
            ),
            "usage": {"requests_remaining": remaining},
            "market_discovery_error": discovery_error,
        }

    params = {
        "regions": "us",
        "markets": ",".join(requested),
        "oddsFormat": "american",
        "dateFormat": "iso",
    }
    payload, headers = _request_json(
        f"/sports/{sport_key}/events/{event_id}/odds",
        params,
    )
    retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        _save_quota_state(headers)
    except OSError:
        pass  # Preserve successfully retrieved quotes despite a persistence failure.
    quotes = _parse_quotes(payload if isinstance(payload, dict) else {}, retrieved_at)
    quote_counts: dict[str, int] = {}
    for quote in quotes:
        key = str(quote.get("market_key") or "")
        quote_counts[key] = quote_counts.get(key, 0) + 1
    record = {
        "cached_at": retrieved_at,
        "quotes": quotes,
        "status": "fetched",
        "event_id": event_id,
        "retrieved_at": retrieved_at,
        "available_markets": sorted(available),
        "requested_markets": list(requested),
        "quote_counts_by_market": quote_counts,
        "market_discovery_error": discovery_error,
        "usage": {
            "requests_used": headers.get("x-requests-used"),
            "requests_remaining": headers.get("x-requests-remaining"),
            "requests_last": headers.get("x-requests-last"),
        },
    }
    try:
        _save_cache(cache_key, record)
    except OSError:
        record["cache_persistence_warning"] = "Quote cache could not be written; live quotes retained."
    return record


def research_supports_first_td(research_text: str) -> bool:
    """Return true only when collected player logs show a credible scoring-role candidate."""
    for line in str(research_text or "").splitlines():
        if not line.startswith("ESPN CURRENT-SEASON PLAYER GAME LOGS"):
            continue
        marker = line.find(": [")
        if marker < 0:
            continue
        try:
            records = json.loads(line[marker + 2:])
        except (TypeError, ValueError):
            continue
        for record in records if isinstance(records, list) else []:
            if not isinstance(record, dict):
                continue
            log = record.get("season_game_log")
            if not isinstance(log, dict):
                continue
            try:
                games = int(log.get("games_available") or 0)
            except (TypeError, ValueError):
                continue
            totals_by_category = log.get("season_totals", {})
            totals = next(iter(totals_by_category.values()), {}) if isinstance(totals_by_category, dict) else {}
            if games <= 0 or not isinstance(totals, dict):
                continue
            try:
                rushing_tds = float(totals.get("rushingTouchdowns", 0) or 0)
                receiving_tds = float(totals.get("receivingTouchdowns", 0) or 0)
                carries = float(totals.get("rushingAttempts", 0) or 0)
                targets = float(totals.get("receivingTargets", 0) or 0)
            except (TypeError, ValueError):
                continue
            position = str(record.get("position") or "").upper()
            if position == "RB" and carries / games >= 7 and rushing_tds >= 2:
                return True
            if position in {"WR", "TE"} and targets / games >= 5 and receiving_tds >= 2:
                return True
            if position == "QB" and carries / games >= 3 and rushing_tds >= 1:
                return True
    return False


def summarize_quotes(
    quotes: list[dict[str, Any]],
    candidate_players: list[str] | None = None,
) -> str:
    """Summarize exact lines, prioritizing researched matchup players and retaining full quotes for validation."""
    if not quotes:
        return "No sportsbook quotes were returned for the requested markets."

    def decimal_odds(value: Any) -> float:
        try:
            price = float(str(value).replace("+", ""))
        except (TypeError, ValueError):
            return 0.0
        if price > 0:
            return 1.0 + price / 100.0
        if price < 0:
            return 1.0 + 100.0 / abs(price)
        return 0.0

    best_by_side: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for quote in quotes:
        key = (
            str(quote.get("market_key") or ""),
            str(quote.get("player") or ""),
            str(quote.get("point") if quote.get("point") is not None else ""),
            str(quote.get("side") or ""),
        )
        prior = best_by_side.get(key)
        if prior is None or decimal_odds(quote.get("price")) > decimal_odds(prior.get("price")):
            best_by_side[key] = quote

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for quote in best_by_side.values():
        key = (
            str(quote.get("market_key") or ""),
            str(quote.get("player") or ""),
            str(quote.get("point") if quote.get("point") is not None else ""),
        )
        grouped.setdefault(key, []).append(quote)

    market_priority = {
        "h2h": 0, "spreads": 1, "totals": 2,
        "player_pass_yds": 3, "player_rush_yds": 4,
        "player_reception_yds": 5, "player_receptions": 6,
        "player_pass_tds": 7, "player_anytime_td": 8,
        "player_pass_attempts": 9, "player_pass_completions": 10,
        "player_rush_attempts": 11,
    }
    game_lines = []
    player_lines = []
    for (market_key, player, point), sides in grouped.items():
        label = str(sides[0].get("market") or market_key)
        side_text = " / ".join(
            f"{q.get('line')} {q.get('price')}@{q.get('sportsbook')}"
            for q in sorted(sides, key=lambda q: str(q.get("side") or ""))
        )
        line = f"{player} | {label} | {side_text}"
        if sides[0].get("market_type") == "game":
            game_lines.append((market_priority.get(market_key, 99), line))
        else:
            player_lines.append((market_priority.get(market_key, 99), player, line))

    lines = [
        "ODDS QUOTES RETRIEVED: "
        + str(max(str(q.get("retrieved_at") or "") for q in quotes))
        + " | Best available price per exact side across returned US books."
    ]
    if game_lines:
        lines.append("THE ODDS API VERIFIED FULL-GAME SPORTSBOOK MARKETS:")
        lines.extend(line for _, line in sorted(game_lines))
    if player_lines:
        # Put quotes for researched matchup candidates first. The full quote
        # records remain available for exact post-AI validation.
        def normalize_player(value: str) -> str:
            return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())

        candidate_order = {
            normalize_player(name): index
            for index, name in enumerate(candidate_players or [])
            if str(name or "").strip()
        }
        if candidate_order:
            matching = [
                item for item in player_lines
                if normalize_player(item[1]) in candidate_order
            ]
        else:
            matching = []
        if matching:
            player_lines = matching
            player_lines.sort(key=lambda item: (
                candidate_order.get(normalize_player(item[1]), 999),
                item[0], item[1], item[2],
            ))
        else:
            # Preserve the event-wide quote pool if candidate/roster names do
            # not normalize to the sportsbook feed's player labels.
            player_lines.sort(key=lambda item: (item[0], item[1], item[2]))
        shown = player_lines[:45]
        lines.append("THE ODDS API VERIFIED PLAYER-PROP QUOTES (best price per exact side):")
        lines.extend(line for _, _, line in shown)
        if len(player_lines) > len(shown):
            lines.append(
                f"{len(player_lines) - len(shown)} additional exact player market/line groups "
                "were retained for validation but omitted from the compact AI context."
            )
    return "\n".join(lines)
