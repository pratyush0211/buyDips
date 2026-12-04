import os

import pytest

from buydips import config, db


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """A new empty SQLite file per test. Set TEST_DATABASE_URL to a throwaway Postgres to run the same tests there
    (production runs Postgres); every table is dropped and rebuilt for each test."""
    url = os.getenv("TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/test.db"
    monkeypatch.setattr(config, "DATABASE_URL", url)
    db.reset_engine(url)
    if url.startswith("postgres"):
        db.metadata.drop_all(db.engine())
    db.init_db()
    yield


@pytest.fixture(autouse=True)
def no_background_threads(monkeypatch):
    """The connection keep-alive is for the live server; tests start no background threads."""
    monkeypatch.setattr(config, "DB_KEEPALIVE_SECONDS", 0)
    monkeypatch.setattr(config, "BACKGROUND_REFRESH", False)   # tests want a changed list at the very next look, not one visit later
    monkeypatch.setattr(config, "MOVERS_MIN_SCAN", 1)          # tests save short lists; the "not built yet" rule has its own test


@pytest.fixture(autouse=True)
def no_live_prices(monkeypatch):
    """No test reaches Yahoo by accident: opening the Movers page tries to refresh followed stocks' prices, which here finds none."""
    from buydips.data import YahooProvider
    monkeypatch.setattr(YahooProvider, "history", lambda self, symbols, *a, **k: {})
    monkeypatch.setattr(YahooProvider, "fetch", lambda self, symbols: {})                   # nor are live prices
    from buydips import live
    live.forget()
    from buydips import data
    monkeypatch.setattr(data, "market_caps", lambda symbols, **k: {})                # nor are company sizes looked up
    monkeypatch.setattr(data, "stock_facts", lambda symbols, **k: {})                # nor stock details
