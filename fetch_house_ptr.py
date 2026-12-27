"""
Fetches House PTRs (Periodic Transaction Reports) from the House Clerk website.
Filings and their filing dates come from the Clerk's yearly index; trades are
parsed from each filing's PDF and saved to data/house_trades.json.

Scanned (image-only) filings have no text to parse. They are listed in
data/house_scanned_filings.json so the gap is visible.

Usage:
    python fetch_house_ptr.py              # fetch 2024 to this year
    python fetch_house_ptr.py --years 2025 # fetch a specific year
"""

import argparse
import csv
import io
import json
import logging
import re
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import pypdf
import requests

from enrich_trades import enrich

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

PUBLIC_BASE = "https://disclosures-clerk.house.gov/public_disc"
PDF_CACHE_DIR = Path(".cache/house_ptrs")
OUTPUT_FILE = Path("data/house_trades.json")
SCANNED_FILE = Path("data/house_scanned_filings.json")

# The PDFs set trade rows, notes and column headings in different font sizes.
ROW_FONT_SIZE = 12.0
NOTE_FONT_SIZE = 11.4

# type, trade date, notification date; the amount follows
TX_RE = re.compile(
    r"(?<![A-Za-z])([PSE])\s*(\(partial\))?\s*"
    r"(\d{2}/\d{2}/\d{4})\s*(\d{2}/\d{2}/\d{4})"
)
AMOUNT_RE = re.compile(
    r"\s*((?:Spouse/DC\s+)?Over\s+\$[\d,]+|\$[\d,]+(?:\.\d+)?(?:\s*-(?:\s*\$[\d,]+)?)?)"
)
ASSET_TYPE_RE = re.compile(r"\[([A-Z0-9]{2})\]")
TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9]{0,5}(?:[.$/-][A-Z]{1,2})?)\)\s*$")
TX_TYPES = {"P": "Purchase", "S": "Sale", "E": "Exchange"}


def get_ptr_filings(year: int) -> list[dict]:
    """Return the year's PTR filings from the Clerk's official index."""
    r = requests.get(f"{PUBLIC_BASE}/financial-pdfs/{year}FD.zip", timeout=60)
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        text = z.read(f"{year}FD.txt").decode("utf-8-sig")

    filings = []
    for row in csv.DictReader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row["FilingType"] != "P":
            continue
        name = " ".join(f"{row['First']} {row['Last']} {row['Suffix'] or ''}".split())
        filings.append({
            "doc_id": row["DocID"],
            "name": name,
            "state": row["StateDst"][:2],
            "district": row["StateDst"][2:],
            "filing_date": datetime.strptime(row["FilingDate"], "%m/%d/%Y").strftime("%m/%d/%Y"),
            "url": f"{PUBLIC_BASE}/ptr-pdfs/{year}/{row['DocID']}.pdf",
        })
    log.info("Year %d: %d PTR filings found", year, len(filings))
    return filings


def download_pdf(filing: dict) -> bool:
    cache_path = PDF_CACHE_DIR / f"{filing['doc_id']}.pdf"
    if cache_path.exists() and cache_path.stat().st_size > 1000:
        return True
    try:
        r = requests.get(filing["url"], timeout=30)
        r.raise_for_status()
        if not r.content.startswith(b"%PDF"):
            raise ValueError("response is not a PDF")
    except (requests.RequestException, ValueError) as e:
        log.warning("Failed to download %s: %s", filing["url"], e)
        return False
    cache_path.write_bytes(r.content)
    return True


def extract_rows(reader: pypdf.PdfReader) -> list[tuple[str, str]]:
    """Return (row_text, note_text) per trade.

    Each trade is a row followed by notes that begin with its filing status, so
    row text is gathered (across page breaks) until the next notes begin.
    """
    rows: list[list[str]] = [["", ""]]
    in_table = False

    def visit(text, cm, tm, font, size):
        nonlocal in_table
        if not text.strip():
            if text and in_table:
                rows[-1][1 if rows[-1][1] else 0] += " "
            return
        if "\n" in text.strip():  # pypdf repeats embedded content as one block
            return
        size = size * abs(tm[0] or 1)
        bold = "Bold" in str((font or {}).get("/BaseFont", ""))
        text = text.replace("\x00", "")
        if bold:
            in_table = in_table or "Asset" in text
        elif not in_table or re.match(r"\s*Filing ID #", text):
            return
        elif abs(size - NOTE_FONT_SIZE) < 0.2:
            rows[-1][1] += text + ("" if text.endswith(" ") else "\n")
        elif abs(size - ROW_FONT_SIZE) < 0.2:
            if rows[-1][1].strip():
                rows.append(["", ""])
            rows[-1][0] += text + " "

    for page in reader.pages:
        page.extract_text(visitor_text=visit)
    return [(re.sub(r"Filing ID #\d+", " ", row), notes) for row, notes in rows]


def parse_row(row: str, notes: str) -> list[dict]:
    """Parse one trade row (or several, if their notes were missing)."""
    row = re.sub(r"\s+", " ", row)
    matches = list(TX_RE.finditer(row))
    trades = []
    start = 0
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(row)
        before, rest = row[start:m.start()], row[m.end():end]
        amount_m = AMOUNT_RE.match(rest)
        amount = amount_m.group(1) if amount_m else ""
        rest = rest[amount_m.end():] if amount_m else rest
        if amount.endswith("-"):  # range split by a page break
            upper = re.search(r"\$[\d,]+", rest)
            if upper:
                amount += " " + upper.group(0)
                rest = rest[:upper.start()] + rest[upper.end():]
        if i + 1 < len(matches):  # rest belongs to the next trade
            start, rest = m.end() + (amount_m.end() if amount_m else 0), ""

        asset = re.sub(r"\s+", " ", f"{before} {rest}").strip()
        asset = re.sub(r"^\d{6,}\s*", "", asset)  # transaction ID on amendments
        owner_m = re.match(r"(SP|JT|DC)\s+", asset)
        asset = asset[owner_m.end():] if owner_m else asset
        type_m = ASSET_TYPE_RE.search(asset)
        name = (asset[:type_m.start()] + asset[type_m.end():]).strip() if type_m else asset
        ticker_m = TICKER_RE.search(asset[:type_m.start()] if type_m else asset)
        if ticker_m:
            name = name.replace(ticker_m.group(0).strip(), "").strip()
        status_m = re.search(r"F\s*S\s*:\s*(\w+)", notes)
        trades.append({
            "owner": {"SP": "Spouse", "JT": "Joint", "DC": "Child"}.get(owner_m.group(1), "") if owner_m else "Self",
            "ticker": ticker_m.group(1) if ticker_m else "N/A",
            "asset_description": re.sub(r"\s+", " ", name) or "N/A",
            "asset_type": type_m.group(1) if type_m else "",
            "type": TX_TYPES[m.group(1)] + (" (Partial)" if m.group(2) else ""),
            "amount": re.sub(r"\s*-\s*", " - ", amount),
            "transaction_date": m.group(3),
            "notification_date": m.group(4),
            "filing_status": status_m.group(1) if status_m else "",
        })
    return trades


def date_issue(trade_date: str, filing_date: str) -> str:
    """Describe why a trade date cannot be right, or return ''."""
    try:
        traded = datetime.strptime(trade_date, "%m/%d/%Y")
    except ValueError:
        return "not a real date"
    if traded > datetime.strptime(filing_date, "%m/%d/%Y"):
        return "trade date is after the filing date"
    if traded.year < 1990:
        return "trade date is implausibly old"
    return ""


def parse_filing(filing: dict) -> list[dict] | None:
    """Return a downloaded filing's trades, or None if it is a scan without text."""
    reader = pypdf.PdfReader(str(PDF_CACHE_DIR / f"{filing['doc_id']}.pdf"))
    rows = extract_rows(reader)
    trades = [t for row, notes in rows for t in parse_row(row, notes)]
    if not trades and not any((p.extract_text() or "").strip() for p in reader.pages):
        return None
    return [{
        "representative": filing["name"],
        "party": "",
        "state": filing["state"],
        "district": filing["district"],
        **t,
        "disclosure_date": filing["filing_date"],
        "date_issue": date_issue(t["transaction_date"], filing["filing_date"]),
        "ptr_link": filing["url"],
        "sector": "Unknown",
    } for t in trades]


def drop_refiled_trades(trades: list[dict]) -> list[dict]:
    """Drop deleted trades, and trades an amendment repeats from another filing.

    Identical rows inside one filing are separate trades, so each distinct trade
    is taken only from the single filing that lists it the most times.
    """
    def key(t):
        return tuple(t[f] for f in ("representative", "transaction_date", "owner", "ticker",
                                    "asset_description", "type", "amount"))
    trades = [t for t in trades if t["filing_status"].lower() != "deleted"]
    per_filing: dict[tuple, Counter] = defaultdict(Counter)
    for t in trades:
        per_filing[key(t)][t["ptr_link"]] += 1
    source = {k: counts.most_common(1)[0][0] for k, counts in per_filing.items()}
    return [t for t in trades if t["ptr_link"] == source[key(t)]]


def fetch_house_trades(years: list[int]) -> list[dict]:
    PDF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    filings = [f for year in years for f in get_ptr_filings(year)]

    log.info("Downloading new filings (%d in total) …", len(filings))
    with ThreadPoolExecutor(max_workers=4) as pool:
        downloaded = [f for f, ok in zip(filings, pool.map(download_pdf, filings)) if ok]

    log.info("Parsing %d filings …", len(downloaded))
    with ProcessPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(parse_filing, downloaded, chunksize=20))

    scanned = [f for f, r in zip(downloaded, results) if r is None]
    empty = [f["url"] for f, r in zip(downloaded, results) if r == []]
    if empty:
        log.warning("%d filings have text but no trades found: %s", len(empty), ", ".join(empty[:10]))
    SCANNED_FILE.parent.mkdir(exist_ok=True)
    SCANNED_FILE.write_text(json.dumps(scanned, indent=2), encoding="utf-8")

    all_trades = [t for r in results if r for t in r]
    trades = drop_refiled_trades(all_trades)
    log.info("Finished: %d trades from %d filings (%d failed to download, %d scanned, %d repeated or deleted trades dropped, %d with bad dates)",
             len(trades), len(filings), len(filings) - len(downloaded), len(scanned),
             len(all_trades) - len(trades), sum(bool(t["date_issue"]) for t in trades))
    return trades


def main():
    parser = argparse.ArgumentParser(description="Fetch House PTR trade data")
    parser.add_argument("--years", nargs="+", type=int, default=list(range(2024, date.today().year + 1)))
    args = parser.parse_args()

    trades = fetch_house_trades(args.years)
    enrich(trades, [])

    OUTPUT_FILE.parent.mkdir(exist_ok=True)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(trades, f, indent=2)
    log.info("Saved %d trades to %s", len(trades), OUTPUT_FILE)
    return trades


if __name__ == "__main__":
    main()
