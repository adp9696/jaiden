"""ESPN public JSON endpoints: scoreboards (with betting lines), historical results, injuries.

ESPN's scoreboard carries a consensus spread / total / moneyline for most games, which lets
Jaiden build multi-season ATS and O/U histories for the NBA and MLB for free.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pandas as pd

from jaiden.data import cache, teams

BASE = "https://site.api.espn.com/apis/site/v2/sports"
PATH = {"nfl": "football/nfl", "nba": "basketball/nba", "mlb": "baseball/mlb"}
NATIONAL_TV = {"ESPN", "ABC", "TNT", "NBC", "Prime Video", "FOX", "CBS", "NBA TV", "Peacock", "FS1", "TBS", "Apple TV+", "Netflix"}
# Approximate regular/post-season windows (month, day) by sport, keyed on ESPN season year.
SEASON_WINDOW = {
    "nba": lambda y: (date(y - 1, 10, 15), date(y, 6, 25)),
    "mlb": lambda y: (date(y, 3, 15), date(y, 11, 5)),
    "nfl": lambda y: (date(y, 9, 1), date(y + 1, 2, 15)),
}


def _num(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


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
    home_spread = None
    details = odds.get("details") or ""
    m = re.match(r"^\s*([A-Za-z]+)\s+(-?\d+(?:\.\d+)?)\s*$", details)
    if m:
        fav = teams.resolve(sport, m.group(1)) or m.group(1).upper()
        val = abs(float(m.group(2)))
        home_spread = -val if fav == hcode else val if fav == acode else None
    elif details.upper() in ("EVEN", "PK", "PICK"):
        home_spread = 0.0
    if home_spread is None and _num(odds.get("spread")) is not None:
        home_spread = _num(odds.get("spread"))
    nets = {n for b in comp.get("broadcasts") or [] for n in b.get("names", [])}
    venue = comp.get("venue") or {}
    return {
        "game_id": f"espn_{ev.get('id')}",
        "espn_id": ev.get("id"),
        "sport": sport,
        "season": (ev.get("season") or {}).get("year"),
        "season_type": (ev.get("season") or {}).get("type"),
        "date": ev.get("date"),
        "home": hcode, "away": acode,
        "home_name": home["team"].get("displayName"), "away_name": away["team"].get("displayName"),
        "home_score": _num(home.get("score")) if completed else None,
        "away_score": _num(away.get("score")) if completed else None,
        "home_record": next((r.get("summary") for r in home.get("records") or [] if r.get("type") == "total"), None),
        "away_record": next((r.get("summary") for r in away.get("records") or [] if r.get("type") == "total"), None),
        "status": status.get("description"),
        "completed": completed,
        "home_spread": home_spread,
        "total_line": _num(odds.get("overUnder")),
        "home_ml": _num((odds.get("homeTeamOdds") or {}).get("moneyLine")),
        "away_ml": _num((odds.get("awayTeamOdds") or {}).get("moneyLine")),
        "odds_provider": (odds.get("provider") or {}).get("name"),
        "national_tv": bool(nets & NATIONAL_TV),
        "broadcasts": sorted(nets),
        "venue": venue.get("fullName"),
        "indoor": venue.get("indoor"),
        "neutral": bool(comp.get("neutralSite")),
        "probables": [
            {"team": teams.resolve(sport, c["team"].get("abbreviation")),
             "pitcher": p.get("athlete", {}).get("displayName"),
             "stat_line": p.get("statistics") and ", ".join(f"{s.get('abbreviation')} {s.get('displayValue')}" for s in p["statistics"])}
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


def _range(sport: str, start: date, end: date) -> list[dict[str, Any]]:
    today = datetime.now(timezone.utc).date()
    ttl = cache.TTL_FOREVER if end < today - timedelta(days=2) else cache.TTL_GAMELOG
    data = cache.get_json(f"{BASE}/{PATH[sport]}/scoreboard",
                          params={"dates": f"{start:%Y%m%d}-{end:%Y%m%d}", "limit": 1000}, ttl=ttl)
    return [e for e in (parse_event(ev, sport) for ev in data.get("events", [])) if e]


def season_games(sport: str, season: int) -> list[dict[str, Any]]:
    """All games for an ESPN season year, fetched month by month (cached permanently once final)."""
    start, end = SEASON_WINDOW[sport](season)
    end = min(end, datetime.now(timezone.utc).date() + timedelta(days=7))
    out: list[dict[str, Any]] = []
    cur = start
    while cur <= end:
        nxt = min((cur.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1), end)
        chunk = _range(sport, cur, nxt)
        if not chunk and (nxt - cur).days > 0:
            # some ESPN deployments ignore date ranges: fall back to daily pulls
            d = cur
            while d <= nxt:
                chunk.extend(scoreboard(sport, d))
                d += timedelta(days=1)
        out.extend(chunk)
        cur = nxt + timedelta(days=1)
    return out


def history(sport: str, seasons: list[int]) -> pd.DataFrame:
    """Unified games table (see analytics.trends) built from ESPN scoreboards."""
    rows: list[dict[str, Any]] = []
    for s in seasons:
        rows.extend(season_games(sport, s))
    return to_games_frame(rows, sport)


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
    if sport == "nba":
        return d.year + 1 if d.month >= 8 else d.year
    if sport == "nfl":
        return d.year if d.month >= 8 else d.year - 1
    return d.year if d.month >= 3 else d.year - 1
