# Architecture

![Public sources flow through refresh_all.py into the data folder, then to the Streamlit app and Excel report](architecture.svg)

| File | What it does |
|---|---|
| `refresh_all.py` | Runs every download below, then saves the results in `data/` |
| `fetch_house_ptr.py` | Reads House trade reports (PDFs) from the House Clerk, 2024 on |
| `fetch_senate_ptr.py` | Reads Senate reports from the Senate eFD site, 2021 on. `refresh_all.py` adds a public archive for 2012–2020. |
| `fetch_executive.py` | Gets Trump's trades from Open Cabinet and checks them against the list of official reports at OGE |
| `enrich_trades.py` | Adds clean names, parties, states, tickers and sectors |
| `PoliticianTradeTracker.py` | Loads and combines all trades; also writes the Excel report |
| `streamlit_app.py` | The web page, at http://localhost:8501 |

Scanned or handwritten House reports and paper Senate reports are not read. The House ones are listed in
`data/house_scanned_filings.json`.
