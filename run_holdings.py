"""The monthly holdings update: for each fund house we can read, find its newest monthly portfolio file, read every scheme in it and store what each holds.
A house whose page or file looks wrong is skipped (and logged) and what was stored before stays; one bad house never stops the others."""
import io
import logging
import os
import shutil
import subprocess
import sys

import requests

from buydips import db, holdings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; buyDips/1.0; +https://buydips.in)"}


def get(url: str, binary: bool = False):
    r = requests.get(url, headers=HEADERS, timeout=120)
    r.raise_for_status()
    return r.content if binary else r.text


def rendered(url: str) -> str:
    """The page after its scripts have run, from a headless Chrome (GitHub's runners have one). Empty if there is none."""
    exe = next((p for p in (shutil.which(n) for n in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")) if p), None)
    if not exe and os.path.exists(MAC_CHROME):
        exe = MAC_CHROME
    if not exe:
        logging.warning("no Chrome here, cannot open %s", url)
        return ""
    done = subprocess.run([exe, "--headless=new", "--no-sandbox", "--disable-gpu", "--virtual-time-budget=25000", "--dump-dom", url],
                          capture_output=True, text=True, timeout=120)
    return done.stdout


def run_source(src: dict, wanted: set) -> dict:
    """Load one house's newest file(s). `wanted` is the scheme keys of funds we hold, so only those are stored."""
    links = holdings.newest_links(rendered(src["page"]) if src.get("render") else get(src["page"]), src)
    if not links:
        logging.warning("%s: no portfolio link found on %s", src["amc"], src["page"])
        return {"amc": src["amc"], "files": 0, "schemes": 0}
    saved = 0
    for url, as_of in links:
        try:
            for sheet in holdings.read_workbook(io.BytesIO(get(url, binary=True))):
                key = holdings.scheme_key(sheet["title"])
                rows = holdings.merge(sheet["rows"])
                if key in wanted and rows and len(rows) >= 3:
                    db.holdings_save(key, sheet["as_of"] or as_of, rows, url, src["amc"], holdings.KEPT_MONTHS)
                    saved += 1
        except Exception as exc:  # noqa: BLE001
            logging.error("%s: %s failed: %s", src["amc"], url, exc)
    return {"amc": src["amc"], "files": len(links), "schemes": saved}


def main() -> int:
    db.init_db()
    wanted = {holdings.scheme_key(f["name"]) for f in db.funds_all()}
    if not wanted:
        logging.error("no funds stored yet: run the funds job first")
        return 1
    results = []
    for src in holdings.SOURCES:
        try:
            results.append(run_source(src, wanted))
        except Exception as exc:  # noqa: BLE001
            logging.error("%s failed: %s", src["amc"], exc)
            results.append({"amc": src["amc"], "error": str(exc)[:120]})
    print({"holdings": results, "schemes_stored": db.holdings_count()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
