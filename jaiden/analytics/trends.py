"""Situational trend engine.

Works on a sport-agnostic *games* table (one row per game, home perspective):

    game_id, sport, season, date, game_type, home, away, home_score, away_score,
    home_spread (points given to the home team; negative = home favoured),
    total_line, home_ml, away_ml, home_rest, away_rest, div_game, primetime,
    roof, temp, wind

`team_rows()` turns that into two rows per game (one per team) with prior-game
features, then `evaluate()` grades a filtered set for a bet type and reports
the record, ROI, a significance test against break-even, a confidence interval
and a split-sample stability check, so data-mined "trends" are flagged.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import binomtest, norm

from jaiden.analytics.odds_math import BREAKEVEN_110, american_to_decimal, implied_prob

BLOWOUT = {"nfl": 14, "nba": 15, "mlb": 5, "nhl": 3}
SPREAD_BUCKETS = {
    "nfl": [(0, 3, "0-2.5"), (3, 7, "3-6.5"), (7, 99, "7+")],
    "nba": [(0, 4.5, "0-4"), (4.5, 9, "4.5-8.5"), (9, 99, "9+")],
    "mlb": [],
    "nhl": [],
}
ML_BUCKETS = [(-10000, -200, "heavy fav (-200 or shorter)"), (-200, -130, "fav (-199 to -130)"),
              (-130, 130, "near pick'em"), (130, 10000, "dog (+130 or longer)")]


# ---------------------------------------------------------------- team-perspective rows
def team_rows(games: pd.DataFrame) -> pd.DataFrame:
    g = games.copy()
    g["date"] = pd.to_datetime(g["date"])
    for col in ("home_spread", "total_line", "home_ml", "away_ml", "home_rest", "away_rest",
                "div_game", "temp", "wind"):
        if col not in g:
            g[col] = np.nan
    for col in ("primetime",):
        if col not in g:
            g[col] = False
    for col in ("roof", "game_type"):
        if col not in g:
            g[col] = None

    common = ["game_id", "sport", "season", "date", "game_type", "total_line", "div_game", "primetime",
              "roof", "temp", "wind"]
    home = g[common].copy()
    home["team"], home["opp"], home["is_home"] = g["home"], g["away"], True
    home["pts"], home["opp_pts"] = g["home_score"], g["away_score"]
    home["spread"], home["ml"], home["opp_ml"] = g["home_spread"], g["home_ml"], g["away_ml"]
    home["rest"], home["opp_rest"] = g["home_rest"], g["away_rest"]

    away = g[common].copy()
    away["team"], away["opp"], away["is_home"] = g["away"], g["home"], False
    away["pts"], away["opp_pts"] = g["away_score"], g["home_score"]
    away["spread"], away["ml"], away["opp_ml"] = -g["home_spread"], g["away_ml"], g["home_ml"]
    away["rest"], away["opp_rest"] = g["away_rest"], g["home_rest"]

    t = pd.concat([home, away], ignore_index=True)
    t["played"] = t["pts"].notna() & t["opp_pts"].notna()
    t["margin"] = t["pts"] - t["opp_pts"]
    t["su"] = np.where(~t["played"], None, np.where(t["margin"] > 0, "W", np.where(t["margin"] < 0, "L", "T")))
    t["ats_margin"] = t["margin"] + t["spread"]
    t["ats"] = np.where(~t["played"] | t["spread"].isna(), None,
                        np.where(t["ats_margin"] > 0, "W", np.where(t["ats_margin"] < 0, "L", "P")))
    t["ou_margin"] = (t["pts"] + t["opp_pts"]) - t["total_line"]
    t["ou"] = np.where(~t["played"] | t["total_line"].isna(), None,
                       np.where(t["ou_margin"] > 0, "O", np.where(t["ou_margin"] < 0, "U", "P")))
    t["favorite"] = t["spread"] < 0
    t.loc[t["spread"].isna() & t["ml"].notna(), "favorite"] = t["ml"] < t["opp_ml"]
    t["month"] = t["date"].dt.month
    t["weekday"] = t["date"].dt.day_name()

    # Prior-game features (same team, same season)
    t = t.sort_values(["team", "date"]).reset_index(drop=True)
    grp = t.groupby(["team", "season"], sort=False)
    t["prev_su"] = grp["su"].shift(1)
    t["prev_ats"] = grp["ats"].shift(1)
    t["prev_ou"] = grp["ou"].shift(1)
    t["prev_margin"] = grp["margin"].shift(1)
    t["prev_was_home"] = grp["is_home"].shift(1)
    t["games_into_season"] = grp.cumcount()

    # current SU win/loss streak entering the game
    def _streak(s: pd.Series, val: str) -> pd.Series:
        out, run = [], 0
        for v in s:
            out.append(run)
            run = run + 1 if v == val else 0
        return pd.Series(out, index=s.index)

    t["win_streak"] = grp["su"].transform(lambda s: _streak(s, "W"))
    t["loss_streak"] = grp["su"].transform(lambda s: _streak(s, "L"))
    # season-to-date ATS cover rate entering the game
    covers = (t["ats"] == "W").astype(float)
    graded = t["ats"].isin(["W", "L"]).astype(float)
    t["_cov"] = covers
    t["_grd"] = graded
    cum_cov = t.groupby(["team", "season"])["_cov"].cumsum() - t["_cov"]
    cum_grd = t.groupby(["team", "season"])["_grd"].cumsum() - t["_grd"]
    t["ats_pct_to_date"] = np.where(cum_grd >= 3, cum_cov / cum_grd.replace(0, np.nan), np.nan)
    t = t.drop(columns=["_cov", "_grd"])

    if "rest" in t and t["rest"].isna().all():
        t["rest"] = grp["date"].diff().dt.days
        t["opp_rest"] = np.nan
    return t


# ---------------------------------------------------------------- filters
FILTER_DOCS: dict[str, str] = {
    "location": "'home' or 'away'",
    "role": "'favorite', 'underdog' or 'pickem'",
    "spread_min / spread_max": "team's spread, team perspective (+3 = getting 3 points; -7 = laying 7)",
    "total_min / total_max": "game total (over/under line)",
    "ml_min / ml_max": "team's moneyline, American odds",
    "rest_min / rest_max": "days since the team's previous game",
    "opp_rest_min / opp_rest_max": "days since the opponent's previous game",
    "rest_adv_min": "team rest minus opponent rest (days)",
    "off_bye": "true = coming off a bye (NFL, 13+ days rest)",
    "back_to_back": "true = second night of a back-to-back (1 day rest)",
    "opp_back_to_back": "true = opponent on 2nd night of a back-to-back",
    "after": "previous game result: su_win, su_loss, ats_win, ats_loss, over, under, blowout_win, blowout_loss, home, away",
    "win_streak_min / loss_streak_min": "straight-up streak entering the game",
    "ats_pct_to_date_min / ats_pct_to_date_max": "season ATS cover rate entering game (0-1, needs 3+ graded games)",
    "div_game": "true/false divisional matchup",
    "primetime": "true/false night/national TV game",
    "playoffs": "true/false",
    "season_min / season_max": "season range, e.g. 2015",
    "months": "list of month numbers",
    "weekdays": "list of weekday names, e.g. ['Monday','Thursday']",
    "opponent": "opponent team code",
    "roof": "'outdoors', 'dome', 'closed', 'open'",
    "wind_min": "mph (NFL weather from nflverse)",
    "temp_max / temp_min": "degrees F",
    "games_into_season_min / games_into_season_max": "games already played this season",
}


def apply_filters(t: pd.DataFrame, f: dict[str, Any], sport: str) -> pd.DataFrame:
    m = pd.Series(True, index=t.index)
    f = {k: v for k, v in (f or {}).items() if v is not None and v != ""}
    if "location" in f:
        m &= t["is_home"] if f["location"] == "home" else ~t["is_home"]
    if "role" in f:
        if f["role"] == "favorite":
            m &= t["favorite"] == True  # noqa: E712
        elif f["role"] == "underdog":
            m &= (t["spread"] > 0) | (t["spread"].isna() & (t["ml"] > t["opp_ml"]))
        elif f["role"] == "pickem":
            m &= t["spread"] == 0
    rng = {
        "spread": "spread", "total": "total_line", "ml": "ml", "rest": "rest", "opp_rest": "opp_rest",
        "ats_pct_to_date": "ats_pct_to_date", "games_into_season": "games_into_season",
        "season": "season", "temp": "temp",
    }
    for key, col in rng.items():
        if f"{key}_min" in f:
            m &= t[col] >= float(f[f"{key}_min"])
        if f"{key}_max" in f:
            m &= t[col] <= float(f[f"{key}_max"])
    if "rest_adv_min" in f:
        m &= (t["rest"] - t["opp_rest"]) >= float(f["rest_adv_min"])
    if f.get("off_bye") is not None:
        cond = t["rest"] >= 13
        m &= cond if _truthy(f["off_bye"]) else ~cond
    if f.get("back_to_back") is not None:
        cond = t["rest"] <= 1
        m &= cond if _truthy(f["back_to_back"]) else ~cond
    if f.get("opp_back_to_back") is not None:
        cond = t["opp_rest"] <= 1
        m &= cond if _truthy(f["opp_back_to_back"]) else ~cond
    if "after" in f:
        a = f["after"]
        blow = BLOWOUT.get(sport, 14)
        cond = {
            "su_win": t["prev_su"] == "W", "su_loss": t["prev_su"] == "L",
            "ats_win": t["prev_ats"] == "W", "ats_loss": t["prev_ats"] == "L",
            "over": t["prev_ou"] == "O", "under": t["prev_ou"] == "U",
            "blowout_win": t["prev_margin"] >= blow, "blowout_loss": t["prev_margin"] <= -blow,
            "home": t["prev_was_home"] == True, "away": t["prev_was_home"] == False,  # noqa: E712
        }.get(a)
        if cond is None:
            raise ValueError(f"unknown 'after' value {a!r}")
        m &= cond
    if "win_streak_min" in f:
        m &= t["win_streak"] >= int(f["win_streak_min"])
    if "loss_streak_min" in f:
        m &= t["loss_streak"] >= int(f["loss_streak_min"])
    if f.get("div_game") is not None:
        m &= t["div_game"] == (1 if _truthy(f["div_game"]) else 0)
    if f.get("primetime") is not None:
        m &= t["primetime"] == _truthy(f["primetime"])
    if f.get("playoffs") is not None:
        post = t["game_type"].fillna("REG") != "REG"
        m &= post if _truthy(f["playoffs"]) else ~post
    if "months" in f:
        m &= t["month"].isin([int(x) for x in f["months"]])
    if "weekdays" in f:
        m &= t["weekday"].isin([str(x).capitalize() for x in f["weekdays"]])
    if "opponent" in f:
        m &= t["opp"].str.upper() == str(f["opponent"]).upper()
    if "roof" in f:
        m &= t["roof"] == f["roof"]
    if "wind_min" in f:
        m &= t["wind"] >= float(f["wind_min"])
    return t[m]


def _truthy(v: Any) -> bool:
    return v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "y")


# ---------------------------------------------------------------- evaluation
@dataclass
class Record:
    wins: int
    losses: int
    pushes: int

    @property
    def n(self) -> int:
        return self.wins + self.losses

    @property
    def pct(self) -> float | None:
        return self.wins / self.n if self.n else None


def wilson(w: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    if n == 0:
        return None
    p = w / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(c - h, 3), round(c + h, 3))


def _grade(rows: pd.DataFrame, bet: str, side: str) -> pd.Series:
    """Return W/L/P per row for the bet (team perspective), NaN if ungradeable."""
    if bet == "ats":
        return rows["ats"]
    if bet == "su" or bet == "ml":
        return rows["su"].replace({"T": "P"})
    if bet == "ou":
        want = "O" if side == "over" else "U"
        return rows["ou"].map(lambda v: None if v is None else ("P" if v == "P" else ("W" if v == want else "L")))
    raise ValueError(f"unknown bet type {bet!r}")


def evaluate(rows: pd.DataFrame, bet: str = "ats", side: str = "over", recent: int = 10,
             min_n: int = 30) -> dict[str, Any]:
    rows = rows[rows["played"]].sort_values("date")
    if bet == "ou":
        rows = rows.drop_duplicates("game_id") if rows["team"].nunique() > 2 else rows
    g = _grade(rows, bet, side)
    rows = rows.assign(grade=g)
    rows = rows[rows["grade"].notna()]
    rec = Record(int((rows["grade"] == "W").sum()), int((rows["grade"] == "L").sum()),
                 int((rows["grade"] == "P").sum()))
    out: dict[str, Any] = {
        "bet": bet if bet != "ou" else f"ou_{side}",
        "record": f"{rec.wins}-{rec.losses}" + (f"-{rec.pushes}" if rec.pushes else ""),
        "n": rec.n,
        "win_pct": round(rec.pct * 100, 1) if rec.pct is not None else None,
        "ci95_win_pct": [round(x * 100, 1) for x in wilson(rec.wins, rec.n)] if rec.n else None,
    }
    if rec.n == 0:
        out["verdict"] = "no graded games match these filters"
        return out

    if bet in ("ats", "ou"):
        roi = (rec.wins * (100 / 110) - rec.losses) / (rec.n + rec.pushes) * 100
        out["roi_pct_at_-110"] = round(roi, 1)
        p_side = binomtest(rec.wins, rec.n, BREAKEVEN_110, alternative="greater").pvalue
        p_fade = binomtest(rec.losses, rec.n, BREAKEVEN_110, alternative="greater").pvalue
        out["p_value"] = round(float(p_side), 4)
        out["p_value_fade"] = round(float(p_fade), 4)
        margin_col = "ats_margin" if bet == "ats" else "ou_margin"
        sign = -1 if (bet == "ou" and side == "under") else 1
        out["avg_cover_margin"] = round(float(sign * rows[margin_col].mean()), 2)
    elif bet == "ml":
        priced = rows[rows["ml"].notna()]
        if len(priced):
            stakes = len(priced)
            pnl = sum((american_to_decimal(o) - 1) if gr == "W" else (-1 if gr == "L" else 0)
                      for o, gr in zip(priced["ml"], priced["grade"]))
            exp_w = sum(implied_prob(o) for o in priced["ml"])
            var = sum(implied_prob(o) * (1 - implied_prob(o)) for o in priced["ml"])
            w = int((priced["grade"] == "W").sum())
            z = (w - exp_w) / math.sqrt(var) if var > 0 else 0
            out["roi_pct"] = round(pnl / stakes * 100, 1)
            out["units"] = round(pnl, 2)
            out["expected_wins_from_odds"] = round(exp_w, 1)
            out["p_value"] = round(float(1 - norm.cdf(z)), 4)
            out["p_value_fade"] = round(float(norm.cdf(z)), 4)
        else:
            out["note"] = "no moneyline prices available for ROI"
    else:  # su
        out["avg_margin"] = round(float(rows["margin"].mean()), 2)

    # stability: chronological halves and most-recent seasons
    half = len(rows) // 2
    if half >= 8:
        a, b = rows.iloc[:half], rows.iloc[half:]
        out["split_halves_win_pct"] = [_pct(a), _pct(b)]
    seasons = sorted(rows["season"].unique())
    if len(seasons) >= 4:
        last3 = rows[rows["season"].isin(seasons[-3:])]
        out["last_3_seasons"] = {"record": _rec_str(last3), "win_pct": _pct(last3)}
    out["by_season"] = {str(s): _rec_str(rows[rows["season"] == s]) for s in seasons[-6:]}
    out["recent_games"] = [
        {
            "date": d.strftime("%Y-%m-%d"), "team": tm, "opp": op, "home": bool(h),
            "score": f"{int(p)}-{int(o)}", "line": None if pd.isna(s) else float(s),
            "total": None if pd.isna(tl) else float(tl), "result": gr,
        }
        for d, tm, op, h, p, o, s, tl, gr in zip(
            rows["date"].tail(recent), rows["team"].tail(recent), rows["opp"].tail(recent),
            rows["is_home"].tail(recent), rows["pts"].tail(recent), rows["opp_pts"].tail(recent),
            rows["spread"].tail(recent), rows["total_line"].tail(recent), rows["grade"].tail(recent))
    ]
    out["verdict"] = verdict(out, min_n)
    return out


def _pct(rows: pd.DataFrame) -> float | None:
    w = int((rows["grade"] == "W").sum())
    l_ = int((rows["grade"] == "L").sum())
    return round(w / (w + l_) * 100, 1) if (w + l_) else None


def _rec_str(rows: pd.DataFrame) -> str:
    w = int((rows["grade"] == "W").sum())
    l_ = int((rows["grade"] == "L").sum())
    p = int((rows["grade"] == "P").sum())
    return f"{w}-{l_}" + (f"-{p}" if p else "")


def verdict(r: dict[str, Any], min_n: int = 30) -> str:
    n = r.get("n", 0)
    p = r.get("p_value")
    pf = r.get("p_value_fade")
    halves = r.get("split_halves_win_pct")
    be = BREAKEVEN_110 * 100 if r["bet"] != "ml" else 50
    if p is None:
        return "descriptive only (not a priced bet)"
    side, pv = ("back", p) if p <= (pf if pf is not None else 1) else ("fade", pf)
    if n < min_n:
        return f"small sample (n={n} < {min_n}) - treat as anecdotal"
    stable = True
    if halves and None not in halves and r["bet"] != "ml":
        stable = (all(h > be for h in halves) if side == "back" else all(h < 100 - be for h in halves))
    if pv < 0.01 and stable:
        return f"strong signal to {side} (p={pv}), stable across both halves of the sample"
    if pv < 0.05:
        return f"significant edge to {side} (p={pv})" + ("" if stable else " but NOT stable across halves - possible noise")
    if pv < 0.15:
        return f"lean to {side} (p={pv}); suggestive, not conclusive"
    return f"no reliable edge (p={pv}); consistent with chance"


def benjamini_hochberg(pvals: list[float]) -> list[float]:
    """Return BH-adjusted q-values (false discovery rate)."""
    n = len(pvals)
    if n == 0:
        return []
    order = sorted(range(n), key=lambda i: pvals[i])
    q = [0.0] * n
    prev = 1.0
    for rank, i in reversed(list(enumerate(order, start=1))):
        prev = min(prev, pvals[i] * n / rank)
        q[i] = prev
    return q


def spread_bucket(sport: str, spread: float | None) -> tuple[float, float, str] | None:
    if spread is None or (isinstance(spread, float) and math.isnan(spread)):
        return None
    a = abs(spread)
    for lo, hi, label in SPREAD_BUCKETS.get(sport, []):
        if lo <= a < hi:
            return lo, hi, label
    return None


def ml_bucket(ml: float | None) -> tuple[float, float, str] | None:
    if ml is None or (isinstance(ml, float) and math.isnan(ml)):
        return None
    for lo, hi, label in ML_BUCKETS:
        if lo <= ml < hi:
            return lo, hi, label
    return None
