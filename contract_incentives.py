"""Dated, player-bound NFL contract incentive reports, not probability boosts.

Only explicit remaining-stat reports are eligible. RSS is a discovery source,
not contract verification; no inference of a coach's intentions or live odds.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import math
import re
import ssl
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import certifi
from late_season import is_late_season, parse_time

# Generic touchdowns aren't necessarily an offensive scoring event (or a
# passing TD); require an explicit rushing/receiving scoring category.
METRICS = {
    "passing yards": ("player_pass_yds", "passingYards"),
    "rushing yards": ("player_rush_yds", "rushingYards"),
    "receiving yards": ("player_reception_yds", "receivingYards"),
    "receptions": ("player_receptions", "receptions"),
    "catches": ("player_receptions", "receptions"),
    "rushing attempts": ("player_rush_attempts", "rushingAttempts"),
    "carries": ("player_rush_attempts", "rushingAttempts"),
    "passing attempts": ("player_pass_attempts", "passingAttempts"),
    "completions": ("player_pass_completions", "completions"),
    "passing touchdowns": ("player_pass_tds", "passingTouchdowns"),
    "rushing touchdowns": ("player_anytime_td", "rushingTouchdowns"),
    "receiving touchdowns": ("player_anytime_td", "receivingTouchdowns"),
    "passing tds": ("player_pass_tds", "passingTouchdowns"),
    "rushing tds": ("player_anytime_td", "rushingTouchdowns"),
    "receiving tds": ("player_anytime_td", "receivingTouchdowns"),
}
_METRIC = "|".join(sorted((re.escape(k) for k in METRICS), key=len, reverse=True))
_COUNT = r"(?P<count>\d{1,3}(?:,\d{3})*|one|two|three|four|five|six|seven|eight|nine|ten)"
_UNIT = rf"(?P<metric>{_METRIC}|reception|catch|carry|completion|passing touchdown|rushing touchdown|receiving touchdown|passing td|rushing td|receiving td)"
_REMAIN = (
    rf"\b(?:needs?|requires?)\s+(?:(?:just|only|another|at least)\s+)?{_COUNT}\s+(?:(?:more|additional)\s+)?{_UNIT}\b",
    rf"\b(?:is|sits|stands)\s+(?:(?:just|only)\s+)?{_COUNT}\s+{_UNIT}\s+(?:away from|short of|shy of)\b",
)
_BONUS = re.compile(r"\b(?:contract|performance)\s+(?:incentives?|bonus(?:es)?)\b|\b(?:incentives?|bonus(?:es)?)\b", re.I)
_UNCERTAIN = re.compile(r"\?|\b(?:rumou?r\w*|speculat\w*|unconfirmed|reportedly may|last season|next season|last year|next year|already (?:earned|met|hit|reached|secured|achieved)|no longer needs|does not need|did not need|not need|needed|previously needed|after last week's game)\b", re.I)
_ACHIEVED = re.compile(r"\b(?:already\s+)?(?:earned|met|hit|reached|secured|achieved|unlocked|clinched)\b.{0,55}\b(?:incentive|bonus)\b", re.I)
# Other statistical requirements are not safe to drop from a single-stat
# milestone, regardless of how they are joined in the report.
_EXTRA_STAT = re.compile(r"\b(?:yards?|receptions?|catches?|touchdowns?|tds?|carr(?:y|ies)|attempts?|completions?|snaps?|games?|wins?|percentage|starts?|sacks?|tackles?|interceptions?|targets?|points?)\b|%", re.I)
_TEMPORAL = re.compile(r"\b(?:playoff game|postseason|preseason|last week|last season|next season|last year|next year)\b", re.I)
_CONDITIONAL = re.compile(r"\b(?:if|unless|as long as|provided that|will not play|won.t play|sit out|inactive)\b", re.I)
_MONEY = re.compile(r"\$\s*(\d[\d,]*(?:\.\d+)?)\s*(million|thousand|[mk])?\b", re.I)
_WORDS = dict(zip("one two three four five six seven eight nine ten".split(), range(1, 11)))
_SINGULAR = {"reception":"receptions","catch":"catches","carry":"carries","completion":"completions",
             "passing touchdown":"passing touchdowns","rushing touchdown":"rushing touchdowns","receiving touchdown":"receiving touchdowns",
             "passing td":"passing tds","rushing td":"rushing tds","receiving td":"receiving tds"}


def key(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _mentions(text, value):
    return bool(value and re.search(r"(?<!\w)" + re.escape(str(value)) + r"(?!\w)", text, re.I))


def _clauses(field, names):
    # Preserve the punctuation of exact current roster names (e.g. A.J.
    # Brown and Brian Robinson Jr.) when splitting article sentences.
    spans = [m.span() for _, name in names for m in
             re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", field, re.I)]
    start = 0
    for separator in re.finditer(r"[;\n]|(?<=[.!?])\s+|\s+but\s+", field):
        if (separator.group().isspace() and "\n" not in separator.group() and separator.start() > 0
                and field[separator.start()-1] == "." and any(a <= separator.start()-1 < b for a,b in spans)):
            continue
        yield field[start:separator.start()]
        start = separator.end()
    yield field[start:]


def _bonus_amount(clause):
    matches = list(_MONEY.finditer(clause))
    if len(matches) != 1:
        return None
    raw, scale = matches[0].groups()
    try:
        from decimal import Decimal
        return Decimal(raw.replace(",", "")) * {"million":1000000,"m":1000000,"thousand":1000,"k":1000}.get((scale or "").casefold(),1)
    except ArithmeticError:
        return None


def _stat_identity(clause):
    matches = set()
    for m in re.finditer(r"\b"+_UNIT+r"\b", clause, re.I):
        metric = _SINGULAR.get(m["metric"].casefold(), m["metric"].casefold())
        matches.add(METRICS[metric][1])
    return next(iter(matches)) if len(matches) == 1 else None


def applies(game):
    return game.get("sport", "nfl") == "nfl" and is_late_season(game)


def _url(value):
    if not isinstance(value, str) or len(value) > 2500 or any(ord(c) < 32 for c in value):
        return ""
    try:
        parts = urllib.parse.urlsplit(value)
        return value if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password else ""
    except ValueError:
        return ""


def search_articles(team, week, players=()):
    """One bounded public feed request per team; no AI or Odds API calls."""
    # Team names and up to six researched skill players share the same feed;
    # never make a separate request for every roster member.
    terms = list(dict.fromkeys([team, team.split()[-1], *players]))[:8]
    targets = " OR ".join('"' + str(name).replace('"','') + '"' for name in terms)
    term = f'({targets}) NFL ("contract incentive" OR "contract bonus" OR "performance bonus" OR "incentive" OR "incentives" OR "bonus") when:7d'
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": term, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Football research/1.0"})
        context = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(request, timeout=8, context=context) as response:
            root = ET.fromstring(response.read(512_001))
        return ([{"title": (item.findtext("title") or "")[:300],
                  "summary": re.sub(r"<[^>]+>", " ", item.findtext("description") or "")[:750],
                  "published": item.findtext("pubDate") or "",
                  "url": item.findtext("link") or "",
                  "publisher": (item.findtext("source") or "")[:100]}
                 for item in root.findall("./channel/item")[:15]], True)
    except (OSError, HTTPException, ValueError, TypeError, ET.ParseError):
        return [], False


def build_reports(game, candidates, articles, team_results=None, now=None):
    """Retain only directly named, dated current-week remaining-stat reports.

    Without explicit current week/opponent wording, require publication after
    the team's latest documented completed game (plus a conservative 4 hours).
    Reject ambiguous multi-stat or multi-player clauses and conflicting figures.
    """
    now = now or datetime.now(timezone.utc)
    kickoff = parse_time(game.get("event_start_utc"))
    if not applies(game) or not kickoff or now >= kickoff:
        return []
    teams = (game.get("Away Team"), game.get("Home Team"))
    names = [(team, str(c.get("name") or "")) for team in teams
             for c in (candidates or {}).get(team, []) if isinstance(c, dict) and c.get("name")]
    latest_game = {team: max((d for row in (team_results or {}).get(team, []) if isinstance(row, dict)
                              and (d := parse_time(row.get("date"))) and d < kickoff), default=None) for team in teams}
    reports, achieved = {}, {}
    for article in articles or []:
        if not isinstance(article, dict):
            continue
        date, url = parse_time(article.get("published")), _url(article.get("url"))
        if not date or not now-timedelta(days=7) <= date <= now or not url:
            continue
        # Look in individual clauses; a roundup's mention of a different
        # player or a different stat cannot supply the required milestone.
        fields = [str(article.get("headline") or article.get("title") or ""),
                  str(article.get("description") or article.get("summary") or "")]
        article_weeks = {int(v) for v in re.findall(r"\bweek\s+(\d{1,2})\b", " ".join(fields), re.I)}
        if article_weeks and int(game["week"]) not in article_weeks:
            continue
        for field in fields:
            for clause in _clauses(field, names):
                clause = " ".join(clause.split())
                if (not _BONUS.search(clause) or not re.search(r"\$\s*\d|\b(?:contract|performance)\b",clause,re.I)
                        or re.search(r"\b(?:fantasy|sportsbook|parlay|betting|promo(?:tion)?)\b",clause,re.I)):
                    continue
                matched = [(team, name) for team, name in names if _mentions(clause,name)]
                if len(set(matched)) != 1:
                    continue
                team, player = matched[0]
                opponent = teams[1] if team == teams[0] else teams[0]
                weeks = {int(v) for v in re.findall(r"\bweek\s+(\d{1,2})\b", clause, re.I)}
                if weeks and weeks != {int(game["week"])}:
                    continue
                # A newly published article can still discuss the prior
                # game; require a current scope or an established postgame date.
                prior = latest_game[team]
                if prior and date < prior+timedelta(hours=4):
                    continue
                if not weeks and not (_mentions(clause, opponent) or _mentions(clause, str(opponent).split()[-1])) and prior is None:
                    continue
                # Completion reports must pass the same current-season and
                # game-scope checks as remaining milestones before suppressing
                # anything. Ambiguous achievements never erase unrelated bonuses.
                if _TEMPORAL.search(clause) or _CONDITIONAL.search(clause):
                    continue
                years = re.findall(r"\b(20\d{2})\s+(?:NFL\s+)?season\b", clause, re.I)
                if years and any(str(game.get("season")) != y for y in years):
                    continue
                amount = _bonus_amount(clause)
                if _ACHIEVED.search(clause):
                    stat = _stat_identity(clause)
                    uncertain = re.search(r"\?|\b(?:not|never|may|might|could|would|will|can|to|rumou?r\w*|speculat\w*|unconfirmed)\b|n.t\s+(?:yet\s+)?(?:earned|met|hit|reached|secured|achieved)", clause, re.I)
                    if stat and amount is not None and not uncertain:
                        identity = (team, key(player), stat, amount)
                        achieved[identity] = max(achieved.get(identity, date), date)
                    continue
                if _UNCERTAIN.search(clause):
                    continue
                subject = re.escape(player) + r"(?:\s*[:,—-]\s*|\s+)(?:(?:still|now|currently|reportedly)\s+)?"
                matches = [m for pattern in _REMAIN for m in re.finditer(subject + pattern, clause, re.I)]
                if len(matches) != 1:
                    continue
                m = matches[0]
                suffix = clause[m.end():]
                # Additional statistical conditions may materially change the
                # milestone; don't turn a combined bonus into one independent prop.
                if (re.search(r"\b(?:\d[\d,.]*|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen)\s*(?:(?:more|additional|rushing|receiving|passing|offensive|defensive)\s+)*"+r"(?:"+_EXTRA_STAT.pattern+r")", suffix, re.I)
                        or re.search(r"\b(?:and|or|plus|as well as|along with|in addition to|together with|combined with|coupled with)\b.{0,100}"+r"(?:"+_EXTRA_STAT.pattern+r")", suffix, re.I)):
                    continue
                raw = m["count"].casefold()
                count = _WORDS[raw] if raw in _WORDS else int(raw.replace(",",""))
                metric = _SINGULAR.get(m["metric"].casefold(), m["metric"].casefold())
                market, field_name = METRICS[metric]
                if not 0 < count <= 2000 or not _BONUS.search(suffix):
                    continue
                row = {"team": team, "player": player, "market": market, "stat": field_name,
                       "metric": metric, "remaining": count, "published": date.isoformat(), "url": url,
                       "publisher": str(article.get("publisher") or "")[:100],
                       "report": clause[:300], "eligible": False, "status": "Reported milestone; independent workload check pending."}
                group = reports.setdefault((team,key(player),field_name), {})
                bonus_key = (count, amount)
                previous = group.get(bonus_key)
                if not previous or row["published"] > previous["published"]:
                    group[bonus_key] = row
    result = []
    for (team, player, _stat), group in reports.items():
        values = [r for (_count, amount), r in group.items()
                  if amount is None or (team, player, _stat, amount) not in achieved
                  or parse_time(r["published"]) > achieved[(team, player, _stat, amount)]]
        if not values:
            continue
        row = max(values, key=lambda r:r["published"])
        if len({r["remaining"] for r in values}) > 1:
            row = {**row,"conflicting":True,"status":"Conflicting remaining counts; excluded from prop context."}
        result.append(row)
    # A bounded, team-balanced set: don't crowd out matchups or odds evidence.
    groups = [[r for r in sorted(result,key=lambda x:(not x.get("conflicting"),x["published"]),reverse=True) if r["team"]==team][:4] for team in teams]
    return [rows[i] for i in range(max(map(len,groups),default=0)) for rows in groups if i<len(rows)]


def collect_context(game, candidates, articles=(), team_results=None, now=None):
    """Reuse existing reporting, supplement with bounded NFL incentive searches."""
    now = now or datetime.now(timezone.utc)
    kickoff = parse_time(game.get("event_start_utc"))
    if not applies(game) or not kickoff or now >= kickoff:
        return {}
    combined = list(articles or [])
    checked = 0
    for team in (game.get("Away Team"), game.get("Home Team")):
        if team:
            players = [str(c["name"]) for c in (candidates or {}).get(team,[]) if isinstance(c,dict)
                       and c.get("name") and str(c.get("position","")).upper() in {"QB","RB","WR","TE"}][:6]
            rows, success = search_articles(team,int(game["week"]),players)
            combined.extend(rows)
            checked += int(success)
    reports = build_reports(game,candidates,combined,team_results,now)
    return {"checked_at":now.isoformat(),"feeds_available":checked,"reports":reports,
            "status":("Reported milestones found; not independently confirmed contract terms." if reports else
                       "No explicit current named incentive milestone found in available reports; this does not rule out undisclosed incentives.")}


def _number(v):
    try:
        n = float(str(v).replace(",",""))
        return n if math.isfinite(n) else None
    except (ValueError,TypeError):
        return None


def assess_context(context, rows, usage):
    """Never let a bonus bypass role, roster, availability, or workload checks."""
    if not context:
        return {}
    by_player = {(r["team"],key(r["player"])): r for r in rows}
    result = []
    for report in context.get("reports",[]):
        item = dict(report)
        row = by_player.get((item["team"],key(item["player"])))
        item["eligible"] = False
        if item.get("conflicting"):
            result.append(item); continue
        if not row or row.get("rest_risk") or "questionable" in str(row.get("availability","")).casefold():
            item["status"] = "Review only — role, roster or availability/workload not independently eligible."
            result.append(item); continue
        market, stat = item["market"], item["stat"]
        if market == "player_anytime_td":
            profile = row.get("td") or {}
            if item["remaining"] != 1 or stat not in profile.get("scoring_categories",[]) or not profile.get("season_total"):
                item["status"] = "Review only — own scoring role or one-TD milestone not supported."
                result.append(item); continue
        elif market not in row.get("markets",{}) and not (market=="player_pass_tds" and "player_pass_yds" in row.get("markets",{})):
            item["status"] = "Review only — no independently eligible matching prop market."
            result.append(item); continue
        log = usage.get(key(item["player"]),{})
        games = _number(log.get("games_available"))
        total = _number((log.get("season") or {}).get(stat))
        last = [_number((g.get("stats") or {}).get(stat)) for g in (log.get("recent") or [])[:3]]
        if not games or games < 3 or total is None or len(last)!=3 or any(v is None for v in last):
            item["status"] = "Review only — incomplete season/recent stat evidence."
            result.append(item); continue
        avg, recent = total/games, sum(last)/3
        need = item["remaining"]
        item.update(season_average=round(avg,2), recent_average=round(recent,2),
                    recent_results=last, recent_reaching=sum(v>=need for v in last))
        # One attainable game and ordinary workload, not best-case production.
        item["eligible"] = avg>0 and max(last)>=need and need<=1.25*max(avg,recent) if market!="player_anytime_td" else avg>0 and any(v>=1 for v in last)
        item["status"] = ("Usage-supported review candidate — no probability uplift." if item["eligible"] else
                          "Review only — reported remaining requirement is not supported by ordinary recent usage.")
        result.append(item)
    return {**context,"reports":result}


def aligned(report, team, player, market, side, threshold=None):
    """A reported milestone may contextualize an over, never a worse line.

    A target of 50 yards does not support Over 50.5 or Over 10.5. Prefer
    thresholds near (but strictly below) the integer target. No line is changed.
    """
    if not report.get("eligible") or report.get("team")!=team or key(report.get("player"))!=key(player) or report.get("market")!=market:
        return False
    if market=="player_anytime_td":
        return report["remaining"]==1 and side.casefold() in {"yes","over"}
    return (side.casefold()=="over" and threshold is not None
            and .5*report["remaining"] <= threshold < report["remaining"])


def compact_reports(context, limit=4):
    """Small, model-safe review data; omit uncorroborated article prose."""
    rows = sorted((context or {}).get("reports",[]),key=lambda r:bool(r.get("eligible")),reverse=True)
    return [{**{k:r[k] for k in ("team","player","metric","remaining","published")},
             "usage_supported":bool(r.get("eligible")),"source":r["url"] if len(r["url"])<=250 else "See workbook source"}
            for r in rows if not r.get("conflicting")][:limit]


def annotate_selections(analysis, context):
    """Attach independently eligible context to matching final selections only."""
    if not context:
        return analysis
    analysis["contract_incentive_context"] = context
    for field in ("picks","research_based_picks","touchdown_scorers","research_based_touchdown_scorers","sneaky_props"):
        td = "touchdown_scorers" in field
        for pick in analysis.get(field,[]):
            name = pick.get("player") if td else pick.get("player_or_team")
            desc = str(pick.get("bet_description") or "")
            if not td and re.search(r"\b(?:first|1st|second|2nd|half|quarter|q[1-4])\b",desc,re.I):
                continue
            market = "player_anytime_td" if td else pick.get("market_key")
            if not market:
                matches = {market for metric,(market,_stat) in METRICS.items()
                           if re.search(r"\b"+re.escape(metric)+r"\b",desc,re.I)}
                market = next(iter(matches)) if len(matches)==1 else None
            if not td and market=="player_anytime_td":
                continue
            point = re.match(r"\s*over\s+(\d+(?:\.\d+)?)\b",desc,re.I)
            if not td and not point:
                continue
            side, threshold = ("yes",None) if td else ("over",float(point[1]))
            candidates = [r for r in context.get("reports",[]) if key(r.get("player"))==key(name)
                          and (not pick.get("team") or key(pick["team"])==key(r["team"]))]
            if len({r["team"] for r in candidates})!=1:
                continue
            for report in candidates:
                if aligned(report,report["team"],name,market,side,threshold):
                    pick["contract_incentive"] = {k:report[k] for k in ("remaining","metric","published","url")}
                    note = f"Reported contract incentive: {report['remaining']} more {report['metric']} needed; verify terms and availability. No probability uplift."
                    rationale = "rationale" if td else "statistical_rationale"
                    old = str(pick.get(rationale) or "")
                    if note not in old:
                        pick[rationale] = (old + " " + note).strip()
                    break
    return analysis


def write_section(sheet, row, context, columns):
    """Show reported milestones even when none qualify for selection."""
    if not context:
        return row
    from openpyxl.styles import Alignment, Font, PatternFill
    sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
    cell = sheet.cell(row,1,"LATE-SEASON CONTRACT INCENTIVE WATCH")
    cell.font=Font(color="FFFFFF",bold=True)
    cell.fill=PatternFill("solid",fgColor="17365D")
    row += 1
    sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
    sheet.cell(row,1,f"{context.get('status','Review only')} Public incentive feeds available: {context.get('feeds_available',0)}/2. A bonus does not guarantee playing time, production, or favorable odds.")
    sheet.cell(row,1).alignment=Alignment(wrap_text=True,vertical="top")
    sheet.row_dimensions[row].height=33
    for r in context.get("reports",[]):
        row += 1
        sheet.merge_cells(start_row=row,start_column=1,end_row=row,end_column=columns)
        stats = (f" | Season/recent average {r['season_average']:g}/{r['recent_average']:g}; reached in {r['recent_reaching']}/3 recent games"
                 if "season_average" in r else "")
        cell=sheet.cell(row,1,f"{r['team']} — {r['player']}: needs {r['remaining']} {r['metric']} | {r['status']}{stats} | {r['report']} | Published {r['published'][:10]}")
        cell.hyperlink=r["url"]
        cell.alignment=Alignment(wrap_text=True,vertical="top")
        cell.fill=PatternFill("solid",fgColor="E2F0D9" if r.get("eligible") else "FFF2CC")
        sheet.row_dimensions[row].height=65
    return row+2
