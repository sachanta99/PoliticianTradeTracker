"""
Fetches President Trump's periodic transaction reports (OGE Form 278-T) and
saves data/executive_trades_oge.json.

The official PDFs are scans, so the trades come from Open Cabinet
(github.com/tbrown034/open-cabinet, free, MIT licence), which transcribes them.
The filing list and posting dates come from the Office of Government Ethics
(OGE); any official report Open Cabinet has not transcribed yet is logged.

Trades listed only in OGE annual reports are left out, because those overlap
with the periodic reports.

Usage:
    python fetch_executive.py
"""

import html
import json
import logging
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote

import requests

from enrich_trades import FUND_SECTOR, clean_text, load_sectors, sector_for

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

OGE_LIST_URL = "https://extapps2.oge.gov/201/Presiden.nsf/API.xsp/v3/rest"
OPEN_CABINET = "https://raw.githubusercontent.com/tbrown034/open-cabinet/main/data"
OUTPUT_FILE = Path("data/executive_trades_oge.json")

AMOUNT_MIDPOINTS = {
    "$1,001 - $15,000": 8_000, "$15,001 - $50,000": 32_500, "$50,001 - $100,000": 75_000,
    "$100,001 - $250,000": 175_000, "$250,001 - $500,000": 375_000, "$500,001 - $1,000,000": 750_000,
    "$1,000,001 - $5,000,000": 3_000_000, "$5,000,001 - $25,000,000": 15_000_000,
    "$25,000,001 - $50,000,000": 37_500_000, "Over $50,000,000": 50_000_000,
}


def _filing_id(url: str) -> str:
    return unquote(url).replace("+", " ").split("/PAS Index/")[-1].split("/")[0]


def get_official_filings() -> dict[str, dict]:
    """Return Trump's 278-T filings from OGE's own list, keyed by filing ID."""
    r = requests.get(OGE_LIST_URL, timeout=60, headers={"User-Agent": "Mozilla/5.0"},
                     params={"draw": 1, "start": 0, "length": 200, "search[value]": "Trump, Donald"})
    r.raise_for_status()
    filings = {}
    for row in r.json()["data"]:
        link = re.search(r"href='([^']+\.pdf)'", html.unescape(row["type"]), re.I)
        if link and row["name"] == "Trump, Donald J" and clean_text(row["type"]).startswith("278 Transaction"):
            filings[_filing_id(link.group(1))] = {"url": link.group(1), "posted": row["docDate"][:10]}
    return filings


def _get_open_cabinet(path: str):
    r = requests.get(f"{OPEN_CABINET}/{path}", timeout=120)
    r.raise_for_status()
    return r.json()


def _name_key(name: str) -> str:
    """Company name as filed, minus brokers' order notes."""
    name = re.sub(r"\b(UNSOLICIT\w*|SOLICITED ORDER.*|AVERAGE UNIT PRICE.*|AVG)\b.*$", "", clean_text(name).upper())
    return re.sub(r"[^A-Z0-9]+", " ", name).strip()


def load_ticker_names() -> dict[str, str]:
    """Map company names as filed to tickers, where only one ticker fits."""
    tickers = defaultdict(set)
    for symbol, asset in _get_open_cabinet("meta/asset-mappings.json")["assets"].items():
        for name in asset["filedAs"] + asset["aliases"]:
            if isinstance(name, str):
                tickers[_name_key(name)].add(symbol)
    names = {name: next(iter(t)) for name, t in tickers.items() if len(t) == 1}
    # Entries a person has confirmed take priority.
    for entry in _get_open_cabinet("meta/asset-dictionary.json")["entries"]:
        if entry.get("ticker"):
            names[_name_key(entry["nameKey"])] = entry["ticker"]
    return names


def _sector(asset: str, ticker: str, sectors: dict[str, str]) -> str:
    sector = sector_for(ticker, "", sectors)
    if sector != "Unknown":
        return sector
    if re.search(r"\d\s*%|\bB/E\b|\bDUE\b", asset, re.I):
        corporate = re.search(r"\b(INC|CORP|LLC|PLC|LTD|CO|LP|BANK)\b", asset, re.I)
        government = re.search(r"\b(CNTY|ST|SCH|AUTH|REV|CITY|TREAS\w*|DIST|B/E|G/?O|MUN\w*)\b", asset, re.I)
        return "Corporate Bonds" if corporate and not government else "Government Bonds"
    return FUND_SECTOR if re.search(r"\b(ETF|FUND|FD)\b", asset, re.I) else "Unknown"


def fetch_executive_trades() -> list[dict]:
    official = get_official_filings()
    log.info("OGE lists %d Trump transaction reports", len(official))
    transactions = _get_open_cabinet("officials/trump-donald-j.json")["transactions"]
    names, sectors = load_ticker_names(), load_sectors()

    trades = []
    for t in transactions:
        filing = official.get(_filing_id(t["sourceUrl"]))
        if not filing:
            continue
        amount = re.sub(r"\s*-\s*", " - ", t["amount"])
        ticker = t["ticker"] or names.get(_name_key(t["description"]), "")
        issue = "" if t["date"] <= filing["posted"] else "trade date is after the filing date"
        trades.append({
            "chamber": "Executive",
            "politician": "Donald J. Trump",
            "party": "R",
            "state": "US",
            "ticker": ticker or "N/A",
            "asset": clean_text(t["description"]),
            "asset_sector": _sector(t["description"], ticker, sectors),
            "type": {"Purchase": "Buy", "Sale": "Sell"}.get(t["type"], t["type"]),
            "amount_raw": amount,
            "amount": AMOUNT_MIDPOINTS.get(amount, 0),
            "trade_date": t["date"],
            "filed_date": filing["posted"],
            "date_issue": f"{t['date']}: {issue}" if issue else "",
            "ptr_link": filing["url"],
        })

    covered = {t["ptr_link"] for t in trades}
    for filing in official.values():
        if filing["url"] not in covered:
            log.warning("Not transcribed yet, posted %s: %s", filing["posted"], filing["url"])
    log.info("Executive: %d trades from %d reports; %d with a ticker, %d with a sector",
             len(trades), len(covered), sum(t["ticker"] != "N/A" for t in trades),
             sum(t["asset_sector"] != "Unknown" for t in trades))
    return trades


def save_executive_trades() -> int:
    trades = fetch_executive_trades()
    if not trades:
        raise RuntimeError("no executive trades found; keeping the previous file")
    OUTPUT_FILE.parent.mkdir(exist_ok=True)
    OUTPUT_FILE.write_text(json.dumps(trades), encoding="utf-8")
    log.info("Saved %d executive trades to %s", len(trades), OUTPUT_FILE)
    return len(trades)


if __name__ == "__main__":
    save_executive_trades()
