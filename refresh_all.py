"""
Refresh all trade data in one shot:
  1. Fetch House PTR trade data (2024 on) from House Clerk PDFs
  2. Fetch Senate trade data: GitHub archive (2012-2020) plus eFD filings (2021 on)
  3. Clean names, parties, tickers and sectors (see enrich_trades.py), and save
  4. Fetch executive branch trades (see fetch_executive.py)
  5. Clear file caches so Streamlit picks up fresh data

Usage:
    python refresh_all.py
"""

import json
import logging
from datetime import date
from pathlib import Path

import requests

from enrich_trades import enrich
from fetch_executive import save_executive_trades
from fetch_house_ptr import fetch_house_trades
from fetch_senate_ptr import drop_refiled_trades, fetch_senate_ptrs, load_saved_trades, merge_trades

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

SENATE_GITHUB_URL = "https://raw.githubusercontent.com/timothycarambat/senate-stock-watcher-data/master/aggregate/all_transactions.json"

CACHE_DIR = Path(".cache")
DATA_DIR = Path("data")


# ── Senate data ────────────────────────────────────────────────────────────────

def fetch_senate_data() -> list[dict]:
    log.info("Downloading Senate data from GitHub …")
    r = requests.get(SENATE_GITHUB_URL, timeout=60)
    r.raise_for_status()
    data = r.json()
    log.info("Senate records downloaded: %d", len(data))
    return data


def collect_senate() -> list[dict]:
    """Combine the 2012-2020 archive with eFD filings from 2021 on."""
    records = fetch_senate_data()
    live_trades = fetch_senate_ptrs(list(range(2021, date.today().year + 1)))
    if not live_trades:
        log.warning("No live eFD trades fetched — keeping previously saved ones")
    # Keep earlier downloads of any filing that could not be fetched this time.
    # Only eFD records carry a disclosure_date; the archive is re-read in full.
    saved = [r for r in load_saved_trades() if r.get("disclosure_date")]
    live_trades = drop_refiled_trades(merge_trades(live_trades, saved))
    return merge_trades(records, live_trades)


# ── Cache helpers ──────────────────────────────────────────────────────────────

def clear_file_caches():
    for name in ["house_trades.json", "senate_trades.json"]:
        p = CACHE_DIR / name
        if p.exists():
            p.unlink()
            log.info("Cleared cache: %s", p)


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    DATA_DIR.mkdir(exist_ok=True)

    log.info("=" * 50)
    log.info("Step 1/5: Fetching House PTR data (2024 on)")
    house_trades = fetch_house_trades(list(range(2024, date.today().year + 1)))

    log.info("=" * 50)
    log.info("Step 2/5: Fetching Senate data")
    senate_records = collect_senate()

    log.info("=" * 50)
    log.info("Step 3/5: Cleaning names, parties, tickers and sectors")
    enrich(house_trades, senate_records)
    for name, records in (("house", house_trades), ("senate", senate_records)):
        path = DATA_DIR / f"{name}_trades.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(records, f)
        log.info("%s: %d trades saved → %s", name.title(), len(records), path)

    log.info("=" * 50)
    log.info("Step 4/5: Fetching executive branch trades")
    try:
        executive_count = save_executive_trades()
    except (requests.RequestException, RuntimeError, KeyError, ValueError) as e:
        log.warning("Executive trades not refreshed, keeping the previous file: %s", e)
        executive_count = 0

    log.info("=" * 50)
    log.info("Step 5/5: Clearing file caches")
    clear_file_caches()

    log.info("=" * 50)
    log.info("Done. Restart Streamlit to load fresh data.")
    log.info("  House:    %d trades", len(house_trades))
    log.info("  Senate:   %d records", len(senate_records))
    log.info("  Executive:%s", f"{executive_count} trades" if executive_count else "not refreshed")


if __name__ == "__main__":
    main()
