"""NFL data from nflverse (free, hosted on GitHub releases).

* Schedules/results since 1999 with closing spread, total and moneylines, rest days,
  divisional flag, roof, temperature, wind, referee, starting QBs.
* Weekly player stats (passing/rushing/receiving/kicking) for prop analysis.
"""
from __future__ import annotations

from datetime import date
from functools import lru_cache

import numpy as np
import pandas as pd

from jaiden.data import cache, teams

GAMES_URL = "https://github.com/nflverse/nflverse-data/releases/download/schedules/games.csv"
PLAYER_WEEK_URL = "https://github.com/nflverse/nflverse-data/releases/download/stats_player/stats_player_week_{season}.csv"

PROP_STATS = {
    "passing_yards": "passing_yards", "pass_yds": "passing_yards", "passing_tds": "passing_tds",
    "pass_tds": "passing_tds", "completions": "completions", "pass_completions": "completions",
    "attempts": "attempts", "pass_attempts": "attempts", "interceptions": "passing_interceptions",
    "rushing_yards": "rushing_yards", "rush_yds": "rushing_yards", "carries": "carries",
    "rush_attempts": "carries", "rushing_tds": "rushing_tds", "receptions": "receptions",
    "receiving_yards": "receiving_yards", "reception_yds": "receiving_yards", "rec_yds": "receiving_yards",
    "receiving_tds": "receiving_tds", "targets": "targets", "fantasy_points_ppr": "fantasy_points_ppr",
    "rush_rec_yds": "rush_rec_yds", "rushing_receiving_yards": "rush_rec_yds", "pass_rush_yds": "pass_rush_yds",
    "anytime_td": "anytime_td", "tds": "anytime_td", "sacks": "def_sacks", "tackles": "tackles",
    "fg_made": "fg_made", "kicking_points": "kicking_points",
}


def current_season(today: date | None = None) -> int:
    d = today or date.today()
    return d.year if d.month >= 8 else d.year - 1


@lru_cache(maxsize=1)
def _raw_games() -> pd.DataFrame:
    return cache.get_csv(GAMES_URL, ttl=cache.TTL_GAMELOG, low_memory=False)


def games(refresh: bool = False) -> pd.DataFrame:
    """All NFL games in Jaiden's unified schema."""
    if refresh:
        _raw_games.cache_clear()
    return normalize_games(_raw_games())


def normalize_games(raw: pd.DataFrame) -> pd.DataFrame:
    g = raw.copy()
    fix = lambda s: s.map(lambda c: teams.NFL_LEGACY.get(c, c))  # noqa: E731
    hour = pd.to_numeric(g["gametime"].astype(str).str.slice(0, 2), errors="coerce")
    out = pd.DataFrame({
        "game_id": g["game_id"],
        "sport": "nfl",
        "season": g["season"].astype(int),
        "week": g["week"],
        "date": pd.to_datetime(g["gameday"]),
        "gametime": g["gametime"],
        "game_type": g["game_type"],
        "home": fix(g["home_team"]),
        "away": fix(g["away_team"]),
        "home_score": g["home_score"],
        "away_score": g["away_score"],
        "home_spread": -pd.to_numeric(g["spread_line"], errors="coerce"),
        "total_line": pd.to_numeric(g["total_line"], errors="coerce"),
        "home_ml": pd.to_numeric(g["home_moneyline"], errors="coerce"),
        "away_ml": pd.to_numeric(g["away_moneyline"], errors="coerce"),
        "home_rest": g["home_rest"],
        "away_rest": g["away_rest"],
        "div_game": g["div_game"],
        "primetime": (hour >= 19) | g["weekday"].isin(["Monday", "Thursday"]),
        "roof": g["roof"],
        "temp": pd.to_numeric(g["temp"], errors="coerce"),
        "wind": pd.to_numeric(g["wind"], errors="coerce"),
        "referee": g.get("referee"),
        "home_qb": g.get("home_qb_name"),
        "away_qb": g.get("away_qb_name"),
        "home_coach": g.get("home_coach"),
        "away_coach": g.get("away_coach"),
        "stadium": g.get("stadium"),
        "neutral": g["location"].eq("Neutral"),
    })
    return out


def upcoming(days: int = 7, today: date | None = None) -> pd.DataFrame:
    g = games()
    t = pd.Timestamp(today or date.today())
    return g[(g["date"] >= t) & (g["date"] <= t + pd.Timedelta(days=days)) & g["home_score"].isna()]


@lru_cache(maxsize=8)
def player_weekly(season: int) -> pd.DataFrame:
    df = cache.get_csv(PLAYER_WEEK_URL.format(season=season), ttl=cache.TTL_GAMELOG, low_memory=False)
    if df.empty:
        return df
    df["rush_rec_yds"] = df["rushing_yards"].fillna(0) + df["receiving_yards"].fillna(0)
    df["pass_rush_yds"] = df["passing_yards"].fillna(0) + df["rushing_yards"].fillna(0)
    df["anytime_td"] = ((df["rushing_tds"].fillna(0) + df["receiving_tds"].fillna(0)) > 0).astype(int)
    df["tackles"] = df.get("def_tackles_solo", 0).fillna(0) + df.get("def_tackle_assists", 0).fillna(0)
    df["kicking_points"] = df.get("fg_made", 0).fillna(0) * 3 + df.get("pat_made", 0).fillna(0)
    df["team"] = df["team"].map(lambda c: teams.NFL_LEGACY.get(c, c))
    df["opponent_team"] = df["opponent_team"].map(lambda c: teams.NFL_LEGACY.get(c, c))
    return df


def player_log(name: str, stat: str, seasons: list[int] | None = None) -> dict:
    col = PROP_STATS.get(stat.lower().replace(" ", "_"), stat)
    seasons = seasons or [current_season() - 1, current_season()]
    frames = []
    for s in seasons:
        try:
            frames.append(player_weekly(s))
        except cache.SourceError:
            continue
    if not frames:
        raise cache.SourceError("no nflverse player data available for those seasons")
    df = pd.concat(frames, ignore_index=True)
    if col not in df:
        raise ValueError(f"unknown NFL stat {stat!r}; try one of {sorted(set(PROP_STATS))}")
    key = name.lower().strip()
    m = df["player_display_name"].str.lower().eq(key) | df["player_name"].str.lower().eq(key)
    if not m.any():
        m = df["player_display_name"].str.lower().str.contains(key, regex=False, na=False)
    sub = df[m]
    if sub.empty:
        raise ValueError(f"no NFL player matching {name!r}")
    pid = sub["player_id"].value_counts().index[0]
    sub = sub[sub["player_id"] == pid].sort_values(["season", "week"])
    sched = games()[["game_id", "home"]]
    sub = sub.merge(sched, on="game_id", how="left") if "game_id" in sub else sub
    return {
        "player": sub["player_display_name"].iloc[-1],
        "position": sub["position"].iloc[-1],
        "team": sub["team"].iloc[-1],
        "stat": col,
        "games": [
            {"season": int(r.season), "week": int(r.week), "opp": r.opponent_team,
             "home": bool(getattr(r, "home", None) == r.team), "value": float(0 if pd.isna(getattr(r, col)) else getattr(r, col))}
            for r in sub.itertuples()
        ],
    }


def team_season_summary(team: str, season: int | None = None) -> dict:
    from jaiden.analytics.trends import team_rows

    season = season or current_season()
    t = team_rows(games())
    t = t[(t["team"] == team) & (t["season"] == season) & t["played"]]
    if t.empty:
        return {"team": team, "season": season, "games": 0}
    return {
        "team": team, "season": season, "games": int(len(t)),
        "su": f"{(t['su'] == 'W').sum()}-{(t['su'] == 'L').sum()}" + (f"-{(t['su'] == 'T').sum()}" if (t['su'] == 'T').any() else ""),
        "ats": f"{(t['ats'] == 'W').sum()}-{(t['ats'] == 'L').sum()}-{(t['ats'] == 'P').sum()}",
        "ou": f"{(t['ou'] == 'O').sum()}-{(t['ou'] == 'U').sum()}-{(t['ou'] == 'P').sum()}",
        "ppg": round(float(t["pts"].mean()), 1),
        "opp_ppg": round(float(t["opp_pts"].mean()), 1),
        "avg_margin": round(float(t["margin"].mean()), 1),
        "avg_ats_margin": round(float(t["ats_margin"].mean()), 1),
        "home_ats": _rec(t[t["is_home"]], "ats"), "away_ats": _rec(t[~t["is_home"]], "ats"),
        "fav_ats": _rec(t[t["favorite"] == True], "ats"), "dog_ats": _rec(t[t["spread"] > 0], "ats"),  # noqa: E712
        "last_5": [f"{r.su} {int(r.pts)}-{int(r.opp_pts)} {'vs' if r.is_home else '@'} {r.opp} (ATS {r.ats})"
                   for r in t.tail(5).itertuples()],
    }


def _rec(t: pd.DataFrame, col: str) -> str:
    return f"{(t[col] == 'W').sum()}-{(t[col] == 'L').sum()}"


def epa_summary(team: str, season: int | None = None) -> dict:
    """Offense/defense efficiency from weekly player stats (EPA totals per game)."""
    season = season or current_season()
    try:
        df = player_weekly(season)
    except cache.SourceError as e:
        return {"error": str(e)}
    if df.empty:
        return {}
    off = df[df["team"] == team].groupby("week")[["passing_epa", "rushing_epa", "receiving_epa"]].sum()
    deff = df[df["opponent_team"] == team].groupby("week")[["passing_epa", "rushing_epa"]].sum()
    if off.empty:
        return {}
    lg_off = df.groupby(["team", "week"])[["passing_epa", "rushing_epa"]].sum().groupby("team").mean()
    lg_off["tot"] = lg_off.sum(axis=1)
    rank = lg_off["tot"].rank(ascending=False)
    return {
        "season": season,
        "off_pass_epa_per_game": round(float(off["passing_epa"].mean()), 2),
        "off_rush_epa_per_game": round(float(off["rushing_epa"].mean()), 2),
        "def_pass_epa_allowed_per_game": round(float(deff["passing_epa"].mean()), 2) if len(deff) else None,
        "def_rush_epa_allowed_per_game": round(float(deff["rushing_epa"].mean()), 2) if len(deff) else None,
        "offense_epa_rank": int(rank.get(team, np.nan)) if team in rank else None,
    }
