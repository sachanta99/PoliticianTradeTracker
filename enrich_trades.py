"""
Adds clean fields to raw House and Senate trade records, leaving the filed
values untouched:

  politician      one consistent name per member of Congress
  party, state    the member's party on the trade date, and their state
  derived_ticker  ticker worked out from the asset name when none was filed
  sector          company sector, or the kind of asset for bonds, funds, etc.
"""

import html
import io
import json
import logging
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

log = logging.getLogger(__name__)

LEGISLATORS_URL = "https://unitedstates.github.io/congress-legislators/legislators-{}.json"
SECTORS_URL = "https://raw.githubusercontent.com/JerBouma/FinanceDatabase/main/compression/{}.bz2"
SECTOR_CACHE = Path(".cache/sectors.json")
SECTOR_CACHE_DAYS = 30

NO_TICKER = ("", "--", "N/A", None)
FUND_SECTOR = "ETFs & Funds"
ASSET_TYPE_SECTORS = {
    # House asset type codes
    "GS": "Government Bonds", "CS": "Corporate Bonds", "CT": "Crypto", "HN": "Private Funds",
    # Senate asset types
    "Municipal Security": "Government Bonds", "Corporate Bond": "Corporate Bonds",
    "Cryptocurrency": "Crypto", "Commodities/Futures Contract": "Commodities",
}
STOCK_TYPES = ("ST", "OP", "Stock", "Stock Option", "", None)


# ── Members of Congress ───────────────────────────────────────────────────────

def _words(name: str) -> list[str]:
    name = unicodedata.normalize("NFD", name or "")
    name = "".join(c for c in name if unicodedata.category(c) != "Mn").lower()
    return re.findall(r"[a-z]+", name.replace("'", "").replace("’", ""))


def _parse_date(raw: str) -> date | None:
    try:
        return datetime.strptime(raw or "", "%m/%d/%Y").date()
    except ValueError:
        return None


def load_members() -> list[dict]:
    """Members of Congress who served since 2011, with their terms."""
    members = []
    for part in ("current", "historical"):
        r = requests.get(LEGISLATORS_URL.format(part), timeout=60)
        r.raise_for_status()
        members += [m for m in r.json() if m["terms"][-1]["end"] >= "2011"]
    for m in members:
        n = m["name"]
        m["display"] = n.get("official_full") or f"{n['first']} {n['last']}"
        m["last_words"] = _words(n["last"])
        m["first_words"] = set(_words(" ".join(
            [n["first"], n.get("middle", ""), n.get("nickname", ""), n.get("official_full", "")]))) - set(m["last_words"])
    log.info("Loaded %d members of Congress", len(members))
    return members


def find_member(members: list[dict], chamber: str, name: str, when: date,
                state: str = "", district: str = "") -> tuple[dict, dict] | None:
    """Return (member, term) for a filer, or None unless exactly one member fits."""
    words = _words(name)
    # Reports can be filed for a while after a member leaves office.
    earliest, latest = (when - timedelta(days=400)).isoformat(), (when + timedelta(days=60)).isoformat()
    found = {}
    for m in members:
        last = m["last_words"]
        if not any(words[i:i + len(last)] == last for i in range(len(words))):
            continue
        for term in m["terms"]:
            if (term["type"] == chamber and term["start"] <= latest and term["end"] >= earliest
                    and (not state or term["state"] == state)):
                found[m["id"]["bioguide"]] = (m, term)
    options = list(found.values())
    if len(options) > 1 and district.isdigit():
        options = [o for o in options if o[1].get("district") == int(district)] or options
    if len(options) > 1:
        scores = [len(o[0]["first_words"] & set(words)) for o in options]
        options = [o for o, score in zip(options, scores) if score == max(scores)]
    return options[0] if len(options) == 1 else None


def party_on(term: dict, when: date) -> str:
    """The member's party on a date, allowing for a switch within the term."""
    party = term.get("party", "")
    for a in term.get("party_affiliations", []):
        if a["start"] <= when.isoformat() <= a["end"]:
            party = a["party"]
    return {"Republican": "R", "Democrat": "D", "Independent": "I", "Libertarian": "L"}.get(party, party[:1])


def add_members(records: list[dict], members: list[dict], chamber: str, name_field: str) -> None:
    cache = {}
    unmatched = Counter()
    for r in records:
        traded, filed = _parse_date(r["transaction_date"]), _parse_date(r.get("disclosure_date"))
        when = filed if r.get("date_issue") or not traded else traded
        # A trade can predate the member's first term, so identify them by filing date.
        key = (r[name_field], r.get("state", ""), r.get("district", ""), filed or when)
        if key not in cache:
            cache[key] = find_member(members, chamber, r[name_field], filed or when,
                                     r.get("state", "") if chamber == "rep" else "", r.get("district", ""))
        if cache[key]:
            member, term = cache[key]
            in_office = [t for t in member["terms"] if t["start"] <= when.isoformat() <= t["end"]]
            r["politician"] = member["display"]
            r["party"] = party_on(in_office[-1] if in_office else term, when)
            r["state"] = term["state"]
        else:
            r["politician"], r["party"] = " ".join(r[name_field].split()), ""
            unmatched[r[name_field]] += 1
    log.info("Identified the member for %d/%d %s trades", len(records) - sum(unmatched.values()),
             len(records), "House" if chamber == "rep" else "Senate")
    if unmatched:
        log.warning("No member match: %s", dict(unmatched))


# ── Tickers and sectors ───────────────────────────────────────────────────────

def load_sectors() -> dict[str, str]:
    """Map US ticker to sector (funds map to FUND_SECTOR), cached for a month."""
    if SECTOR_CACHE.exists() and time.time() - SECTOR_CACHE.stat().st_mtime < SECTOR_CACHE_DAYS * 86400:
        return json.loads(SECTOR_CACHE.read_text(encoding="utf-8"))
    try:
        sectors = {}
        for table in ("etfs", "funds", "equities"):  # equities last, so they win any clash
            r = requests.get(SECTORS_URL.format(table), timeout=120)
            r.raise_for_status()
            df = pd.read_csv(io.BytesIO(r.content), compression="bz2", low_memory=False, keep_default_na=False)
            df = df[~df["symbol"].astype(str).str.contains(".", regex=False)]  # dotted = foreign listing
            for symbol, sector in zip(df["symbol"], df["sector"] if table == "equities" else [FUND_SECTOR] * len(df)):
                if sector or symbol not in sectors:
                    sectors[str(symbol)] = sector
    except (requests.RequestException, OSError, KeyError, ValueError) as e:
        log.warning("Could not download sectors: %s", e)
        return json.loads(SECTOR_CACHE.read_text(encoding="utf-8")) if SECTOR_CACHE.exists() else {}
    SECTOR_CACHE.parent.mkdir(exist_ok=True)
    SECTOR_CACHE.write_text(json.dumps(sectors), encoding="utf-8")
    log.info("Loaded sectors for %d tickers", len(sectors))
    return sectors


def sector_for(ticker: str, asset_type: str, sectors: dict[str, str]) -> str:
    if ticker not in NO_TICKER:
        symbol = ticker.strip().upper().replace(".", "-").replace("/", "-")
        for candidate in (symbol, re.split(r"[-$]", symbol)[0]):  # BRK-B, then BRK
            if sectors.get(candidate):
                return sectors[candidate]
    return ASSET_TYPE_SECTORS.get(asset_type, "Unknown")


def clean_text(raw: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(raw or "")).split())


def _company_key(name: str) -> str:
    """Reduce a company name to a comparable form, keeping any share class."""
    name = re.sub(r"\([^)]*\)", " ", clean_text(name).lower()).replace("&", " and ")
    name = re.sub(r"\bcl\b", "class", name)
    drop = {"inc", "incorporated", "corp", "corporation", "co", "company", "companies", "plc", "ltd", "limited",
            "the", "common", "stock", "shares", "ordinary", "cmn", "new", "com", "and"}
    return " ".join(w for w in re.findall(r"[a-z0-9]+", name) if w not in drop)


def build_name_index(records: list[dict]) -> dict[str, str]:
    """Map company name to ticker, for names always filed with the same ticker."""
    seen = defaultdict(Counter)
    for r in records:
        if r["ticker"] not in NO_TICKER and r.get("asset_type") in ("ST", "Stock"):
            seen[_company_key(r["asset_description"])][r["ticker"].strip().upper()] += 1
    return {name: next(iter(t)) for name, t in seen.items() if len(name) > 2 and len(t) == 1}


def derive_ticker(asset: str, known: set[str], names: dict[str, str]) -> str:
    """Work out a stock's ticker from its name; '' unless it is unambiguous."""
    asset = clean_text(asset)
    for pattern in (r"^([A-Za-z]{1,5}(?:\.[A-Za-z])?)$",       # "aapl"
                    r"^([A-Z]{1,5}(?:\.[A-Z])?)\s*-\s*[A-Z]",  # "AAPL - Apple Inc."
                    r"^([A-Z]{1,5})\s+(?:CALL|PUT)S?\b"):      # "SMCI CALL"
        m = re.search(pattern, asset)
        if m and m.group(1).upper() in known:
            return m.group(1).upper()
    if _company_key(asset) in names:
        return names[_company_key(asset)]
    m = re.search(r"\(([A-Z]{1,5}(?:\.[A-Z])?)\)$", asset)      # "Baxter International (BAX)"
    # "(DE)" after a company name usually means incorporated in Delaware.
    return m.group(1) if m and m.group(1) in known and m.group(1) not in ("DE", "MD", "NV") else ""


def enrich(house: list[dict], senate: list[dict]) -> None:
    """Add the clean fields to both chambers' records in place."""
    members = load_members()
    add_members(house, members, "rep", "representative")
    add_members(senate, members, "sen", "senator")

    sectors = load_sectors()
    records = house + senate
    names = build_name_index(records)
    known = {r["ticker"].strip().upper() for r in records if r["ticker"] not in NO_TICKER}
    known |= {s.replace("-", ".") for s in sectors}
    for r in records:
        r["asset_description"] = clean_text(r["asset_description"])
        r["derived_ticker"] = ""
        if r["ticker"] in NO_TICKER and r.get("asset_type") in STOCK_TYPES:
            r["derived_ticker"] = derive_ticker(r["asset_description"], known, names)
        r["sector"] = sector_for(r["derived_ticker"] or r["ticker"], r.get("asset_type"), sectors)
    log.info("Tickers worked out from names: %d; trades with a sector: %d/%d",
             sum(bool(r["derived_ticker"]) for r in records),
             sum(r["sector"] != "Unknown" for r in records), len(records))
