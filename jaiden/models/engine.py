"""Turns slider settings into predicted margins and bets, and replays them over past seasons.

A model is one weight (0-10) per factor. Its rating of a game is the weighted sum of the factor values; how many points
one unit of rating is worth, and home advantage, are learned from earlier seasons only. The bet is the side where the
prediction and the sportsbook disagree most.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import numpy as np
from scipy.stats import norm

from jaiden import config
from jaiden.models import ratings

MAX_WEIGHT = 10
# Most bets per period. NFL weeks run Thursday to Wednesday; three a week lost less than five on past seasons.
MAX_BETS = {"nfl": (3, "week"), "nba": (5, "day"), "mlb": (5, "day"), "nhl": (5, "day")}
SHOW_FROM = 2022             # first season in the results; older ones are only learned from
MIN_GAP = {"nfl": 2.0, "nba": 3.0, "mlb": 0.04, "nhl": 0.04}     # points against the spread, or win probability
MIN_LEARN = 200              # finished games needed before a season can be tested
SPREAD_PRICE = -110          # assumed for past spreads: their prices weren't stored
FULL_SEASON = {"nfl": 285, "nba": 1300, "mlb": 2430, "nhl": 1390}
MIN_SEASONS = 2.0            # seasons' worth of priced games before a league opens
OPEN_EARLY = {"nhl": 0.8}    # opened with less (ESPN has no usable NHL prices before Dec 2025); the page says so
FEW_BETS = 100


def clean_weights(sport: str, weights: dict[str, Any]) -> dict[str, int]:
    """Whole numbers from 0 to 10 for exactly this league's factors. Raises ValueError with a message for the user."""
    if sport not in ratings.FACTORS:
        raise ValueError("Pick a league first.")
    out = {}
    for f in ratings.FACTORS[sport]:
        try:
            v = int(weights.get(f.key, 0) or 0)
        except (TypeError, ValueError):
            raise ValueError(f"{f.label} must be a number from 0 to {MAX_WEIGHT}.") from None
        if not 0 <= v <= MAX_WEIGHT:
            raise ValueError(f"{f.label} must be from 0 to {MAX_WEIGHT}.")
        out[f.key] = v
    if not any(out.values()):
        raise ValueError("Move at least one slider above 0.")
    return out


def _implied(ml: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(ml > 0, 100 / (ml + 100), -ml / (-ml + 100))


def _payout(ml: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(ml > 0, ml / 100, 100 / -ml)


def _learn(score: np.ndarray, margin: np.ndarray, neutral: np.ndarray) -> tuple[float, float, float]:
    """(home advantage, points per unit of rating, spread of the misses) from finished games."""
    home = (~neutral).astype(float)
    x = np.column_stack([home, score])
    (adv, b), *_ = np.linalg.lstsq(x, margin, rcond=None)
    if b < 0:                                    # the factors pointed the wrong way: trust them not at all
        adv, b = float(np.average(margin, weights=home)) if home.any() else 0.0, 0.0
    return float(adv), float(b), float(np.std(margin - adv * home - b * score))


def predict(sport: str, weights: dict[str, int], data: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Predicted home margin and home win probability per game. Every season uses only seasons before it."""
    w = np.array([weights[f.key] for f in ratings.FACTORS[sport]], dtype=float)
    z = data["z"].astype(float)
    done = np.isfinite(data["margin"])
    usable = done & (data["covered"] | (sport == "nfl"))
    pred, prob = np.full(len(z), np.nan), np.full(len(z), np.nan)
    first = data["season"].min() if len(z) else 0
    for s in np.unique(data["season"]):
        past = usable & (data["season"] < s)
        if s > first:                            # the first season's ratings start from nothing: learn from later ones when we can
            later = past & (data["season"] > first)
            past = later if later.sum() >= MIN_LEARN else past
        if past.sum() < MIN_LEARN:
            continue
        scale = z[past].std(axis=0)
        scale[scale == 0] = 1.0
        score = (z / scale) @ w / w.sum()
        adv, b, sd = _learn(score[past], data["margin"][past].astype(float), data["neutral"][past])
        now = data["season"] == s
        pred[now] = adv * ~data["neutral"][now] + b * score[now]
        # Baseball's home side skips its last at-bat when ahead, so it wins more often than its average margin implies.
        learned = adv * ~data["neutral"][past] + b * score[past]
        shift = sd * (norm.ppf((data["margin"][past] > 0).mean()) - norm.ppf(norm.cdf(learned / sd).mean()))
        prob[now] = norm.cdf((pred[now] + shift) / sd)
    return {"margin": pred, "home_prob": prob}


def choose(sport: str, p: dict[str, np.ndarray], data: dict[str, np.ndarray], keep: np.ndarray) -> dict[str, np.ndarray]:
    """The bets among the games in `keep`, in date order: the biggest disagreements of each day (NFL: week), up to the
    league's limit. Sides: 1 home, -1 away."""
    if sport in config.ML_SPORTS:
        ih, ia = _implied(data["home_ml"].astype(float)), _implied(data["away_ml"].astype(float))
        gap = p["home_prob"] - ih / (ih + ia)
        price = np.where(gap > 0, data["home_ml"], data["away_ml"]).astype(float)
        lo, hi = config.TRACKER_PRICE_RANGE
        with np.errstate(invalid="ignore"):
            playable = (price >= lo) & (price <= hi)
    else:
        gap = p["margin"] + data["spread"]
        price = np.full(len(gap), float(SPREAD_PRICE))
        playable = np.ones(len(gap), bool)
    size = np.abs(np.nan_to_num(gap.astype(float)))
    idx = np.flatnonzero(keep & playable & (size >= MIN_GAP[sport]))
    limit, per = MAX_BETS[sport]
    period = data["day"] // 7 if per == "week" else data["day"]      # day 0 was a Thursday
    idx = idx[np.lexsort((data["game_id"][idx], -size[idx], period[idx]))]
    starts = np.searchsorted(period[idx], period[idx])               # position of each period's first bet
    idx = idx[np.arange(len(idx)) - starts < limit]
    idx = idx[np.lexsort((-size[idx], data["day"][idx]))]
    return {"idx": idx, "side": np.sign(gap[idx]).astype(int), "gap": gap[idx], "price": price[idx]}


def grade(sport: str, bets: dict[str, np.ndarray], data: dict[str, np.ndarray]) -> np.ndarray:
    """Units won or lost per bet, one unit each (0 = push)."""
    i, side = bets["idx"], bets["side"]
    m = data["margin"][i].astype(float) * side
    if sport not in config.ML_SPORTS:
        m = m + data["spread"][i].astype(float) * side
    return np.where(m > 0, _payout(bets["price"]), np.where(m < 0, -1.0, 0.0))


def coverage(sport: str) -> dict[str, Any]:
    """How much priced, rated history a league has, and whether that is enough to open its builder."""
    needs = min(MIN_SEASONS, OPEN_EARLY.get(sport, MIN_SEASONS))
    data = ratings.load(sport)
    if data is None:                             # not set up yet, which says nothing about how much history there is
        return {"open": False, "ready": False, "needs": needs, "thin": True, "seasons": 0.0, "games": 0}
    line = np.isfinite(data["home_ml"]) if sport in config.ML_SPORTS else np.isfinite(data["spread"])
    ok = line & np.isfinite(data["margin"]) & (data["covered"] | (sport == "nfl"))
    ok &= (data["season"] > data["season"].min()) & (data["season"] >= SHOW_FROM)
    n = round(int(ok.sum()) / FULL_SEASON[sport], 1)
    by = {int(s): int((ok & (data["season"] == s)).sum()) for s in np.unique(data["season"])}
    return {"open": n >= needs, "ready": True, "needs": needs, "thin": n < MIN_SEASONS, "seasons": n, "games": int(ok.sum()), "by_season": by}


def _day(n: int) -> str:
    return (date(1970, 1, 1) + timedelta(days=int(n))).isoformat()


def _tally(units: np.ndarray) -> dict[str, Any]:
    n = len(units)
    return {"bets": n, "wins": int((units > 0).sum()), "losses": int((units < 0).sum()), "pushes": int((units == 0).sum()),
            "units": round(float(units.sum()), 1), "roi": round(float(units.mean()) * 100, 1) if n else None}


def verdict(units: np.ndarray) -> dict[str, str]:
    """One plain sentence on what the past result means."""
    if len(units) < FEW_BETS:
        return {"key": "few", "text": f"Only {len(units)} bet{'s' if len(units) != 1 else ''}. That is too few to tell."}
    se = float(units.std(ddof=1)) / len(units) ** 0.5
    t = float(units.mean()) / se if se else 0.0
    if t >= 2:
        return {"key": "strong", "text": "It made money, and more than luck usually explains. New games are the real test."}
    if units.sum() > 0:
        return {"key": "luck", "text": "It made money, but that could just be luck."}
    return {"key": "lost", "text": "It lost money. Most models do, because sportsbooks are hard to beat."}


def backtest(sport: str, weights: dict[str, Any], recent: int = 6) -> dict[str, Any]:
    """How these sliders would have done on past seasons."""
    weights = clean_weights(sport, weights)
    data = ratings.load(sport)
    if data is None:
        raise LookupError("This league's history is still being prepared.")
    p = predict(sport, weights, data)
    keep = np.isfinite(data["margin"]) & (data["covered"] | (sport == "nfl")) & (data["season"] >= SHOW_FROM)
    bets = choose(sport, p, data, keep)
    units = grade(sport, bets, data)
    i = bets["idx"]
    season = data["season"][i]
    days = data["day"][i]
    curve = []
    if len(i):
        total = np.cumsum(units)
        last = np.flatnonzero(np.append(days[1:] != days[:-1], True))          # one point per day
        step = max(1, len(last) // 150)
        pts = sorted({*last[::step].tolist(), int(last[-1])})
        curve = [{"day": _day(days[k]), "units": round(float(total[k]), 1), "bets": int(k) + 1} for k in pts]
    out = []
    for k in range(len(i) - 1, max(-1, len(i) - 1 - recent), -1):
        g, home = i[k], bets["side"][k] > 0
        b = {"day": _day(days[k]), "home": str(data["home"][g]), "away": str(data["away"][g]),
             "team": str(data["home"][g] if home else data["away"][g]), "price": int(bets["price"][k]),
             "result": "won" if units[k] > 0 else "lost" if units[k] < 0 else "push"}
        if sport in config.ML_SPORTS:
            prob = float(p["home_prob"][g])
            b["model"] = round((prob if home else 1 - prob) * 100)
        else:
            b["line"] = float(data["spread"][g]) * (1 if home else -1)
            b["model"] = round(float(p["margin"][g]) * (1 if home else -1), 1)
        out.append(b)
    return {"sport": sport, "weights": weights, **_tally(units), "verdict": verdict(units), "curve": curve, "recent": out,
            "seasons": [{"season": int(s), **_tally(units[season == s])} for s in np.unique(season)[::-1]],
            "limit": MAX_BETS[sport][0], "per": MAX_BETS[sport][1],
            "market": "moneyline" if sport in config.ML_SPORTS else "spread"}
