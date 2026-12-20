"""Database layer (SQLAlchemy Core). SQLite locally, Postgres in production, same code."""

import logging
import base64
import json
import threading
import time
import zlib
from contextlib import contextmanager
import hashlib
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from sqlalchemy import event, exc
from sqlalchemy.exc import IntegrityError
from sqlalchemy import (
    Boolean, Column, Date, and_, DateTime, false, true, Float, Text, ForeignKey, Index, Integer, MetaData, PrimaryKeyConstraint,
    String, Table, bindparam, create_engine, delete, exists, func, insert, inspect, literal, select, text, update,
)

from . import config

log = logging.getLogger("buyDips.db")

metadata = MetaData()

users = Table(
    "users", metadata,
    Column("id", Integer, primary_key=True),
    Column("email", String(320), unique=True, nullable=False),
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at", DateTime, nullable=False),
    Column("last_login_sent_at", DateTime),
    Column("first_signin_at", DateTime),  # set once, when the person first clicks a sign-in link
    Column("alerts_seen_at", DateTime),   # when they last opened Alerts: newer alerts show as a badge on the bell
    Column("buckets_seen_at", DateTime),  # when they last opened Buckets: newer red flags show as a badge on the tab
    Column("perf_share_token", String(32), unique=True),  # set only while they share "how my list has done"; NULL = private
    Column("brief_email", Boolean, nullable=False, default=False, server_default=false()),  # opted in to the daily brief email
    Column("brief_sent_on", String(10)),                  # the day the last daily brief email went out
    Column("digest_email", Boolean, nullable=False, default=True, server_default=true()),   # the daily market email (on for everyone who signs up; one switch in Settings turns it off)
    Column("digest_sent_on", String(10)),                 # the day the last daily market email went out
    Column("movers_sent_on", String(10)),                 # the scan day the last weekly movers email was for
    Column("wake_email", Boolean, nullable=False, default=False, server_default=false()),   # opted in to the "waking up" email (quiet stocks that started moving today)
    Column("wake_sent_on", String(10)),                   # the newest trading day whose wake-ups have been emailed to them
)

subscriptions = Table(
    "subscriptions", metadata,
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("symbol", String(40), nullable=False),
    Column("threshold_pct", Float, nullable=False),
    PrimaryKeyConstraint("user_id", "symbol"),
    Index("ix_subs_symbol", "symbol"),
)

alerts_sent = Table(
    "alerts_sent", metadata,
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("symbol", String(40), nullable=False),
    Column("session", String(10), nullable=False),
    Column("sent_at", DateTime, nullable=False),
    # What the alert said, kept for the Alerts tab. Empty on rows sent before 24 Nov 2026.
    Column("change_pct", Float), Column("price", Float), Column("prev_close", Float), Column("threshold_pct", Float),
    PrimaryKeyConstraint("user_id", "symbol", "session"),
    Index("ix_alerts_user_sent", "user_id", "sent_at"),   # the Alerts tab and the badge on every page
)

buckets = Table(
    "buckets", metadata,
    Column("id", Integer, primary_key=True),
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("name", String(60), nullable=False),
    Column("created_at", DateTime, nullable=False),
    Column("share_token", String(32), unique=True),   # set only while the owner is sharing; NULL means private
    Column("share_perf", Boolean, nullable=False, default=False, server_default=false()),  # also show the average since added
    Column("also_watch", Boolean, nullable=False, default=False, server_default=false()),  # every stock in it is also on the owner's watchlist (dip alerts)
    Index("ix_buckets_user", "user_id"),   # every page lists or counts a user's buckets
)

bucket_items = Table(
    "bucket_items", metadata,
    Column("bucket_id", Integer, ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False),
    Column("symbol", String(40), nullable=False),
    Column("added_price", Float),   # price when the stock was added; filled by the next sync if it wasn't known yet
    Column("added_at", DateTime, nullable=False),
    Column("flagged_at", DateTime),  # set once, when the red-flag email for this stock has been sent
    Column("split_through", Date),       # splits/bonuses up to this ex-date are already folded into added_price
    Column("split_checked_at", DateTime),  # last time we looked for splits, so a stock is not re-checked every run
    PrimaryKeyConstraint("bucket_id", "symbol"),
)

# The latest price per symbol, refreshed by the alert job, so pages never call the data provider.
# Daily price-history figures per symbol (1 week / 1 month / 3 months / 1 year returns and distance from the 1-year
# high), refreshed once a day by the alert job so pages never wait on Yahoo.
perf_cache = Table(
    "perf_cache", metadata,
    Column("symbol", String(40), primary_key=True),
    Column("last_date", String(10)),
    Column("last_price", Float),
    Column("r1w", Float), Column("r1m", Float), Column("r3m", Float), Column("r1y", Float),
    Column("from_high", Float),
    Column("series", Text),      # JSON [[date, close], ...] for the last year: draws the charts
    Column("signals", Text),     # JSON [{k, text, s}, ...] technical signals found today
    Column("updated_at", DateTime, nullable=False),
)

# How big a company is (market value in US dollars), refreshed monthly for the stocks the Movers scan flags or people follow.
caps = Table(
    "caps", metadata,
    Column("symbol", String(40), primary_key=True),
    Column("cap_usd", Float, nullable=False),
    Column("updated_at", DateTime, nullable=False),
)

# Stored company details (sector, beta, trading volume, results date), gathered in the background and read from here, so no page ever waits on
# Yahoo. The columns are the few facts the Movers cards and theme lists use; `data` is the full detail as JSON.
facts = Table(
    "facts", metadata,
    Column("symbol", String(40), primary_key=True),
    Column("sector", String(60)), Column("industry", String(90)),
    Column("beta", Float), Column("avg_volume", Float), Column("next_earnings", String(10)),
    Column("data", Text),
    Column("updated_at", DateTime),
)

# One researched brief per stock per day, shared by everyone who follows that stock. A row with worthy = false records
# "looked, nothing notable" so the stock is not researched again that day. symbol "_run" marks the day's run complete.
briefs = Table(
    "briefs", metadata,
    Column("symbol", String(40), primary_key=True),
    Column("day", String(10), primary_key=True),
    Column("worthy", Boolean, nullable=False, default=False),
    Column("material", Integer, nullable=False, default=0),
    Column("headline", String(200)),
    Column("body", Text),        # JSON {points:[{t,u,d}], targets:[{by,p,u,d}], consensus:{...}, signals:[...]}
    Column("created_at", DateTime, nullable=False),
)

quotes_cache = Table(
    "quotes_cache", metadata,
    Column("symbol", String(40), primary_key=True),
    Column("price", Float, nullable=False),
    Column("prev_close", Float, nullable=False),
    Column("session", String(10), nullable=False),
    Column("updated_at", DateTime, nullable=False),
)

login_codes = Table(
    "login_codes", metadata,
    Column("code_hash", String(64), primary_key=True),  # SHA-256 of the code; the code itself is never stored
    Column("email", String(320), nullable=False),
    Column("expires_at", DateTime, nullable=False),
)

# The 6-digit code that comes with a sign-in email, as an alternative to tapping the link. A person who asks twice
# still has both emails' codes working (the newest few are kept), so typing the code from an earlier email is fine.
signin_pins = Table(
    "signin_pins", metadata,
    Column("email", String(320), primary_key=True),
    Column("pin_hash", String(64), primary_key=True),   # SHA-256 of email + code; the code itself is never stored
    Column("tries", Integer, nullable=False, default=0),
    Column("expires_at", DateTime, nullable=False),
)
PINS_KEPT = 3

# One row per photo or scanned PDF read by the AI: who and when, so each person (and the whole site) can read only so
# many a day. Nothing about the file, the stocks in it or the result is kept.
reads = Table(
    "reads", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", Integer, nullable=False),
    Column("created_at", DateTime, nullable=False),
    Column("kind", String(10), nullable=False, default="photo", server_default="photo"),   # "photo" or "why": each has its own daily allowance
)

# The nightly chart numbers for every tracked stock (MACD, RSI, averages, 52-week range), used by "Find stocks" on a bucket. Replaced whole each night.
screen = Table(
    "screen", metadata,
    Column("symbol", String(40), primary_key=True),
    Column("market", String(8), nullable=False), Column("as_of", String(10), nullable=False), Column("close", Float),
    Column("macd", Float), Column("signal", Float), Column("cross", Integer), Column("rsi", Float),
    Column("d50", Float), Column("d200", Float), Column("from_high", Float), Column("from_low", Float),
    Column("liq", Float), Column("closes", Text),                       # median daily value traded; a year of closes (see screener.pack_closes)
    Column("saved_at", DateTime),                                       # when the nightly run saved this row (a cache reloads when it changes)
)

# Mutual funds (AMFI's Growth schemes): the latest NAV, and about three years of daily NAVs packed in `series` (see funds.pack). Written by the nightly funds job.
funds_t = Table(
    "funds", metadata,
    Column("code", String(12), primary_key=True),
    Column("name", String(200), nullable=False), Column("amc", String(120)), Column("category", String(120)),
    Column("plan", String(8), nullable=False), Column("isin", String(16)),
    Column("nav", Float, nullable=False), Column("nav_date", String(10), nullable=False),
    Column("series", Text), Column("updated_at", DateTime),
)

# Each fund's expense ratio (yearly fee, percent) for its scheme's Direct and Regular plans, from AMFI, kept apart from `funds` so the nightly NAV save never wipes it.
fund_fees = Table(
    "fund_fees", metadata,
    Column("code", String(12), primary_key=True),
    Column("ter_direct", Float), Column("ter_regular", Float), Column("as_of", String(10)),
)

# What a scheme holds, from the fund house's monthly portfolio file. Shared by all plans of a scheme (the key is holdings.scheme_key), the newest KEPT_MONTHS months
# kept. `rows` is a JSON list of {isin, name, sector, pct, kind}; `source` is where the file was.
fund_holdings = Table(
    "fund_holdings", metadata,
    Column("scheme", String(140), primary_key=True), Column("as_of", String(10), primary_key=True),
    Column("rows", Text, nullable=False), Column("source", String(300)), Column("amc", String(60)),
)

# The weekly "what the news said" note for a leading or lagging sector: two short points, each tied to a headline we fetched. One row per market, sector and week.
sector_notes = Table(
    "sector_notes", metadata,
    Column("market", String(8), primary_key=True), Column("sector", String(40), primary_key=True), Column("week", String(10), primary_key=True),
    Column("points", Text, nullable=False), Column("created_at", DateTime, nullable=False),
)

# Company results, one row per stock: the next results date (and whether it is only an estimate) and up to five recent quarters ({q: period end, rev, profit} as JSON,
# newest first, in the company's own currency), as Yahoo reports them. Filled in batches by run_results.py; pages only read it.
earnings = Table(
    "earnings", metadata,
    Column("symbol", String(24), primary_key=True), Column("market", String(8), nullable=False), Column("next_date", String(10)), Column("estimated", Boolean, nullable=False, default=False),
    Column("quarters", Text, nullable=False, default="[]"), Column("currency", String(8)), Column("updated_at", DateTime, nullable=False),
    Index("ix_earnings_market_next", "market", "next_date"),
)

# A signed-in person's recent SIP calculator plans (the last SIP_PLANS_KEPT, newest first), so they can come back to one or remove it. `qs` is the plan's address
# (everything the calculator needs), `title` and `summary` are what the list shows.
sip_plans = Table(
    "sip_plans", metadata,
    Column("id", Integer, primary_key=True),
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("qs", String(300), nullable=False), Column("title", String(120), nullable=False), Column("summary", String(240), nullable=False),
    Column("created_at", DateTime, nullable=False), Column("updated_at", DateTime, nullable=False),
    Index("ix_sip_plans_user", "user_id", "updated_at"),
)
SIP_PLANS_KEPT = 10

# The mutual funds a person follows, kept apart from `subscriptions` (which holds stocks) so nothing that assumes a stock ticker ever meets a fund code.
# threshold_pct is the alert level: the percent the NAV may fall from the previous NAV before an email; NULL means no alert.
fund_subs = Table(
    "fund_subs", metadata,
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("code", String(12), nullable=False),
    Column("threshold_pct", Float),
    PrimaryKeyConstraint("user_id", "code"),
    Index("ix_fund_subs_code", "code"),
)

# Fund alerts already emailed: one per person, fund and NAV date, so a fund is alerted at most once per published NAV.
fund_alerts_sent = Table(
    "fund_alerts_sent", metadata,
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("code", String(12), nullable=False),
    Column("nav_date", String(10), nullable=False),
    Column("sent_at", DateTime, nullable=False),
    Column("change_pct", Float), Column("nav", Float), Column("prev_nav", Float), Column("threshold_pct", Float),
    PrimaryKeyConstraint("user_id", "code", "nav_date"),
)

# Mutual funds inside a bucket, apart from bucket_items (stocks) for the same reason as fund_subs. added_nav is the NAV on the day it was added.
bucket_funds = Table(
    "bucket_funds", metadata,
    Column("bucket_id", Integer, ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False),
    Column("code", String(12), nullable=False),
    Column("added_nav", Float, nullable=False),
    Column("added_at", DateTime, nullable=False),
    PrimaryKeyConstraint("bucket_id", "code"),
)

# What the AI features actually used each day: one row per day and kind ("research" for briefs and Why?, "photo" for photo reading).
ai_usage = Table(
    "ai_usage", metadata,
    Column("day", String(10), primary_key=True),
    Column("kind", String(10), primary_key=True),
    Column("calls", Integer, nullable=False, default=0), Column("failures", Integer, nullable=False, default=0),
    Column("tokens_in", Integer, nullable=False, default=0), Column("tokens_out", Integer, nullable=False, default=0),
    Column("searches", Integer, nullable=False, default=0),
)

# The weekly scan: one row per flagged stock per scan day. kind is "up" or "down"; tier is how many weeks (1, 2 or 3).
movers = Table(
    "movers", metadata,
    Column("symbol", String(32), primary_key=True),
    Column("day", String(10), primary_key=True),
    Column("span", String(6), primary_key=True, default="weeks"),          # "weeks" or "months"
    Column("spark", Text),                                                  # JSON list of the last ~14 weekly closes, for the little chart
    Column("as_of", String(10)),                                            # the date of the latest price this result was worked out from
    Column("kind", String(4), nullable=False),
    Column("tier", Integer, nullable=False),
    Column("w1", Float), Column("w2", Float), Column("w3", Float),
    Column("move", Float), Column("dd52", Float), Column("score", Float), Column("price", Float),
    Column("extended", Boolean, nullable=False, default=False),
    Column("severe", Boolean, nullable=False, default=False),
    Column("woke_on", String(10)),                                          # "wake" results only: the day the quiet stock started moving
    Index("ix_movers_day_span", "day", "span"),     # every Movers page reads one day and span; the primary key starts with the symbol
)

_engine = None


def _make_engine(url: str):
    """The database is far from the web server, so every network round trip counts (about 0.1 to 0.25 s each) and opening a
    connection costs several of them. So: a small pool that is kept warm (see keep_warm), connections are replaced rarely and by the
    keep-alive rather than by a visitor, and a connection is only tested on checkout when it has sat idle for a while."""
    if url.startswith("postgres"):
        eng = create_engine(url, pool_size=config.DB_POOL_SIZE, max_overflow=config.DB_MAX_OVERFLOW, pool_timeout=20,
                            pool_recycle=config.DB_RECYCLE_SECONDS)
    else:
        eng = create_engine(url, pool_recycle=240)
    if eng.dialect.name == "postgresql":
        @event.listens_for(eng, "checkout")
        def _ping_if_idle(dbapi_con, record, proxy):
            now = time.time()
            idle = now - record.info.get("last_used", 0)
            record.info["last_used"] = now
            if idle > 90:
                try:
                    cur = dbapi_con.cursor()
                    cur.execute("SELECT 1")
                    cur.close()
                    dbapi_con.rollback()
                except Exception as exc_:  # noqa: BLE001
                    raise exc.DisconnectionError() from exc_
    return eng


_warm_started = False


def keep_warm(seconds: Optional[int] = None) -> None:
    """Start (once per process) a background thread that touches every pooled connection every `seconds`, so the first visitor after a
    quiet minute does not pay for a new connection (about 2 s to a far database). Does nothing on SQLite or when seconds is 0."""
    global _warm_started
    seconds = config.DB_KEEPALIVE_SECONDS if seconds is None else seconds
    if _warm_started or seconds <= 0 or not config.DATABASE_URL.startswith("postgres"):
        return
    _warm_started = True

    def touch():
        with _auto() as conn:
            conn.execute(text("SELECT 1")).scalar()

    def loop():
        while True:
            try:
                parallel(*[touch] * config.DB_POOL_SIZE)           # one ping per pooled connection, at the same time
            except Exception:  # noqa: BLE001  (a failed ping is retried next round; never let this thread die)
                pass
            time.sleep(seconds)

    threading.Thread(target=loop, name="db-keepalive", daemon=True).start()


_stock_locks: Dict[str, threading.Lock] = {}
_stock_locks_guard = threading.Lock()


@contextmanager
def stock_lock(symbol: str, wait: float = 15.0):
    """Only one request at a time may research one stock, across every web worker (a database lock on Postgres, a thread lock
    elsewhere). Yields True once it holds the lock, or False if it could not get it within `wait` seconds. A request that waited
    should look again for the saved answer, because whoever held the lock has usually just saved one."""
    deadline = time.monotonic() + wait
    if engine().dialect.name == "postgresql":
        key = 8_100_000_000 + zlib.crc32(symbol.encode())
        conn = engine().connect().execution_options(isolation_level="AUTOCOMMIT")
        got = False
        try:
            while True:
                got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar())
                if got or time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
            yield got
        finally:
            try:
                if got:
                    conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
            finally:
                conn.close()
    else:
        with _stock_locks_guard:
            lock = _stock_locks.setdefault(symbol, threading.Lock())
        got = lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        try:
            yield got
        finally:
            if got:
                lock.release()


def parallel(*fns):
    """Run independent database reads at the same time, each on its own pooled connection, and return their results in the same order.
    Every read costs a network round trip, so a page that needs five of them is five times as slow when they run one after another."""
    if len(fns) == 1:
        return [fns[0]()]
    with ThreadPoolExecutor(len(fns)) as pool:
        futures = [pool.submit(f) for f in fns]
        return [f.result() for f in futures]


def engine():
    global _engine
    if _engine is None:
        _engine = _make_engine(config.DATABASE_URL)
    return _engine


def _auto():
    """A connection for ONE statement: autocommit, so there is no BEGIN, COMMIT or ROLLBACK round trip around it."""
    return engine().connect().execution_options(isolation_level="AUTOCOMMIT")


_ttl: Dict[str, tuple] = {}
_ttl_lock = threading.Lock()


def cached(key: str, seconds: float, fn):
    """fn()'s result, kept in this process for `seconds`. For reads that change rarely and cost a long round trip to fetch (company sizes, saved briefs).
    A write that changes the data calls forget_cache with the key's prefix, so this process never serves its own stale write."""
    now = time.monotonic()
    with _ttl_lock:
        hit = _ttl.get(key)
    if hit and now - hit[0] < seconds:
        return hit[1]
    value = fn()
    with _ttl_lock:
        _ttl[key] = (now, value)
    return value


def forget_cache(prefix: str = "") -> None:
    with _ttl_lock:
        for k in [k for k in _ttl if k.startswith(prefix)]:
            del _ttl[k]


def reset_engine(url: Optional[str] = None) -> None:
    """Point at a different database (used by tests)."""
    global _engine
    forget_cache()
    if _engine is not None:
        _engine.dispose()
    _engine = _make_engine(url or config.DATABASE_URL)


def init_db() -> None:
    metadata.create_all(engine())
    _migrate()
    _lock_down_new_tables()


def _lock_down_new_tables() -> None:
    """On Postgres (Supabase) keep row-level security on for the tables made after the first lock-down. The app's own role bypasses it, so nothing changes for the
    app; it only stops the public Data API from reading them."""
    if engine().dialect.name != "postgresql":
        return
    try:
        with engine().begin() as conn:
            conn.exec_driver_sql("ALTER TABLE earnings ENABLE ROW LEVEL SECURITY")
    except Exception:  # noqa: BLE001  (a role that may not alter the table is fine: the table still works)
        log.warning("could not enable row-level security on earnings")


def _migrate() -> None:
    """Add columns introduced after the first deploy (create_all never alters existing tables)."""
    wanted = [("screen", "liq", "DOUBLE PRECISION"), ("screen", "closes", "TEXT"), ("screen", "saved_at", "TIMESTAMP"), ("users", "first_signin_at", "TIMESTAMP"), ("alerts_sent", "change_pct", "DOUBLE PRECISION"),
              ("alerts_sent", "price", "DOUBLE PRECISION"), ("alerts_sent", "prev_close", "DOUBLE PRECISION"),
              ("alerts_sent", "threshold_pct", "DOUBLE PRECISION"),
              ("bucket_items", "split_through", "DATE"), ("bucket_items", "split_checked_at", "TIMESTAMP"),
              ("users", "alerts_seen_at", "TIMESTAMP"), ("users", "buckets_seen_at", "TIMESTAMP"),
              ("buckets", "share_token", "VARCHAR(32)"), ("buckets", "share_perf", "BOOLEAN DEFAULT FALSE"), ("buckets", "also_watch", "BOOLEAN DEFAULT FALSE NOT NULL"),
              ("users", "perf_share_token", "VARCHAR(32)"),
              ("perf_cache", "series", "TEXT"), ("perf_cache", "signals", "TEXT"),
              ("users", "brief_email", "BOOLEAN DEFAULT FALSE"), ("users", "brief_sent_on", "VARCHAR(10)"),
              ("reads", "kind", "VARCHAR(10) DEFAULT 'photo' NOT NULL"), ("users", "movers_sent_on", "VARCHAR(10)"),
              ("users", "digest_email", "BOOLEAN DEFAULT TRUE NOT NULL"), ("users", "digest_sent_on", "VARCHAR(10)"),
              ("movers", "woke_on", "VARCHAR(10)"), ("users", "wake_email", "BOOLEAN DEFAULT FALSE NOT NULL"), ("users", "wake_sent_on", "VARCHAR(10)")]
    for table, column, ddl in wanted:
        if column in {c["name"] for c in inspect(engine()).get_columns(table)}:
            continue
        try:
            with engine().begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
                if column in ("alerts_seen_at", "buckets_seen_at"):
                    # Everything that already happened counts as seen, so nobody opens to a pile of badges.
                    conn.execute(text(f"UPDATE users SET {column} = :t"), {"t": _now()})
                if column == "first_signin_at":
                    # Everyone who already exists counts as already welcomed, so they don't trigger notices.
                    conn.execute(text("UPDATE users SET first_signin_at = created_at WHERE first_signin_at IS NULL"))
        except Exception:  # noqa: BLE001  (another worker may have added it at the same moment)
            if column not in {c["name"] for c in inspect(engine()).get_columns(table)}:
                raise
    # create_all never touches a table that already exists, so indexes added later are created by hand (safe to repeat).
    with engine().begin() as conn:
        for name, table, cols in (("ix_buckets_user", "buckets", "user_id"), ("ix_movers_day_span", "movers", "day, span"),
                                  ("ix_alerts_user_sent", "alerts_sent", "user_id, sent_at"), ("ix_subs_symbol", "subscriptions", "symbol")):
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({cols})"))


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)                  # naive UTC, as stored (datetime.utcnow() is deprecated)


def normalize_email(email: str) -> str:
    return email.strip().lower()


# ---------- users ----------

def get_or_create_user(email: str) -> dict:
    email = normalize_email(email)
    with engine().begin() as conn:
        row = conn.execute(select(users).where(users.c.email == email)).mappings().first()
        if row is None:
            conn.execute(insert(users).values(email=email, active=True, created_at=_now()))
            row = conn.execute(select(users).where(users.c.email == email)).mappings().first()
        elif not row["active"]:
            conn.execute(update(users).where(users.c.id == row["id"]).values(active=True))
            row = conn.execute(select(users).where(users.c.id == row["id"])).mappings().first()
        return dict(row)


def mark_first_signin(user_id: int) -> bool:
    """True exactly once per user: the first time they sign in (safe if two workers race)."""
    with engine().begin() as conn:
        result = conn.execute(
            update(users).where((users.c.id == user_id) & (users.c.first_signin_at.is_(None)))
            .values(first_signin_at=_now())
        )
    return result.rowcount == 1


def user_count() -> int:
    with _auto() as conn:
        return conn.execute(select(func.count()).select_from(users)).scalar()


def get_user(user_id: int) -> Optional[dict]:
    with _auto() as conn:
        row = conn.execute(select(users).where(users.c.id == user_id)).mappings().first()
        return dict(row) if row else None


_EPOCH = datetime(1970, 1, 1)


def mark_seen(user_id: int, what: str) -> datetime:
    """Record that the person has just looked at "alerts" or "buckets"; returns the time stored."""
    col = {"alerts": users.c.alerts_seen_at, "buckets": users.c.buckets_seen_at}[what]
    now = _now()
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values({col.key: now}))
    return now


def get_user_with_badges(user_id: int) -> Optional[dict]:
    """The user row plus bell_n (alerts since they last looked) and flag_n (red flags since they last looked): one
    statement instead of two, because it runs on every page."""
    a = (select(func.count()).select_from(alerts_sent)
         .where((alerts_sent.c.user_id == users.c.id) & (alerts_sent.c.sent_at > func.coalesce(users.c.alerts_seen_at, _EPOCH)))
         .scalar_subquery())
    fa = (select(func.count()).select_from(fund_alerts_sent)
          .where((fund_alerts_sent.c.user_id == users.c.id) & (fund_alerts_sent.c.sent_at > func.coalesce(users.c.alerts_seen_at, _EPOCH)))
          .scalar_subquery())
    f = (select(func.count()).select_from(bucket_items.join(buckets, buckets.c.id == bucket_items.c.bucket_id))
         .where((buckets.c.user_id == users.c.id) & (bucket_items.c.flagged_at > func.coalesce(users.c.buckets_seen_at, _EPOCH)))
         .scalar_subquery())
    with _auto() as conn:
        row = conn.execute(select(users, (a + fa).label("bell_n"), f.label("flag_n")).where(users.c.id == user_id)).mappings().first()
    return dict(row) if row else None


def seconds_since_login_link(email: str) -> Optional[float]:
    """Seconds since we last emailed this address a sign-in link (None if never)."""
    with _auto() as conn:
        row = conn.execute(
            select(users.c.last_login_sent_at).where(users.c.email == normalize_email(email))
        ).first()
    if not row or not row[0]:
        return None
    return (_now() - row[0]).total_seconds()


def is_returning_user(email: str) -> bool:
    """True if this address has signed in before (so it is a real person, not a made-up address typed into the box)."""
    with _auto() as conn:
        row = conn.execute(select(users.c.first_signin_at).where(users.c.email == normalize_email(email))).first()
    return bool(row and row[0])


def new_login_emails_since(hours: int = 24) -> int:
    """How many accounts for first-time addresses were opened in the last `hours` hours. An account counts once, whether or not
    its owner has clicked the link yet, so real sign-ups use up the allowance just as made-up addresses do."""
    with _auto() as conn:
        return conn.execute(select(func.count()).select_from(users).where(users.c.created_at > _now() - timedelta(hours=hours))).scalar() or 0

def prune_old(days: int = 60) -> dict:
    """Forget Movers lists and researched briefs older than `days` days (shared pages for them stop working)."""
    cutoff = (_now() - timedelta(days=days)).date().isoformat()
    with engine().begin() as conn:
        return {"movers": conn.execute(delete(movers).where(movers.c.day < cutoff)).rowcount,
                "briefs": conn.execute(delete(briefs).where(briefs.c.day < cutoff)).rowcount}


def mark_login_link_sent(email: str) -> None:
    with engine().begin() as conn:
        conn.execute(
            update(users).where(users.c.email == normalize_email(email)).values(last_login_sent_at=_now())
        )


def unsubscribe_user(user_id: int) -> None:
    """Stop all emails but keep the account (they can sign in again later)."""
    with engine().begin() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(active=False))


def delete_user(user_id: int) -> None:
    with engine().begin() as conn:
        row = conn.execute(select(users.c.email).where(users.c.id == user_id)).first()
        if row:   # anything still waiting to sign this address in
            conn.execute(delete(signin_pins).where(signin_pins.c.email == row[0]))
            conn.execute(delete(login_codes).where(login_codes.c.email == row[0]))
        ids = [r[0] for r in conn.execute(select(buckets.c.id).where(buckets.c.user_id == user_id))]
        if ids:
            conn.execute(delete(bucket_items).where(bucket_items.c.bucket_id.in_(ids)))
            conn.execute(delete(bucket_funds).where(bucket_funds.c.bucket_id.in_(ids)))
        conn.execute(delete(buckets).where(buckets.c.user_id == user_id))
        conn.execute(delete(alerts_sent).where(alerts_sent.c.user_id == user_id))
        conn.execute(delete(subscriptions).where(subscriptions.c.user_id == user_id))
        conn.execute(delete(fund_subs).where(fund_subs.c.user_id == user_id))
        conn.execute(delete(fund_alerts_sent).where(fund_alerts_sent.c.user_id == user_id))
        conn.execute(delete(reads).where(reads.c.user_id == user_id))
        conn.execute(delete(sip_plans).where(sip_plans.c.user_id == user_id))
        conn.execute(delete(users).where(users.c.id == user_id))


# ---------- photo reading allowance ----------

def claim_read(user_id: int, per_user: int, budget: int, kind: str = "photo") -> str:
    """Record one AI use of this kind if this person and the whole site are under today's (UTC) caps: "ok", "user" or "site"."""
    start = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    with engine().begin() as conn:
        if conn.dialect.name == "postgresql":      # one claim at a time per kind, so simultaneous requests cannot all pass the check
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 7_300_000 + sum(map(ord, kind))})
        conn.execute(delete(reads).where(reads.c.created_at < start - timedelta(days=2)))      # tidy up
        today = (reads.c.created_at >= start) & (reads.c.kind == kind)
        if conn.execute(select(func.count()).select_from(reads).where(today & (reads.c.user_id == user_id))).scalar() >= per_user:
            return "user"
        if conn.execute(select(func.count()).select_from(reads).where(today)).scalar() >= budget:
            return "site"
        conn.execute(insert(reads).values(user_id=user_id, created_at=_now(), kind=kind))
    return "ok"


def reads_used_today(user_id: int, kind: str) -> int:
    """How many of this kind of allowance the person has used since midnight UTC."""
    start = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    with _auto() as conn:
        return conn.execute(select(func.count()).select_from(reads).where((reads.c.user_id == user_id) & (reads.c.kind == kind) & (reads.c.created_at >= start))).scalar() or 0


def record_ai_usage(kind: str, ok: bool, tokens_in: int = 0, tokens_out: int = 0, searches: int = 0) -> None:
    """Add one AI request to today's totals. Never raises: counting must not break the feature it counts."""
    try:
        day = _now().date().isoformat()
        add = {"calls": ai_usage.c.calls + 1, "failures": ai_usage.c.failures + (0 if ok else 1), "tokens_in": ai_usage.c.tokens_in + int(tokens_in or 0),
               "tokens_out": ai_usage.c.tokens_out + int(tokens_out or 0), "searches": ai_usage.c.searches + int(searches or 0)}
        where = (ai_usage.c.day == day) & (ai_usage.c.kind == kind)
        with engine().begin() as conn:
            if conn.execute(update(ai_usage).where(where).values(**add)).rowcount:
                return
        try:
            with engine().begin() as conn:
                conn.execute(insert(ai_usage).values(day=day, kind=kind, calls=1, failures=0 if ok else 1, tokens_in=int(tokens_in or 0),
                                                     tokens_out=int(tokens_out or 0), searches=int(searches or 0)))
        except Exception:  # noqa: BLE001  (another request created today's row first)
            with engine().begin() as conn:
                conn.execute(update(ai_usage).where(where).values(**add))
    except Exception:  # noqa: BLE001
        log.warning("could not record AI usage")


def ai_usage_days(days: int = 14) -> list:
    """Daily AI totals, newest first."""
    since = (_now().date() - timedelta(days=days)).isoformat()
    with _auto() as conn:
        return [dict(r) for r in conn.execute(select(ai_usage).where(ai_usage.c.day >= since).order_by(ai_usage.c.day.desc(), ai_usage.c.kind)).mappings()]


def ping() -> bool:
    """True if the database answers a trivial question."""
    with _auto() as conn:
        return conn.execute(text("SELECT 1")).scalar() == 1


def refund_read(user_id: int, kind: str = "photo") -> None:
    """Give back the newest use: the AI could not be reached, which is not the person's doing."""
    with engine().begin() as conn:
        newest = conn.execute(select(reads.c.id).where((reads.c.user_id == user_id) & (reads.c.kind == kind)).order_by(reads.c.id.desc()).limit(1)).scalar()
        if newest is not None:
            conn.execute(delete(reads).where(reads.c.id == newest))


# ---------- subscriptions ----------

def get_subscriptions(user_id: int) -> Dict[str, float]:
    with _auto() as conn:
        rows = conn.execute(
            select(subscriptions.c.symbol, subscriptions.c.threshold_pct).where(
                subscriptions.c.user_id == user_id
            )
        ).all()
    return {symbol: pct for symbol, pct in rows}


def set_subscriptions(user_id: int, items: Dict[str, float]) -> None:
    forget_cache("followed")
    with engine().begin() as conn:
        conn.execute(delete(subscriptions).where(subscriptions.c.user_id == user_id))
        if items:
            conn.execute(
                insert(subscriptions),
                [{"user_id": user_id, "symbol": s, "threshold_pct": t} for s, t in items.items()],
            )
        conn.execute(update(users).where(users.c.id == user_id).values(active=True))


def active_subscriptions() -> List[dict]:
    """Every (user, symbol, threshold) that should be checked, for active users only."""
    with _auto() as conn:
        rows = conn.execute(
            select(users.c.id, users.c.email, subscriptions.c.symbol, subscriptions.c.threshold_pct)
            .join(subscriptions, subscriptions.c.user_id == users.c.id)
            .where(users.c.active.is_(True))
        ).all()
    return [{"user_id": r[0], "email": r[1], "symbol": r[2], "threshold_pct": r[3]} for r in rows]


# ---------- alert dedupe ----------

def sent_sessions(user_id: int) -> set:
    """(symbol, session) pairs this user has already been alerted about."""
    with _auto() as conn:
        rows = conn.execute(
            select(alerts_sent.c.symbol, alerts_sent.c.session).where(alerts_sent.c.user_id == user_id)
        ).all()
    return {(s, sess) for s, sess in rows}


def sent_sessions_many(user_ids) -> Dict[int, set]:
    """sent_sessions for several people in one query: {user_id: {(symbol, session), ...}}."""
    out: Dict[int, set] = {u: set() for u in user_ids}
    ids = list(out)
    with _auto() as conn:
        for k in range(0, len(ids), 500):
            for uid, sym, sess in conn.execute(select(alerts_sent.c.user_id, alerts_sent.c.symbol, alerts_sent.c.session)
                                               .where(alerts_sent.c.user_id.in_(ids[k:k + 500]))):
                out[uid].add((sym, sess))
    return out


def alert_prices_many(user_ids) -> Dict[int, Dict[tuple, float]]:
    """alert_prices for several people in one query."""
    out: Dict[int, Dict[tuple, float]] = {u: {} for u in user_ids}
    ids = list(out)
    with _auto() as conn:
        for k in range(0, len(ids), 500):
            for uid, sym, sess, price in conn.execute(select(alerts_sent.c.user_id, alerts_sent.c.symbol, alerts_sent.c.session, alerts_sent.c.price)
                                                      .where(alerts_sent.c.user_id.in_(ids[k:k + 500]) & alerts_sent.c.price.isnot(None))):
                if not sess.startswith("f"):
                    out[uid][(sym, sess)] = price
    return out


def followup_key(session: str) -> str:
    """The key under which a stock's follow-up alert for `session` (YYYY-MM-DD) is remembered: 9 characters, so it fits the column
    and can never equal a real date. Each stock gets at most one follow-up per trading day."""
    return "f" + session[2:]


def alert_prices(user_id: int) -> Dict[tuple, float]:
    """{(symbol, session): the price in the first alert sent} for this person. Alerts sent before prices were kept have none."""
    with _auto() as conn:
        rows = conn.execute(select(alerts_sent.c.symbol, alerts_sent.c.session, alerts_sent.c.price)
                            .where((alerts_sent.c.user_id == user_id) & alerts_sent.c.price.isnot(None))).all()
    return {(s, sess): p for s, sess, p in rows if not sess.startswith("f")}


def record_alerts(user_id: int, items: List[tuple]) -> None:
    """Remember what was sent. Each item is (symbol, session) or (symbol, session, details), where
    details may hold change_pct, price, prev_close and threshold_pct."""
    with engine().begin() as conn:
        for symbol, session, *rest in items:
            extra = {k: v for k, v in (rest[0] if rest else {}).items()
                     if k in ("change_pct", "price", "prev_close", "threshold_pct")}
            exists = conn.execute(
                select(alerts_sent.c.user_id).where(
                    (alerts_sent.c.user_id == user_id)
                    & (alerts_sent.c.symbol == symbol)
                    & (alerts_sent.c.session == session)
                )
            ).first()
            if not exists:
                conn.execute(
                    insert(alerts_sent).values(
                        user_id=user_id, symbol=symbol, session=session, sent_at=_now(), **extra
                    )
                )


def alerts_for_user(user_id: int, limit: int = 100) -> List[dict]:
    """This user's alert history, newest first."""
    with _auto() as conn:
        rows = conn.execute(
            select(alerts_sent).where(alerts_sent.c.user_id == user_id)
            .order_by(alerts_sent.c.sent_at.desc()).limit(limit)
        ).mappings().all()
    return [dict(r) for r in rows]


def fund_alerts_for_user(user_id: int, limit: int = 100) -> List[dict]:
    """This person's fund alert history, newest first, with each fund's name."""
    with _auto() as conn:
        rows = conn.execute(select(fund_alerts_sent, funds_t.c.name, funds_t.c.plan).select_from(fund_alerts_sent.outerjoin(funds_t, funds_t.c.code == fund_alerts_sent.c.code))
                            .where(fund_alerts_sent.c.user_id == user_id).order_by(fund_alerts_sent.c.sent_at.desc()).limit(limit)).mappings().all()
    return [dict(r) for r in rows]


def set_active(user_id: int, active: bool) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(active=active))


# ---------- sign-in codes ----------

def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def create_login_code(email: str, minutes: int) -> str:
    """A short random code for a sign-in link, valid for `minutes`."""
    # 16 lowercase letters/digits (a-z, 2-7): easy to read, 80 bits of randomness.
    code = base64.b32encode(secrets.token_bytes(10)).decode().lower()
    with engine().begin() as conn:
        conn.execute(delete(login_codes).where(login_codes.c.expires_at < _now()))  # tidy up
        conn.execute(insert(login_codes).values(
            code_hash=_hash(code), email=normalize_email(email), expires_at=_now() + timedelta(minutes=minutes)
        ))
    return code


def create_login_pin(email: str, minutes: int) -> str:
    """A fresh 6-digit code for this email, valid for `minutes`. The newest PINS_KEPT codes stay valid together."""
    email = normalize_email(email)
    with engine().begin() as conn:
        conn.execute(delete(signin_pins).where(signin_pins.c.expires_at < _now()))  # tidy up
        while True:
            pin = f"{secrets.randbelow(10 ** 6):06d}"
            h = _hash(f"{email}:{pin}")
            if not conn.execute(select(signin_pins.c.pin_hash).where((signin_pins.c.email == email) & (signin_pins.c.pin_hash == h))).first():
                break
        conn.execute(insert(signin_pins).values(email=email, pin_hash=h, tries=0, expires_at=_now() + timedelta(minutes=minutes)))
        keep = [r[0] for r in conn.execute(select(signin_pins.c.pin_hash).where(signin_pins.c.email == email)
                                           .order_by(signin_pins.c.expires_at.desc()).limit(PINS_KEPT))]
        conn.execute(delete(signin_pins).where((signin_pins.c.email == email) & signin_pins.c.pin_hash.notin_(keep)))
    return pin


def pin_result(email: str, pin: str, max_tries: int) -> str:
    """"ok" once for a right unexpired code; otherwise "none" (no live code), "locked" (too many wrong tries) or "wrong".
    Every guess uses up one of `max_tries` before it is compared, so parallel guesses cannot get extra attempts."""
    email = normalize_email(email)
    with engine().begin() as conn:
        used = conn.execute(update(signin_pins).where(
            (signin_pins.c.email == email) & (signin_pins.c.expires_at >= _now()) & (signin_pins.c.tries < max_tries)
        ).values(tries=signin_pins.c.tries + 1)).rowcount
        if used == 0:
            locked = conn.execute(delete(signin_pins).where((signin_pins.c.email == email) & (signin_pins.c.tries >= max_tries))).rowcount
            return "locked" if locked else "none"
        right = conn.execute(delete(signin_pins).where((signin_pins.c.email == email) & (signin_pins.c.pin_hash == _hash(f"{email}:{pin}")))).rowcount
        return "ok" if right >= 1 else "wrong"


def check_login_pin(email: str, pin: str, max_tries: int) -> bool:
    return pin_result(email, pin, max_tries) == "ok"


def consume_login_code(code: str) -> Optional[str]:
    """Use up a sign-in link: the email it belongs to the first time, None after that or once expired."""
    email = email_for_login_code(code)
    if not email:
        return None
    with engine().begin() as conn:
        gone = conn.execute(delete(login_codes).where(login_codes.c.code_hash == _hash(code))).rowcount
    return email if gone == 1 else None


def clear_login_credentials(email: str) -> None:
    """After someone signs in, neither the other way in (link or code) for that email works any more."""
    email = normalize_email(email)
    with engine().begin() as conn:
        conn.execute(delete(signin_pins).where(signin_pins.c.email == email))
        conn.execute(delete(login_codes).where(login_codes.c.email == email))


def email_for_login_code(code: str) -> Optional[str]:
    """The email a valid, unexpired sign-in code belongs to, else None."""
    with _auto() as conn:
        row = conn.execute(
            select(login_codes.c.email, login_codes.c.expires_at).where(login_codes.c.code_hash == _hash(code))
        ).first()
    if not row or row[1] < _now():
        return None
    return row[0]


# ---------- buckets ----------

def count_buckets(user_id: int) -> int:
    with _auto() as conn:
        return conn.execute(select(func.count()).select_from(buckets).where(buckets.c.user_id == user_id)).scalar()


def create_bucket(user_id: int, name: str, limit: Optional[int] = None) -> Optional[int]:
    """The new bucket's id, or None if the user is already at `limit` buckets. The limit check is part of the INSERT
    itself (one atomic statement), and the user's row is locked first on Postgres, so simultaneous creates can't overshoot."""
    cap = limit if limit is not None else 10 ** 9
    with engine().begin() as conn:
        conn.execute(select(users.c.id).where(users.c.id == user_id).with_for_update())
        count = select(func.count()).select_from(buckets).where(buckets.c.user_id == user_id).scalar_subquery()
        stmt = (insert(buckets).from_select(["user_id", "name", "created_at"],
                                            select(literal(user_id, Integer), literal(name, String), literal(_now(), DateTime)).where(count < cap))
                .returning(buckets.c.id))
        row = conn.execute(stmt).first()
    return row[0] if row else None


def list_buckets(user_id: int) -> List[dict]:
    with _auto() as conn:
        rows = conn.execute(select(buckets).where(buckets.c.user_id == user_id).order_by(buckets.c.created_at, buckets.c.id)).mappings().all()
    return [dict(r) for r in rows]


def get_bucket(user_id: int, bucket_id: int) -> Optional[dict]:
    """The bucket, but only if it belongs to this user (anyone else's looks like it doesn't exist)."""
    if not 0 < bucket_id < 2**31:  # a made-up huge id in the URL must read as "not found", not crash the database driver
        return None
    with _auto() as conn:
        row = conn.execute(select(buckets).where((buckets.c.id == bucket_id) & (buckets.c.user_id == user_id))).mappings().first()
    return dict(row) if row else None


def set_also_watch(bucket_id: int, on: bool) -> None:
    with _auto() as conn:
        conn.execute(update(buckets).where(buckets.c.id == bucket_id).values(also_watch=on))


def watch_missing(user_id: int, symbols, threshold_for, limit: int) -> Dict[str, list]:
    """Put each of `symbols` the person does not already watch on their watchlist at `threshold_for(symbol)`, up to `limit`
    stocks in all. Stocks already watched keep their own alert level. Returns {"added": [...], "full": [...]}."""
    forget_cache("followed")
    out = {"added": [], "full": []}
    with engine().begin() as conn:
        conn.execute(select(users.c.id).where(users.c.id == user_id).with_for_update())
        have = {r[0] for r in conn.execute(select(subscriptions.c.symbol).where(subscriptions.c.user_id == user_id))}
        for s in dict.fromkeys(symbols):
            if s in have:
                continue
            if len(have) >= limit:
                out["full"].append(s)
                continue
            conn.execute(insert(subscriptions), [{"user_id": user_id, "symbol": s, "threshold_pct": threshold_for(s)}])
            have.add(s)
            out["added"].append(s)
        if out["added"]:
            conn.execute(update(users).where(users.c.id == user_id).values(active=True))
    return out


def set_share(bucket_id: int, token: Optional[str], perf: bool) -> None:
    with _auto() as conn:
        conn.execute(update(buckets).where(buckets.c.id == bucket_id).values(share_token=token, share_perf=perf))


def set_perf_share(user_id: int, token: Optional[str]) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(perf_share_token=token))


def get_perf_share_user(token: str) -> Optional[dict]:
    """The person sharing their performance under this link. Only people currently sharing have a token."""
    if not token or len(token) > 32:
        return None
    with _auto() as conn:
        row = conn.execute(select(users).where((users.c.perf_share_token == token) & users.c.active)).mappings().first()
    return dict(row) if row else None


def get_shared_bucket(token: str) -> Optional[dict]:
    """A bucket by its share link. Only buckets whose owner is currently sharing have a token."""
    if not token or len(token) > 32:
        return None
    with _auto() as conn:
        row = conn.execute(select(buckets).where(buckets.c.share_token == token)).mappings().first()
    return dict(row) if row else None


def rename_bucket(bucket_id: int, name: str) -> None:
    with _auto() as conn:
        conn.execute(update(buckets).where(buckets.c.id == bucket_id).values(name=name))


def delete_bucket(bucket_id: int) -> None:
    forget_cache("followed")
    with engine().begin() as conn:
        conn.execute(delete(bucket_items).where(bucket_items.c.bucket_id == bucket_id))
        conn.execute(delete(bucket_funds).where(bucket_funds.c.bucket_id == bucket_id))
        conn.execute(delete(buckets).where(buckets.c.id == bucket_id))


def bucket_items_for(bucket_ids: List[int]) -> Dict[int, List[dict]]:
    out: Dict[int, List[dict]] = {i: [] for i in bucket_ids}
    if not bucket_ids:
        return out
    with _auto() as conn:
        rows = conn.execute(select(bucket_items).where(bucket_items.c.bucket_id.in_(bucket_ids))
                            .order_by(bucket_items.c.added_at, bucket_items.c.symbol)).mappings().all()
    for r in rows:
        out[r["bucket_id"]].append(dict(r))
    return out


def add_bucket_items(bucket_id: int, items, limit: Optional[int] = None) -> Dict[str, str]:
    """Add several stocks in ONE transaction. `items` is [(symbol, added_price)]. Returns {symbol: "added" | "exists" |
    "full"}. Each limit and duplicate check is part of its INSERT statement, and the bucket row is locked first on
    Postgres, so simultaneous requests can't overshoot the limit or double up."""
    forget_cache("followed")
    cap = limit if limit is not None else 10 ** 9
    mine = bucket_items.c.bucket_id == bucket_id
    out: Dict[str, str] = {}
    with engine().begin() as conn:
        conn.execute(select(buckets.c.id).where(buckets.c.id == bucket_id).with_for_update())
        for symbol, added_price in items:
            if symbol in out:
                continue
            count = select(func.count()).select_from(bucket_items).where(mine).scalar_subquery()
            dup = exists().where(mine & (bucket_items.c.symbol == symbol))
            stmt = insert(bucket_items).from_select(
                ["bucket_id", "symbol", "added_price", "added_at"],
                select(literal(bucket_id, Integer), literal(symbol, String), literal(added_price, Float), literal(_now(), DateTime))
                .where((count < cap) & ~dup))
            try:
                done = conn.execute(stmt).rowcount == 1
            except IntegrityError:  # lost a race on the primary key: someone else added it a moment ago
                out[symbol] = "exists"
                continue
            if done:
                out[symbol] = "added"
            else:
                out[symbol] = "exists" if conn.execute(select(bucket_items.c.symbol).where(mine & (bucket_items.c.symbol == symbol))).first() else "full"
    return out


def add_bucket_item(bucket_id: int, symbol: str, added_price: Optional[float], limit: Optional[int] = None) -> str:
    """One stock: "added", "exists" or "full" (see add_bucket_items)."""
    return add_bucket_items(bucket_id, [(symbol, added_price)], limit)[symbol]


def remove_bucket_item(bucket_id: int, symbol: str) -> None:
    forget_cache("followed")
    with _auto() as conn:
        conn.execute(delete(bucket_items).where((bucket_items.c.bucket_id == bucket_id) & (bucket_items.c.symbol == symbol)))


def quotes_for(symbols) -> Dict[str, dict]:
    symbols = list(symbols)
    if not symbols:
        return {}
    with _auto() as conn:
        rows = conn.execute(select(quotes_cache).where(quotes_cache.c.symbol.in_(symbols))).mappings().all()
    return {r["symbol"]: dict(r) for r in rows}


def quotes_all() -> Dict[str, dict]:
    """Every saved latest price (a few hundred to a few thousand rows: only stocks somebody follows have one)."""
    with _auto() as conn:
        rows = conn.execute(select(quotes_cache)).mappings().all()
    return {r["symbol"]: dict(r) for r in rows}


def save_quotes(quotes) -> None:
    """Remember the latest price per symbol: one read, then one bulk insert and one bulk update, however many
    symbols there are. `quotes` are objects with symbol, price, prev_close, session."""
    rows = {q.symbol: dict(symbol=q.symbol, price=q.price, prev_close=q.prev_close, session=q.session, updated_at=_now())
            for q in quotes}
    if not rows:
        return
    with engine().begin() as conn:
        have = set()
        names = list(rows)
        for i in range(0, len(names), 500):  # keep each IN list modest
            have.update(r[0] for r in conn.execute(select(quotes_cache.c.symbol).where(quotes_cache.c.symbol.in_(names[i:i + 500]))))
        new = [r for k, r in rows.items() if k not in have]
        old = [{"b_symbol": k, **{c: v for c, v in r.items() if c != "symbol"}} for k, r in rows.items() if k in have]
        if new:
            conn.execute(insert(quotes_cache), new)
        if old:
            conn.execute(update(quotes_cache).where(quotes_cache.c.symbol == bindparam("b_symbol")), old)


def perf_for(symbols) -> Dict[str, dict]:
    symbols = list(symbols)
    if not symbols:
        return {}
    with _auto() as conn:
        rows = conn.execute(select(perf_cache).where(perf_cache.c.symbol.in_(symbols))).mappings().all()
    return {r["symbol"]: dict(r) for r in rows}


def _followed_by(user_id: int):
    """A subquery of every symbol on this person's watchlist or in their buckets, so one statement can use it without a first lookup."""
    return (select(subscriptions.c.symbol).where(subscriptions.c.user_id == user_id)
            .union(select(bucket_items.c.symbol).join(buckets, buckets.c.id == bucket_items.c.bucket_id).where(buckets.c.user_id == user_id)))


def perf_for_followed(user_id: int) -> Dict[str, dict]:
    """perf_for for everything this person follows, in one statement. The rows carry a year of prices each, so a person's set is kept for 45 seconds in
    this process (cleared when prices or their lists are written here) rather than fetched again by every page they open."""
    def read():
        with _auto() as conn:
            rows = conn.execute(select(perf_cache).where(perf_cache.c.symbol.in_(_followed_by(user_id).scalar_subquery()))).mappings().all()
        return {r["symbol"]: dict(r) for r in rows}
    return dict(cached(f"followed:{user_id}", 45, read))


def perf_for_bucket(bucket_id: int) -> Dict[str, dict]:
    """perf_for the stocks in one bucket, in one statement (so a page can ask for it at the same time as the bucket itself)."""
    with _auto() as conn:
        syms = select(bucket_items.c.symbol).where(bucket_items.c.bucket_id == bucket_id).scalar_subquery()
        rows = conn.execute(select(perf_cache).where(perf_cache.c.symbol.in_(syms))).mappings().all()
    return {r["symbol"]: dict(r) for r in rows}


def perf_stale_in(perf: Dict[str, dict], symbols, max_age_hours: int = 20) -> list:
    """perf_stale worked out from rows already loaded: the symbols with no figures, or figures older than `max_age_hours`."""
    fresh_after = _now() - timedelta(hours=max_age_hours)
    out = []
    for s in symbols:
        r = perf.get(s)
        if not r or r["updated_at"] < fresh_after or (r.get("series") is None and r.get("last_date") is not None):
            out.append(s)
    return out


def all_caps() -> Dict[str, float]:
    """{symbol: market value in US dollars} for every stock whose size we know. A few thousand small rows, changed only by the nightly run, so
    each web process keeps them for ten minutes instead of fetching them (half a second) on every page."""
    def read():
        with _auto() as conn:
            return {r[0]: r[1] for r in conn.execute(select(caps.c.symbol, caps.c.cap_usd))}
    return dict(cached("caps", 600, read))


def caps_missing(symbols, max_age_days: int) -> list:
    """Which of `symbols` have no size saved, or one older than `max_age_days`."""
    symbols = sorted(set(symbols))
    if not symbols:
        return []
    fresh_after = _now() - timedelta(days=max_age_days)
    fresh = set()
    with _auto() as conn:
        for i in range(0, len(symbols), 400):                                              # chunks: older SQLite allows few parameters per statement
            fresh |= {r[0] for r in conn.execute(select(caps.c.symbol).where(caps.c.symbol.in_(symbols[i:i + 400]) & (caps.c.updated_at >= fresh_after)))}
    return [s for s in symbols if s not in fresh]


def save_caps(found: Dict[str, float]) -> None:
    """Remember sizes: replaces any older figure for the same symbols, in one transaction."""
    forget_cache("caps")
    if not found:
        return
    now = _now()
    with engine().begin() as conn:
        names = list(found)
        for i in range(0, len(names), 400):
            conn.execute(delete(caps).where(caps.c.symbol.in_(names[i:i + 400])))
        conn.execute(caps.insert(), [dict(symbol=s, cap_usd=float(c), updated_at=now) for s, c in found.items()])


def save_screen(rows: List[dict]) -> int:
    """Replace the whole screen table with `rows`, in one transaction (a failed night leaves yesterday's numbers in place)."""
    if not rows:
        return 0
    with engine().begin() as conn:
        conn.execute(delete(screen))
        now = _now()
        for i in range(0, len(rows), 500):
            conn.execute(screen.insert(), [{**r, "saved_at": now} for r in rows[i:i + 500]])
    return len(rows)


def funds_save(rows: List[dict]) -> int:
    """Replace each given fund's row (insert if new). Rows: code, name, amc, category, plan, isin, nav, nav_date, series."""
    if not rows:
        return 0
    now = _now()
    with engine().begin() as conn:
        for i in range(0, len(rows), 400):
            chunk = rows[i:i + 400]
            conn.execute(delete(funds_t).where(funds_t.c.code.in_([r["code"] for r in chunk])))
            conn.execute(funds_t.insert(), [{**r, "updated_at": now} for r in chunk])
    return len(rows)


def sip_plan_save(user_id: int, qs: str, title: str, summary: str, plan_id: Optional[int] = None) -> int:
    """Record a plan and return its id. With `plan_id` (a plan this person already saved in this visit) it is updated in place; a plan identical to their newest
    is only touched; otherwise a new row is added and the oldest beyond SIP_PLANS_KEPT are dropped."""
    now = _now()
    with engine().begin() as conn:
        if plan_id:
            hit = conn.execute(update(sip_plans).where((sip_plans.c.id == plan_id) & (sip_plans.c.user_id == user_id)).values(qs=qs, title=title, summary=summary, updated_at=now))
            if hit.rowcount:
                return plan_id
        newest = conn.execute(select(sip_plans.c.id, sip_plans.c.qs).where(sip_plans.c.user_id == user_id).order_by(sip_plans.c.updated_at.desc(), sip_plans.c.id.desc()).limit(1)).first()
        if newest and newest[1] == qs:
            conn.execute(update(sip_plans).where(sip_plans.c.id == newest[0]).values(updated_at=now))
            return newest[0]
        new_id = conn.execute(insert(sip_plans).values(user_id=user_id, qs=qs, title=title, summary=summary, created_at=now, updated_at=now)).inserted_primary_key[0]
        old = [r[0] for r in conn.execute(select(sip_plans.c.id).where(sip_plans.c.user_id == user_id).order_by(sip_plans.c.updated_at.desc(), sip_plans.c.id.desc()).offset(SIP_PLANS_KEPT))]
        if old:
            conn.execute(delete(sip_plans).where(sip_plans.c.id.in_(old)))
        return new_id


def sip_plans_for(user_id: int) -> List[dict]:
    with _auto() as conn:
        rows = conn.execute(select(sip_plans).where(sip_plans.c.user_id == user_id).order_by(sip_plans.c.updated_at.desc(), sip_plans.c.id.desc()).limit(SIP_PLANS_KEPT)).mappings().all()
    return [dict(r) for r in rows]


def sip_plan_remove(user_id: int, plan_id: int) -> bool:
    with engine().begin() as conn:
        return bool(conn.execute(delete(sip_plans).where((sip_plans.c.id == plan_id) & (sip_plans.c.user_id == user_id))).rowcount)


def sector_notes_save(market: str, week: str, notes: Dict[str, list]) -> None:
    """Store a week's notes ({sector key: [points]}, an empty list meaning "looked, nothing usable"), replacing that week's, and tidy up old weeks."""
    now = _now()
    with engine().begin() as conn:
        conn.execute(delete(sector_notes).where(sector_notes.c.created_at < now - timedelta(days=40)))
        for key, points in notes.items():
            conn.execute(delete(sector_notes).where((sector_notes.c.market == market) & (sector_notes.c.sector == key) & (sector_notes.c.week == week)))
            conn.execute(insert(sector_notes).values(market=market, sector=key[:40], week=week, points=json.dumps(points, separators=(",", ":")), created_at=now))
    forget_cache("notes:newest")                                      # a write in this process is shown straight away (other processes see it within five minutes)


def sector_notes_have(market: str, week: str) -> bool:
    with _auto() as conn:
        return bool(conn.execute(select(func.count()).select_from(sector_notes).where((sector_notes.c.market == market) & (sector_notes.c.week == week))).scalar())


def sector_notes_latest(market: str) -> Dict[str, dict]:
    """{sector key: {"week", "points"}} from the newest week stored for the market (only sectors with at least one point)."""
    with _auto() as conn:
        week = conn.execute(select(func.max(sector_notes.c.week)).where(sector_notes.c.market == market)).scalar()
        if not week:
            return {}
        rows = conn.execute(select(sector_notes).where((sector_notes.c.market == market) & (sector_notes.c.week == week))).mappings().all()
    return {r["sector"]: {"week": r["week"], "points": json.loads(r["points"]), "updated": r["created_at"]} for r in rows if json.loads(r["points"])}


def sector_notes_days(market: str, limit: int = 30) -> List[dict]:
    """[{"week", "notes": {key: [points]}, "updated"}] for the newest `limit` weeks (or days) stored under a tag, newest first."""
    with _auto() as conn:
        weeks = [r[0] for r in conn.execute(select(sector_notes.c.week).where(sector_notes.c.market == market).distinct().order_by(sector_notes.c.week.desc()).limit(limit))]
        if not weeks:
            return []
        rows = conn.execute(select(sector_notes).where((sector_notes.c.market == market) & (sector_notes.c.week.in_(weeks)))).mappings().all()
    by: Dict[str, dict] = {w: {"week": w, "notes": {}, "updated": None} for w in weeks}
    for r in rows:
        by[r["week"]]["notes"][r["sector"]] = json.loads(r["points"])
        by[r["week"]]["updated"] = max(filter(None, [by[r["week"]]["updated"], r["created_at"]]))
    return [by[w] for w in weeks]


def sector_notes_newest(market: str) -> Optional[dict]:
    """{"week", "points"} for the newest stored row under a tag (one query, kept for five minutes in this process), or None. For a headline number on a tile."""
    def read():
        with _auto() as conn:
            r = conn.execute(select(sector_notes).where(sector_notes.c.market == market).order_by(sector_notes.c.week.desc()).limit(1)).mappings().first()
        return {"week": r["week"], "points": json.loads(r["points"])} if r else None
    return cached(f"notes:newest:{market}", 300, read)


def holdings_save(scheme: str, as_of: str, rows: List[dict], source: str, amc: str, keep: int = 2) -> None:
    """Store one scheme's holdings for a month (replacing that month's), and drop all but its newest `keep` months."""
    with engine().begin() as conn:
        conn.execute(delete(fund_holdings).where((fund_holdings.c.scheme == scheme) & (fund_holdings.c.as_of == as_of)))
        conn.execute(insert(fund_holdings).values(scheme=scheme, as_of=as_of, rows=json.dumps(rows, separators=(",", ":")), source=source[:300], amc=amc[:60]))
        old = [r[0] for r in conn.execute(select(fund_holdings.c.as_of).where(fund_holdings.c.scheme == scheme).order_by(fund_holdings.c.as_of.desc()).offset(keep))]
        if old:
            conn.execute(delete(fund_holdings).where((fund_holdings.c.scheme == scheme) & (fund_holdings.c.as_of.in_(old))))


def holdings_get(scheme: str) -> List[dict]:
    """[{as_of, rows, source, amc}] for a scheme, newest month first (at most two)."""
    with _auto() as conn:
        got = conn.execute(select(fund_holdings).where(fund_holdings.c.scheme == scheme).order_by(fund_holdings.c.as_of.desc()).limit(2)).mappings().all()
    return [{**dict(r), "rows": json.loads(r["rows"])} for r in got]


def holdings_count() -> int:
    with _auto() as conn:
        return conn.execute(select(func.count(func.distinct(fund_holdings.c.scheme)))).scalar() or 0


def fund_fees_save(rows: List[dict]) -> int:
    """Replace the stored expense ratios for the given funds. Rows: code, ter_direct, ter_regular, as_of."""
    if not rows:
        return 0
    with engine().begin() as conn:
        for i in range(0, len(rows), 400):
            chunk = rows[i:i + 400]
            conn.execute(delete(fund_fees).where(fund_fees.c.code.in_([r["code"] for r in chunk])))
            conn.execute(fund_fees.insert(), chunk)
    return len(rows)


def fund_fees_count() -> int:
    with _auto() as conn:
        return conn.execute(select(func.count()).select_from(fund_fees)).scalar() or 0


def fund_fee_get(code: str) -> Optional[dict]:
    with _auto() as conn:
        row = conn.execute(select(fund_fees).where(fund_fees.c.code == code)).mappings().first()
    return dict(row) if row else None


def fund_subs_get(user_id: int) -> Dict[str, Optional[float]]:
    """{fund code: alert level or None} for the funds this person follows."""
    with _auto() as conn:
        return {c: t for c, t in conn.execute(select(fund_subs.c.code, fund_subs.c.threshold_pct).where(fund_subs.c.user_id == user_id))}


def fund_sub_set(user_id: int, code: str, pct: Optional[float]) -> None:
    with engine().begin() as conn:
        conn.execute(delete(fund_subs).where((fund_subs.c.user_id == user_id) & (fund_subs.c.code == code)))
        conn.execute(insert(fund_subs), [{"user_id": user_id, "code": code, "threshold_pct": pct}])


def fund_sub_remove(user_id: int, code: str) -> None:
    with engine().begin() as conn:
        conn.execute(delete(fund_subs).where((fund_subs.c.user_id == user_id) & (fund_subs.c.code == code)))


def fund_subs_view(user_id: int) -> List[dict]:
    """The followed funds with their latest NAV and packed history, in the order they were saved: one statement."""
    with _auto() as conn:
        rows = conn.execute(select(funds_t.c.code, funds_t.c.name, funds_t.c.amc, funds_t.c.category, funds_t.c.plan, funds_t.c.nav, funds_t.c.nav_date, funds_t.c.series, fund_subs.c.threshold_pct)
                            .select_from(fund_subs.join(funds_t, funds_t.c.code == fund_subs.c.code)).where(fund_subs.c.user_id == user_id)
                            .order_by(funds_t.c.name)).mappings().all()
    return [dict(r) for r in rows]


def fund_alert_candidates() -> List[dict]:
    """Every followed fund with an alert level, for active people: user_id, email, code, name, plan, nav, nav_date, series, threshold_pct."""
    with _auto() as conn:
        rows = conn.execute(select(users.c.id.label("user_id"), users.c.email, funds_t.c.code, funds_t.c.name, funds_t.c.plan, funds_t.c.nav, funds_t.c.nav_date,
                                   funds_t.c.series, fund_subs.c.threshold_pct)
                            .select_from(fund_subs.join(users, users.c.id == fund_subs.c.user_id).join(funds_t, funds_t.c.code == fund_subs.c.code))
                            .where(users.c.active.is_(True) & fund_subs.c.threshold_pct.isnot(None))).mappings().all()
    return [dict(r) for r in rows]


def fund_alerts_sent_for(user_ids) -> set:
    """{(user_id, code, nav_date)} already emailed to these people."""
    ids = list(user_ids)
    out = set()
    with _auto() as conn:
        for k in range(0, len(ids), 500):
            out |= {(u, c, d) for u, c, d in conn.execute(select(fund_alerts_sent.c.user_id, fund_alerts_sent.c.code, fund_alerts_sent.c.nav_date)
                                                           .where(fund_alerts_sent.c.user_id.in_(ids[k:k + 500])))}
    return out


def fund_alerts_record(user_id: int, items: List[dict]) -> None:
    now = _now()
    with engine().begin() as conn:
        for i in items:
            conn.execute(delete(fund_alerts_sent).where((fund_alerts_sent.c.user_id == user_id) & (fund_alerts_sent.c.code == i["code"]) & (fund_alerts_sent.c.nav_date == i["nav_date"])))
            conn.execute(insert(fund_alerts_sent), [{"user_id": user_id, "code": i["code"], "nav_date": i["nav_date"], "sent_at": now, "change_pct": i["change_pct"],
                                                     "nav": i["nav"], "prev_nav": i["prev_nav"], "threshold_pct": i["threshold"]}])


def bucket_funds_for(bucket_ids) -> Dict[int, List[dict]]:
    """{bucket_id: [fund rows]} with each fund's name, plan, latest NAV and packed history, and the NAV and time it was added at."""
    ids = list(bucket_ids)
    out: Dict[int, List[dict]] = {i: [] for i in ids}
    if not ids:
        return out
    with _auto() as conn:
        rows = conn.execute(select(bucket_funds.c.bucket_id, bucket_funds.c.code, bucket_funds.c.added_nav, bucket_funds.c.added_at, funds_t.c.name, funds_t.c.amc, funds_t.c.plan,
                                   funds_t.c.nav, funds_t.c.nav_date, funds_t.c.series)
                            .select_from(bucket_funds.join(funds_t, funds_t.c.code == bucket_funds.c.code)).where(bucket_funds.c.bucket_id.in_(ids))
                            .order_by(bucket_funds.c.added_at, funds_t.c.name)).mappings().all()
    for r in rows:
        out[r["bucket_id"]].append(dict(r))
    return out


def bucket_funds_for_user(user_id: int) -> Dict[int, List[dict]]:
    """bucket_funds_for for all of one person's buckets, without first asking which buckets they have."""
    with _auto() as conn:
        ids = [r[0] for r in conn.execute(select(buckets.c.id).where(buckets.c.user_id == user_id))]
    return bucket_funds_for(ids)


def add_bucket_fund(bucket_id: int, code: str) -> bool:
    """Put a fund in a bucket at its latest NAV. False if it is unknown or already there."""
    with engine().begin() as conn:
        f = conn.execute(select(funds_t.c.nav).where(funds_t.c.code == code)).first()
        if not f or conn.execute(select(bucket_funds.c.code).where((bucket_funds.c.bucket_id == bucket_id) & (bucket_funds.c.code == code))).first():
            return False
        conn.execute(insert(bucket_funds), [{"bucket_id": bucket_id, "code": code, "added_nav": f[0], "added_at": _now()}])
    return True


def remove_bucket_fund(bucket_id: int, code: str) -> None:
    with engine().begin() as conn:
        conn.execute(delete(bucket_funds).where((bucket_funds.c.bucket_id == bucket_id) & (bucket_funds.c.code == code)))


def funds_all() -> List[dict]:
    """Every stored fund with its packed history (about 3,600 rows: used by the rankings, which cache the result)."""
    with _auto() as conn:
        return [dict(r) for r in conn.execute(select(funds_t.c.code, funds_t.c.name, funds_t.c.amc, funds_t.c.category, funds_t.c.plan, funds_t.c.nav, funds_t.c.nav_date, funds_t.c.series, funds_t.c.updated_at)).mappings()]


def funds_signature() -> tuple:
    """(how many funds, when the newest was saved): changes whenever the nightly job saves, so a cache knows to reload."""
    with _auto() as conn:
        return tuple(conn.execute(select(func.count(), func.max(funds_t.c.updated_at)).select_from(funds_t)).one())


def funds_series() -> Dict[str, str]:
    """{code: packed series} for every stored fund (the job merges today's NAV into these)."""
    with _auto() as conn:
        return {r[0]: r[1] for r in conn.execute(select(funds_t.c.code, funds_t.c.series))}


def fund_get(code: str) -> Optional[dict]:
    with _auto() as conn:
        row = conn.execute(select(funds_t).where(funds_t.c.code == code)).mappings().first()
    return dict(row) if row else None


def fund_search(q: str, limit: int = 8, plan: str = "Direct") -> List[dict]:
    """Funds whose name contains every word of `q`, the chosen plan first, shortest names (the plainest matches) first."""
    words = [w for w in q.lower().split() if w][:5]
    if not words:
        return []
    cond = [funds_t.c.name.ilike("%" + w.replace("%", "").replace("_", "") + "%") for w in words]
    with _auto() as conn:
        rows = conn.execute(select(funds_t.c.code, funds_t.c.name, funds_t.c.amc, funds_t.c.category, funds_t.c.plan, funds_t.c.nav, funds_t.c.nav_date)
                            .where(and_(*cond)).order_by((funds_t.c.plan != plan), func.length(funds_t.c.name), funds_t.c.name).limit(limit)).mappings().all()
    return [dict(r) for r in rows]


def fund_count() -> int:
    with _auto() as conn:
        return conn.execute(select(func.count()).select_from(funds_t)).scalar() or 0


def screen_find(where: list, market: Optional[str], size_bounds: Optional[tuple], limit: int = 60) -> dict:
    """Stocks matching every condition in `where`, biggest companies first. `size_bounds` is (low, high) market value in US dollars (either may
    be None); only stocks whose size we know can match it. Returns {"rows": [...], "total": n, "as_of": newest date}."""
    j = screen.outerjoin(caps, caps.c.symbol == screen.c.symbol)
    conds = list(where)
    if market:
        conds.append(screen.c.market == market)
    if size_bounds:
        lo, hi = size_bounds
        conds.append(caps.c.cap_usd.isnot(None))
        if lo is not None:
            conds.append(caps.c.cap_usd >= lo)
        if hi is not None:
            conds.append(caps.c.cap_usd < hi)
    cond = and_(*conds) if conds else None
    with _auto() as conn:
        q = select(screen, caps.c.cap_usd).select_from(j)
        c = select(func.count()).select_from(j)
        if cond is not None:
            q, c = q.where(cond), c.where(cond)
        rows = [dict(r) for r in conn.execute(q.order_by(caps.c.cap_usd.is_(None), caps.c.cap_usd.desc(), screen.c.symbol).limit(limit)).mappings()]
        total = conn.execute(c).scalar() or 0
        as_of = conn.execute(select(func.max(screen.c.as_of))).scalar()
    return {"rows": rows, "total": total, "as_of": as_of}


def screen_signature() -> tuple:
    """(newest price date, rows with closes, newest save time): changes whenever the nightly run saves, so a cache can tell when to reload."""
    with _auto() as conn:
        return tuple(conn.execute(select(func.max(screen.c.as_of), func.count(screen.c.closes), func.max(screen.c.saved_at))).one())


def screen_all() -> List[dict]:
    """Every stock with its stored year of closes (packed) and its chart numbers: symbol, market, as_of, liq, closes, macd, signal, cross, rsi, d50, d200, from_high, from_low."""
    with _auto() as conn:
        return [dict(r) for r in conn.execute(select(screen.c.symbol, screen.c.market, screen.c.as_of, screen.c.liq, screen.c.closes, screen.c.macd, screen.c.signal,
                                                     screen.c.cross, screen.c.rsi, screen.c.d50, screen.c.d200, screen.c.from_high, screen.c.from_low)
                                              .where(screen.c.closes.isnot(None))).mappings()]


def bucket_symbols(user_id: int) -> set:
    """Every symbol in any of this person's buckets."""
    with _auto() as conn:
        return {r[0] for r in conn.execute(select(bucket_items.c.symbol).join(buckets, buckets.c.id == bucket_items.c.bucket_id).where(buckets.c.user_id == user_id))}


def screen_counts() -> tuple:
    """(stocks in the screen, how many of them have a known company size)."""
    with _auto() as conn:
        total = conn.execute(select(func.count()).select_from(screen)).scalar() or 0
        sized = conn.execute(select(func.count()).select_from(screen.join(caps, caps.c.symbol == screen.c.symbol))).scalar() or 0
    return total, sized


def facts_light() -> Dict[str, dict]:
    """{symbol: {sector, industry, beta, avg_volume, next_earnings}} for every stock whose details are stored: what cards use."""
    with _auto() as conn:
        rows = conn.execute(select(facts.c.symbol, facts.c.sector, facts.c.industry, facts.c.beta, facts.c.avg_volume, facts.c.next_earnings)
                            .where(facts.c.updated_at.is_not(None))).mappings().all()
    return {r["symbol"]: dict(r) for r in rows}




def facts_todo(symbols, max_age_days: int, limit: int) -> list:
    """Which stocks to gather details for in this run, at most `limit`: those of `symbols` (in the order given) that have no details or details
    older than `max_age_days`."""
    symbols = list(dict.fromkeys(symbols))
    fresh_after = _now() - timedelta(days=max_age_days)
    with _auto() as conn:
        fresh = set()
        for i in range(0, len(symbols), 400):
            fresh |= {r[0] for r in conn.execute(select(facts.c.symbol).where(facts.c.symbol.in_(symbols[i:i + 400]) & (facts.c.updated_at >= fresh_after)))}
    return [s for s in symbols if s not in fresh][:limit]


def facts_numbers(symbols) -> Dict[str, bool]:
    """{symbol: whether its stored details include at least a PE, a P/B or an ROE}: a stored row can be empty when Yahoo knew almost nothing."""
    symbols = list(symbols)
    out: Dict[str, bool] = {}
    with _auto() as conn:
        for i in range(0, len(symbols), 400):
            for sym, raw in conn.execute(select(facts.c.symbol, facts.c.data).where(facts.c.symbol.in_(symbols[i:i + 400]))):
                try:
                    d = json.loads(raw or "{}")
                except ValueError:
                    d = {}
                v, h = d.get("valuation") or {}, d.get("health") or {}
                out[sym] = any(x is not None for x in (v.get("pe"), v.get("pb"), h.get("roe")))
    return out


def facts_full(symbols) -> Dict[str, dict]:
    """{symbol: the stored details (profile, valuation, health, ...) plus "_updated_at"} for the stocks that have them. Read only."""
    symbols = list(dict.fromkeys(symbols))
    out: Dict[str, dict] = {}
    with _auto() as conn:
        for i in range(0, len(symbols), 400):
            for sym, raw, upd in conn.execute(select(facts.c.symbol, facts.c.data, facts.c.updated_at).where(facts.c.symbol.in_(symbols[i:i + 400]))):
                try:
                    d = json.loads(raw or "{}")
                except ValueError:
                    continue
                if isinstance(d, dict) and d:
                    d["_updated_at"] = upd
                    out[sym] = d
    return out


def facts_save(found: Dict[str, dict]) -> None:
    """Store gathered details (replacing older ones for the same stocks), splitting out the few columns that cards read."""
    if not found:
        return
    now = _now()
    rows = []
    for sym, d in found.items():
        p, r = d.get("profile") or {}, d.get("risk") or {}
        rows.append(dict(symbol=sym, sector=(p.get("sector") or None) and p["sector"][:60], industry=(p.get("industry") or None) and p["industry"][:90],
                         beta=r.get("beta"), avg_volume=r.get("avg_volume"), next_earnings=(d.get("earnings") or {}).get("next"),
                         data=json.dumps(d), updated_at=now))
    with engine().begin() as conn:
        names = list(found)
        for i in range(0, len(names), 400):
            conn.execute(delete(facts).where(facts.c.symbol.in_(names[i:i + 400])))
        conn.execute(facts.insert(), rows)


def perf_stale(symbols, max_age_hours: int = 20) -> list:
    """Which of `symbols` have no figures yet, or figures older than `max_age_hours`."""
    symbols = list(symbols)
    if not symbols:
        return []
    fresh_after = _now() - timedelta(hours=max_age_hours)
    with _auto() as conn:
        # Figures saved before charts and signals existed (a price but no series) are refreshed at once; a symbol
        # with no usable history (no price either) is trusted for the day so it isn't retried every hour.
        fresh = {r[0] for r in conn.execute(select(perf_cache.c.symbol).where(
            perf_cache.c.symbol.in_(symbols) & (perf_cache.c.updated_at >= fresh_after)
            & (perf_cache.c.series.isnot(None) | perf_cache.c.last_date.is_(None))))}
    return [s for s in symbols if s not in fresh]


def save_perf(rows: Dict[str, Optional[dict]]) -> None:
    """Replace the figures for each symbol. A symbol with no usable history is stored empty, so it isn't retried every
    hour. One delete and one bulk insert."""
    forget_cache("followed")
    if not rows:
        return
    keys = ("last_date", "last_price", "r1w", "r1m", "r3m", "r1y", "from_high", "series", "signals")
    now = _now()
    batch = [{"symbol": s, "updated_at": now, **{k: (m or {}).get(k) for k in keys}} for s, m in rows.items()]
    with engine().begin() as conn:
        conn.execute(delete(perf_cache).where(perf_cache.c.symbol.in_(list(rows))))
        conn.execute(insert(perf_cache), batch)


# ---------- daily briefs ----------

RUN_MARK = "_run"


def save_brief(symbol: str, day: str, worthy: bool, material: int, headline: Optional[str], body: Optional[dict]) -> None:
    forget_cache("briefs")
    with engine().begin() as conn:
        conn.execute(delete(briefs).where(briefs.c.created_at < _now() - timedelta(days=30)))   # tidy up
        conn.execute(delete(briefs).where((briefs.c.symbol == symbol) & (briefs.c.day == day)))
        conn.execute(insert(briefs).values(symbol=symbol, day=day, worthy=worthy, material=material, headline=headline,
                                           body=json.dumps(body, separators=(",", ":")) if body else None, created_at=_now()))


def _brief_row(r) -> dict:
    d = dict(r)
    d["body"] = json.loads(d["body"]) if d.get("body") else {}
    return d


def get_brief(symbol: str, day: str) -> Optional[dict]:
    with _auto() as conn:
        row = conn.execute(select(briefs).where((briefs.c.symbol == symbol) & (briefs.c.day == day))).mappings().first()
    return _brief_row(row) if row else None


def worthy_briefs(symbols, since_day: str) -> Dict[str, dict]:
    """The newest worthy brief (on or after `since_day`) for each of `symbols`."""
    symbols = list(symbols)
    if not symbols:
        return {}
    with _auto() as conn:
        rows = conn.execute(select(briefs).where(briefs.c.symbol.in_(symbols) & briefs.c.worthy & (briefs.c.day >= since_day))
                            .order_by(briefs.c.day)).mappings().all()
    return {r["symbol"]: _brief_row(r) for r in rows}      # later days overwrite earlier ones


def briefs_recent(symbols, since_day: str) -> Dict[str, dict]:
    """The newest saved answer (notable or not) on or after `since_day` for each of `symbols`."""
    symbols = list(symbols)
    if not symbols:
        return {}
    out: Dict[str, dict] = {}
    with _auto() as conn:
        for k in range(0, len(symbols), 500):
            rows = conn.execute(select(briefs).where(briefs.c.symbol.in_(symbols[k:k + 500]) & (briefs.c.day >= since_day))
                                .order_by(briefs.c.day)).mappings().all()
            out.update({r["symbol"]: _brief_row(r) for r in rows})        # later days overwrite earlier ones
    return out


def recent_brief(symbol: str, since_day: str) -> Optional[dict]:
    return briefs_recent([symbol], since_day).get(symbol)


def briefs_map(symbols, day: str) -> Dict[str, dict]:
    """Every saved answer (notable or not) for `symbols` on `day`: {symbol: brief}."""
    symbols = list(symbols)
    if not symbols:
        return {}
    out: Dict[str, dict] = {}
    with _auto() as conn:
        for k in range(0, len(symbols), 500):
            rows = conn.execute(select(briefs).where(briefs.c.symbol.in_(symbols[k:k + 500]) & (briefs.c.day == day))).mappings().all()
            out.update({r["symbol"]: _brief_row(r) for r in rows})
    return out


def briefs_on(symbols, day: str) -> List[dict]:
    """Which of `symbols` were researched on `day` (worthy or not): [{symbol, worthy}]."""
    symbols = list(symbols)
    if not symbols:
        return []
    with _auto() as conn:
        rows = conn.execute(select(briefs.c.symbol, briefs.c.worthy).where(briefs.c.symbol.in_(symbols) & (briefs.c.day == day))).all()
    return [{"symbol": r[0], "worthy": bool(r[1])} for r in rows]


def brief_run_done(day: str) -> bool:
    return get_brief(RUN_MARK, day) is not None


# ---------- the weekly scan ----------

def save_movers(day: str, results: List[dict]) -> None:
    """Replace this scan day's results; scans older than eight weeks are dropped."""
    keep = ("symbol", "kind", "tier", "w1", "w2", "w3", "move", "dd52", "score", "price", "extended", "severe")
    old = (datetime.fromisoformat(day) - timedelta(weeks=8)).date().isoformat()
    with engine().begin() as conn:
        conn.execute(delete(movers).where(movers.c.day < old))
        conn.execute(delete(movers).where(movers.c.day == day))
        for k in range(0, len(results), 500):
            conn.execute(insert(movers), [{**{c: r[c] for c in keep}, "day": day, "span": r.get("span", "weeks"), "as_of": r.get("as_of"), "woke_on": r.get("woke_on"),
                                           "spark": json.dumps(r["spark"]) if r.get("spark") else None} for r in results[k:k + 500]])


def _mover(r) -> dict:
    d = dict(r)
    try:
        d["spark"] = json.loads(d.get("spark") or "[]")
    except ValueError:
        d["spark"] = []
    return d


def latest_movers_day() -> Optional[str]:
    with _auto() as conn:
        return conn.execute(select(func.max(movers.c.day))).scalar()


def movers_on(day: str, span: Optional[str] = None) -> List[dict]:
    q = select(movers).where(movers.c.day == day)
    if span:
        q = q.where(movers.c.span == span)
    with _auto() as conn:
        rows = conn.execute(q.order_by(movers.c.score.desc())).mappings().all()
    return [_mover(r) for r in rows]


def mover_for(symbol: str, day: str, span: str = "weeks") -> Optional[dict]:
    with _auto() as conn:
        r = conn.execute(select(movers).where((movers.c.symbol == symbol) & (movers.c.day == day) & (movers.c.span == span))).mappings().first()
    return _mover(r) if r else None


def movers_latest(span: str, user_id: int) -> List[dict]:
    """The newest day's list for `span`, plus (when that is the months list) this person's own stocks from the weeks list, in one statement."""
    newest = select(func.max(movers.c.day)).scalar_subquery()
    q = select(movers).where(movers.c.day == newest)
    if span == "weeks":
        q = q.where(movers.c.span == "weeks")
    else:
        q = q.where((movers.c.span == span) | ((movers.c.span == "weeks") & movers.c.symbol.in_(_followed_by(user_id).scalar_subquery())))
    with _auto() as conn:
        rows = conn.execute(q.order_by(movers.c.score.desc())).mappings().all()
    return [_mover(r) for r in rows]


def briefs_since(since_day: str) -> List[dict]:
    """Every saved brief (notable or not) from `since_day` on, oldest first. A few hundred rows at most, and the same for everyone, so each web
    process keeps them for two minutes."""
    def read():
        with _auto() as conn:
            rows = conn.execute(select(briefs).where((briefs.c.day >= since_day) & (briefs.c.symbol != "_run")).order_by(briefs.c.day)).mappings().all()
        return [_brief_row(r) for r in rows]
    return list(cached(f"briefs:{since_day}", 120, read))


def bucket_items_for_user(user_id: int) -> Dict[int, List[dict]]:
    """bucket_items_for for all of one person's buckets, without first asking which buckets they have."""
    with _auto() as conn:
        rows = conn.execute(select(bucket_items).join(buckets, buckets.c.id == bucket_items.c.bucket_id).where(buckets.c.user_id == user_id)
                            .order_by(bucket_items.c.added_at, bucket_items.c.symbol)).mappings().all()
    out: Dict[int, List[dict]] = {}
    for r in rows:
        out.setdefault(r["bucket_id"], []).append(dict(r))
    return out


def quotes_for_buckets(user_id: int, bucket_id: Optional[int] = None) -> Dict[str, dict]:
    """The latest prices for every stock in one person's buckets (or in one bucket), without first listing the stocks."""
    sym = select(bucket_items.c.symbol).join(buckets, buckets.c.id == bucket_items.c.bucket_id).where(buckets.c.user_id == user_id)
    if bucket_id is not None:
        sym = sym.where(bucket_items.c.bucket_id == bucket_id)
    with _auto() as conn:
        rows = conn.execute(select(quotes_cache).where(quotes_cache.c.symbol.in_(sym.scalar_subquery()))).mappings().all()
    return {r["symbol"]: dict(r) for r in rows}



def movers_among(symbols, day: str, span: str = "weeks") -> Dict[str, dict]:
    symbols = list(symbols)
    if not symbols:
        return {}
    with _auto() as conn:
        rows = conn.execute(select(movers).where(movers.c.symbol.in_(symbols) & (movers.c.day == day) & (movers.c.span == span))).mappings().all()
    return {r["symbol"]: _mover(r) for r in rows}


def followed_symbols(user_id: Optional[int] = None) -> set:
    """Symbols on a watchlist or in a bucket: one person's, or everyone's when no user is given."""
    with _auto() as conn:
        a = select(subscriptions.c.symbol).join(users, users.c.id == subscriptions.c.user_id).where(users.c.active.is_(True))
        b = select(bucket_items.c.symbol).join(buckets, buckets.c.id == bucket_items.c.bucket_id).join(users, users.c.id == buckets.c.user_id).where(users.c.active.is_(True))
        if user_id is not None:
            a, b = a.where(subscriptions.c.user_id == user_id), b.where(buckets.c.user_id == user_id)
            return {r[0] for r in conn.execute(select(subscriptions.c.symbol).where(subscriptions.c.user_id == user_id)
                                               .union(select(bucket_items.c.symbol).join(buckets, buckets.c.id == bucket_items.c.bucket_id)
                                                      .where(buckets.c.user_id == user_id)))}
        return {r[0] for r in conn.execute(a)} | {r[0] for r in conn.execute(b)}


def users_for_movers_email(day: str) -> List[dict]:
    """Active people who opted in to brief emails and haven't had this week's."""
    with _auto() as conn:
        rows = conn.execute(select(users.c.id, users.c.email).where(
            users.c.active.is_(True) & users.c.brief_email & (func.coalesce(users.c.movers_sent_on, "") != day))).all()
    return [{"user_id": r[0], "email": r[1]} for r in rows]


def mark_movers_sent(user_id: int, day: str) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(movers_sent_on=day))


def users_for_brief_email(day: str) -> List[dict]:
    """Active people who opted in to the daily brief email and haven't had today's."""
    with _auto() as conn:
        rows = conn.execute(select(users.c.id, users.c.email).where(
            users.c.active.is_(True) & users.c.brief_email & (func.coalesce(users.c.brief_sent_on, "") != day))).all()
    return [{"user_id": r[0], "email": r[1]} for r in rows]


def mark_brief_sent(user_id: int, day: str) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(brief_sent_on=day))


def users_for_digest(day: str) -> List[dict]:
    """Active people who have not turned the daily market email off and have not had today's."""
    with _auto() as conn:
        rows = conn.execute(select(users.c.id, users.c.email).where(
            users.c.active.is_(True) & users.c.digest_email & (func.coalesce(users.c.digest_sent_on, "") != day)).order_by(users.c.id)).all()
    return [{"user_id": r[0], "email": r[1]} for r in rows]


def mark_digest_sent(user_id: int, day: str) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(digest_sent_on=day))


def users_for_wake(last_day: str) -> List[dict]:
    """Active people who opted in to the waking-up email and have not yet had the wake-ups of trading day `last_day` (or a later one)."""
    with _auto() as conn:
        rows = conn.execute(select(users.c.id, users.c.email).where(
            users.c.active.is_(True) & users.c.wake_email & (func.coalesce(users.c.wake_sent_on, "") < last_day)).order_by(users.c.id)).all()
    return [{"user_id": r[0], "email": r[1]} for r in rows]


def mark_wake_sent(user_id: int, day: str) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(wake_sent_on=day))


def set_wake_email(user_id: int, on: bool) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(wake_email=on))


def set_digest_email(user_id: int, on: bool) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(digest_email=on))


def set_brief_email(user_id: int, on: bool) -> None:
    with _auto() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(brief_email=on))


def prune_quotes(days: int = 30) -> int:
    """Forget prices for symbols nothing has refreshed in `days` days (stocks nobody follows any more)."""
    with _auto() as conn:
        return conn.execute(delete(quotes_cache).where(quotes_cache.c.updated_at < _now() - timedelta(days=days))).rowcount


def bucket_symbol_sets() -> tuple:
    """(every symbol in any bucket, the symbols that still lack a starting price): two small DISTINCT queries, so the
    alert job can decide what to fetch without loading every bucket row."""
    with _auto() as conn:
        everything = {r[0] for r in conn.execute(select(bucket_items.c.symbol).distinct())}
        unpriced = {r[0] for r in conn.execute(select(bucket_items.c.symbol).where(bucket_items.c.added_price.is_(None)).distinct())}
    return everything, unpriced


def iter_open_bucket_items(batch: int = 5000):
    """Bucket stocks that haven't been red-flagged yet, with their owner, streamed in batches so memory stays flat
    however many there are. (Already-flagged stocks never need looking at again.)"""
    stmt = (select(bucket_items.c.bucket_id, bucket_items.c.symbol, bucket_items.c.added_price, bucket_items.c.flagged_at,
                   bucket_items.c.added_at, bucket_items.c.split_through, bucket_items.c.split_checked_at,
                   buckets.c.name.label("bucket_name"), buckets.c.user_id, users.c.email, users.c.active)
            .select_from(bucket_items.join(buckets, buckets.c.id == bucket_items.c.bucket_id)
                         .join(users, users.c.id == buckets.c.user_id))
            .where(bucket_items.c.flagged_at.is_(None)))
    with engine().connect() as conn:
        for row in conn.execution_options(stream_results=True, yield_per=batch).execute(stmt).mappings():
            yield dict(row)


def update_baseline(bucket_id: int, symbol: str, added_price: float, split_through) -> None:
    """A split or bonus happened after the stock was added: restate its starting price in today's terms, once."""
    with _auto() as conn:
        conn.execute(update(bucket_items).where((bucket_items.c.bucket_id == bucket_id) & (bucket_items.c.symbol == symbol))
                     .values(added_price=added_price, split_through=split_through, split_checked_at=_now()))


def mark_split_checked(pairs: List[tuple]) -> None:
    """Nothing to adjust: remember we looked, so this stock isn't re-checked on every run."""
    with engine().begin() as conn:
        for bucket_id, symbol in pairs:
            conn.execute(update(bucket_items).where((bucket_items.c.bucket_id == bucket_id) & (bucket_items.c.symbol == symbol))
                         .values(split_checked_at=_now()))


def set_added_price(bucket_id: int, symbol: str, price: float) -> None:
    with _auto() as conn:
        conn.execute(update(bucket_items).where((bucket_items.c.bucket_id == bucket_id) & (bucket_items.c.symbol == symbol)
                                                & (bucket_items.c.added_price.is_(None))).values(added_price=price))


def mark_flagged(pairs: List[tuple]) -> None:
    with engine().begin() as conn:
        for bucket_id, symbol in pairs:
            conn.execute(update(bucket_items).where((bucket_items.c.bucket_id == bucket_id) & (bucket_items.c.symbol == symbol)
                                                    & (bucket_items.c.flagged_at.is_(None))).values(flagged_at=_now()))


def earnings_updated() -> Dict[str, datetime]:
    """{symbol: when its row was last filled}, for choosing whom to refresh next. A row saved before the extra figures (operating profit and the rest) existed
    counts as not filled, so the next runs fetch it again."""
    with _auto() as conn:
        rows = conn.execute(select(earnings.c.symbol, earnings.c.updated_at, earnings.c.quarters)).all()
    out = {}
    for sym, at, q in rows:
        try:
            first = (json.loads(q or "[]") or [{}])[0]
        except ValueError:
            first = {}
        if not first or "op" in first:
            out[sym] = at
    return out


def earnings_save(rows: List[dict]) -> int:
    """Insert or replace each row ({symbol, market, next_date, estimated, quarters (a list), currency}). Returns how many were stored."""
    now = _now()
    n = 0
    with engine().begin() as conn:
        for r in rows:
            vals = dict(market=r["market"], next_date=r.get("next_date"), estimated=bool(r.get("estimated")), quarters=json.dumps(r.get("quarters") or [], separators=(",", ":")),
                        currency=(r.get("currency") or "")[:8] or None, updated_at=now)
            if conn.execute(update(earnings).where(earnings.c.symbol == r["symbol"]).values(**vals)).rowcount == 0:
                conn.execute(insert(earnings).values(symbol=r["symbol"], **vals))
            n += 1
    forget_cache("earnings")
    return n


def earnings_all(market: Optional[str] = None) -> List[dict]:
    """Every stored row, with `quarters` decoded. Kept five minutes in this process (the page reads it often and it changes a few times a day)."""
    def load():
        with _auto() as conn:
            rows = conn.execute(select(earnings)).mappings().all()
        return [{**dict(r), "quarters": json.loads(r["quarters"] or "[]")} for r in rows]
    rows = cached("earnings:all", 300, load)
    return [r for r in rows if market is None or r["market"] == market]
