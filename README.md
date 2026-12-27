# Politician Trade Tracker

See the stock trades reported by members of Congress and President Trump, using free public records.
Runs on your own computer as a web page, with an optional Excel report.

- Filter by ticker, politician, party, source or date
- Filter each main table by its own columns
- See trades over time, by politician and by asset
- Download the filtered trades as CSV

## Screenshots

**The whole page filtered to one ticker, here NVDA**

![Trade totals and recent NVDA trades, with filters on the left](docs/images/overview.png)

**Trades over time and by politician**

![Line chart of estimated trade value and a table of politicians trading NVDA](docs/images/by-politician.png)

## How it works

![Public sources flow through refresh_all.py into the data folder, then to the Streamlit app and Excel report](architecture.svg)

[architecture.md](architecture.md) describes each file.

| Source | Covers |
|---|---|
| [House Clerk](https://disclosures-clerk.house.gov/FinancialDisclosure) | House trades, 2024 on |
| [Senate eFD](https://efdsearch.senate.gov) | Senate trades, 2021 on |
| [Senate Stock Watcher](https://github.com/timothycarambat/senate-stock-watcher-data) | Senate trades, 2012 to 2020 |
| [Open Cabinet](https://github.com/tbrown034/open-cabinet) | President Trump's trades, checked against the official list of reports at OGE |
| [congress-legislators](https://github.com/unitedstates/congress-legislators) | Members' names, parties and states |
| [FinanceDatabase](https://github.com/JerBouma/FinanceDatabase) | Company sectors |

## Set up

Needs Python 3.11 or later. These steps are for Windows PowerShell, run from this folder:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe refresh_all.py
```

The last step downloads the trades, which are not stored in this repo. The first run fetches thousands of
reports and takes much longer than later ones, which take a few minutes.

**Before you run it:** the Senate site requires users to accept its terms, and `refresh_all.py` accepts them for
you. By law these reports may not be used for commercial purposes, except by the news media. Read the terms on the
[Senate site](https://efdsearch.senate.gov/search/home/) first.

## Use

| To | Run |
|---|---|
| Open the app | `.venv\Scripts\streamlit.exe run streamlit_app.py`, then go to http://localhost:8501 |
| Get the latest trades | `.venv\Scripts\python.exe refresh_all.py`, then restart the app |
| Make an Excel report | `.venv\Scripts\python.exe tracker.py`; it is saved in `output\` |

The **Ticker** box and the other sidebar filters change the whole page. **Filter only this table by column**
changes only the table below it.

## Limits

- **Amounts are estimates.** Reports give a range, such as $1,001 to $15,000, not an exact figure.
- **Net Profit Est. is not real profit.** It is worked out from those estimates.
- **Trades appear late.** Members have up to 45 days to report a trade.
- **Some reports are missing.** Scanned House reports and paper Senate reports are not read.
- **Some details are worked out, not reported.** Sectors and some tickers are matched automatically and can be wrong.

For research only, not investment advice.
