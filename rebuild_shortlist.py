"""Rebuild the Best Overall Bets tab of an existing research-only workbook.

No data providers, AI models or Odds API calls are made; the source workbook is
unchanged. Only displayed research rows with matching ESPN source links qualify.
"""
from __future__ import annotations

import argparse
import re
import tempfile
from pathlib import Path

from openpyxl import load_workbook

from main import _write_best_overall_sheet, game_is_no_longer_pregame


def _research_rows(sheet, label):
    for row in sheet.iter_rows():
        if str(row[0].value or "").startswith(label):
            for cells in sheet.iter_rows(min_row=row[0].row + 2):
                if not isinstance(cells[0].value, int):
                    break
                yield [cell.value for cell in cells]
            return


def _observations(value):
    match = re.fullmatch(r"(\d+)/(\d+) recent \(not a prediction\)", str(value or ""))
    return (int(match[1]), int(match[2])) if match else (None, None)


def _workbook_research_analysis(sheet):
    sources = {}
    prefix = "ESPN player game log — "
    for cell in sheet["A"]:
        if str(cell.value or "").startswith(prefix) and cell.hyperlink:
            sources[str(cell.value)[len(prefix):].strip().casefold()] = cell.hyperlink.target
    picks, scorers = [], []
    for row in _research_rows(sheet, "RESEARCH-BASED PLAYER PROP SUGGESTIONS"):
        if len(row) < 11 or "NOT VERIFIED" not in str(row[4]).upper():
            continue
        hits, sample = _observations(row[6])
        picks.append({
            "rank": row[0], "market_type": "Player Prop", "player_or_team": row[1],
            "bet_description": row[2], "average_per_game": row[3], "play_threshold": row[5],
            "historical_hits": hits, "historical_sample": sample, "confidence": row[7],
            "statistical_rationale": row[8], "risk_factors": row[9], "data_quality": row[10],
            "availability": "Questionable" if "questionable" in str(row[9]).casefold() else "Not confirmed",
            "rest_risk": "starter-rest/workload risk" in str(row[9]).casefold(),
            "research_source": sources.get(str(row[1]).strip().casefold()),
            "research_origin": "workbook_research", "market_quote_verified": False,
            "ai_matchup_rationale": row[12] if len(row) > 12 and str(row[11] or "").startswith("AI") else "",
        })
    for row in _research_rows(sheet, "RESEARCH-BASED TOUCHDOWN CANDIDATES"):
        if len(row) < 11 or "NOT VERIFIED" not in str(row[5]).upper():
            continue
        hits, sample = _observations(row[7])
        scorers.append({
            "rank": row[0], "player": row[1], "team": row[2], "availability": row[3],
            "rest_risk": "starter-rest/workload risk" in str(row[10]).casefold(),
            "average_per_game": row[6], "historical_hits": hits, "historical_sample": sample,
            "confidence": row[8], "rationale": row[9], "risk_factors": row[10],
            "research_source": sources.get(str(row[1]).strip().casefold()),
            "research_origin": "workbook_research", "market_quote_verified": False,
            "ai_matchup_rationale": row[12] if len(row) > 12 and str(row[11] or "").startswith("AI") else "",
        })
    return {"research_based_picks": picks, "research_based_touchdown_scorers": scorers}


def rebuild_shortlist(source: Path, output: Path) -> int:
    """Copy the research-only workbook with a newly ranked shortlist."""
    if source.resolve() == output.resolve():
        raise ValueError("Choose a different output path so the source workbook is preserved.")
    workbook = load_workbook(source)
    try:
        from slate_accumulation import META,_read_meta
        if META in workbook.sheetnames:
            data=_read_meta(workbook)
            entries=[e for e in data["entries"] if e.get("payload")]
            games=[e["game"] for e in entries]
            analyses=[{**e["payload"]["analysis"],"slate_retained":True} for e in entries]
            if any(a.get("picks") or a.get("touchdown_scorers") for a in analyses):
                raise ValueError("Offline research-only rebuild cannot reverify paid or quoted picks.")
            for a in analyses:
                for section in ("research_based_picks","research_based_touchdown_scorers"):
                    a[section]=[{**p,"research_origin":"workbook_research"} for p in a.get(section,[])]
            if "Best Overall Bets" in workbook.sheetnames:del workbook["Best Overall Bets"]
            _write_best_overall_sheet(workbook,games,analyses)
            count=sum(isinstance(row[0].value,int) for row in workbook["Best Overall Bets"].iter_rows(min_row=5))
            with tempfile.NamedTemporaryFile(dir=output.parent,suffix=".xlsx",prefix=".shortlist-",delete=False) as handle:
                temporary=Path(handle.name)
            try:
                workbook.save(temporary);temporary.replace(output)
            finally:temporary.unlink(missing_ok=True)
            return count
        weekly = workbook["Weekly Matchups"]
        fields = ["Game Date (ET)", "Away Team", "Home Team", "Betting Line", "Game Status"]
        if tuple(c.value for c in weekly[4][:5]) != tuple(fields):
            raise ValueError("Unsupported Weekly Matchups sheet layout.")
        games = [dict(zip(fields, row)) for row in weekly.iter_rows(min_row=5, max_col=5, values_only=True)
                 if row[1] and row[2]]
        sheets = [s for s in workbook.worksheets if s.title not in {"Weekly Matchups", "Best Overall Bets", "Historical Results", "Sportsbook History", "Role & Value Watch"}]
        if not games or len(games) != len(sheets):
            raise ValueError("Could not match the weekly slate to the matchup sheets.")
        analyses = []
        for game, sheet in zip(games, sheets):
            matchup = f"{game['Away Team']} at {game['Home Team']}"
            if not str(sheet["A1"].value or "").startswith(matchup + " —"):
                raise ValueError("Matchup sheet order does not match the weekly slate.")
            # A completed game has no research mode and must remain skipped.
            if game_is_no_longer_pregame(game):
                analyses.append({})
                continue
            if "RESEARCH_ONLY" not in str(sheet["A3"].value or ""):
                raise ValueError("Offline rebuild supports research-only reports. Verified reports require original quote metadata.")
            analyses.append(_workbook_research_analysis(sheet))
        if "Best Overall Bets" in workbook.sheetnames:
            del workbook["Best Overall Bets"]
        _write_best_overall_sheet(workbook, games, analyses)
        shortlist = workbook["Best Overall Bets"]
        count = sum(isinstance(row[0].value, int) for row in shortlist.iter_rows(min_row=5))
        # Atomic save: never leave a partially rewritten result after an error.
        with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".xlsx", prefix=".shortlist-", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            workbook.save(temporary)
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)
        return count
    finally:
        workbook.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, default=Path("NFL_Weekly_Matchups.xlsx"))
    parser.add_argument("output", nargs="?", type=Path, default=Path("NFL_Weekly_Matchups_Shortlist.xlsx"))
    args = parser.parse_args()
    count = rebuild_shortlist(args.source, args.output)
    print(f"Saved {count} eligible shortlist rows to {args.output}. No provider calls were made.")


if __name__ == "__main__":
    main()
