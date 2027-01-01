"""Optional no-key pregame evidence for the existing paid AI analyst."""
from __future__ import annotations

from datetime import datetime, timezone
from http.client import HTTPException
import re
from urllib.parse import urlencode
from game_weather import _get_json, game_weather_context
from late_season import build_late_season_context, is_late_season, parse_time
from contract_incentives import collect_context as collect_incentive_context

ESPN = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/"


def _roster_names(payload):
    names = []
    for group in payload.get("athletes") or []:
        if not isinstance(group, dict):
            continue
        for player in group.get("items") or []:
            if not isinstance(player, dict):
                continue
            name = player.get("displayName") or player.get("fullName")
            if isinstance(name, str) and name.strip():
                names.append({"name": name.strip()})
    return names


def _articles(payload):
    result = []
    for item in payload.get("articles") or []:
        if not isinstance(item, dict):
            continue
        links = item.get("links") or {}
        web = links.get("web") or {} if isinstance(links, dict) else {}
        url = web.get("href") if isinstance(web, dict) else None
        if isinstance(url, str) and url.startswith("https://"):
            result.append({"headline": str(item.get("headline") or "")[:250],
                           "description": str(item.get("description") or "")[:500],
                           "published": item.get("published"), "url": url})
    return result


class ContextCollector:
    """Cache successful public responses only for the current pregame run."""
    def __init__(self, fetch=None, now=None):
        self.fetch = fetch or _get_json
        self.now = now
        self.cache = {}

    def get(self, url):
        if url not in self.cache:
            try:
                value = self.fetch(url)
                if isinstance(value, dict):
                    self.cache[url] = value
            except (OSError, HTTPException, ValueError, TypeError, AttributeError, KeyError):
                pass
        return self.cache.get(url, {})

    def collect(self, game):
        try:
            return self._collect(game)
        except (OSError, HTTPException, ValueError, TypeError, AttributeError, KeyError):
            # Optional context cannot prevent the original paid research.
            return {}

    def _collect(self, game):
        now = self.now or datetime.now(timezone.utc)
        kickoff = parse_time(game.get("event_start_utc"))
        if not kickoff or kickoff <= now:
            return {}
        sources = []
        summary = {}
        event_id = str(game.get("event_id") or "")
        if event_id.isdigit():
            summary_url = ESPN + "summary?" + urlencode({"event": event_id})
            summary = self.get(summary_url)
            if summary:
                sources.append({"title": "ESPN game summary / venue", "url": summary_url})
        weather = game_weather_context(game, {"game_info": summary.get("gameInfo") or {}},
                                       fetch=self.get, now=now)
        sources.extend(weather.pop("sources", []))
        if game.get("venue") and isinstance(game.get("scoreboard_url"), str):
            sources.append({"title": "ESPN scoreboard venue", "url": game["scoreboard_url"]})
        rest = []
        incentives = (game.get("value_context") or {}).get("contract_incentive_context") or {}
        if is_late_season(game):
            season = str(game.get("season") or "")
            standings_url = ("https://site.api.espn.com/apis/v2/sports/football/nfl/standings?"
                             + urlencode({"season": season, "type": 2})) if re.fullmatch(r"\d{4}", season) else ""
            standings = self.get(standings_url) if standings_url else {}
            candidates = {}
            articles = _articles(self.get(ESPN + "news?limit=100"))
            for name, team_id in ((game["Away Team"], game.get("away_team_id")),
                                  (game["Home Team"], game.get("home_team_id"))):
                if not str(team_id or "").isdigit():
                    continue
                root = ESPN + "teams/" + str(team_id) + "/"
                roster = self.get(root + "roster")
                candidates[name] = _roster_names(roster)
                if candidates[name]:
                    sources.append({"title": "ESPN current roster — " + name, "url": root + "roster"})
                # ESPN team news uses the league news endpoint with team filter.
                articles.extend(_articles(self.get(ESPN + "news?" + urlencode({"team": team_id, "limit": 30}))))
            if standings:
                sources.append({"title": "ESPN season standings", "url": standings_url})
            rest = build_late_season_context(game, candidates, standings,
                                             standings_url if standings else "", articles, now)
            if not incentives:
                incentives = collect_incentive_context(game,candidates,articles,now=now)
            # Bound the supplemental prompt; keep confirmed rest and workload reports first.
            for team in rest:
                rows = team["reports"]
                rows.sort(key=lambda r: (r["level"] != "monitor", r["published"]), reverse=True)
                team["reports"] = rows[:8]
                for row in team["reports"]:
                    sources.append({"title": "ESPN starter-rest / playoff evidence", "url": row["url"]})
                if len(rows) > 8:
                    team["status"] += "; additional reports omitted, verify with fresh research."
        # Keep the evidence separate from the AI's web-search citations.
        return {"as_of": now.isoformat(), "weather": weather, "starter_rest": rest,
                "contract_incentive_context": incentives, "sources": list({s["url"]: s for s in sources}.values())}
