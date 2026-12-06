"""Settings, all read from environment variables (or a local .env file)."""

import os
import re

from dotenv import load_dotenv

load_dotenv()


def _db_url() -> str:
    # Tolerate stray whitespace/quotes from copy-paste.
    url = os.getenv("DATABASE_URL", "sqlite:///buydips.db").strip().strip("\"'").strip()
    # Hosts hand out "postgres://" or "postgresql+psycopg://" (a driver we don't install); normalise
    # every Postgres style to the psycopg2 driver we do install.
    url = re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql+psycopg2://", url)
    _check_db_url(url)
    return url


def _check_db_url(url: str) -> None:
    """Fail at startup with a plain-English reason (never echoing the URL, which holds a password)."""
    from sqlalchemy.engine import make_url

    problem = None
    if "[" in url or "]" in url or "YOUR-" in url.upper():
        problem = "it still contains the [YOUR-PASSWORD] placeholder (remove the square brackets and use your real password)"
    elif not url.startswith(("postgresql://", "postgresql+", "sqlite:")):
        problem = "it must start with postgresql://"
    else:
        try:
            make_url(url)
        except Exception:  # noqa: BLE001
            problem = ("it can't be parsed; a password containing @ / # ? or % must be URL-encoded, or reset to "
                       "letters and numbers only")
    if problem:
        raise RuntimeError(
            "DATABASE_URL is invalid: " + problem + ". It should look like "
            "postgresql://USER:PASSWORD@HOST:5432/postgres"
        )


DATABASE_URL = _db_url()
SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-change-me")
# Public address used in emailed links. On Render, RENDER_EXTERNAL_URL is set automatically;
# set BASE_URL explicitly once a custom domain is attached.
BASE_URL = (os.getenv("BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "http://127.0.0.1:5000").rstrip("/")

# How email is sent: "smtp" (Gmail etc.), or an HTTPS API: "brevo" / "resend".
# HTTPS APIs are needed on hosts that block outgoing SMTP, such as Render's free plan.
EMAIL_PROVIDER = os.getenv("EMAIL_PROVIDER", "smtp").strip().lower()
EMAIL_API_KEY = os.getenv("EMAIL_API_KEY", "").strip()

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
# Address shown in the From header (defaults to the SMTP login)
MAIL_FROM = os.getenv("MAIL_FROM", "") or SMTP_USER

# Where "a new user joined" notices go (leave empty to disable).
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip()

# Optional public contact address shown in the footer and privacy page.
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "").strip()

ALERT_TIME_BUDGET_SECONDS = int(os.getenv("ALERT_TIME_BUDGET_SECONDS", "420"))   # stop sending dip emails after this long in one run; the rest go on the next run (the job has a 10 minute limit)
TRUSTED_PROXY_HOPS = int(os.getenv("TRUSTED_PROXY_HOPS", "1"))                 # proxies between a visitor and the app that add their own entry to X-Forwarded-For (Render: 1; behind Cloudflare too: 2)
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "5"))                       # database connections kept per web worker (Supabase's session pooler allows about 15 in all)
DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "1"))
DB_RECYCLE_SECONDS = int(os.getenv("DB_RECYCLE_SECONDS", "1500"))        # replace a connection this old (the keep-alive below does it, not a visitor)
DB_KEEPALIVE_SECONDS = int(os.getenv("DB_KEEPALIVE_SECONDS", "45"))      # touch every pooled connection this often so none goes cold; 0 turns it off
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "90"))                       # how long a sign-in lasts on a device
LOGIN_LINK_MINUTES = 15
LOGIN_LINK_COOLDOWN_SECONDS = 60
LOGIN_PER_IP_HOURLY = int(os.getenv("LOGIN_PER_IP_HOURLY", "10"))    # sign-in emails one network may ask for per hour (a shared office or hostel is still fine)
LOGIN_NEW_DAILY = int(os.getenv("LOGIN_NEW_DAILY", "150"))          # first-time addresses emailed per 24 hours, whole site: set this under your email plan's daily limit, leaving room for alerts
LOGIN_PIN_TRIES = 5   # wrong guesses allowed on one emailed 6-digit code before it is thrown away
MAX_WATCHLIST_ITEMS = 25
# If more than this share of symbols fail to load in one run, the run is marked failed.
MAX_FETCH_FAILURE_RATIO = 0.5

DISCLAIMER = (
    "This is an automated price alert for information only. It is not investment advice or a recommendation to buy "
    "or sell anything, and buyDips is not a SEBI-registered investment adviser or research analyst. "
    "Prices come from a third-party source and may be delayed or inaccurate."
)

# Buckets: named groups of stocks whose performance is tracked from the day each stock was added.
BUCKET_FLAG_PCT = float(os.getenv("BUCKET_FLAG_PCT", "10"))  # a stock this far below its added price gets a red flag
MAX_BUCKETS = 10
MAX_BUCKET_ITEMS = 25
# Alert levels offered on the first-run screen (percent fall from the previous close).
START_LEVELS = (2.0, 3.0, 5.0)

# The daily brief: once each morning, Claude researches the few followed stocks that triggered a technical signal.
# With no key set nothing is researched and pages simply have no brief.
# AI_ENABLED=false switches every AI feature off at once (the Why? buttons, the daily brief, photo reading) without touching the key: with it off,
# the key reads as empty, which every feature already treats as "AI is not set up".
AI_ENABLED = os.getenv("AI_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip() if AI_ENABLED else ""
# Optional error reporting (Sentry). With no DSN nothing is sent anywhere.
SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()
# Reading the stocks out of an uploaded photo or scanned PDF (documents with text are read without any AI). With no key
# set, photos are simply not accepted. The caps keep the bill small: per person per day, and for the whole site.
READER_MODEL = os.getenv("READER_MODEL", "claude-haiku-5-5").strip()
READ_MAX_BYTES = int(os.getenv("READ_MAX_BYTES", str(8_000_000)))
READ_PER_USER_DAILY = int(os.getenv("READ_PER_USER_DAILY", "10"))
READ_DAILY_BUDGET = int(os.getenv("READ_DAILY_BUDGET", "40"))
MOVERS_AI_FOLLOWED_MAX = int(os.getenv("MOVERS_AI_FOLLOWED_MAX", "15"))         # flagged stocks people follow that are explained automatically per daily update
MOVERS_AI_OTHERS_PER_KIND = int(os.getenv("MOVERS_AI_OTHERS_PER_KIND", "5"))    # plus this many of the biggest movers, and this many of the biggest fallers, nobody follows
MOVERS_BIG_MOVE_PCT = float(os.getenv("MOVERS_BIG_MOVE_PCT", "25"))             # a move this big is looked into even when Yahoo lists no headline
MOVERS_TIME_BUDGET_SECONDS = int(os.getenv("MOVERS_TIME_BUDGET_SECONDS", "1500"))
MOVERS_ANSWER_DAYS = int(os.getenv("MOVERS_ANSWER_DAYS", "6"))                   # a saved answer about a stock is reused for this many days, so a stock is explained at most about once a week
MOVERS_FRESH_HOURS = int(os.getenv("MOVERS_FRESH_HOURS", "6"))                 # a followed stock's prices are re-fetched when someone opens Movers and they are older than this
MOVERS_FIRST_WAIT_SECONDS = float(os.getenv("MOVERS_FIRST_WAIT_SECONDS", "6"))      # a brand-new list waits this long for its first prices, no longer
WHY_FAIL_PAUSE_SECONDS = int(os.getenv("WHY_FAIL_PAUSE_SECONDS", "300"))   # after a failed lookup, that stock is not retried for this long
USD_INR = float(os.getenv("USD_INR", "88"))                                       # used only if the live rupee rate cannot be fetched
CAP_MEGA_USD = float(os.getenv("CAP_MEGA_USD", "200e9"))                          # company size groups by market value in US dollars, one rule for every market
CAP_LARGE_USD = float(os.getenv("CAP_LARGE_USD", "10e9"))
CAP_MID_USD = float(os.getenv("CAP_MID_USD", "2e9"))                              # below this (or unknown) a company counts as small
CAPS_MAX_AGE_DAYS = int(os.getenv("CAPS_MAX_AGE_DAYS", "30"))                     # a stock's size is re-checked this often
CAPS_TIME_BUDGET_SECONDS = int(os.getenv("CAPS_TIME_BUDGET_SECONDS", "300"))
CAPS_PER_RUN = int(os.getenv("CAPS_PER_RUN", "1500"))
FACTS_MAX_AGE_DAYS = int(os.getenv("FACTS_MAX_AGE_DAYS", "14"))                   # a stock's stored details are refreshed this often
FACTS_PER_RUN = int(os.getenv("FACTS_PER_RUN", "500"))                            # stocks whose details are gathered per nightly run (about 2 s each, six at a time)
FACTS_TIME_BUDGET_SECONDS = int(os.getenv("FACTS_TIME_BUDGET_SECONDS", "600"))
MOVERS_MIN_SCAN = int(os.getenv("MOVERS_MIN_SCAN", "40"))     # a saved list shorter than this is treated as "the market scan has not really run"
BACKGROUND_REFRESH = os.getenv("BACKGROUND_REFRESH", "1") == "1"            # the market list is reloaded in the background when it changes, so nobody waits on it; tests turn this off
LIVE_TTL_SECONDS = int(os.getenv("LIVE_TTL_SECONDS", "180"))                     # an open market's price is refreshed when someone looks and it is older than this
LIVE_BUDGET = int(os.getenv("LIVE_BUDGET", "150"))                               # most symbols this server fetches from Yahoo for live prices per window
LIVE_WINDOW_SECONDS = int(os.getenv("LIVE_WINDOW_SECONDS", "300"))
LIVE_MAX_PER_CALL = int(os.getenv("LIVE_MAX_PER_CALL", "25"))                    # most symbols one page view can ask Yahoo about
LIVE_MAX_SYMBOLS = int(os.getenv("LIVE_MAX_SYMBOLS", "60"))                      # most symbols one /api/quotes call answers for
LIVE_BACKOFF_SECONDS = int(os.getenv("LIVE_BACKOFF_SECONDS", "600"))             # pause after Yahoo fails or refuses
MOVERS_LIVE_MAX = int(os.getenv("MOVERS_LIVE_MAX", "20"))                       # stocks re-fetched in one page open (the rest follow on the next)
WHY_PER_USER_DAILY = int(os.getenv("WHY_PER_USER_DAILY", "3"))                  # "Why?" presses per person per day that may start new research
WHY_DAILY_BUDGET = int(os.getenv("WHY_DAILY_BUDGET", "20"))                    # and for the whole site
BRIEF_MODEL = os.getenv("BRIEF_MODEL", "claude-haiku-5-5").strip()   # the cheapest model; set claude-sonnet-5-5 for sharper judgement at ~20x the token price
BRIEF_MAX_PER_DAY = int(os.getenv("BRIEF_MAX_PER_DAY", "10"))   # hard ceiling on stocks researched per day (the cost cap)
BRIEF_MAX_SEARCHES = int(os.getenv("BRIEF_MAX_SEARCHES", "1"))             # web pages read are most of the cost: one search is usually enough
BRIEF_FORCE = os.getenv("BRIEF_FORCE", "").strip().lower() in ("1", "true")   # a manual run only: research again even if today is done
BRIEF_STRICT_NUMBERS = os.getenv("BRIEF_STRICT_NUMBERS", "").strip().lower() in ("1", "true")   # drop any figure we cannot find in a quoted passage or headline
BRIEF_MIN_SIGNAL = 2                                              # a stock needs a signal at least this strong (1 minor to 3 major), or a dip
BRIEF_MIN_MATERIAL = 6                                            # 0-10 significance a brief needs before anyone sees it
BRIEF_RUN_AFTER_UTC_HOUR = 3                                      # first job run at or after this hour (08:30 IST) does the day's research
BRIEF_TIME_BUDGET_SECONDS = 480                                   # stop researching after this long in one run (the job has a 10 minute limit); the next run resumes
BRIEF_MAX_FAILURES = 3                                            # stop for the hour after this many failed requests in a row
