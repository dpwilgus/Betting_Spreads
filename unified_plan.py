"""Small, testable selection and cost-planning helpers; no network access."""
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

MAX_GAMES = 16

def filter_event_ids(games, requested):
    ids = [v.strip() for v in requested.split(",") if v.strip()]
    if not ids or len(ids) > MAX_GAMES or len(ids) != len(set(ids)) or not all(v.isdigit() for v in ids):
        raise ValueError("Select 1 to 16 unique numeric event IDs.")
    selected = [g for g in games if str(g.get("event_id")) in ids]
    if len(selected) != len(ids):
        raise ValueError("Some selected events are no longer on this slate; refresh selections.")
    return selected

def pregame_event(game, now=None):
    """Fail closed for missing kickoff or non-pregame state in the shared launcher."""
    now = now or datetime.now(timezone.utc)
    try:
        kickoff = datetime.fromisoformat(str(game["event_start_utc"]).replace("Z","+00:00"))
        if kickoff.tzinfo is None or kickoff <= now:
            return False
    except (KeyError, ValueError, TypeError):
        return False
    if game.get("scoreboard_state") not in (None,"pre"):
        return False
    status=str(game.get("Game Status","")).casefold()
    return bool(status) and not any(s in status for s in ("final","completed","in progress","halftime","quarter","overtime","cancelled","canceled","postponed"))

def estimate_cost(count, allowance, *, ledger=None, model=None, rates=None, paid=True, ai=True):
    """User-provided USD planning rates; no claim about actual provider tariffs."""
    if not paid or not ai:
        return 0.0, "No paid AI requests planned"
    if not isinstance(count, int) or not 0 <= count <= MAX_GAMES:
        raise ValueError("Choose at most 16 games total.")
    allowance = float(allowance)
    if not math.isfinite(allowance) or allowance < 0:
        raise ValueError("Enter a nonnegative planning cost per game.")
    if ledger and model and rates is not None:
        rates = tuple(map(float, rates))
        if len(rates) != 3 or any(not math.isfinite(v) or v < 0 for v in rates):
            raise ValueError("Enter nonnegative pricing rates.")
        costs = []
        try:
            for line in Path(ledger).read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                    if r.get("model") != model or r.get("response_status") != "completed":
                        continue
                    i,o,w = (r.get(k) for k in ("input_tokens","output_tokens","web_search_call_items"))
                    if any(not isinstance(v,int) or v < 0 for v in (i,o,w)):
                        continue
                    costs.append((i*rates[0]+o*rates[1])/1_000_000+w*rates[2]/1000)
                except (ValueError,TypeError,AttributeError):
                    continue
        except OSError:
            pass
        if costs:
            return count*median(costs[-30:]), f"Recent median, {min(30,len(costs))} completed requests (your rates)"
    return count*allowance, "Planning allowance × game count (not a spending cap)"
