"""
Fetches Senate PTR (Periodic Transaction Reports) from efdsearch.senate.gov.
Downloads each filing's detail page, parses trade data, and appends to
data/senate_trades.json.

The site requires accepting its terms on the use of disclosure reports before
searching; this script submits that acceptance. Paper (scanned) filings have no
machine-readable trades and are skipped.

Usage:
    python fetch_senate_ptr.py                    # fetch 2021-2026
    python fetch_senate_ptr.py --years 2023 2024  # specific years

NOTE: efdsearch.senate.gov is periodically under maintenance.
      The script will detect this and exit cleanly.
"""

import argparse
import html as html_lib
import json
import logging
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

import requests

from enrich_trades import enrich

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

EFD_BASE = "https://efdsearch.senate.gov"
SEARCH_URL = f"{EFD_BASE}/search/report/data/"
AGREE_URL = f"{EFD_BASE}/search/home/"
SEARCH_PAGE_URL = f"{EFD_BASE}/search/"
REQUEST_PAUSE = 1.0  # seconds between filing downloads; the site returns 403 if rushed
MAX_CONSECUTIVE_FAILURES = 5  # then stop downloading rather than keep hitting the site
DATA_FILE = Path("data/senate_trades.json")
CACHE_DIR = Path(".cache/senate_ptrs")


def _check_maintenance(text: str) -> bool:
    return "MAINTENANCE" in text.upper() or "TEMPORARILY UNAVAILABLE" in text.upper()


def get_session_and_csrf() -> tuple[requests.Session, str] | None:
    """Establish a session with the eFD site and return (session, csrf_token)."""
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})
    r = session.get(AGREE_URL, timeout=15)
    if _check_maintenance(r.text):
        log.error("efdsearch.senate.gov is under maintenance. Try again later.")
        return None
    m = re.search(r'csrfmiddlewaretoken[^>]+value="([^"]+)"', r.text)
    if not m:
        log.error("Could not find CSRF token on eFD home page.")
        return None
    # Accept the site's terms; on success it redirects to the search page.
    r = session.post(
        AGREE_URL,
        data={"csrfmiddlewaretoken": m.group(1), "prohibition_agreement": "1"},
        headers={"Referer": AGREE_URL},
        timeout=15,
    )
    if not r.ok or r.url.rstrip("/") != SEARCH_PAGE_URL.rstrip("/"):
        log.error("eFD did not accept the terms agreement (HTTP %d, %s).", r.status_code, r.url)
        return None
    return session, session.cookies.get("csrftoken", "")


def get_ptr_filings(session: requests.Session, csrf: str, year: int) -> list[dict]:
    """Return list of PTR filing metadata dicts for a given year."""
    start_date = f"01/01/{year}"
    end_date = f"12/31/{year}"
    filings = []
    offset = 0
    page_size = 100

    while True:
        payload = {
            "csrfmiddlewaretoken": csrf,
            "start": str(offset),
            "length": str(page_size),
            "report_types": "[11]",   # 11 = Periodic Transaction Report
            "filer_types": "[]",
            "submitted_start_date": f"{start_date} 00:00:00",
            "submitted_end_date": f"{end_date} 23:59:59",
            "candidate_state": "",
            "senator_state": "",
            "office_id": "",
            "first_name": "",
            "last_name": "",
        }
        r = session.post(
            SEARCH_URL,
            data=payload,
            headers={
                "X-CSRFToken": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": SEARCH_PAGE_URL,
            },
            timeout=30,
        )
        if _check_maintenance(r.text):
            log.error("eFD site went into maintenance during fetch.")
            break
        try:
            data = r.json()
        except Exception:
            log.warning("Non-JSON response at offset %d: %s", offset, r.text[:200])
            break

        rows = data.get("data", [])
        total = data.get("recordsTotal", 0)
        for row in rows:
            # row is [first_name, last_name, office, report_link_html, filed_date]
            if len(row) < 5:
                continue
            first, last, office, link_html, filed_date = row[:5]
            url_m = re.search(r'href="([^"]+)"', link_html)
            if not url_m:
                continue
            url = url_m.group(1)
            if not url.startswith("http"):
                url = EFD_BASE + url
            filings.append({
                "senator": re.sub(r"\s+", " ", f"{first} {last}").strip(),
                "office": office.strip(),
                "filed_date": filed_date.strip(),
                "url": url,
            })

        offset += len(rows)
        log.info("Year %d: fetched %d/%d filings", year, min(offset, total), total)
        if offset >= total or not rows:
            break
        time.sleep(0.3)

    return filings


def _clean_cell(cell: str) -> str:
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", cell))
    return re.sub(r"\s+", " ", text).strip()


def parse_ptr_page(html: str, filing: dict) -> list[dict]:
    """Parse an electronic PTR page; columns are located by their header names."""
    trades = []
    for table in re.findall(r"<table[^>]*>.*?</table>", html, re.DOTALL | re.IGNORECASE):
        headers = [_clean_cell(h).lower() for h in
                   re.findall(r"<th\b[^>]*>(.*?)</th>", table, re.DOTALL | re.IGNORECASE)]
        if "transaction date" not in headers:
            continue
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.DOTALL | re.IGNORECASE):
            cells = [_clean_cell(c) for c in
                     re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE)]
            if len(cells) != len(headers):
                continue
            col = dict(zip(headers, cells))
            trades.append({
                "transaction_date": col["transaction date"],
                "owner": col.get("owner", ""),
                "ticker": col.get("ticker", "--"),
                "asset_description": col.get("asset name", ""),
                "asset_type": col.get("asset type", ""),
                "type": col.get("type", ""),
                "amount": col.get("amount", ""),
                "comment": col.get("comment", ""),
                "senator": filing["senator"],
                "ptr_link": filing["url"],
                "party": "",
                "disclosure_date": filing["filed_date"],
                "sector": "Unknown",
            })
    return trades


def fetch_filing(session: requests.Session, filing: dict, cache_only: bool = False) -> list[dict] | None:
    """Return the filing's trades, or None if it could not be downloaded."""
    cache_key = re.sub(r"[^\w]", "_", filing["url"].rstrip("/").split("/")[-1])
    cache_path = CACHE_DIR / f"{cache_key}.html"

    if cache_path.exists():
        html = cache_path.read_text(encoding="utf-8")
    elif cache_only:
        return None
    else:
        time.sleep(REQUEST_PAUSE)
        try:
            r = session.get(filing["url"], timeout=30)
            r.raise_for_status()
            if "/search/view/ptr/" not in r.url or _check_maintenance(r.text[:3000]):
                raise ValueError(f"unexpected page {r.url}")
            html = r.text
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(html, encoding="utf-8")
        except (requests.RequestException, ValueError) as e:
            log.warning("Failed to fetch %s: %s", filing["url"], e)
            return None

    return parse_ptr_page(html, filing)


def drop_refiled_trades(trades: list[dict]) -> list[dict]:
    """Drop trades repeated across a senator's filings (amendments restate them).

    Identical rows inside one filing are separate trades, so each distinct trade
    is taken only from the single filing that lists it the most times.
    """
    fields = ("senator", "transaction_date", "owner", "ticker", "asset_description", "type", "amount")
    per_filing: dict[tuple, Counter] = defaultdict(Counter)
    for t in trades:
        per_filing[tuple(t[f] for f in fields)][t["ptr_link"]] += 1
    source = {key: counts.most_common(1)[0][0] for key, counts in per_filing.items()}
    return [t for t in trades if t["ptr_link"] == source[tuple(t[f] for f in fields)]]


def fetch_senate_ptrs(years: list[int]) -> list[dict]:
    result = get_session_and_csrf()
    if result is None:
        return []
    session, csrf = result

    all_trades: list[dict] = []
    failures = 0  # consecutive failed downloads
    for year in years:
        log.info("Fetching Senate PTR filings for %d …", year)
        # Key by URL: a filing can repeat if results shift between pages.
        filings = list({f["url"]: f for f in get_ptr_filings(session, csrf, year)}.values())
        electronic = [f for f in filings if "/view/ptr/" in f["url"]]
        results = []
        for filing in electronic:
            result = fetch_filing(session, filing, cache_only=failures >= MAX_CONSECUTIVE_FAILURES)
            results.append(result)
            failures = failures + 1 if result is None else 0 if failures < MAX_CONSECUTIVE_FAILURES else failures
            if result is None and failures == MAX_CONSECUTIVE_FAILURES:
                log.error("eFD keeps refusing downloads; using only cached filings from here on.")
        trades = [t for r in results if r for t in r]
        all_trades.extend(trades)
        log.info("Year %d: %d filings (%d paper skipped, %d failed, %d with no trades), %d trades",
                 year, len(filings), len(filings) - len(electronic),
                 sum(r is None for r in results), sum(r == [] for r in results), len(trades))

    unique = drop_refiled_trades(all_trades)
    log.info("Dropped %d trades restated in other filings; %d remain",
             len(all_trades) - len(unique), len(unique))
    return unique


def merge_trades(existing: list[dict], new_trades: list[dict]) -> list[dict]:
    """Append trades from filings (by ptr_link) that existing does not already hold."""
    known = {r.get("ptr_link") for r in existing}
    added = [t for t in new_trades if t.get("ptr_link") not in known]
    log.info("Merged %d new records into existing %d", len(added), len(existing))
    return existing + added


def load_saved_trades() -> list[dict]:
    if DATA_FILE.exists():
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    return []


def main():
    parser = argparse.ArgumentParser(description="Fetch Senate PTR trade data from eFD")
    parser.add_argument("--years", nargs="+", type=int, default=list(range(2021, 2027)))
    parser.add_argument("--no-merge", action="store_true", help="Overwrite instead of merging")
    args = parser.parse_args()

    trades = fetch_senate_ptrs(args.years)
    if not trades:
        log.warning("No trades fetched — eFD may be under maintenance or no PTRs found.")
        return

    if args.no_merge:
        merged = trades
    else:
        merged = merge_trades(load_saved_trades(), trades)

    enrich([], merged)
    DATA_FILE.parent.mkdir(exist_ok=True)
    DATA_FILE.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    log.info("Saved %d total records to %s", len(merged), DATA_FILE)


if __name__ == "__main__":
    main()
