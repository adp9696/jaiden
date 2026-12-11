"""One place to get a sport's games table (history + upcoming) in the unified schema."""
from __future__ import annotations

import time
from typing import Any

import numpy as np
import pandas as pd

from jaiden.data import espn, nfl
from jaiden.store import db

DEFAULT_SEASONS_BACK = {"nfl": 20, "nba": 6, "mlb": 6, "nhl": 6}
_mem: dict[str, tuple[float, pd.DataFrame]] = {}


def games(sport: str, seasons_back: int | None = None, max_age: float = 3600) -> pd.DataFrame:
    sport = sport.lower()
    seasons_back = seasons_back or DEFAULT_SEASONS_BACK[sport]
    key = f"{sport}:{seasons_back}"
    hit = _mem.get(key)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    if sport == "nfl":
        g = nfl.games()
        g = g[g["season"] >= nfl.current_season() - seasons_back]
    else:
        cur = espn.current_season(sport)
        g = espn.history(sport, list(range(cur - seasons_back + 1, cur + 1)))
        g = _attach_closing_lines(g, sport)
    _mem[key] = (time.time(), g)
    return g


def ensure_team_lines(sport: str, g: pd.DataFrame, team_codes: list[str], limit: int = 160,
                      seasons_back: int | None = None) -> pd.DataFrame:
    """Fetch missing ESPN lines for these teams' finished games now (newest first), so a team question
    doesn't wait for the nightly backfill. Returns the (possibly rebuilt) games table."""
    if sport == "nfl" or g.empty or "completed" not in g:
        return g
    miss = g[g["completed"].fillna(False).astype(bool) & (g["home"].isin(team_codes) | g["away"].isin(team_codes))
             & g["total_line"].isna() & g["game_id"].astype(str).str.startswith("espn_")].sort_values("date", ascending=False)
    if miss.empty:
        return g
    todo = [(gid.removeprefix("espn_"), h, a) for gid, h, a in zip(miss["game_id"], miss["home"], miss["away"])]
    if not espn.backfill_lines(sport, todo, limit):
        return g
    _mem.clear()
    return games(sport, seasons_back)


def backfill_lines(sport: str, limit: int = 1500) -> int:
    """Store ESPN lines for up to `limit` more finished games (newest first). Run by the scheduler."""
    cur = espn.current_season(sport)
    rows: list[dict[str, Any]] = []
    for s in range(cur, cur - DEFAULT_SEASONS_BACK[sport], -1):
        rows.extend(espn.season_games(sport, s))
    done = sorted((r for r in rows if r.get("completed") and r.get("espn_id")), key=lambda r: r.get("date") or "",
                  reverse=True)
    n = espn.backfill_lines(sport, [(r["espn_id"], r["home"], r["away"]) for r in done], limit, workers=4)
    if n:
        _mem.clear()
    return n


def _attach_closing_lines(g: pd.DataFrame, sport: str) -> pd.DataFrame:
    """Prefer Jaiden's own last pre-game snapshot (consensus) over ESPN's single-book line when present."""
    if g.empty:
        return g
    with db.connect() as c:
        # finished games are rolled up into closing_lines nightly; games from the last day still come from snapshots
        closed = c.execute("SELECT home, away, commence_time, spread, total FROM closing_lines WHERE sport=?", (sport,)).fetchall()
        rows = c.execute(
            "SELECT s.home, s.away, s.commence_time, s.market, s.outcome, s.point, s.price FROM odds_snapshots s "
            "JOIN (SELECT event_id, MAX(taken_at) t FROM odds_snapshots WHERE sport=? AND taken_at <= commence_time "
            "AND event_id NOT IN (SELECT event_id FROM closing_lines WHERE sport=?) "
            "GROUP BY event_id) last ON s.event_id=last.event_id AND s.taken_at=last.t WHERE s.market IN ('spreads','totals')",
            (sport, sport),
        ).fetchall()
    if not rows and not closed:
        return g
    spreads: dict[Any, float] = {}
    totals: dict[Any, float] = {}
    if rows:
        snap = pd.DataFrame([dict(r) for r in rows])
        snap["day"] = pd.to_datetime(snap["commence_time"], utc=True).dt.tz_convert("America/New_York").dt.date
        spreads.update(snap[(snap["market"] == "spreads") & (snap["outcome"] == snap["home"])]
                       .groupby(["home", "away", "day"])["point"].median().to_dict())
        totals.update(snap[(snap["market"] == "totals") & (snap["outcome"] == "Over")]
                      .groupby(["home", "away", "day"])["point"].median().to_dict())
    if closed:
        cl = pd.DataFrame([dict(r) for r in closed])
        cl["day"] = pd.to_datetime(cl["commence_time"], utc=True).dt.tz_convert("America/New_York").dt.date
        for r in cl.itertuples():
            if r.spread is not None and not pd.isna(r.spread):
                spreads[(r.home, r.away, r.day)] = float(r.spread)
            if r.total is not None and not pd.isna(r.total):
                totals[(r.home, r.away, r.day)] = float(r.total)
    g = g.copy()
    keys = list(zip(g["home"], g["away"], g["date"].dt.date))
    g["home_spread"] = [spreads.get(k, v) for k, v in zip(keys, g["home_spread"])]
    g["total_line"] = [totals.get(k, v) for k, v in zip(keys, g["total_line"])]
    return g


def apply_live_lines(g: pd.DataFrame, live: list[dict[str, Any]]) -> pd.DataFrame:
    """Overwrite upcoming games' lines with live consensus lines from the Odds API."""
    from statistics import median

    if g.empty or not live:
        return g
    g = g.copy()
    for ev in live:
        day = pd.Timestamp(ev["commence_time"]).tz_convert("America/New_York").date()
        m = (g["home"] == ev["home"]) & (g["away"] == ev["away"]) & (g["date"].dt.date == day)
        if not m.any():
            continue
        sp, tot, hml, aml = [], [], [], []
        for mk in ev.get("books", {}).values():
            for o in mk.get("spreads", []):
                if o["name"] == ev["home"] and o.get("point") is not None:
                    sp.append(o["point"])
            for o in mk.get("totals", []):
                if o["name"] == "Over" and o.get("point") is not None:
                    tot.append(o["point"])
            for o in mk.get("h2h", []):
                (hml if o["name"] == ev["home"] else aml).append(o["price"])
        if sp:
            g.loc[m, "home_spread"] = median(sp)
        if tot:
            g.loc[m, "total_line"] = median(tot)
        if hml:
            g.loc[m, "home_ml"] = median(hml)
        if aml:
            g.loc[m, "away_ml"] = median(aml)
    return g


def upcoming_mask(g: pd.DataFrame, days: int = 1, start: pd.Timestamp | None = None) -> pd.Series:
    start = (start or pd.Timestamp.now(tz="America/New_York").tz_localize(None)).normalize()
    return g["home_score"].isna() & (g["date"] >= start) & (g["date"] < start + pd.Timedelta(days=days))


__all__ = ["games", "apply_live_lines", "upcoming_mask", "np"]
