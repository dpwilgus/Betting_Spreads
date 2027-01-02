"""College-only ESPN data adapter. No NFL endpoints or synthetic player statistics."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from live_research import (_get_json, _compact_player_gamelog, _compact_team_stats,
                           _extract_roster_players, _extract_recent_team_results)
from research_props import number

ET = ZoneInfo("America/New_York")
SITE = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/"
CORE = "https://sports.core.api.espn.com/v2/sports/football/leagues/college-football/"
LOG = "https://site.web.api.espn.com/apis/common/v3/sports/football/college-football/"
MAX_GAMES = 16
MAX_PLAYERS_PER_TEAM = 12
SKILL = {"QB", "RB", "WR", "TE"}


def _dt(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except ValueError:
        return None


def scoreboard_url(day: date | None = None):
    # ESPN's dated scoreboard represents the Eastern sports day (including
    # late games whose ISO UTC date is the following day).
    start = day or datetime.now(ET).date()
    return SITE + "scoreboard?" + urlencode({
        "dates": start.strftime("%Y%m%d"), "groups": 80, "limit": 100,
    })


def fetch_college_games(day: date | None = None, cfp_only: bool = False, *, top25_only: bool = True):
    from main import extract_games
    start = day or datetime.now(ET).date()
    end = start if day else start + timedelta(days=6)
    selected = []
    seen = set()
    data_sets = [_get_json(scoreboard_url(start + timedelta(days=i)))
                 for i in range((end-start).days + 1)]
    games, by_id = [], {}
    season = start.year - int(start.month < 3)
    for data in data_sets:
        if not data.get("events"):
            continue
        daily, season, _ = extract_games(data)
        games.extend(daily)
        by_id.update({str(e["id"]): e for e in data["events"] if e.get("id")})
    for game in games:
        if game["event_id"] in seen:
            continue
        seen.add(game["event_id"])
        event = by_id.get(game["event_id"], {})
        comp = (event.get("competitions") or [{}])[0]
        kickoff = _dt(game["event_start_utc"])
        if not kickoff or not start <= kickoff.astimezone(ET).date() <= end:
            continue
        ranks = {}
        for competitor in comp.get("competitors", []):
            rank = (competitor.get("curatedRank") or {}).get("current")
            if isinstance(rank, int) and not isinstance(rank, bool) and 1 <= rank <= 25:
                ranks[competitor.get("homeAway")] = rank
        notes = "; ".join(str(n.get("headline") or "") for n in comp.get("notes", []) if isinstance(n, dict))
        cfp = bool(re.search(r"college football playoff|\bCFP\b", notes, re.I))
        if ((top25_only or cfp_only) and not ranks) or (cfp_only and not cfp):
            continue
        game.update(sport="college", away_rank=ranks.get("away"), home_rank=ranks.get("home"),
                    cfp=cfp, bowl=notes, neutral_site=bool(comp.get("neutralSite")),
                    scoreboard_state=(event.get("status") or {}).get("type", {}).get("state"),
                    season=(event.get("season") or {}).get("year", season))
        selected.append(game)
    # CFP first; then games involving two ranked teams, then highest ranked.
    selected.sort(key=lambda g: (not g["cfp"], not (g["away_rank"] and g["home_rank"]),
                                 min(g["away_rank"] or 99, g["home_rank"] or 99),
                                 g["event_start_utc"], g["event_id"]))
    if not selected:
        raise ValueError(f"No {'ranked ' if top25_only or cfp_only else ''}college football games found for the requested Eastern date(s).")
    if len({g["season"] for g in selected}) != 1:
        raise ValueError("Selected college slate spans multiple seasons; specify a date.")
    season = selected[0]["season"]
    return sorted(selected[:MAX_GAMES], key=lambda g: _dt(g["event_start_utc"])), season, str(day) if day else f"{start} to {end}"


def _leader_ids(payload):
    # Prioritize current passing, rushing, receiving, and scoring roles; don't
    # request every scholarship athlete's game log.
    limits = {"passingLeader": 1, "rushingLeader": 4, "receivingLeader": 5,
              "rushingTouchdowns": 3, "receivingTouchdowns": 3}
    groups = {c.get("name"): c.get("leaders", []) for c in payload.get("categories", [])}
    chosen = {}
    for category, limit in limits.items():
        for entry in groups.get(category, [])[:limit]:
            value = number(entry.get("value"))
            ref = str((entry.get("athlete") or {}).get("$ref") or "")
            match = re.search(r"/athletes/(\d+)(?:\?|$)", ref)
            if match and value is not None and value > 0:
                chosen.setdefault(match.group(1), category)
    return dict(list(chosen.items())[:MAX_PLAYERS_PER_TEAM])


def _college_log(payload, position, team_id, cutoff, season):
    """Compute totals from distinct completed current-team games, including prior playoff rounds.

    ESPN's postseason totals may repeat regular-season totals. Summing documented
    game rows avoids duplicate totals and future-game leakage.
    """
    metadata = payload.get("events") or {}
    names = payload.get("names") or []
    rows = {}
    for section in payload.get("seasonTypes", []):
        if not str(section.get("displayName") or "").startswith(str(season)):
            continue
        for category in section.get("categories", []):
            for item in category.get("events", []):
                ident = str(item.get("eventId") or "")
                meta = metadata.get(ident) or {}
                stamp = _dt(meta.get("gameDate"))
                if not ident or not stamp or stamp >= cutoff or meta.get("gameResult") not in {"W", "L", "T"}:
                    continue
                team_ids = {str(meta.get(k) or "") for k in ("homeTeamId", "awayTeamId")}
                if str(team_id) not in team_ids or str((meta.get("team") or {}).get("id") or "") != str(team_id):
                    continue
                stats = {k: number(v) for k, v in zip(names, item.get("stats", []))}
                stats = {k: v for k, v in stats.items() if v is not None}
                if not stats:
                    continue
                record = {"date": meta["gameDate"], "week": meta.get("week"),
                          "opponent": (meta.get("opponent") or {}).get("displayName"),
                          "home_away": meta.get("atVs"), "result": meta["gameResult"],
                          "stats": stats}
                if ident in rows and rows[ident]["stats"] != stats:
                    # Conflicting duplicated observations invalidate this player log.
                    return {}
                rows[ident] = record
    ordered = sorted(rows.values(), key=lambda r: r["date"], reverse=True)
    common = set.intersection(*(set(g["stats"]) for g in ordered)) if ordered else set()
    # Only additive production/workload is used by the shared prop engine.
    additive = {"passingAttempts", "completions", "passingYards", "passingTouchdowns",
                "interceptions", "rushingAttempts", "rushingYards", "rushingTouchdowns",
                "receptions", "receivingYards", "receivingTouchdowns", "receivingTargets"}
    totals = {k: sum(g["stats"][k] for g in ordered) for k in common & additive}
    return _compact_player_gamelog({"games_available": len(ordered),
                "season_totals": {"completed games": totals}, "recent_games": ordered}, position)


def _opponent_stats(payload):
    result = _compact_team_stats(payload)
    opponent = payload.get("results", {}).get("opponent") or []
    mapping = {"passingYardsPerGame": "passingYardsAllowedPerGame",
               "rushingYardsPerGame": "rushingYardsAllowedPerGame",
               "totalPointsPerGame": "pointsAllowedPerGame"}
    defensive = {}
    for category in opponent:
        if isinstance(category, dict):
            for stat in category.get("stats", []):
                label = mapping.get(stat.get("name"))
                value = number(stat.get("value"))
                if label and value is not None:
                    defensive[label] = value
    result["categories"].setdefault("defensive", []).extend(
        {"name": k, "value": v} for k, v in defensive.items())
    return result


def collect_college_research(game):
    """Adapt current college rosters, leaders, logs, news and team form to shared analysis."""
    cutoff = min(_dt(game["event_start_utc"]), datetime.now(timezone.utc))
    season = int(game["season"])
    sources, gaps, sections = [], [], []
    rosters, candidates, statuses, stats, results = {}, {}, [], {}, {}
    game_info = {}
    def fetch(url, title):
        try:
            payload = _get_json(url, timeout=15)
            if not isinstance(payload, dict) or not payload:
                raise ValueError("empty data")
            sources.append({"title": title, "url": url})
            return payload
        except Exception as exc:
            gaps.append(f"{title}: {type(exc).__name__}")
            return {}
    event_url = SITE + "summary?" + urlencode({"event": game["event_id"]})
    summary = fetch(event_url, "ESPN college matchup summary")
    game_info = summary.get("gameInfo") or {}
    sections.append(f"COLLEGE FOOTBALL MATCHUP: {game['Away Team']} at {game['Home Team']}. "
                    f"{game.get('bowl', '')}. Neutral site: {game.get('neutral_site', False)}. "
                    "Historical scoring and usage only; verify college game-day availability, opt-outs and transfer status.")
    # Official matchup news is retained as source material, not interpreted as
    # an injury designation merely because a player's name appears.
    articles = (summary.get("news") or {}).get("articles") or []
    news = []
    for article in articles[:8]:
        url = ((article.get("links") or {}).get("web") or {}).get("href")
        if url and url.startswith("https://"):
            item = {"headline": article.get("headline"), "published": article.get("published"),
                    "description": article.get("description"), "url": url}
            news.append(item)
            sources.append({"title": str(item["headline"] or "ESPN college football news"), "url": url})
    if news:
        sections.append("ESPN COLLEGE MATCHUP NEWS (review availability/opt-outs): " + json.dumps(news, ensure_ascii=False))
    for side in ("away", "home"):
        team = game[side.title() + " Team"]
        ident = game[side + "_team_id"]
        roster_url = SITE + f"teams/{ident}/roster?season={season}"
        roster_payload = fetch(roster_url, f"ESPN current college roster — {team}")
        roster = {p["id"]: p for p in _extract_roster_players(roster_payload) if p["position"] in SKILL}
        rosters[team] = [p["name"] for p in roster.values()]
        raw_athletes = {str(a.get("id")): a for group in roster_payload.get("athletes", [])
                        for a in group.get("items", []) if isinstance(a, dict)}
        for pid, p in roster.items():
            raw = raw_athletes.get(pid, {})
            for report in raw.get("injuries") or []:
                status = report.get("status")
                if isinstance(status, str) and status:
                    statuses.append({"player": p["name"], "team": team, "position": p["position"],
                                     "status": status, "source_url": roster_url})
            raw_status = raw.get("status") or {}
            designation = str(raw_status.get("name") or "") if isinstance(raw_status, dict) else str(raw_status)
            if designation and designation.lower() != "active":
                statuses.append({"player": p["name"], "team": team, "position": p["position"],
                                 "status": designation, "source_url": roster_url})
        leaders_url = CORE + f"seasons/{season}/types/2/teams/{ident}/leaders"
        leader_ids = _leader_ids(fetch(leaders_url, f"ESPN college season leaders — {team}"))
        # ESPN's matchup leaders can restore the primary role when the core
        # leaderboard endpoint is unavailable, but do not guess a backup.
        if not leader_ids:
            for group in summary.get("leaders", []):
                if str((group.get("team") or {}).get("id")) == ident:
                    for cat in group.get("leaders", []):
                        for entry in cat.get("leaders", [])[:1]:
                            pid = str((entry.get("athlete") or {}).get("id") or "")
                            if pid:
                                leader_ids[pid] = {"passingYards": "passingLeader"}.get(cat.get("name"), str(cat.get("name")))
        chosen = [(pid, roster[pid], reason) for pid, reason in leader_ids.items()
                  if pid in roster and (roster[pid]["position"] != "QB" or reason == "passingLeader")]
        candidates[team] = []
        def get_log(entry):
            pid, p, reason = entry
            url = LOG + f"athletes/{pid}/gamelog?season={season}"
            data = fetch(url, f"ESPN player game log — {p['name']}")
            return p, reason, _college_log(data, p["position"], ident, cutoff, season)
        with ThreadPoolExecutor(max_workers=4) as pool:
            for p, reason, usage in pool.map(get_log, chosen):
                if not usage.get("games_available"):
                    continue
                description = "College current roster and season usage leader; game-day role unconfirmed"
                candidate = {"name": p["name"], "position": p["position"], "research_reason": description,
                             "college_qb_leader": reason == "passingLeader"}
                candidates[team].append(candidate)
                sections.append(f"ESPN CURRENT-SEASON PLAYER GAME LOGS — {team} (completed current-team games): "
                                + json.dumps([{"player": p["name"], "position": p["position"],
                                               "research_reason": description, "usage_and_recent_stats": usage}], ensure_ascii=False))
        stats_url = SITE + f"teams/{ident}/statistics?season={season}&seasontype=2"
        stats[team] = _opponent_stats(fetch(stats_url, f"ESPN current college team statistics — {team}"))
        game_results = []
        for season_type in (2, 3):
            schedule_url = SITE + f"teams/{ident}/schedule?season={season}&seasontype={season_type}"
            payload = fetch(schedule_url, f"ESPN college team schedule — {team} (type {season_type})")
            game_results += _extract_recent_team_results(payload, ident, limit=30)
        unique = {r["date"]: r for r in game_results if _dt(r["date"]) and _dt(r["date"]) < cutoff}
        results[team] = sorted(unique.values(), key=lambda r: r["date"], reverse=True)[:5]
        sections.append(f"ESPN CURRENT-SEASON TEAM STATISTICS — {team}: " + json.dumps(stats[team], ensure_ascii=False))
    if statuses:
        sections.append("CURRENT INJURY EVIDENCE: " + json.dumps(statuses, ensure_ascii=False))
    sources.sort(key=lambda entry: (entry["title"], entry["url"]))
    gaps.sort()
    sections.extend(gaps)
    sections.append("RESEARCH SOURCE INDEX\n" + "\n".join(f"- {s['title']}: {s['url']}" for s in sources))
    return {"sport": "college", "research_text": "\n\n".join(sections), "sources": sources,
            "rosters": rosters, "selected_player_candidates": candidates, "injury_statuses": statuses,
            "team_statistics": stats, "team_recent_results": results, "game_info": game_info,
            "college_data_gaps": gaps, "role_news": news, "news_evidence_text": json.dumps(news, ensure_ascii=False)}
