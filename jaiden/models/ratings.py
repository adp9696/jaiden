"""Team ratings behind the model builder's sliders.

For every game, each slider gets one number: how much that factor favours the home team, in standard units, using only
games from earlier days. The numbers for a league are built once a night and saved as one small file, so testing a model
is arithmetic on a few thousand rows and never loads the full history (the server has little memory).
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np
import pandas as pd

from jaiden.data import cache, espn, history, nfl, teams

log = logging.getLogger("jaiden.models")


@dataclass(frozen=True)
class Factor:
    key: str
    label: str
    about: str                       # shown when someone taps the slider's name


FORM = Factor("form", "Recent form", "How well each team has played over its last handful of games, win or lose.")
REST = Factor("rest", "Rest", "Which team has had more days off since its last game.")
FACTORS: dict[str, list[Factor]] = {
    "nfl": [
        Factor("passing", "Passing", "How well each team throws the ball, against how well its opponent defends the pass."),
        Factor("running", "Running", "How well each team runs the ball, against how well its opponent stops the run."),
        Factor("defense", "Defense", "How little each defense gives up per play."),
        Factor("turnovers", "Turnovers", "Which team protects the ball and takes it away from opponents."),
        FORM, REST],
    "nba": [
        Factor("shooting", "Shooting", "Points scored per shot taken, against how well the opponent defends shots."),
        Factor("threes", "Three-pointers", "Threes made per game, against how many the opponent allows."),
        Factor("rebounding", "Rebounding", "Which team grabs a bigger share of the rebounds."),
        Factor("defense", "Defense", "How few points each team allows per possession."),
        FORM, REST],
    "mlb": [
        Factor("pitcher", "Starting pitcher", "How few runs the other team scores in games each pitcher starts."),
        Factor("hitting", "Hitting", "Hits per game, against how many the opponent gives up."),
        Factor("scoring", "Scoring", "Runs scored per game."),
        Factor("defense", "Pitching and defense", "How few runs each team allows per game."),
        FORM],
    "nhl": [
        Factor("scoring", "Scoring", "Goals scored per game."),
        Factor("shots", "Shots", "How many shots each team puts on net."),
        Factor("goalie", "Goaltending", "The share of shots each team's goalies stop."),
        Factor("defense", "Defense", "How few shots each team allows."),
        FORM, REST],
}
# Seasons rated, counting the current one. The first is only used to learn from, never to show results.
SEASONS = {"nfl": 13, "nba": 7, "mlb": 7, "nhl": 7}
REST_CAP = {"nfl": 7, "nba": 3, "nhl": 3, "mlb": 3}


# ------------------------------------------------------------------ rolling averages
class Rolling:
    """A team's average of one stat relative to the league, weighted toward recent games and pulled toward average
    while there are few games. `keep` is the weight each older game retains; `carry` is how much survives a new season."""

    def __init__(self, keep: float, prior: float, carry: float) -> None:
        self.keep, self.prior, self.carry = keep, prior, carry
        self.sum: dict[str, float] = {}
        self.n: dict[str, float] = {}
        self.season: dict[str, int] = {}
        self.league_sum = self.league_n = 0.0

    def get(self, team: str | None, season: int) -> float:
        if team is None or team not in self.n:
            return 0.0
        c = self.carry if self.season[team] != season else 1.0
        return c * self.sum[team] / (c * self.n[team] + self.prior)

    def add(self, team: str | None, season: int, value: float | None) -> None:
        if team is None or value is None or not np.isfinite(value):
            return
        mean = self.league_sum / self.league_n if self.league_n else value
        c = self.carry if self.season.get(team, season) != season else 1.0
        self.sum[team] = self.keep * c * self.sum.get(team, 0.0) + (value - mean)
        self.n[team] = self.keep * c * self.n.get(team, 0.0) + 1
        self.season[team] = season
        self.league_sum = 0.999 * self.league_sum + value
        self.league_n = 0.999 * self.league_n + 1


def _ratio(a: Any, b: Any) -> float | None:
    return float(a) / float(b) if a is not None and b else None


# Each league: what one finished game says about a side. x = own box score, y = the opponent's. "pts" is the score.
Side = dict[str, Any]
STATS: dict[str, dict[str, Callable[[Side, Side], float | None]]] = {
    "nfl": {
        "pass": lambda x, y: _ratio(x.get("pass_epa"), x.get("pass_n")),
        "run": lambda x, y: _ratio(x.get("run_epa"), x.get("run_n")),
        "play": lambda x, y: _ratio(x.get("pass_epa", 0) + x.get("run_epa", 0), x.get("pass_n", 0) + x.get("run_n", 0)),
        "lost": lambda x, y: x.get("lost"),
    },
    "nba": {
        "shoot": lambda x, y: _ratio(x["pts"], x["fga"] + 0.44 * x["fta"]) if "fga" in x and "fta" in x else None,
        "threes": lambda x, y: x.get("tpm"),
        "reb": lambda x, y: _ratio(x["reb"], x["reb"] + y["reb"]) if "reb" in x and "reb" in y else None,
        "eff": lambda x, y: _ratio(x["pts"], (x["fga"] + 0.44 * x["fta"] + y["fga"] + 0.44 * y["fta"]) / 2)
        if all(k in s for s in (x, y) for k in ("fga", "fta")) else None,
    },
    "mlb": {"hits": lambda x, y: x.get("h"), "runs": lambda x, y: x["pts"]},
    "nhl": {
        "goals": lambda x, y: x["pts"],
        # a shot on goal is either saved or a goal
        "shots": lambda x, y: y["sv"] + x["pts"] if "sv" in y else None,
        "save": lambda x, y: _ratio(x["sv"], x["sv"] + y["pts"]) if "sv" in x else None,
    },
}
WINDOW = {"nfl": (0.92, 4, 0.5), "nba": (0.96, 10, 0.4), "mlb": (0.975, 20, 0.4), "nhl": (0.97, 15, 0.4)}
FORM_WINDOW = {"nfl": (0.7, 3, 0.0), "nba": (0.8, 4, 0.0), "mlb": (0.85, 6, 0.0), "nhl": (0.85, 5, 0.0)}


def _edges(sport: str, own: Callable[[str], float], allowed: Callable[[str], float], own2: Callable[[str], float],
           allowed2: Callable[[str], float]) -> dict[str, float]:
    """Home minus away for each factor. own/allowed are the home team's averages, own2/allowed2 the away team's."""
    clash = lambda s: (own(s) + allowed2(s)) - (own2(s) + allowed(s))  # noqa: E731  offence against that defence
    offence = lambda s: own(s) - own2(s)  # noqa: E731
    stops = lambda s: allowed2(s) - allowed(s)  # noqa: E731
    if sport == "nfl":
        return {"passing": clash("pass"), "running": clash("run"), "defense": stops("play"),
                "turnovers": -clash("lost")}
    if sport == "nba":
        return {"shooting": clash("shoot"), "threes": clash("threes"), "rebounding": offence("reb"), "defense": stops("eff")}
    if sport == "mlb":
        return {"hitting": clash("hits"), "scoring": offence("runs"), "defense": stops("runs")}
    return {"scoring": offence("goals"), "shots": offence("shots"), "goalie": offence("save"), "defense": stops("shots")}


def rate_games(sport: str, g: pd.DataFrame, box: Callable[[Any, str], Side]) -> np.ndarray:
    """One row of slider values per row of `g` (sorted by date), before standardising. `box(game, "h"|"a")` returns a
    side's box score. A whole day is rated before any of its results are learned."""
    keys = [f.key for f in FACTORS[sport]]
    off = {s: Rolling(*WINDOW[sport]) for s in STATS[sport]}
    dfn = {s: Rolling(*WINDOW[sport]) for s in STATS[sport]}
    form = Rolling(*FORM_WINDOW[sport])
    starter = Rolling(0.95, 8, 0.7)
    cap = REST_CAP[sport]
    out = np.zeros((len(g), len(keys)), dtype=np.float64)
    rows = list(g.itertuples())
    days = g["date"].dt.normalize().to_numpy()
    i = 0
    while i < len(rows):
        j = i
        while j < len(rows) and days[j] == days[i]:
            j += 1
        boxes = [(box(r, "h"), box(r, "a")) for r in rows[i:j]]
        for k, (r, (bh, ba)) in enumerate(zip(rows[i:j], boxes)):
            s = int(r.season)
            e = _edges(sport, lambda x: off[x].get(r.home, s), lambda x: dfn[x].get(r.home, s),
                       lambda x: off[x].get(r.away, s), lambda x: dfn[x].get(r.away, s))
            e["form"] = form.get(r.home, s) - form.get(r.away, s)
            if sport == "mlb":
                e["pitcher"] = starter.get(ba.get("sp"), s) - starter.get(bh.get("sp"), s)
            if "rest" in keys:
                hr, ar = r.home_rest, r.away_rest
                e["rest"] = 0.0 if pd.isna(hr) or pd.isna(ar) else float(min(hr, cap + 1) - min(ar, cap + 1)) \
                    if sport != "nfl" else float(np.clip(hr - ar, -cap, cap))
            out[i + k] = [e[x] for x in keys]
        for r, (bh, ba) in zip(rows[i:j], boxes):
            if pd.isna(r.home_score) or pd.isna(r.away_score):
                continue
            s = int(r.season)
            bh, ba = {**bh, "pts": float(r.home_score)}, {**ba, "pts": float(r.away_score)}
            for name, fn in STATS[sport].items():
                hv, av = fn(bh, ba), fn(ba, bh)
                off[name].add(r.home, s, hv)
                dfn[name].add(r.home, s, av)
                off[name].add(r.away, s, av)
                dfn[name].add(r.away, s, hv)
            m = bh["pts"] - ba["pts"]
            form.add(r.home, s, m)
            form.add(r.away, s, -m)
            if sport == "mlb":
                starter.add(bh.get("sp"), s, ba["pts"])
                starter.add(ba.get("sp"), s, bh["pts"])
        i = j
    return out


# ------------------------------------------------------------------ building the files
def current_season(sport: str) -> int:
    return nfl.current_season() if sport == "nfl" else espn.current_season(sport)


def _inputs(sport: str) -> tuple[pd.DataFrame, Callable[[Any, str], Side]]:
    cur = current_season(sport)
    seasons = range(cur - SEASONS[sport] + 1, cur + 1)
    if sport == "nfl":
        g = nfl.games()
        table: dict[tuple[str, str], Side] = {}
        for s in seasons:
            try:
                w = nfl.team_weekly(s)
            except cache.SourceError as e:
                log.warning("no NFL team stats for %s: %s", s, e)
                continue
            for r in w.to_dict("records"):
                table[(r.pop("game_id"), r.pop("team"))] = r
        return g[g["season"].isin(seasons)], lambda r, side: table.get((r.game_id, r.home if side == "h" else r.away), {})
    g = history.games(sport)
    if min(seasons) < g["season"].min():         # one season more than the shared history, to learn from
        g = pd.concat([espn.history(sport, [min(seasons)]), g], ignore_index=True)
    stats: dict[str, Any] = {}
    for s in seasons:
        stats.update(espn.team_stats(sport, s))
    return g[g["season"].isin(seasons)], lambda r, side: stats.get(str(r.game_id).removeprefix("espn_"), {}).get(side, {})


def build(sport: str) -> dict[str, Any]:
    """Rate every game of a league and save the file. Returns what was built."""
    g, box = _inputs(sport)
    known = set(teams.TEAMS[sport])
    g = g[g["home"].isin(known) & g["away"].isin(known)].sort_values("date").reset_index(drop=True)
    if "status" in g:
        g = g[~g["status"].astype(str).str.contains("Postponed|Canceled|Suspended", case=False)].reset_index(drop=True)
    raw = rate_games(sport, g, box)
    played = g["home_score"].notna().to_numpy()
    num = lambda c: pd.to_numeric(g[c], errors="coerce").to_numpy(dtype=np.float32)  # noqa: E731
    neutral = g["neutral"].fillna(False).astype(bool).to_numpy() if "neutral" in g else np.zeros(len(g), bool)
    hml, aml = num("home_ml"), num("away_ml")
    ok = np.array([espn.two_way(h, a) for h, a in zip(hml, aml)], dtype=bool) if len(g) else np.zeros(0, bool)
    hml[~ok] = aml[~ok] = np.nan
    spread = num("home_spread")
    if sport in ("mlb", "nhl"):
        spread[:] = np.nan                       # run and puck lines aren't bet by models
    covered = np.array([bool(box(r, "h")) and bool(box(r, "a")) for r in g.itertuples()]) if len(g) else np.zeros(0, bool)
    data = {
        "z": raw.astype(np.float32), "margin": num("home_score") - num("away_score"), "season": g["season"].to_numpy(np.int32),
        "day": (g["date"].dt.normalize() - pd.Timestamp("1970-01-01")).dt.days.to_numpy(np.int32),
        "home": g["home"].to_numpy(dtype="U5"), "away": g["away"].to_numpy(dtype="U5"),
        "game_id": g["game_id"].astype(str).to_numpy(dtype="U24"), "neutral": neutral, "spread": spread,
        "home_ml": hml, "away_ml": aml, "covered": covered,
    }
    path = cache.path_for(f"ratings_{sport}.npz")
    tmp = path.with_name(f"ratings_{sport}.tmp.npz")
    np.savez_compressed(tmp, **data)
    os.replace(tmp, path)
    with _lock:
        _mem.pop(sport, None)
    out = {"games": int(len(g)), "played": int(played.sum()), "with_stats": int((covered & played).sum())}
    log.info("rated %s: %s", sport, out)
    return out


_mem: dict[str, tuple[float, dict[str, np.ndarray]]] = {}
_lock = threading.Lock()


def load(sport: str) -> dict[str, np.ndarray] | None:
    """The saved ratings (kept in memory until the file changes), or None before the first build."""
    path = cache.path_for(f"ratings_{sport}.npz")
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return None
    with _lock:
        hit = _mem.get(sport)
        if hit and hit[0] == stamp:
            return hit[1]
        with np.load(path, allow_pickle=False) as f:
            data = {k: f[k] for k in f.files}
        _mem[sport] = (stamp, data)
        return data


def refresh(sport: str, stat_days: int = 2000) -> dict[str, Any]:
    """Nightly: download missing team stats (newest season first, up to `stat_days` days), then rebuild the ratings."""
    left = stat_days
    if sport != "nfl":
        cur = current_season(sport)
        for s in range(cur, cur - SEASONS[sport], -1):
            if left <= 0:
                break
            left -= espn.backfill_team_stats(sport, s, max_days=left)
    return {**build(sport), "days_downloaded": stat_days - left}
