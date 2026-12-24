"""The Odds API (https://the-odds-api.com): live odds across sportsbooks, including props.

Free tier = 500 credits/month. Cost = (#markets) x (#regions, or 1 per 10 bookmakers listed).
Every call records the remaining credits so Jaiden and the scheduler stay inside budget.
"""
from __future__ import annotations

from typing import Any

import httpx

from jaiden import config
from jaiden.data import cache, teams
from jaiden.store import db

BASE = "https://api.the-odds-api.com/v4"
SPORT_KEYS = {"nfl": "americanfootball_nfl", "nba": "basketball_nba", "mlb": "baseball_mlb", "nhl": "icehockey_nhl"}
SHARP_BOOKS = ["pinnacle"]
DEFAULT_BOOKS = ["draftkings", "fanduel", "betmgm", "williamhill_us", "novig", "betonlineag", "espnbet", "betrivers",
                 "fanatics", "pinnacle"]
# Names people type -> The Odds API bookmaker keys.
BOOK_ALIASES = {"caesars": "williamhill_us", "williamhill": "williamhill_us", "espn": "espnbet", "espn bet": "espnbet",
                "thescore": "espnbet", "thescore bet": "espnbet", "hard rock": "hardrockbet", "hardrock": "hardrockbet",
                "mgm": "betmgm", "dk": "draftkings", "fd": "fanduel", "bally": "ballybet", "parx": "betparx",
                "betonline": "betonlineag", "mybookie": "mybookieag", "underdog fantasy": "underdog"}


def book_key(name: str) -> str:
    n = name.strip().lower()
    return BOOK_ALIASES.get(n, n.replace(" ", ""))

PROP_MARKETS = {
    "nba": {"points": "player_points", "rebounds": "player_rebounds", "assists": "player_assists",
            "threes": "player_threes", "pra": "player_points_rebounds_assists", "blocks": "player_blocks",
            "steals": "player_steals", "turnovers": "player_turnovers", "points_rebounds": "player_points_rebounds",
            "points_assists": "player_points_assists", "rebounds_assists": "player_rebounds_assists"},
    "nfl": {"passing_yards": "player_pass_yds", "passing_tds": "player_pass_tds", "completions": "player_pass_completions",
            "attempts": "player_pass_attempts", "interceptions": "player_pass_interceptions",
            "rushing_yards": "player_rush_yds", "carries": "player_rush_attempts", "receptions": "player_receptions",
            "receiving_yards": "player_reception_yds", "anytime_td": "player_anytime_td",
            "rush_rec_yds": "player_rush_reception_yds"},
    "mlb": {"hits": "batter_hits", "total_bases": "batter_total_bases", "home_runs": "batter_home_runs",
            "rbis": "batter_rbis", "runs": "batter_runs_scored", "hits_runs_rbis": "batter_hits_runs_rbis",
            "strikeouts": "pitcher_strikeouts", "pitcher_outs": "pitcher_outs", "earned_runs": "pitcher_earned_runs",
            "hits_allowed": "pitcher_hits_allowed", "walks": "batter_walks"},
    "nhl": {"points": "player_points", "goals": "player_goals", "assists": "player_assists",
            "shots_on_goal": "player_shots_on_goal", "shots": "player_shots_on_goal", "sog": "player_shots_on_goal",
            "power_play_points": "player_power_play_points", "pp_points": "player_power_play_points",
            "saves": "player_total_saves", "goalie_saves": "player_total_saves",
            "anytime_goal": "player_goal_scorer_anytime", "goal_scorer": "player_goal_scorer_anytime"},
}


class OddsUnavailable(cache.SourceError):
    pass


def _key() -> str:
    if not config.ODDS_API_KEY:
        raise OddsUnavailable("ODDS_API_KEY is not set; get a free key at the-odds-api.com and add it to .env")
    return config.ODDS_API_KEY


def _track(r: httpx.Response) -> None:
    last = r.headers.get("x-requests-last")
    rem = r.headers.get("x-requests-remaining")
    if last is not None or rem is not None:
        db.record_api_usage("odds_api", int(float(last or 0)), int(float(rem)) if rem else None)


def credits() -> dict[str, Any]:
    u = db.get_api_usage("odds_api")
    u["monthly_budget"] = config.MONTHLY_ODDS_BUDGET
    return u


def _books_param(books: list[str] | None) -> str:
    if config.SAAS:  # one shared list for everyone, so every user hits the same cache entry
        return ",".join(dict.fromkeys(book_key(b) for b in config.ODDS_BOOKS))
    chosen = list(dict.fromkeys([book_key(b) for b in books or []] + SHARP_BOOKS))
    for b in DEFAULT_BOOKS:
        if len(chosen) >= 10:
            break
        if b not in chosen:
            chosen.append(b)
    return ",".join(chosen[:10])


def request_cost(n_markets: int, books_csv: str) -> int:
    """Credits a request can cost: one per market for every 10 bookmakers (or part of 10) asked for."""
    return n_markets * -(-len(books_csv.split(",")) // 10)


def events(sport: str) -> list[dict[str, Any]]:
    """Upcoming events (free endpoint, costs no credits)."""
    data = cache.get_json(f"{BASE}/sports/{SPORT_KEYS[sport]}/events", params={"apiKey": _key()},
                          ttl=cache.TTL_LIVE, cache_key=f"odds_events:{sport}", on_response=_track)
    return [_event_header(e, sport) for e in data]


def odds(sport: str, markets: str = "h2h,spreads,totals", books: list[str] | None = None,
         ttl: float = cache.TTL_ODDS, books_csv: str | None = None) -> list[dict[str, Any]]:
    """`books_csv` pins the exact bookmaker keys (the track record uses its own list)."""
    params = {"apiKey": _key(), "markets": markets, "oddsFormat": "american", "dateFormat": "iso",
              "bookmakers": books_csv or _books_param(books)}
    data = cache.get_json(f"{BASE}/sports/{SPORT_KEYS[sport]}/odds", params=params, ttl=ttl,
                          cache_key=f"odds:{sport}:{markets}:{params['bookmakers']}", on_response=_track)
    return [normalize_event(e, sport) for e in data]


def event_odds(sport: str, event_id: str, markets: str, books: list[str] | None = None,
               books_csv: str | None = None, ttl: float = cache.TTL_ODDS) -> dict[str, Any]:
    params = {"apiKey": _key(), "markets": markets, "oddsFormat": "american", "dateFormat": "iso",
              "bookmakers": books_csv or _books_param(books)}
    data = cache.get_json(f"{BASE}/sports/{SPORT_KEYS[sport]}/events/{event_id}/odds", params=params,
                          ttl=ttl, cache_key=f"evodds:{event_id}:{markets}:{params['bookmakers']}",
                          on_response=_track)
    return normalize_event(data, sport)


def _event_header(e: dict[str, Any], sport: str) -> dict[str, Any]:
    return {
        "id": e["id"], "sport": sport, "commence_time": e.get("commence_time"),
        "home_name": e.get("home_team"), "away_name": e.get("away_team"),
        "home": teams.resolve(sport, e.get("home_team")) or e.get("home_team"),
        "away": teams.resolve(sport, e.get("away_team")) or e.get("away_team"),
    }


def normalize_event(e: dict[str, Any], sport: str) -> dict[str, Any]:
    """{..., books: {book: {market: [{name, price, point, description}]}}} with team names -> codes."""
    out = _event_header(e, sport)
    books: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for b in e.get("bookmakers", []):
        mk: dict[str, list[dict[str, Any]]] = {}
        for m in b.get("markets", []):
            mk[m["key"]] = [
                {"name": teams.resolve(sport, o["name"]) or o["name"], "price": o.get("price"),
                 "point": o.get("point"), "description": o.get("description")}
                for o in m.get("outcomes", [])
            ]
        books[b["key"]] = mk
    out["books"] = books
    return out


def snapshot_rows(ev: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for book, mk in ev.get("books", {}).items():
        for market, outs in mk.items():
            for o in outs:
                name = o["name"] if not o.get("description") else f"{o['description']}|{o['name']}"
                rows.append({"sport": ev["sport"], "event_id": ev["id"], "commence_time": ev.get("commence_time"),
                             "home": ev.get("home"), "away": ev.get("away"), "book": book, "market": market,
                             "outcome": name, "price": o.get("price"), "point": o.get("point")})
    return rows
