"""Runtime configuration, read from the environment (and an optional .env file)."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

MODEL = "claude-opus-5-5"
DB_PATH = Path(os.getenv("JAIDEN_DB", str(ROOT / "jaiden.db")))
IDS_PATH = ROOT / ".jaiden_ids.json"
ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
SNAPSHOTS_ENABLED = os.getenv("JAIDEN_SNAPSHOTS", "1") == "1"
MONTHLY_ODDS_BUDGET = int(os.getenv("JAIDEN_MONTHLY_ODDS_BUDGET", "450"))
HTTP_TIMEOUT = float(os.getenv("JAIDEN_HTTP_TIMEOUT", "20"))
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

SPORTS = ("nfl", "nba", "mlb")

# Hosts Jaiden's built-in web_search / web_fetch may reach (sandbox networking is "limited").
WEB_HOSTS = [
    "espn.com", "www.espn.com",
    "rotowire.com", "www.rotowire.com",
    "covers.com", "www.covers.com",
    "actionnetwork.com", "www.actionnetwork.com",
    "baseball-reference.com", "www.baseball-reference.com",
    "pro-football-reference.com", "www.pro-football-reference.com",
    "basketball-reference.com", "www.basketball-reference.com",
    "fangraphs.com", "www.fangraphs.com",
    "mlb.com", "www.mlb.com",
    "nba.com", "www.nba.com",
    "nfl.com", "www.nfl.com",
    "cbssports.com", "www.cbssports.com",
    "underdogfantasy.com",
    "swishanalytics.com", "www.swishanalytics.com",
]
WEB_DOMAINS = sorted({h.removeprefix("www.") for h in WEB_HOSTS})
