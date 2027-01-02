"""Runtime configuration, read from the environment (and an optional .env file)."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

MODEL = "claude-opus-5-5"  # model for single-user local mode (JAIDEN_LOCAL_AGENT picks which agent)

# --- hosting mode -------------------------------------------------------------------------------
# "local": one user on your own computer, no login or billing (the default).
# "saas":  accounts, Stripe plans and usage caps for paying customers (set this on Render).
MODE = os.getenv("JAIDEN_MODE", "local").strip().lower()
SAAS = MODE == "saas"
# Beta: the site says so and nobody can subscribe yet. Set JAIDEN_BETA=0 to open paid plans.
BETA = os.getenv("JAIDEN_BETA", "1").strip() != "0"
APP_URL = os.getenv("APP_URL", "http://localhost:8000").rstrip("/")
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}

# --- models: one Managed Agent per model, chosen by plan -----------------------------------------
MODELS = {"sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
LOCAL_AGENT = os.getenv("JAIDEN_LOCAL_AGENT", "opus")
# Rough average cost of one research question, for the admin dashboard's spend estimate (USD).
EST_COST_PER_QUESTION = {"sonnet": float(os.getenv("JAIDEN_COST_SONNET", "0.18")),
                         "opus": float(os.getenv("JAIDEN_COST_OPUS", "0.35"))}
# Hard cap on what one chat (one agent session) may cost, in USD; the platform stops new work at the cap. 0 = off.
SESSION_BUDGET = {"sonnet": float(os.getenv("JAIDEN_BUDGET_SONNET", "4")),
                  "opus": float(os.getenv("JAIDEN_BUDGET_OPUS", "8"))}
# Questions a free-trial user gets in the 7 days before the first charge.
TRIAL_QUESTIONS = int(os.getenv("JAIDEN_TRIAL_QUESTIONS", "25"))
# Spending kill switch: total questions allowed per UTC day across all users (0 = no limit).
DAILY_QUESTION_LIMIT = int(os.getenv("JAIDEN_DAILY_QUESTION_LIMIT", "0"))

# --- billing and email --------------------------------------------------------------------------
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
STRIPE_PORTAL_CONFIG = os.getenv("STRIPE_PORTAL_CONFIG", "").strip()
STRIPE_PRICES = {"pro": os.getenv("STRIPE_PRICE_PRO", "").strip(),
                 "pro_year": os.getenv("STRIPE_PRICE_PRO_YEAR", "").strip()}


def price_for(plan: str, interval: str = "month") -> str:
    """Stripe price id for a plan and billing interval ("month" or "year")."""
    return STRIPE_PRICES.get(plan if interval != "year" else f"{plan}_year", "")
TRIAL_DAYS = int(os.getenv("JAIDEN_TRIAL_DAYS", "7"))
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
EMAIL_FROM = os.getenv("JAIDEN_EMAIL_FROM", "Jaiden <onboarding@resend.dev>")
DB_PATH = Path(os.getenv("JAIDEN_DB", str(ROOT / "jaiden.db")))
CACHE_DIR = Path(os.getenv("JAIDEN_CACHE_DIR", str(ROOT / "data_cache")))
IDS_PATH = ROOT / ".jaiden_ids.json"
IDS_JSON = os.getenv("JAIDEN_IDS_JSON", "").strip()  # same content as .jaiden_ids.json, for hosted servers
ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
SNAPSHOTS_ENABLED = os.getenv("JAIDEN_SNAPSHOTS", "1") == "1"
MONTHLY_ODDS_BUDGET = int(os.getenv("JAIDEN_MONTHLY_ODDS_BUDGET", "450"))
HTTP_TIMEOUT = float(os.getenv("JAIDEN_HTTP_TIMEOUT", "20"))
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

SPORTS = ("nfl", "nba", "mlb", "nhl")
# Moneyline-first sports: the spread is a fixed +/-1.5 run/puck line, so no ATS work or key numbers.
ML_SPORTS = frozenset({"mlb", "nhl"})

# Books requested from The Odds API in saas mode: one shared list for every user, so the odds cache is
# shared too. Cost is 1 credit per market per 10 books. Override with a comma list in JAIDEN_ODDS_BOOKS.
ODDS_BOOKS = [b.strip() for b in os.getenv("JAIDEN_ODDS_BOOKS", ",".join([
    "pinnacle", "draftkings", "fanduel", "betmgm", "williamhill_us", "espnbet", "betrivers", "fanatics",
    "hardrockbet", "ballybet", "betparx", "fliff", "betonlineag", "bovada", "novig", "kalshi", "prophetx",
    "circasports", "prizepicks", "underdog",
])).split(",") if b.strip()]

# --- fair ("true") price, see jaiden/analytics/market.py ----------------------------------------------
# Player props: how much each book's no-vig probability counts. Books not listed can be bet but don't vote.
# Judgement from published studies that disagree with each other (Dec 2026), not a fit to our own results: compare
# with GET /api/admin/track/voters before changing them.
PROP_WEIGHTS = {"fanduel": 3, "novig": 3, "pinnacle": 2, "kalshi": 2, "draftkings": 2,
                "prophetx": 1, "betonlineag": 1, "circasports": 1}
PROP_MIN_WEIGHT = 4                  # total weight needed to judge a prop price
GAME_ANCHOR = "pinnacle"             # game lines: the true price when it is posted
GAME_REFERENCES = {"pinnacle": 1, "circasports": 1, "novig": 1, "betonlineag": 1}
MIN_VOTERS = 2                       # books needed for any blend
VOTER_HOLD_RANGE = (-2.0, 10.0)      # percent margin; outside it a quote is stale or too thin to trust
EXCHANGES = frozenset({"novig", "kalshi", "prophetx"})

# --- model builder (jaiden/models/) ------------------------------------------------------------------
# The Models page is switched off. JAIDEN_MODELS=admin shows it to admins, JAIDEN_MODELS=on to everyone.
_MODELS = os.getenv("JAIDEN_MODELS", "off").strip().lower()
MODELS_ENABLED = _MODELS in ("admin", "on")      # off: no page, no API and no nightly ratings build
MODELS_OPEN = _MODELS == "on"

# --- public track record ---------------------------------------------------------------------------
# A daily, automatic, hash-chained ledger of Jaiden's own picks (game lines and player props), graded from final
# results. Hosted by default; costs Odds API credits, so it needs a paid Odds API plan.
# Posting the daily picks to X (see jaiden/social.py): off, dry (draft only) or live.
X_POST_MODE = os.getenv("JAIDEN_X_POST", "off").strip().lower()
if X_POST_MODE not in ("off", "dry", "live"):
    X_POST_MODE = "off"
# OAuth 2.0 user tokens: generate them in the X developer console (Keys & Tokens > Access Token).
X_CLIENT_ID = os.getenv("X_CLIENT_ID", "").strip()
X_CLIENT_SECRET = os.getenv("X_CLIENT_SECRET", "").strip()
X_ACCESS_TOKEN = os.getenv("X_ACCESS_TOKEN", "").strip()
X_REFRESH_TOKEN = os.getenv("X_REFRESH_TOKEN", "").strip()
X_LINK = os.getenv("JAIDEN_X_LINK", "").strip()      # empty: the thread has no link (add it by hand in a reply)
X_STYLE = os.getenv("JAIDEN_X_STYLE", "writeup").strip().lower()   # writeup: the top pick with a paragraph; list: top picks
X_MAX_PICKS = int(os.getenv("JAIDEN_X_MAX_PICKS", "5"))   # tweet only the highest-EV picks of the day
X_MAX_LEN = int(os.getenv("JAIDEN_X_MAX_LEN", "4000"))   # X Premium allows long posts; 280 on a free account
TRACKER_ENABLED = os.getenv("JAIDEN_TRACKER", "1" if SAAS else "0") == "1"
# Picks are only taken at these US-licensed books; the two sharp books are fetched only to price the fair line.
TRACKER_PICK_BOOKS = ["draftkings", "fanduel", "betmgm", "williamhill_us", "espnbet", "betrivers", "fanatics", "hardrockbet"]
TRACKER_FAIR_BOOKS = [b.strip() for b in os.getenv(
    "JAIDEN_TRACKER_FAIR_BOOKS", "pinnacle,betonlineag,circasports,novig,kalshi,prophetx").split(",") if b.strip()]
TRACKER_METHOD = "v2"                # v1: first sharp book found; v2: blended prop price, confirmed game lines
TRACKER_HORIZON_HOURS = 30
TRACKER_MIN_EV = {"game": 2.0, "prop_market": 1.0, "prop_model": 3.0}   # percent
TRACKER_MAX_PER_BOOK = int(os.getenv("JAIDEN_TRACKER_MAX_PER_BOOK", "3"))   # picks per sportsbook per day (0 = no cap)
USER_CLV_DAILY_CREDITS = int(os.getenv("JAIDEN_USER_CLV_DAILY_CREDITS", "150"))   # Odds API credits a day for users' closing lines
TRACKER_MAX_PICKS = {"game": 5, "prop": 6}          # per league per daily run
TRACKER_PRICE_RANGE = (-250, 300)                    # skip heavy favourites and long shots
TRACKER_MIN_BOOKS = {"game": 4, "prop": 4}           # books quoting the market, so the fair line is meaningful
TRACKER_MIN_GAMES = 15                                # game-log sample needed to model a prop
TRACKER_PROP_EVENTS = 8                               # games per league scanned for props
TRACKER_DAILY_CREDITS = int(os.getenv("JAIDEN_TRACKER_DAILY_CREDITS", "300"))
TRACKER_CREDIT_RESERVE = int(os.getenv("JAIDEN_TRACKER_CREDIT_RESERVE", "60"))  # always left for users
TRACKER_PROPS = {
    "nba": ["points", "rebounds", "assists", "threes"],
    "nfl": ["passing_yards", "rushing_yards", "receiving_yards", "receptions"],
    "mlb": ["strikeouts", "hits", "total_bases"],
    "nhl": ["shots_on_goal", "points", "saves"],
}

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
    "nhl.com", "www.nhl.com",
    "dailyfaceoff.com", "www.dailyfaceoff.com",
    "hockey-reference.com", "www.hockey-reference.com",
    "naturalstattrick.com", "www.naturalstattrick.com",
    "cbssports.com", "www.cbssports.com",
    "underdogfantasy.com",
    "swishanalytics.com", "www.swishanalytics.com",
]
WEB_DOMAINS = sorted({h.removeprefix("www.") for h in WEB_HOSTS})
