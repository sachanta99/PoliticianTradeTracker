"""
Politician Stock Trade Tracker
================================
Fetches daily congressional stock disclosures from two free public sources:
  • House: https://house-stock-watcher-data.s3-us-east-2.amazonaws.com/data/all_transactions.json
  • Senate: https://senate-stock-watcher-data.s3-us-east-2.amazonaws.com/aggregate/all_transactions.json

Outputs a formatted Excel workbook with:
  - All Trades sheet   (full history, colour-coded buy/sell)
  - Recent Trades      (last N days, highlighted)
  - By Politician      (one row per politician with trade counts & value)
  - By Stock           (most-traded tickers across all politicians)
  - Summary            (stats, last-run info)

Run once:     python tracker.py
Run on cron:  python tracker.py --schedule   (runs every day at 06:00)
"""

import argparse
import json
import logging
import os
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

import requests
import schedule
from openpyxl import Workbook
from openpyxl.styles import (Alignment, Border, Font, PatternFill, Side)
from openpyxl.utils import get_column_letter

# ── Config ─────────────────────────────────────────────────────────────────────
HOUSE_URL  = "https://house-stock-watcher-data.s3-us-east-2.amazonaws.com/data/all_transactions.json"
SENATE_URL = "https://raw.githubusercontent.com/timothycarambat/senate-stock-watcher-data/master/aggregate/all_transactions.json"

# Optional user-provided mirrors (comma-separated URLs)
# Example:
#   set POLITRACKER_HOUSE_URLS=https://mirror1/house.json,https://mirror2/house.json
#   set POLITRACKER_SENATE_URLS=https://mirror1/senate.json
HOUSE_URL_FALLBACKS = [
    "https://house-stock-watcher-data.s3-us-west-2.amazonaws.com/data/all_transactions.json",
]
SENATE_URL_FALLBACKS = [
    "https://senate-stock-watcher-data.s3-us-west-2.amazonaws.com/aggregate/all_transactions.json",
    "https://raw.githubusercontent.com/timothycarambat/senate-stock-watcher-data/master/aggregate/all_transactions.json",
]

# Optional local file fallbacks (JSON arrays).
HOUSE_LOCAL_FALLBACK = Path("data/house_trades.json")
SENATE_LOCAL_FALLBACK = Path("data/senate_trades.json")
EXECUTIVE_OGE_FILE = Path("data/executive_trades_oge.json")   # from fetch_executive.py
EXECUTIVE_LOCAL_FALLBACK = Path("data/executive_trades.json")  # maintained by hand; used if the above is missing

OUTPUT_DIR        = Path("output")
RECENT_DAYS       = 14          # trades filed within this many days are "recent"
REQUEST_TIMEOUT   = 30
CACHE_DIR         = Path(".cache")
CACHE_TTL_HOURS   = 6           # re-download source data after this many hours

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Colour palette ─────────────────────────────────────────────────────────────
C = {
    "hdr_buy":      "1F6B3A",   "hdr_sell":     "8B1A1A",
    "hdr_neutral":  "1A3A6B",   "hdr_recent":   "7B4F00",
    "hdr_white":    "FFFFFF",
    "buy_light":    "EAF4EE",   "sell_light":   "FAF0F0",
    "recent_hl":    "FFF3CD",   "recent_border":"E6A817",
    "alt_blue":     "EEF2FA",   "alt_gray":     "F5F5F5",
    "total_bg":     "C8E6C9",   "total_sell_bg":"FFCDD2",
    "total_blue":   "C5D8F5",   "note_bg":      "FFF9C4",
    "rep_bg":       "FFE8E8",   "dem_bg":       "E8EEFF",
    "ind_bg":       "F0F0F0",
    "green_text":   "1F6B3A",   "red_text":     "8B1A1A",
}

def hex_fill(hex_str):
    return PatternFill("solid", start_color=hex_str, fgColor=hex_str)

def hdr_font(color="FFFFFF"):
    return Font(name="Arial", bold=True, color=color, size=11)

def body_font(bold=False, color="000000"):
    return Font(name="Arial", bold=bold, size=10, color=color)

thin  = Side(style="thin",   color="D0D0D0")
thick = Side(style="medium", color="AAAAAA")
std_border   = Border(left=thin,  right=thin,  top=thin,  bottom=thin)
thick_border = Border(left=thick, right=thick, top=thick, bottom=thick)
center = Alignment(horizontal="center", vertical="center", wrap_text=False)
left   = Alignment(horizontal="left",   vertical="center", wrap_text=False)
wrap   = Alignment(horizontal="left",   vertical="top",    wrap_text=True)

# ── Data fetching ──────────────────────────────────────────────────────────────
def _cache_path(name):
    CACHE_DIR.mkdir(exist_ok=True)
    return CACHE_DIR / f"{name}.json"

def _cache_last_modified(path):
    if not path.exists():
        return "never"
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")

def _cache_valid(path):
    if not path.exists():
        return False
    age = time.time() - path.stat().st_mtime
    return age < CACHE_TTL_HOURS * 3600

def _env_url_list(var_name):
    raw = os.getenv(var_name, "")
    return [u.strip() for u in raw.split(",") if u.strip()]

def _dedupe_keep_order(items):
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            out.append(item)
            seen.add(item)
    return out

def _extract_xml_endpoint(resp):
    """Extract S3 redirect endpoint from XML body, if present."""
    ctype = (resp.headers.get("content-type") or "").lower()
    body = resp.text or ""
    if "xml" not in ctype and not body.lstrip().startswith("<?xml"):
        return None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    endpoint = root.findtext("Endpoint")
    return endpoint.strip() if endpoint else None

def _rewrite_to_endpoint(url, endpoint):
    """Rewrite URL host to the endpoint host while keeping the same path/query."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, endpoint, parts.path, parts.query, parts.fragment))

def _preview_text(text, n=180):
    return (text or "").strip().replace("\n", " ")[:n]

def _is_local_source(source):
    s = str(source).strip()
    return s.lower().startswith("file://") or Path(s).exists()

def _to_local_path(source):
    s = str(source).strip()
    if s.lower().startswith("file://"):
        # file:///C:/path/file.json -> C:/path/file.json
        parsed = urlsplit(s)
        return Path(unquote(parsed.path.lstrip("/")))
    return Path(s)

def fetch_json(urls, cache_name):
    path = _cache_path(cache_name)
    # Prefer explicit local sources over cache so manual file updates take effect immediately.
    local_sources = [src for src in _dedupe_keep_order(urls) if _is_local_source(src)]
    for source in local_sources:
        path_local = _to_local_path(source)
        if not path_local.exists():
            continue
        log.info("Loading local source %s …", path_local)
        try:
            with open(path_local, encoding="utf-8") as f:
                data = json.load(f)
            with open(path, "w") as f:
                json.dump(data, f)
            log.info("Loaded %d records from local source for %s", len(data) if isinstance(data, list) else "?", cache_name)
            return data
        except Exception as e:
            log.warning("Local source failed: %s -> %s", source, e)

    if _cache_valid(path):
        log.info("Cache hit: %s", cache_name)
        with open(path) as f:
            return json.load(f)
    errors = []
    for source in _dedupe_keep_order(urls):
        if _is_local_source(source):
            path_local = _to_local_path(source)
            log.info("Loading local source %s …", path_local)
            try:
                with open(path_local, encoding="utf-8") as f:
                    data = json.load(f)
                with open(path, "w") as f:
                    json.dump(data, f)
                log.info("Loaded %d records from local source for %s", len(data) if isinstance(data, list) else "?", cache_name)
                return data
            except Exception as e:
                msg = f"{source} -> {e}"
                errors.append(msg)
                log.warning("Source failed: %s", msg)
                continue

        url = str(source).strip()
        log.info("Fetching %s …", url)
        try:
            r = requests.get(url, timeout=REQUEST_TIMEOUT)

            # S3 may return a PermanentRedirect XML response with an Endpoint hint.
            if r.status_code in (301, 307, 308):
                endpoint = _extract_xml_endpoint(r)
                if endpoint:
                    redirected_url = _rewrite_to_endpoint(url, endpoint)
                    log.warning("Redirect hint from source; retrying %s", redirected_url)
                    r = requests.get(redirected_url, timeout=REQUEST_TIMEOUT)

            r.raise_for_status()

            ctype = (r.headers.get("content-type") or "").lower()
            if "json" not in ctype and not (r.text or "").lstrip().startswith(("[", "{")):
                raise ValueError(
                    f"Unexpected content-type '{ctype or 'unknown'}' with body preview: '{_preview_text(r.text)}'"
                )

            data = r.json()
            with open(path, "w") as f:
                json.dump(data, f)
            log.info("Fetched %d records from %s", len(data) if isinstance(data, list) else "?", cache_name)
            return data
        except Exception as e:
            msg = f"{url} -> {e}"
            errors.append(msg)
            log.warning("Source failed: %s", msg)

    if path.exists():
        log.warning("All sources failed for %s; using stale cache (last updated %s)", cache_name, _cache_last_modified(path))
        with open(path) as f:
            return json.load(f)

    err_text = "\n  - ".join(errors) if errors else "No URLs provided"
    raise RuntimeError(
        f"Unable to fetch {cache_name} from any source.\n"
        f"Tried:\n  - {err_text}\n"
        f"You can set POLITRACKER_HOUSE_URLS / POLITRACKER_SENATE_URLS with comma-separated mirror URLs."
    )

# ── Data normalisation ─────────────────────────────────────────────────────────
AMOUNT_MAP = {
    "$1,001 - $15,000":      8_000,
    "$15,001 - $50,000":    32_500,
    "$50,001 - $100,000":   75_000,
    "$100,001 - $250,000":  175_000,
    "$250,001 - $500,000":  375_000,
    "$500,001 - $1,000,000":750_000,
    "$1,000,001 - $5,000,000": 3_000_000,
    "$5,000,001 - $25,000,000":15_000_000,
    "$25,000,001 - $50,000,000":37_500_000,
    "Over $50,000,000":     50_000_000,
    "Spouse/DC Over $1,000,000": 1_000_000,
}

def parse_amount(raw):
    """Return midpoint of the disclosed range, or 0."""
    if not raw:
        return 0
    raw = str(raw).strip()
    if raw in AMOUNT_MAP:
        return AMOUNT_MAP[raw]
    # Try to parse exact dollar values like "$360.00"
    clean = raw.replace("$", "").replace(",", "").strip()
    try:
        return float(clean)
    except ValueError:
        return 0

def parse_date(raw):
    """Return a date object or None."""
    if not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(str(raw)[:10], fmt[:len(fmt)]).date()
        except ValueError:
            continue
    return None

def normalise_type(raw):
    r = str(raw or "").lower()
    if "sale" in r or "sell" in r:
        return "Sell"
    if "purchase" in r or "buy" in r or "bought" in r:
        return "Buy"
    if "exchange" in r:
        return "Exchange"
    return raw.title() if raw else "Unknown"

def clean_ticker(raw):
    if not raw or str(raw).strip() in ("--", "N/A", ""):
        return "N/A"
    return str(raw).strip().upper()

def normalise_house(records):
    out = []
    for r in records:
        t = {
            "chamber":    "House",
            "politician": r.get("politician") or r.get("representative", "Unknown"),
            "party":      r.get("party", ""),
            "state":      r.get("state", ""),
            "ticker":     clean_ticker(r.get("derived_ticker") or r.get("ticker")),
            "asset":      r.get("asset_description", r.get("ticker", "")),
            "asset_sector": r.get("sector", r.get("industry", "Unknown")),
            "type":       normalise_type(r.get("type")),
            "amount_raw": r.get("amount", ""),
            "amount":     parse_amount(r.get("amount")),
            # An impossible date is kept as reported, but not used as the trade date.
            "trade_date": None if r.get("date_issue") else parse_date(r.get("transaction_date")),
            "filed_date": parse_date(r.get("disclosure_date")),
            "date_issue": f"{r.get('transaction_date')}: {r['date_issue']}" if r.get("date_issue") else "",
            "district":   r.get("district", ""),
            "cap_gains_over_200": r.get("cap_gains_over_200", ""),
        }
        out.append(t)
    return out

def normalise_senate(records):
    out = []
    for r in records:
        trades = r.get("transactions", [r])
        for t_raw in trades:
            t = {
                "chamber":    "Senate",
                "politician": r.get("politician") or r.get("senator", t_raw.get("senator", "Unknown")),
                "party":      r.get("party", t_raw.get("party", "")),
                "state":      r.get("state", t_raw.get("state", "")),
                "ticker":     clean_ticker(t_raw.get("derived_ticker") or t_raw.get("ticker")),
                "asset":      t_raw.get("asset_description", t_raw.get("ticker", "")),
                "asset_sector": t_raw.get("sector", t_raw.get("industry", "Unknown")),
                "type":       normalise_type(t_raw.get("type")),
                "amount_raw": t_raw.get("amount", ""),
                "amount":     parse_amount(t_raw.get("amount")),
                "trade_date": parse_date(t_raw.get("transaction_date")),
                "filed_date": parse_date(t_raw.get("disclosure_date", t_raw.get("date"))),
                "district":   "",
                "cap_gains_over_200": "",
            }
            out.append(t)
    return out

def load_normalized_local_trades(path):
    """Load already-normalized trades from a local JSON file.

    Expected item keys match the internal normalized schema used by this script.
    Missing keys are backfilled with safe defaults.
    """
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)

    out = []
    for r in raw if isinstance(raw, list) else []:
        out.append({
            "chamber": r.get("chamber", "Executive"),
            "politician": r.get("politician", "Unknown"),
            "party": r.get("party", ""),
            "state": r.get("state", ""),
            "ticker": clean_ticker(r.get("ticker", "N/A")),
            "asset": r.get("asset", ""),
            "asset_sector": r.get("asset_sector", "Unknown"),
            "type": normalise_type(r.get("type", "Unknown")),
            "amount_raw": r.get("amount_raw", ""),
            "amount": parse_amount(r.get("amount_raw")) if not r.get("amount") else r.get("amount"),
            "trade_date": None if r.get("date_issue") else parse_date(r.get("trade_date")),
            "date_issue": r.get("date_issue", ""),
            "filed_date": parse_date(r.get("filed_date")),
            "district": r.get("district", ""),
            "cap_gains_over_200": r.get("cap_gains_over_200", ""),
        })
    return out

def load_all_trades():
    house_urls = [HOUSE_URL] + HOUSE_URL_FALLBACKS + _env_url_list("POLITRACKER_HOUSE_URLS")
    senate_urls = [SENATE_URL] + SENATE_URL_FALLBACKS + _env_url_list("POLITRACKER_SENATE_URLS")
    if HOUSE_LOCAL_FALLBACK.exists():
        house_urls.append(str(HOUSE_LOCAL_FALLBACK))
    if SENATE_LOCAL_FALLBACK.exists():
        senate_urls.append(str(SENATE_LOCAL_FALLBACK))
    house_raw  = fetch_json(house_urls,  "house_trades")
    senate_raw = fetch_json(senate_urls, "senate_trades")
    executive_file = EXECUTIVE_OGE_FILE if EXECUTIVE_OGE_FILE.exists() else EXECUTIVE_LOCAL_FALLBACK
    executive_local = load_normalized_local_trades(executive_file)
    if executive_local:
        log.info("Loaded %d executive trades from %s", len(executive_local), executive_file)
    trades = normalise_house(house_raw) + normalise_senate(senate_raw) + executive_local
    # Sort newest first by filed date then trade date
    trades.sort(key=lambda x: (x["filed_date"] or date.min), reverse=True)
    log.info("Total normalised trades: %d", len(trades))
    return trades

# ── Excel helpers ──────────────────────────────────────────────────────────────
def apply_hdr(ws, fill_hex, font_color="FFFFFF"):
    fill = hex_fill(fill_hex)
    font = hdr_font(font_color)
    for cell in ws[1]:
        cell.fill      = fill
        cell.font      = font
        cell.alignment = center
        cell.border    = std_border
    ws.row_dimensions[1].height = 22

def style_data_row(ws, row_idx, alt_fill_hex=None, font_color="000000"):
    fill = hex_fill(alt_fill_hex) if (alt_fill_hex and row_idx % 2 == 0) else None
    for cell in ws[row_idx]:
        cell.font      = body_font(color=font_color)
        cell.border    = std_border
        cell.alignment = left if cell.column == 1 else center
        if fill:
            cell.fill = fill

def set_widths(ws, widths):
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

def freeze(ws, cell="A2"):
    ws.freeze_panes = cell

def add_autofilter(ws):
    ws.auto_filter.ref = ws.dimensions

def fmt_date(d):
    return d.strftime("%Y-%m-%d") if d else ""

def party_fill(party):
    p = str(party).upper()
    if p.startswith("R"):
        return hex_fill(C["rep_bg"])
    if p.startswith("D"):
        return hex_fill(C["dem_bg"])
    return hex_fill(C["ind_bg"])

def is_recent(trade, cutoff):
    d = trade.get("filed_date") or trade.get("trade_date")
    return d is not None and d >= cutoff

# ── Sheet builders ─────────────────────────────────────────────────────────────
ALL_COLS    = ["Chamber","Politician","Party","State","Ticker","Asset Description",
               "Trade Type","Trade Date","Filed Date","Amount Range","Amount (Mid $)","Days Since Filed"]
RECENT_COLS = ALL_COLS + ["🔔 Recent?"]

def write_all_trades(wb, trades, cutoff):
    ws = wb.create_sheet("All Trades")
    ws.append(ALL_COLS)
    apply_hdr(ws, C["hdr_neutral"])

    today = date.today()
    for i, t in enumerate(trades, 2):
        filed = t["filed_date"]
        days_since = (today - filed).days if filed else ""
        row = [
            t["chamber"], t["politician"], t["party"], t["state"],
            t["ticker"], t["asset"][:60] if t["asset"] else "",
            t["type"], fmt_date(t["trade_date"]), fmt_date(t["filed_date"]),
            t["amount_raw"], t["amount"] or 0, days_since,
        ]
        ws.append(row)

        # colour by trade type
        if t["type"] == "Buy":
            base_fill = C["buy_light"]
            amt_color = C["green_text"]
        elif t["type"] == "Sell":
            base_fill = C["sell_light"]
            amt_color = C["red_text"]
        else:
            base_fill = C["alt_gray"]
            amt_color = "000000"

        style_data_row(ws, i, base_fill if i % 2 == 0 else None)

        # recent highlight overrides row fill
        if is_recent(t, cutoff):
            for col in range(1, len(ALL_COLS) + 1):
                cell = ws.cell(row=i, column=col)
                cell.fill   = hex_fill(C["recent_hl"])
                cell.border = Border(
                    left=Side(style="thin", color=C["recent_border"]),
                    right=Side(style="thin", color=C["recent_border"]),
                    top=Side(style="thin", color=C["recent_border"]),
                    bottom=Side(style="thin", color=C["recent_border"]),
                )

        # amount colour
        ws.cell(row=i, column=11).font = body_font(bold=True, color=amt_color)
        ws.cell(row=i, column=11).number_format = '$#,##0'

    set_widths(ws, [8, 26, 6, 6, 8, 40, 10, 12, 12, 26, 16, 14])
    freeze(ws)
    add_autofilter(ws)
    log.info("All Trades sheet: %d rows", len(trades))
    return ws


def write_recent_trades(wb, trades, cutoff):
    ws = wb.create_sheet("Recent Trades 🔔")
    recent = [t for t in trades if is_recent(t, cutoff)]
    ws.append(ALL_COLS)
    apply_hdr(ws, C["hdr_recent"])

    today = date.today()
    for i, t in enumerate(recent, 2):
        filed = t["filed_date"]
        days_since = (today - filed).days if filed else ""
        row = [
            t["chamber"], t["politician"], t["party"], t["state"],
            t["ticker"], t["asset"][:60] if t["asset"] else "",
            t["type"], fmt_date(t["trade_date"]), fmt_date(t["filed_date"]),
            t["amount_raw"], t["amount"] or 0, days_since,
        ]
        ws.append(row)

        for col in range(1, len(ALL_COLS) + 1):
            cell = ws.cell(row=i, column=col)
            cell.fill   = hex_fill(C["recent_hl"])
            cell.border = Border(
                left=Side(style="thin", color=C["recent_border"]),
                right=Side(style="thin", color=C["recent_border"]),
                top=Side(style="thin", color=C["recent_border"]),
                bottom=Side(style="thin", color=C["recent_border"]),
            )
            cell.font      = body_font()
            cell.alignment = left if col == 1 else center

        ws.cell(row=i, column=11).font = body_font(
            bold=True,
            color=C["green_text"] if t["type"] == "Buy" else C["red_text"]
        )
        ws.cell(row=i, column=11).number_format = '$#,##0'

    set_widths(ws, [8, 26, 6, 6, 8, 40, 10, 12, 12, 26, 16, 14])
    freeze(ws)
    add_autofilter(ws)
    log.info("Recent Trades sheet: %d rows (last %d days)", len(recent), RECENT_DAYS)
    return ws


def write_by_politician(wb, trades):
    ws = wb.create_sheet("By Politician")
    headers = ["Politician","Chamber","Party","State",
               "Total Trades","Buys","Sells","Total Value ($)",
               "Buy Value ($)","Sell Value ($)","Most Recent Trade","Most Traded Ticker"]
    ws.append(headers)
    apply_hdr(ws, C["hdr_neutral"])

    from collections import defaultdict, Counter
    stats = defaultdict(lambda: {
        "chamber":"","party":"","state":"",
        "buys":0,"sells":0,"total":0,
        "buy_val":0,"sell_val":0,"total_val":0,
        "latest": date.min, "tickers": Counter(),
    })

    for t in trades:
        k = t["politician"]
        s = stats[k]
        s["chamber"] = t["chamber"]
        s["party"]   = t["party"]
        s["state"]   = t["state"]
        s["total"]  += 1
        if t["type"] == "Buy":
            s["buys"]    += 1
            s["buy_val"] += t["amount"]
        elif t["type"] == "Sell":
            s["sells"]    += 1
            s["sell_val"] += t["amount"]
        s["total_val"] += t["amount"]
        d = t["filed_date"] or t["trade_date"]
        if d and d > s["latest"]:
            s["latest"] = d
        if t["ticker"] not in ("N/A", ""):
            s["tickers"][t["ticker"]] += 1

    sorted_pols = sorted(stats.items(), key=lambda x: x[1]["total_val"], reverse=True)

    for i, (name, s) in enumerate(sorted_pols, 2):
        latest = s["latest"].strftime("%Y-%m-%d") if s["latest"] != date.min else ""
        top_ticker = s["tickers"].most_common(1)[0][0] if s["tickers"] else ""
        row = [
            name, s["chamber"], s["party"], s["state"],
            s["total"], s["buys"], s["sells"], s["total_val"],
            s["buy_val"], s["sell_val"], latest, top_ticker,
        ]
        ws.append(row)

        # party-colour the row
        pfill = party_fill(s["party"])
        for col in range(1, len(headers) + 1):
            cell = ws.cell(row=i, column=col)
            cell.fill      = pfill
            cell.font      = body_font()
            cell.border    = std_border
            cell.alignment = left if col == 1 else center

        for col in (8, 9, 10):
            ws.cell(row=i, column=col).number_format = '$#,##0'

    # Legend
    leg_row = len(sorted_pols) + 3
    for r, (label, clr) in enumerate(
        [("Republican", C["rep_bg"]), ("Democrat", C["dem_bg"]), ("Independent", C["ind_bg"])], leg_row
    ):
        c = ws.cell(row=r, column=1, value=label)
        c.fill   = hex_fill(clr)
        c.font   = body_font(bold=True)
        c.border = std_border
        c.alignment = center

    set_widths(ws, [26, 8, 8, 6, 12, 8, 8, 18, 16, 16, 16, 14])
    freeze(ws)
    add_autofilter(ws)
    log.info("By Politician sheet: %d politicians", len(sorted_pols))
    return ws


def write_by_stock(wb, trades):
    ws = wb.create_sheet("By Stock")
    headers = ["Ticker","Total Trades","Buys","Sells","Total Value ($)",
               "Politicians Trading","Most Recent Trade","Buy Value ($)","Sell Value ($)"]
    ws.append(headers)
    apply_hdr(ws, C["hdr_neutral"])

    from collections import defaultdict
    stats = defaultdict(lambda: {
        "buys":0,"sells":0,"total":0,
        "buy_val":0,"sell_val":0,"total_val":0,
        "politicians": set(), "latest": date.min,
    })

    for t in trades:
        k = t["ticker"]
        if k in ("N/A", "", "--"):
            continue
        s = stats[k]
        s["total"]  += 1
        if t["type"] == "Buy":
            s["buys"]    += 1
            s["buy_val"] += t["amount"]
        elif t["type"] == "Sell":
            s["sells"]    += 1
            s["sell_val"] += t["amount"]
        s["total_val"] += t["amount"]
        s["politicians"].add(t["politician"])
        d = t["filed_date"] or t["trade_date"]
        if d and d > s["latest"]:
            s["latest"] = d

    sorted_stocks = sorted(stats.items(), key=lambda x: x[1]["total"], reverse=True)

    for i, (ticker, s) in enumerate(sorted_stocks, 2):
        latest = s["latest"].strftime("%Y-%m-%d") if s["latest"] != date.min else ""
        row = [
            ticker, s["total"], s["buys"], s["sells"], s["total_val"],
            len(s["politicians"]), latest, s["buy_val"], s["sell_val"],
        ]
        ws.append(row)
        alt = C["alt_blue"] if i % 2 == 0 else None
        style_data_row(ws, i, alt)
        ws.cell(row=i, column=5).number_format = '$#,##0'
        ws.cell(row=i, column=8).number_format = '$#,##0'
        ws.cell(row=i, column=9).number_format = '$#,##0'
        ws.cell(row=i, column=2).font = body_font(bold=True)

    set_widths(ws, [10, 12, 8, 8, 18, 18, 16, 16, 16])
    freeze(ws)
    add_autofilter(ws)
    log.info("By Stock sheet: %d unique tickers", len(sorted_stocks))
    return ws


def write_summary(wb, trades, cutoff, run_time):
    ws = wb.create_sheet("Summary", 0)   # insert as first sheet
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 28
    ws.column_dimensions["C"].width = 28

    def hrow(row, text, fill_hex):
        c = ws.cell(row=row, column=1, value=text)
        c.fill = hex_fill(fill_hex)
        c.font = Font(name="Arial", bold=True, color="FFFFFF", size=12)
        c.alignment = left
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
        ws.row_dimensions[row].height = 20

    def drow(row, label, val, fmt=None):
        lc = ws.cell(row=row, column=1, value=label)
        lc.font = body_font(bold=True)
        lc.alignment = left
        lc.border = std_border
        if row % 2 == 0:
            lc.fill = hex_fill(C["alt_blue"])

        vc = ws.cell(row=row, column=2, value=val)
        vc.font = body_font()
        vc.alignment = center
        vc.border = std_border
        if fmt:
            vc.number_format = fmt
        if row % 2 == 0:
            vc.fill = hex_fill(C["alt_blue"])

    today = date.today()
    recent = [t for t in trades if is_recent(t, cutoff)]
    buys  = [t for t in trades if t["type"] == "Buy"]
    sells = [t for t in trades if t["type"] == "Sell"]
    total_val = sum(t["amount"] for t in trades)

    from collections import Counter
    pol_count = len(set(t["politician"] for t in trades))
    top_pol   = Counter(t["politician"] for t in trades).most_common(1)
    top_stock = Counter(t["ticker"] for t in trades if t["ticker"] not in ("N/A","")).most_common(1)

    hrow(1, "📊 Politician Trade Tracker — Summary", C["hdr_neutral"])
    drow(2,  "Last updated",              run_time)
    drow(3,  "Data as of",                today.strftime("%Y-%m-%d"))
    drow(4,  "Recent window",             f"Last {RECENT_DAYS} days (since {cutoff})")
    hrow(6,  "Trade Counts", C["hdr_neutral"])
    drow(7,  "Total trades",              len(trades))
    drow(8,  "Recent trades (filed)",     len(recent))
    drow(9,  "Total buys",                len(buys))
    drow(10, "Total sells",               len(sells))
    drow(11, "Unique politicians",        pol_count)
    drow(12, "Most active politician",    top_pol[0][0] if top_pol else "")
    drow(13, "Most traded ticker",        top_stock[0][0] if top_stock else "")
    hrow(15, "Value Estimates (mid-range)", C["hdr_neutral"])
    drow(16, "Total disclosed value",     total_val, '$#,##0')
    drow(17, "Total buy value",           sum(t["amount"] for t in buys), '$#,##0')
    drow(18, "Total sell value",          sum(t["amount"] for t in sells), '$#,##0')
    hrow(20, "Data Sources", C["hdr_neutral"])
    drow(21, "House source",   HOUSE_URL)
    drow(22, "Senate source",  SENATE_URL)
    drow(23, "STOCK Act",      "Disclosures required within 30-45 days of transaction")
    drow(24, "OGE 278-T",      "Used for executive branch (e.g. President)")

    # Disclaimer
    ws.merge_cells("A26:C28")
    disc = ws.cell(row=26, column=1,
        value="⚠ DISCLAIMER: All trade values are midpoints of disclosed ranges, not exact figures. "
              "Disclosures may lag by up to 45 days. Data is sourced from public STOCK Act filings. "
              "This tool is for informational purposes only and does not constitute financial advice. "
              "No wrongdoing is implied by any trade listed.")
    disc.font      = Font(name="Arial", italic=True, size=9, color="555555")
    disc.alignment = wrap
    disc.fill      = hex_fill(C["note_bg"])
    disc.border    = std_border
    ws.row_dimensions[26].height = 60

    ws.freeze_panes = "A2"
    log.info("Summary sheet written")
    return ws

# ── Main build ─────────────────────────────────────────────────────────────────
def build_excel(trades):
    today    = date.today()
    cutoff   = today - timedelta(days=RECENT_DAYS)
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    wb = Workbook()
    # Remove default sheet
    del wb[wb.sheetnames[0]]

    write_summary(wb, trades, cutoff, run_time)
    write_recent_trades(wb, trades, cutoff)
    write_all_trades(wb, trades, cutoff)
    write_by_politician(wb, trades)
    write_by_stock(wb, trades)

    OUTPUT_DIR.mkdir(exist_ok=True)
    fname = OUTPUT_DIR / f"politician_trades_{today.strftime('%Y%m%d')}.xlsx"
    wb.save(fname)
    log.info("Saved → %s", fname)
    return fname

def run():
    log.info("─" * 60)
    log.info("Politician Trade Tracker  running …")
    trades = load_all_trades()
    path   = build_excel(trades)
    log.info("Done. Output: %s", path)
    return path

# ── Entry point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Politician Stock Trade Tracker")
    parser.add_argument("--schedule", action="store_true",
                        help="Run on a daily schedule at 06:00 local time")
    parser.add_argument("--time", default="06:00",
                        help="Time to run daily scheduler (HH:MM, default 06:00)")
    parser.add_argument("--recent-days", type=int, default=RECENT_DAYS,
                        help=f"Days to consider 'recent' (default {RECENT_DAYS})")
    args = parser.parse_args()

    RECENT_DAYS = args.recent_days

    if args.schedule:
        log.info("Scheduler mode: daily at %s", args.time)
        run()   # run immediately on start
        schedule.every().day.at(args.time).do(run)
        while True:
            schedule.run_pending()
            time.sleep(60)
    else:
        path = run()
        print(f"\n✅  Excel saved to: {path}")
