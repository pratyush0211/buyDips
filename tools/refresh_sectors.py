"""Refresh the sector lists the Sectors page uses (run by hand when you want them current, say twice a year; the files are small and committed):
  - India: NSE's own Nifty 500 list, which names each company's industry  ->  buydips/sectordata/nifty500.csv
  - US:    Yahoo's sector for each Nasdaq-100 stock we follow              ->  buydips/sectordata/us_sectors.json
Usage:  python tools/refresh_sectors.py"""
import csv
import io
import json
import pathlib
import sys
import time

import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from buydips import catalog  # noqa: E402

OUT = ROOT / "buydips" / "sectordata"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; buyDips/1.0; +https://buydips.in)"}


def india() -> int:
    r = requests.get("https://archives.nseindia.com/content/indices/ind_nifty500list.csv", headers=HEADERS, timeout=60)
    r.raise_for_status()
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
    keep = [(f"{x['Symbol'].strip()}.NS", x["Industry"].strip()) for x in rows if f"{x['Symbol'].strip()}.NS" in catalog.BY_SYMBOL and x.get("Industry")]
    if len(keep) < 400:
        raise SystemExit(f"NSE list looks wrong ({len(keep)} usable rows): not saved")
    with open(OUT / "nifty500.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "industry"])
        w.writerows(keep)
    return len(keep)


def us() -> int:
    import yfinance as yf
    out = {}
    for item in catalog.ITEMS:
        if item["type"] == "stock" and item["group"] == "US":
            try:
                sector = (yf.Ticker(item["symbol"]).info or {}).get("sector")
            except Exception as exc:  # noqa: BLE001
                print("skipped", item["symbol"], type(exc).__name__)
                sector = None
            if sector:
                out[item["symbol"]] = sector
            time.sleep(0.3)
    if len(out) < 60:
        raise SystemExit(f"only {len(out)} US sectors found: not saved")
    (OUT / "us_sectors.json").write_text(json.dumps(dict(sorted(out.items())), indent=0))
    return len(out)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    print({"india": india(), "us": us()})
