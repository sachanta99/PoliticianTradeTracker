"""CLI launcher for Politician Trade Tracker.

This wrapper lets you run:
  python tracker.py
  python tracker.py --schedule
"""

from pathlib import Path
import runpy


if __name__ == "__main__":
    target = Path(__file__).with_name("PoliticianTradeTracker.py")
    runpy.run_path(str(target), run_name="__main__")
