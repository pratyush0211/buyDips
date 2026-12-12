"""The fundamentals job: picks stocks without recent details, shuffles so unanswerable ones never block, reports coverage, and goes red when Yahoo does not answer."""
import random
from array import array

from buydips import catalog, db, fundamentals, tracker
from tests.test_web import client  # noqa: F401


def _cache(n=12):
    syms = [s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and i.get("group") == "India"][:n]
    return {s: {"market": "India", "liq": 1e9 - i, "closes": array("f", [100.0] * 80), "as_of": "2026-12-11", "nums": {}} for i, s in enumerate(syms)}


def _answer(sym):
    return {"profile": {"sector": "Technology", "industry": "Software"}, "valuation": {"pe": 18.0, "pb": 3.0}, "health": {"roe": 0.2, "debt_to_equity": 10.0, "profit_margin": 0.15},
            "risk": {"beta": 1.0, "avg_volume": 1e6}, "earnings": {"next": None}}


def test_it_stores_what_yahoo_answers_and_reports_coverage(client):
    cache = _cache(12)
    out = fundamentals.refresh(cache, fetch=lambda syms, budget_seconds=0: {s: _answer(s) for s in syms}, batch=5, rng=random.Random(1))
    assert out["asked"] == 5 and out["got"] == 5 and out["failed"] == 0 and out["answered"] == 1.0
    assert out["coverage"]["fresh"] == 5 and out["coverage"]["with_numbers"] == 5 and out["still_missing"] >= 0
    again = fundamentals.refresh(cache, fetch=lambda syms, budget_seconds=0: {s: _answer(s) for s in syms}, batch=5, rng=random.Random(2))
    assert again["coverage"]["fresh"] == 10                                       # the next run takes different stocks: the stored five are not asked again


def test_a_stock_yahoo_cannot_answer_for_does_not_block_the_rest(client):
    cache = _cache(6)
    dead = next(iter(cache))
    fetch = lambda syms, budget_seconds=0: {s: _answer(s) for s in syms if s != dead}      # noqa: E731
    for seed in range(4):
        fundamentals.refresh(cache, fetch=fetch, batch=3, rng=random.Random(seed))
    cov = fundamentals.coverage(list(cache))
    assert cov["fresh"] >= 5 and not db.facts_numbers([dead]).get(dead)


def test_a_run_is_red_when_yahoo_answers_for_under_half(client):
    cache = _cache(8)
    out = fundamentals.refresh(cache, fetch=lambda syms, budget_seconds=0: {}, batch=8)
    assert out["asked"] == 8 and out["got"] == 0 and fundamentals.is_failure(out)
    ok = fundamentals.refresh(cache, fetch=lambda syms, budget_seconds=0: {s: _answer(s) for s in syms}, batch=8)
    assert not fundamentals.is_failure(ok)
    nothing = fundamentals.refresh({}, fetch=lambda syms, budget_seconds=0: {}, batch=8)
    assert nothing["asked"] == 0 and not fundamentals.is_failure(nothing)
