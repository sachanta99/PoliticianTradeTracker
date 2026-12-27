---
description: Restart the Politician Trade Tracker Streamlit app
---

# Run: Politician Trade Tracker

Stops any running instance and starts the Streamlit app fresh.

## Steps

1. Kill any existing Streamlit/Python process on port 8501:

```powershell
Get-Process -Name python -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -like '*streamlit*' } |
  Stop-Process -Force -ErrorAction SilentlyContinue
```

2. Fetch all trade data and apply party affiliations (house + senate + party lookup in one step). This takes ~3 minutes on first run; subsequent runs are faster because House PDFs are cached in `.cache/house_ptrs/`:

```powershell
cd "c:\Users\s_ach\OneDrive\Documents\PoliticanTradeTracker"
.venv\Scripts\python.exe refresh_all.py
```

`refresh_all.py` does:
- Downloads party lookup from congress-legislators (current + historical, 12 000+ members)
- Fetches House PTR PDFs from House Clerk (2024, 2025, 2026) and parses trade data
- Downloads Senate trade data from GitHub archive (2012–2020)
- Applies party (R/D/I) to ~98% of records in both chambers
- Clears the file caches so Streamlit loads fresh data

3. Start the app:

```powershell
cd "c:\Users\s_ach\OneDrive\Documents\PoliticanTradeTracker"
Start-Process -FilePath ".venv\Scripts\streamlit.exe" -ArgumentList "run streamlit_app.py" -WindowStyle Normal
```

4. Wait up to 15 seconds for it to respond, polling every 2 seconds:

```powershell
$ready = $false
for ($i = 0; $i -lt 8; $i++) {
    Start-Sleep -Seconds 2
    try {
        $r = Invoke-WebRequest -Uri "http://localhost:8501" -TimeoutSec 5 -UseBasicParsing
        if ($r.StatusCode -eq 200) { $ready = $true; break }
    } catch {}
}
if ($ready) { "App is up at http://localhost:8501" }
else { "App may still be starting — check http://localhost:8501" }
```

5. Report how many trades were loaded and confirm the URL.

## Notes

- The venv is at `.venv\` inside the project directory.
- Default port is 8501. If something else is on 8501, Streamlit auto-picks 8502.
- Senate 2021+ data requires `efdsearch.senate.gov` which is periodically under maintenance — not included in the refresh.
- Executive data (`data/executive_trades.json`) is maintained manually and is not auto-refreshed.
