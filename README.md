# buyDips 📉

Pick the indexes, stocks and gold and silver ETFs you follow (every company listed on the NSE or BSE, the Nasdaq-100, Gold BeES and Silver ETF), set how far they must fall, and get an email when they do.

## How it works

- **Website** (`buydips/web.py`, Flask): passwordless sign-in by emailed link or 6-digit code, a watchlist page, a daily AI brief (researched once each morning for followed stocks that triggered a technical signal, shown only when notable, with sources, charts, share cards and an optional email) and a performance page, one-click unsubscribe, account deletion.
- **Scheduled job** (`run_check.py`, started by `.github/workflows/check.yml` on a 20-minute GitHub schedule, Mon–Fri, which GitHub often delays or skips, so an external trigger (cron-job.org) also starts it about hourly; in practice, expect a check about once an hour): fetches each distinct watched symbol once, then emails every user whose alert level was crossed. Each (user, symbol, trading session) alerts at most once. The run fails loudly if most prices can't be fetched.
- **Data** (`buydips/data.py`): Yahoo Finance via `yfinance`, behind a small provider interface so it can be swapped for a licensed source.
- **Catalog** (`buydips/catalog.json`): the curated, Yahoo-verified list users can choose from.
- **Storage**: Postgres (Supabase) in production, SQLite locally. Tables: `users`, `subscriptions`, `alerts_sent`.
- **Email** (`buydips/mailer.py`): Resend/Brevo over HTTPS, or SMTP.

## The Movers dashboard

Every weekday night, and Saturday morning (`.github/workflows/movers.yml`, `run_movers.py`), buyDips looks at every stock in the catalog (rolling 5-trading-day weeks), with no AI,
and saves the early movers (up 1, 2 or 3 weeks in a row), early dips (down 1, 2 or 3 weeks), and over months the steady climbers and furthest
fallers (1 to 3 months) to the `movers` table, with a small price chart for each. Every flagged stock has a public share page (`/m/<day>/<weeks|months>/<symbol>`)
and share images. The Movers page (the landing page after sign-in) lists what you follow first, then everything else. AI is the last step
and has to be earned: a free headline check (Google News, Yahoo as fallback) decides whether there is anything to explain; followed stocks
are explained automatically each week, only the top `MOVERS_AI_OTHERS_PER_KIND` movers and fallers nobody follows are, and anyone can press
**Why?** (limited to `WHY_PER_USER_DAILY` a day). Every answer is saved per stock and reused for `MOVERS_ANSWER_DAYS` days, shared by everyone. A person's own stocks are recalculated from current prices each time the page opens (`MOVERS_FRESH_HOURS`), so their view is never stale; the Saturday run also sends the weekly email. The weekly email goes only to people
who opted in to brief emails, and dip alerts mention when the stock was also on this week's list of big fallers, so it is one email, not two.

## Run locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
.venv/bin/flask --app wsgi run --port 5000     # http://127.0.0.1:5000
.venv/bin/python run_check.py                  # one alert run
.venv/bin/python -m pytest                     # tests
```

With no email configured, sign-in links and codes are printed to the server log instead of sent.

## Deploy

- **Website**: Render (`render.yaml`). Set `DATABASE_URL`, `SECRET_KEY`, `EMAIL_API_KEY`, `MAIL_FROM`, `EMAIL_PROVIDER`.
- **Scheduled job**: GitHub Actions. Secrets: `DATABASE_URL`, `SECRET_KEY`, `EMAIL_API_KEY`, and `ANTHROPIC_API_KEY` for the daily brief (the AI research runs in this job, not on the website). Repository variable: `BASE_URL`.
- **Photo and document reading** (a bucket's "Add from a photo or file"): PDF, Word, Excel and CSV files are read on the website itself with no AI. A photo, screenshot or scanned PDF is read by Claude, so the **website** (Render) also needs `ANTHROPIC_API_KEY`; without it photos are simply not offered. Settings: `READER_MODEL` (default `claude-haiku-5-5`), `READ_PER_USER_DAILY` (10) and `READ_DAILY_BUDGET` (300 a day for the whole site), `READ_MAX_BYTES` (8 MB). Nothing uploaded is stored; only a per-day count of photo reads is kept.
- `SECRET_KEY` must be **identical** in both places: it signs the unsubscribe links in emails.

## Notes

- Alerts are for information only, not investment advice. Prices come from a third-party source and may be delayed.
- Yahoo data is unofficial and fine for a small beta; use a licensed provider before a wide public launch.

## Market holidays (refresh every December)

`buydips/holidays.json` lists weekday closures for India (from NSE's "Trading holidays" circular) and the US
(from NYSE's hours-and-calendars page). Alerts are skipped on those days. If the current year has no dates,
each run logs a warning. Weekends need no entry. Early closes and Diwali Muhurat sessions are not special-cased.
