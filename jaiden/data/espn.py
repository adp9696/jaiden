"""ESPN public JSON endpoints: scoreboards (with betting lines), historical results, injuries.

Results come from daily scoreboards (ESPN no longer serves date-range scoreboards, and team schedules
are too large), parsed and stored slim, one entry per league-season. ESPN dropped lines from finished games' scoreboards, so historical closing lines come from
each game's summary "pickcenter", fetched once per game, kept forever, and backfilled a batch at a time.
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pandas as pd

from jaiden import config
from jaiden.data import cache, teams
from jaiden.store import db

log = logging.getLogger("jaiden.data")

BASE = "https://site.api.espn.com/apis/site/v2/sports"
PATH = {"nfl": "football/nfl", "nba": "basketball/nba", "mlb": "baseball/mlb", "nhl": "hockey/nhl"}
NATIONAL_TV = {"ESPN", "ABC", "TNT", "NBC", "Prime Video", "FOX", "CBS", "NBA TV", "Peacock", "FS1", "TBS", "Apple TV+", "Netflix"}
# Approximate regular/post-season windows (month, day) by sport, keyed on ESPN season year.
SEASON_WINDOW = {
    "nba": lambda y: (date(y - 1, 10, 15), date(y, 6, 25)),
    "nhl": lambda y: (date(y - 1, 10, 1), date(y, 6, 30)),
    "mlb": lambda y: (date(y, 3, 15), date(y, 11, 5)),
    "nfl": lambda y: (date(y, 9, 1), date(y + 1, 2, 15)),
}


def _num(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _score(c: dict[str, Any]) -> float | None:
    sc = c.get("score")
    return _num(sc.get("value") if isinstance(sc, dict) else sc)


def parse_line(odds: dict[str, Any], sport: str, hcode: str | None, acode: str | None) -> dict[str, Any]:
    """Home spread, total and moneylines from an ESPN odds / pickcenter entry.

    ESPN's "details" reads "BOS -6.5" for spread sports but "VGK -125" (a moneyline) for hockey and
    baseball, so in those sports only the "spread" field (the home run/puck line) is trusted.
    """
    odds = odds or {}
    home_spread = None
    details = (odds.get("details") or "").strip()
    m = re.match(r"^\s*([A-Za-z.]+)\s+(-?\d+(?:\.\d+)?)\s*$", details)
    home_ml = _num((odds.get("homeTeamOdds") or {}).get("moneyLine"))
    away_ml = _num((odds.get("awayTeamOdds") or {}).get("moneyLine"))
    if sport in config.ML_SPORTS:
        sp = _num(odds.get("spread"))
        home_spread = sp if sp is not None and abs(sp) <= 3 else None
        if m and abs(float(m.group(2))) >= 100:  # "VGK -125": the favourite's moneyline
            fav = teams.resolve(sport, m.group(1)) or m.group(1).upper()
            if fav == hcode and home_ml is None:
                home_ml = float(m.group(2))
            elif fav == acode and away_ml is None:
                away_ml = float(m.group(2))
    else:
        if m:
            fav = teams.resolve(sport, m.group(1)) or m.group(1).upper()
            val = abs(float(m.group(2)))
            home_spread = -val if fav == hcode else val if fav == acode else None
        elif details.upper() in ("EVEN", "PK", "PICK"):
            home_spread = 0.0
        if home_spread is None and _num(odds.get("spread")) is not None:
            home_spread = _num(odds.get("spread"))
    return {
        "home_spread": home_spread,
        "total_line": _num(odds.get("overUnder")),
        "home_ml": home_ml,
        "away_ml": away_ml,
        "odds_provider": (odds.get("provider") or {}).get("name"),
    }


def parse_event(ev: dict[str, Any], sport: str) -> dict[str, Any] | None:
    comp = (ev.get("competitions") or [{}])[0]
    cs = comp.get("competitors") or []
    home = next((c for c in cs if c.get("homeAway") == "home"), None)
    away = next((c for c in cs if c.get("homeAway") == "away"), None)
    if not home or not away:
        return None
    hcode = teams.resolve(sport, home["team"].get("abbreviation")) or home["team"].get("abbreviation")
    acode = teams.resolve(sport, away["team"].get("abbreviation")) or away["team"].get("abbreviation")
    status = (comp.get("status") or ev.get("status") or {}).get("type", {})
    completed = bool(status.get("completed"))
    odds = (comp.get("odds") or [{}])[0] if comp.get("odds") else {}
    line = parse_line(odds, sport, hcode, acode)
    nets = {n for b in comp.get("broadcasts") or [] for n in b.get("names", [])}
    nets |= {(b.get("media") or {}).get("shortName") for b in comp.get("broadcasts") or [] if b.get("media")}
    nets.discard(None)
    venue = comp.get("venue") or {}
    return {
        "game_id": f"espn_{ev.get('id')}",
        "espn_id": ev.get("id"),
        "sport": sport,
        "season": (ev.get("season") or {}).get("year"),
        "season_type": (ev.get("season") or {}).get("type") or (ev.get("seasonType") or {}).get("type"),
        "date": ev.get("date"),
        "home": hcode, "away": acode,
        "home_name": home["team"].get("displayName"), "away_name": away["team"].get("displayName"),
        "home_score": _score(home) if completed else None,
        "away_score": _score(away) if completed else None,
        "home_record": next((r.get("summary") for r in home.get("records") or [] if r.get("type") == "total"), None),
        "away_record": next((r.get("summary") for r in away.get("records") or [] if r.get("type") == "total"), None),
        "status": status.get("description"),
        "completed": completed,
        **line,
        "national_tv": bool(nets & NATIONAL_TV),
        "broadcasts": sorted(nets),
        "venue": venue.get("fullName"),
        "indoor": venue.get("indoor"),
        "neutral": bool(comp.get("neutralSite")),
        "probables": [
            {"team": teams.resolve(sport, c["team"].get("abbreviation")),
             "goalie" if sport == "nhl" else "pitcher": p.get("athlete", {}).get("displayName"),
             "stat_line": ", ".join(f"{s.get('abbreviation')} {s.get('displayValue')}" for s in p.get("statistics") or []) or None}
            for c in cs for p in c.get("probables") or []
        ],
    }


def scoreboard(sport: str, day: date | str | None = None) -> list[dict[str, Any]]:
    d = _as_date(day) if day else datetime.now(timezone.utc).date()
    today = datetime.now(timezone.utc).date()
    ttl = cache.TTL_FOREVER if d < today - timedelta(days=2) else cache.TTL_LIVE
    data = cache.get_json(f"{BASE}/{PATH[sport]}/scoreboard",
                          params={"dates": d.strftime("%Y%m%d"), "limit": 300}, ttl=ttl)
    return [e for e in (parse_event(ev, sport) for ev in data.get("events", [])) if e]


# Fields kept from each game. Only parsed rows are stored, one cache entry per league-season (~300 bytes
# a game): raw ESPN responses are never cached here (team schedules can be 12 MB each).
SLIM_FIELDS = ("game_id", "espn_id", "sport", "season", "season_type", "date", "home", "away", "home_name",
               "away_name", "home_score", "away_score", "status", "completed", "home_spread", "total_line",
               "home_ml", "away_ml", "national_tv", "venue", "indoor", "neutral")


def _day_games(sport: str, day: date) -> list[dict[str, Any]] | None:
    """One day's parsed games from ESPN's scoreboard (~200 KB, not cached), or None when it failed."""
    try:
        data = cache.get_json(f"{BASE}/{PATH[sport]}/scoreboard",
                              params={"dates": day.strftime("%Y%m%d"), "limit": 300}, ttl=0)
    except cache.SourceError:
        return None
    return [{k: e.get(k) for k in SLIM_FIELDS} for e in (parse_event(ev, sport) for ev in data.get("events", [])) if e]


def season_games(sport: str, season: int) -> list[dict[str, Any]]:
    """All games for an ESPN season year from daily scoreboards (stored permanently once the season is over).

    ESPN no longer serves date-range scoreboards, and team schedules are too large (up to 12 MB each)
    for a small server, so each day is fetched once, parsed and only the slim rows are kept."""
    start, end = SEASON_WINDOW[sport](season)
    today = datetime.now(timezone.utc).date()
    ttl = cache.TTL_FOREVER if end < today - timedelta(days=2) else cache.TTL_GAMELOG
    key = f"espnseason:{sport}:{season}"
    hit = db.cache_get(key)
    if hit:
        return [dict(r) for r in hit]
    end = min(end, today + timedelta(days=7))
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    with ThreadPoolExecutor(max_workers=4) as ex:
        chunks = list(ex.map(lambda d: _day_games(sport, d), days))
    seen: dict[str, dict[str, Any]] = {}
    if any(ch is None for ch in chunks):
        ttl = min(ttl, cache.TTL_GAMELOG)  # a download failed: retry later instead of keeping a gap forever
    for ch in chunks:
        for e in ch or []:
            seen.setdefault(e["game_id"], e)
    out = list(seen.values())
    if not out:
        raise cache.SourceError(f"ESPN returned no {sport.upper()} schedule for the {season} season")
    db.cache_set(key, out, ttl)
    return [dict(r) for r in out]


# ---------------------------------------------------------------- historical lines (summary pickcenter)
def _line_key(sport: str, espn_id: str) -> str:
    return f"espnline:{sport}:{espn_id}"


def game_line(sport: str, espn_id: str, home: str | None = None, away: str | None = None) -> dict[str, Any]:
    """Closing-ish line for one finished game from ESPN's summary pickcenter (stored forever)."""
    key = _line_key(sport, espn_id)
    hit = db.cache_get(key)
    if hit is not None:
        return hit
    data = cache.get_json(f"{BASE}/{PATH[sport]}/summary", params={"event": espn_id}, ttl=0)
    picks = data.get("pickcenter") or data.get("odds") or []
    line = parse_line(picks[0], sport, home, away) if picks else {}
    line = {k: v for k, v in line.items() if v is not None}
    db.cache_set(key, line, cache.TTL_FOREVER)
    return line


def cached_lines(sport: str, espn_ids: list[str]) -> dict[str, dict[str, Any]]:
    got = db.cache_get_many([_line_key(sport, i) for i in espn_ids])
    return {i: got[_line_key(sport, i)] for i in espn_ids if _line_key(sport, i) in got}


def backfill_lines(sport: str, games: list[tuple[str, str, str]], limit: int, workers: int = 4) -> int:
    """Fetch lines for up to `limit` finished games (espn_id, home, away) that have none stored yet."""
    have = cached_lines(sport, [g[0] for g in games])
    todo = [g for g in games if g[0] not in have][:limit]
    if not todo:
        return 0

    def one(g: tuple[str, str, str]) -> bool:
        try:
            game_line(sport, *g)
            return True
        except cache.SourceError:
            return False

    with ThreadPoolExecutor(max_workers=workers) as ex:
        done = sum(ex.map(one, todo))
    log.info("backfilled %s %s game lines (%s requested)", done, sport, len(todo))
    return done


def history(sport: str, seasons: list[int]) -> pd.DataFrame:
    """Unified games table (see analytics.trends) built from ESPN scoreboards."""
    rows: list[dict[str, Any]] = []
    for s in seasons:
        rows.extend(season_games(sport, s))
    attach_lines(rows, sport)
    return to_games_frame(rows, sport)


# Finished games whose lines are fetched inline when a history is built (the scheduler does the rest).
INLINE_BACKFILL = 120


def two_way(home_ml: Any, away_ml: Any) -> bool:
    """Is this a normal moneyline pair? ESPN's 2021-24 NHL prices are three-way (the draw after regulation is a third
    outcome), so the two sides add up to well under 100%. Using them as moneylines makes every bet look profitable."""
    h, a = _num(home_ml), _num(away_ml)
    if h is None or a is None or abs(h) < 100 or abs(a) < 100:
        return False
    imp = lambda x: 100 / (x + 100) if x > 0 else -x / (-x + 100)  # noqa: E731
    return 0.995 <= imp(h) + imp(a) <= 1.12


def attach_lines(rows: list[dict[str, Any]], sport: str, inline: int = INLINE_BACKFILL) -> None:
    done = sorted((r for r in rows if r.get("completed") and r.get("espn_id")), key=lambda r: r.get("date") or "",
                  reverse=True)
    if inline:
        backfill_lines(sport, [(r["espn_id"], r["home"], r["away"]) for r in done], inline)
    lines = cached_lines(sport, [r["espn_id"] for r in done])
    for r in done:
        for k, v in (lines.get(r["espn_id"]) or {}).items():
            if r.get(k) is None:
                r[k] = v
        if r.get("home_ml") is not None and r.get("away_ml") is not None and not two_way(r["home_ml"], r["away_ml"]):
            r["home_ml"] = r["away_ml"] = None


# ---------------------------------------------------------------- team stats per game (for the model builder)
# What the daily scoreboard carries for each side. Kept apart from the games table so that stays small.
TEAM_STATS = {
    "nba": {"fgm": "fieldGoalsMade", "fga": "fieldGoalsAttempted", "tpm": "threePointFieldGoalsMade",
            "fta": "freeThrowsAttempted", "reb": "rebounds"},
    "nhl": {"sv": "saves"},
    "mlb": {"h": "hits"},
}


def parse_team_stats(ev: dict[str, Any], sport: str) -> dict[str, Any] | None:
    """{id, h: {...}, a: {...}} for one game: its box-score totals once final, and the probable pitchers."""
    comp = (ev.get("competitions") or [{}])[0]
    out: dict[str, Any] = {"id": str(ev.get("id"))}
    final = bool((comp.get("status") or {}).get("type", {}).get("completed"))
    for c in comp.get("competitors") or []:
        side = {}
        if final:
            have = {s.get("name"): _num(s.get("displayValue")) for s in c.get("statistics") or []}
            side = {k: have.get(name) for k, name in TEAM_STATS[sport].items() if have.get(name) is not None}
        if sport == "mlb":
            p = next(iter(c.get("probables") or []), None)
            if p and p.get("athlete"):
                side["sp"] = p["athlete"].get("displayName")
        out["h" if c.get("homeAway") == "home" else "a"] = side
    return out if "h" in out and "a" in out else None


def _stats_key(sport: str, season: int) -> str:
    return f"espnstats:{sport}:{season}"


def backfill_team_stats(sport: str, season: int, max_days: int = 400, workers: int = 4) -> int:
    """Download team stats for up to `max_days` days of a season that aren't stored yet. Days settle after two days;
    newer ones, and the next two days' probable pitchers, are fetched again each time. Returns the days fetched."""
    start, end = SEASON_WINDOW[sport](season)
    today = datetime.now(timezone.utc).date()
    saved = db.cache_get(_stats_key(sport, season)) or {"days": [], "games": {}}
    done = set(saved["days"])
    end = min(end, today + timedelta(days=2))
    todo = [d for d in (start + timedelta(days=i) for i in range((end - start).days + 1)) if d.isoformat() not in done]
    todo = todo[::-1][:max_days]                 # newest first

    def one(day: date) -> list[dict[str, Any]] | None:
        try:
            data = cache.get_json(f"{BASE}/{PATH[sport]}/scoreboard",
                                  params={"dates": day.strftime("%Y%m%d"), "limit": 300}, ttl=0)
        except cache.SourceError:
            return None
        return [g for g in (parse_team_stats(ev, sport) for ev in data.get("events", [])) if g]

    n = 0
    for i in range(0, len(todo), 40):            # save as we go, so a restart doesn't lose the night's work
        part = todo[i:i + 40]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for day, got in zip(part, ex.map(one, part)):
                if got is None:
                    continue
                n += 1
                saved["games"].update({g["id"]: {"h": g["h"], "a": g["a"]} for g in got})
                if day < today - timedelta(days=2):
                    done.add(day.isoformat())
        saved["days"] = sorted(done)
        db.cache_set(_stats_key(sport, season), saved, cache.TTL_FOREVER)
    return n


def team_stats(sport: str, season: int) -> dict[str, dict[str, Any]]:
    """Stored stats by ESPN game id (may be incomplete while the backfill is running)."""
    return (db.cache_get(_stats_key(sport, season)) or {}).get("games", {})


def to_games_frame(rows: list[dict[str, Any]], sport: str) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).drop_duplicates("game_id")
    df["date"] = pd.to_datetime(df["date"], utc=True).dt.tz_convert("America/New_York").dt.tz_localize(None)
    df["game_type"] = df["season_type"].map({1: "PRE", 2: "REG", 3: "POST", 5: "PLAYIN"}).fillna("REG")
    df = df[df["game_type"] != "PRE"]
    df["primetime"] = df["national_tv"]
    df["roof"] = df["indoor"].map({True: "dome", False: "outdoors"})
    df = add_rest(df)
    keep = ["game_id", "sport", "season", "date", "game_type", "home", "away", "home_score", "away_score",
            "home_spread", "total_line", "home_ml", "away_ml", "home_rest", "away_rest", "primetime", "roof",
            "venue", "neutral", "status", "completed", "home_name", "away_name", "probables", "broadcasts"]
    df["div_game"] = float("nan")
    return df[[c for c in keep if c in df] + ["div_game"]].sort_values("date").reset_index(drop=True)


def add_rest(df: pd.DataFrame) -> pd.DataFrame:
    """Days since each team's previous game (1 = back-to-back)."""
    long = pd.concat([
        df[["game_id", "season", "date", "home"]].rename(columns={"home": "team"}),
        df[["game_id", "season", "date", "away"]].rename(columns={"away": "team"}),
    ]).sort_values(["team", "date"])
    long["day"] = long["date"].dt.normalize()
    long["rest"] = long.groupby(["team", "season"])["day"].diff().dt.days
    rest = long.set_index(["game_id", "team"])["rest"]
    df = df.copy()
    df["home_rest"] = [rest.get((g, t)) for g, t in zip(df["game_id"], df["home"])]
    df["away_rest"] = [rest.get((g, t)) for g, t in zip(df["game_id"], df["away"])]
    return df


def injuries(sport: str, team: str | None = None) -> list[dict[str, Any]]:
    data = cache.get_json(f"{BASE}/{PATH[sport]}/injuries", ttl=cache.TTL_LIVE * 2)
    code = teams.resolve(sport, team) if team else None
    out = []
    for t in data.get("injuries", []):
        tcode = teams.resolve(sport, t.get("displayName") or "") or t.get("displayName")
        if code and tcode != code:
            continue
        for i in t.get("injuries", []):
            a = i.get("athlete") or {}
            out.append({
                "team": tcode,
                "player": a.get("displayName"),
                "position": (a.get("position") or {}).get("abbreviation"),
                "status": i.get("status"),
                "detail": i.get("shortComment") or i.get("longComment"),
                "updated": i.get("date"),
            })
    return out


def _as_date(d: date | str) -> date:
    if isinstance(d, date):
        return d
    return datetime.strptime(d.replace("-", ""), "%Y%m%d").date()


def current_season(sport: str, today: date | None = None) -> int:
    """ESPN season year for today's date."""
    d = today or datetime.now(timezone.utc).date()
    if sport in ("nba", "nhl"):
        return d.year + 1 if d.month >= 8 else d.year
    if sport == "nfl":
        return d.year if d.month >= 8 else d.year - 1
    return d.year if d.month >= 3 else d.year - 1
