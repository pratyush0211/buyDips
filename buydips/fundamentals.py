"""Company fundamentals (sector, PE, P/B, ROE, debt to equity, margin) for the stocks the Rankings will use, gathered by their own job so a failure is loud.

The nightly price job also collects these as a side task, but a failure there is swallowed and only 39 stocks ever got stored. This job covers the same list the
Results tile uses (the most traded stocks of each market plus everything people follow), picks the stocks with no recent details first, and reports how much of the
list is covered. A red run means Yahoo refused or answered for almost nothing."""
import logging
import random
from typing import Callable, Dict, Optional

from . import config, data, db, results

log = logging.getLogger("buyDips.fundamentals")
MAX_AGE_DAYS = 7                    # a stock's stored details are refreshed this often
BATCH = 300                         # stocks asked for per run (about 2 s each, six at a time, inside the time budget)
BUDGET_SECONDS = 900
MIN_ANSWER_RATE = 0.5               # a run that asked for stocks and got under half of them back counts as a failure
KEYS = ("pe", "pb", "roe", "debt_to_equity", "profit_margin")


def _filled(d: dict) -> bool:
    v, h = d.get("valuation") or {}, d.get("health") or {}
    return v.get("pe") is not None or v.get("pb") is not None or h.get("roe") is not None


def coverage(symbols, max_age_days: int = MAX_AGE_DAYS) -> dict:
    """How much of `symbols` has recent details: {"universe", "fresh", "with_numbers", "share"}."""
    symbols = list(dict.fromkeys(symbols))
    stale = set(db.facts_todo(symbols, max_age_days, len(symbols) or 1))
    fresh = [s for s in symbols if s not in stale]
    have = db.facts_numbers(fresh) if fresh else {}
    return {"universe": len(symbols), "fresh": len(fresh), "with_numbers": sum(1 for s in fresh if have.get(s)),
            "share": round(len(fresh) / len(symbols), 3) if symbols else 0.0}


def refresh(cache: Dict[str, dict], fetch: Optional[Callable] = None, batch: int = BATCH, budget: float = BUDGET_SECONDS, rng: Optional[random.Random] = None) -> dict:
    """Gather details for up to `batch` of the universe's stocks that have none or old ones. Stocks Yahoo cannot answer for are not retried first every time:
    the order is shuffled each run, so they never block the rest. Returns {asked, got, failed, answered, coverage}."""
    fetch = fetch or data.stock_facts
    universe = results.universe(cache, db.followed_symbols())
    need = db.facts_todo(universe, MAX_AGE_DAYS, len(universe) or 1)
    (rng or random).shuffle(need)
    todo = need[:batch]
    got = fetch(todo, budget_seconds=budget) if todo else {}
    db.facts_save(got)
    failed = [s for s in todo if s not in got]
    out = {"asked": len(todo), "got": len(got), "failed": len(failed), "answered": round(len(got) / len(todo), 2) if todo else 1.0,
           "still_missing": len(need) - len(got), "coverage": coverage(universe)}
    if failed:
        log.warning("no details for %d of %d stocks, for example %s", len(failed), len(todo), ", ".join(failed[:8]))
    return out


def is_failure(out: dict) -> bool:
    """A run is red when it asked for stocks and Yahoo answered for fewer than half of them."""
    return bool(out["asked"]) and out["answered"] < MIN_ANSWER_RATE
