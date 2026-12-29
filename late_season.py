"""Conservative, sourced late-season workload context; clinching is not rest."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
import re

def name_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def parse_time(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        try:
            stamp = parsedate_to_datetime(str(value))
        except (ValueError, TypeError, OverflowError):
            return None
    return stamp.astimezone(timezone.utc) if stamp.tzinfo else None


def is_late_season(game):
    try:
        season_type = game.get("season_type", 2)
        if isinstance(season_type, dict):
            season_type = season_type.get("id") or season_type.get("type")
        return int(season_type) == 2 and 15 <= int(game.get("week", 0)) <= 18
    except (ValueError, TypeError):
        return False


def _mentions(text, name):
    return bool(name and re.search(r"(?<!\w)" + re.escape(str(name)) + r"(?!\w)", text, re.I))


def _team_mentioned(text, team):
    # Full franchise name or nickname, not ambiguous city names.
    return _mentions(text, team) or _mentions(text, team.split()[-1])


def _standings_entry(payload, team_id, team):
    """Accept only explicit descriptions; never infer locked seed from rank."""
    if not isinstance(payload, dict):
        return ""
    children = payload.get("children")
    for group in [payload, *(children if isinstance(children, list) else [])]:
        if not isinstance(group, dict):
            continue
        standings = group.get("standings")
        if not isinstance(standings, dict):
            continue
        entries = standings.get("entries")
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            info = entry.get("team") or {}
            if not isinstance(info, dict):
                continue
            if not ((team_id and str(info.get("id")) == str(team_id)) or info.get("displayName") == team):
                continue
            notes = entry.get("note") or entry.get("notes") or []
            notes = notes if isinstance(notes, list) else [notes]
            values = [entry.get(k) for k in ("clincher", "clincherDescription", "playoffStatus")]
            values += [n.get("description") or n.get("text") if isinstance(n, dict) else n for n in notes]
            stats = entry.get("stats")
            for stat in stats if isinstance(stats, list) else []:
                if isinstance(stat, dict) and str(stat.get("name", "")).casefold() in {"clincher", "playoffstatus"}:
                    values += [stat.get("description"), stat.get("displayValue")]
            for value in values:
                if isinstance(value, str) and re.search(r"\b(clinched|eliminated|locked)\b", value, re.I):
                    return value[:240]
    return ""


def build_late_season_context(game, candidates, standings, standings_url, articles, now=None):
    """Only use dated, matchup-bound rest news. Uncertain language is not confirmation.

    A standings description is a monitoring signal only. Team-wide rest reports
    are workload risks, never proof that every named player will sit.
    """
    if not is_late_season(game):
        return []
    now = now or datetime.now(timezone.utc)
    kickoff = parse_time(game.get("event_start_utc"))
    cutoff = min(now, kickoff) if kickoff else now
    teams = (str(game.get("Away Team", "")), str(game.get("Home Team", "")))
    result = []
    for team, opponent, team_id in zip(teams, teams[::-1], (game.get("away_team_id"), game.get("home_team_id"))):
        status = _standings_entry(standings or {}, team_id, team) if standings_url else ""
        reports = []
        if status:
            reports.append({"level": "monitor", "player": "", "text": status + "; playoff status alone does not establish starter rest.",
                            "url": standings_url, "published": "", "kind": "standings"})
        named_players = [str(c.get("name") or "") for c in candidates.get(team, []) if isinstance(c, dict)]
        for article in articles:
            if not isinstance(article, dict):
                continue
            date = parse_time(article.get("published"))
            url = str(article.get("url") or "")
            if not date or not cutoff - timedelta(days=7) <= date <= cutoff or not url.startswith("https://"):
                continue
            headline = str(article.get("headline") or article.get("title") or "")
            description = str(article.get("description") or article.get("summary") or "")
            raw = headline + ". " + description
            named = [name for name in named_players if _mentions(raw, name)]
            # A general league article must identify the relevant team or a
            # current roster candidate. A targeted feed alone is not proof.
            if not _team_mentioned(raw, team) and not named:
                continue
            if any(re.search(r"(?<!\w)" + re.escape(alias) +
                       r"\s+(?:have\s+|has\s+)?(?:clinched|locked up|secured)\s+(?:the\s+|a\s+)?(?:no\.\s*1|number one|top|first.round bye|playoff berth|division)",
                       headline, re.I) for alias in (team, team.split()[-1])):
                reports.append({"level": "monitor", "player": "", "text": headline[:240] +
                                "; playoff position alone does not establish starter rest.",
                                "url": url, "published": date.isoformat(), "kind": "playoff_news"})
            # Require this game/week, not an article about last week's game
            # or a future playoff round. Look in the same clause as rest.
            for clause in [part for field in (headline, description) for part in re.split(r"[;\n]|\s+but\s+", field)]:
                if not clause.strip():
                    continue
                mentioned_weeks = {int(w) for w in re.findall(r"\bweek\s+(\d{1,2})\b", clause, re.I)}
                if mentioned_weeks and mentioned_weeks != {int(game["week"])}:
                    continue
                if not (_team_mentioned(clause, opponent) or mentioned_weeks):
                    continue
                if re.search(r"\b(?:last week|last season|next season|playoff game|preseason|training camp|practice)\b", clause, re.I):
                    continue
                no_rest = re.search(r"\b(?:won't|will not|not planning to|no plans to|not expected to|not considering)\s+(?:rest|sit)|\b(?:play|start)\s+(?:all|the)\s+starters\b", clause, re.I)
                if no_rest:
                    # A current explicit negative is monitoring evidence, not
                    # a risk report. Keep only strongly bound named statements.
                    clear_names = [name for name in named if re.search(re.escape(name) + r"\s+(?:will not|won't)\s+(?:rest|sit)\b", clause, re.I)]
                    for name in named:
                        if any(re.search(r"(?<!\w)" + re.escape(alias) +
                                r"\s+(?:will not|won't|have no plans to)\s+(?:rest|sit)\s+" +
                                re.escape(name) + r"(?!\w)", clause, re.I)
                                for alias in (team, team.split()[-1])) and name not in clear_names:
                            clear_names.append(name)
                    if re.search(r"\bstarters\b", clause, re.I) and any(
                            re.search(r"(?<!\w)" + re.escape(alias) + r"\s+(?:will not|won't|have no plans to)\s+rest\b", clause, re.I)
                            for alias in (team, team.split()[-1])):
                        clear_names.append("")
                    if not re.search(r"\b(?:if|could|might|may|likely|expect\w*|whether)\b", clause, re.I):
                        for name in clear_names:
                            reports.append({"level": "monitor", "player": name, "text": clause.strip()[:330],
                                            "url": url, "published": date.isoformat(), "kind": "news"})
                    continue
                # A newer explicit named starter decision can supersede an
                # older rest report. It does not override medical injury data.
                cleared = [name for name in named if _mentions(clause, name)
                           and re.search(re.escape(name) + r"\s+(?:will|to)\s+(?:play|start|not rest)\b", clause, re.I)
                           and not re.search(r"\b(?:may|might|could|if|likely|expect\w*|whether)\b", clause, re.I)]
                partial = bool(re.search(r"\b(?:snap count|limited (?:snaps|workload|reps)|limit(?:ed|ing)?\s+(?:his|their|the)?\s*(?:snaps|workload|reps)|(?:first|second|third|fourth|1st|2nd|3rd|4th)\s+(?:half|quarter)|part of the game|only\s+\d+\s+snaps)\b", clause, re.I))
                if partial:
                    cleared = []
                for name in cleared:
                    reports.append({"level": "monitor", "player": name, "text": clause.strip()[:330],
                                    "url": url, "published": date.isoformat(), "kind": "news"})
                rest = re.search(r"\b(?:rest(?:ing|ed)?|sit(?:ting)?|limit(?:ing|ed)?|snap count|not play|inactive)\b", clause, re.I)
                if not rest:
                    continue
                in_clause = [name for name in named if _mentions(clause, name)]
                group = re.search(r"\b(?:starters|starting players|key players|first.team)\b", clause, re.I)
                team_subject = any(re.search(r"(?<!\w)" + re.escape(alias) +
                                  r"(?:'s)?\s+(?:(?:coach|are|is|have|has|plan|plans|planning|may|might|could|will|to|consider|considering|expected|likely)\s+){0,5}(?:rest|sit|limit|resting|sitting|limiting)\b",
                                  clause, re.I) for alias in (team, team.split()[-1]))
                if not in_clause and not (group and team_subject):
                    continue
                uncertain = "?" in clause or bool(re.search(r"\b(?:may|might|could|consider\w*|expect\w*|likely|possible|if|whether|rumou?r\w*|uncertain|question\w*|hypothetical|deny|denies|denied)\b", clause, re.I))
                for player in in_clause or [""]:
                    if player in cleared:
                        continue
                    # Only an explicit named statement of nonparticipation
                    # counts as confirmed rest. A limit/snap count is risk.
                    affirmative = (player and not uncertain and not partial and
                        (re.search(r"\b(?:will|to)\s+(?:rest|sit)\s+" + re.escape(player) + r"(?!\w)", clause, re.I)
                         or re.search(re.escape(player) + r"\s+(?:will|to)\s+(?:rest|sit|not play)\b", clause, re.I)))
                    # Explicit current-game nonparticipation is sufficient
                    # to exclude a named player; do not infer the reason.
                    confirmed = bool(affirmative)
                    reports.append({"level": "confirmed_rest" if confirmed else "workload_risk", "player": player,
                                    "text": clause.strip()[:330], "url": url, "published": date.isoformat(), "kind": "news"})
        # For conflicting signals, risk wins over a stale exclusion if the
        # latest named report is uncertain. Do not use repeated headlines to
        # multiply a risk signal. Preserve team-wide, named, and standings facts.
        latest = {}
        for report in reports:
            key = (report["kind"], name_key(report["player"]))
            prior = latest.get(key)
            if not prior or report["published"] > prior["published"] or (
                    report["published"] == prior["published"] and report["level"] == "workload_risk"):
                latest[key] = report
        rows = sorted(latest.values(), key=lambda r: (r["kind"] == "news", r["published"]), reverse=True)
        result.append({"team": team, "reports": rows,
                       "status": "Sourced reports available" if rows else "No current sourced rest/clinching signal found; not proof starters will play.",
                       "standings_checked": bool(standings_url)})
    return result


def rest_reports(context, team, player):
    return [r for entry in context if entry.get("team") == team for r in entry.get("reports", [])
            if r.get("level") in {"confirmed_rest", "workload_risk"}
            and (not r.get("player") or name_key(r["player"]) == name_key(player))]


def rest_risk(context, team, player):
    return any(r["level"] == "workload_risk" for r in rest_reports(context, team, player))


def confirmed_rest(context, team, player):
    return any(r["level"] == "confirmed_rest" and r.get("player") and name_key(r["player"]) == name_key(player)
               for r in rest_reports(context, team, player))
