"""Player-prop analysis: hit rates, distributions and a calibrated over/under probability."""
from __future__ import annotations

import math
from typing import Any, Sequence

import numpy as np
from scipy.stats import nbinom, norm, poisson

from jaiden.analytics.odds_math import devig, ev_pct, implied_prob, prob_to_american


def hit_rate(values: Sequence[float], line: float, side: str = "over") -> dict[str, Any]:
    v = np.asarray(values, dtype=float)
    if len(v) == 0:
        return {"n": 0}
    over = int((v > line).sum())
    under = int((v < line).sum())
    push = int((v == line).sum())
    hits = over if side == "over" else under
    return {"n": len(v), "hits": hits, "pushes": push,
            "hit_pct": round(hits / len(v) * 100, 1), "avg": round(float(v.mean()), 2)}


def model_prob(values: Sequence[float], line: float, half_life: float = 10.0) -> dict[str, Any]:
    """P(over) from a recency-weighted distribution fit, blended with the weighted empirical rate.

    Count-like stats with small means (e.g. threes, strikeouts, TDs, receptions) use a Poisson /
    negative binomial fit; larger stats (points, yards) use a normal with continuity correction.
    """
    v = np.asarray(values, dtype=float)
    n = len(v)
    if n < 3:
        return {"p_over": None, "method": "insufficient data"}
    # values are chronological; newest last
    w = 0.5 ** (np.arange(n)[::-1] / half_life)
    w = w / w.sum()
    mean = float((w * v).sum())
    var = float((w * (v - mean) ** 2).sum()) * n / max(n - 1, 1)
    integer_line = float(line).is_integer()
    count_like = bool(np.all(np.equal(np.mod(v, 1), 0))) and mean < 12

    if count_like:
        k = math.floor(line)  # P(X > line) = 1 - P(X <= floor(line))
        if var > mean * 1.15 and mean > 0:
            p_nb = mean / var
            r = mean * p_nb / (1 - p_nb)
            p_over = float(1 - nbinom.cdf(k, r, p_nb))
            p_push = float(nbinom.pmf(int(line), r, p_nb)) if integer_line else 0.0
            method = "negative binomial (overdispersed counts)"
        else:
            p_over = float(1 - poisson.cdf(k, max(mean, 1e-6)))
            p_push = float(poisson.pmf(int(line), max(mean, 1e-6))) if integer_line else 0.0
            method = "poisson"
    else:
        sd = max(math.sqrt(var), 1e-6)
        p_over = float(1 - norm.cdf(line + 0.5, mean, sd)) if integer_line else float(1 - norm.cdf(line, mean, sd))
        p_push = float(norm.cdf(line + 0.5, mean, sd) - norm.cdf(line - 0.5, mean, sd)) if integer_line else 0.0
        method = "normal"

    emp_over = float((w * (v > line)).sum())
    # Shrink the empirical rate toward the model; more games -> more weight on the empirical rate.
    k_prior = 15.0
    blended = (n * emp_over + k_prior * p_over) / (n + k_prior)
    return {
        "p_over": round(blended, 4),
        "p_under": round(max(0.0, 1 - blended - p_push), 4),
        "p_push": round(p_push, 4),
        "weighted_mean": round(mean, 2),
        "weighted_sd": round(math.sqrt(var), 2),
        "method": method + " blended with recency-weighted hit rate",
    }


def analyze_prop(values: Sequence[float], line: float, *, over_odds: float | None = None,
                 under_odds: float | None = None, splits: dict[str, Sequence[float]] | None = None,
                 minutes: Sequence[float] | None = None) -> dict[str, Any]:
    v = list(values)
    out: dict[str, Any] = {"line": line, "games": len(v)}
    if not v:
        out["note"] = "no games found"
        return out
    out["hit_rates_over"] = {
        "last_5": hit_rate(v[-5:], line), "last_10": hit_rate(v[-10:], line),
        "last_20": hit_rate(v[-20:], line), "season_or_all": hit_rate(v, line),
    }
    arr = np.asarray(v, dtype=float)
    out["distribution"] = {
        "mean": round(float(arr.mean()), 2), "median": float(np.median(arr)),
        "sd": round(float(arr.std(ddof=1)), 2) if len(arr) > 1 else 0.0,
        "p10": float(np.percentile(arr, 10)), "p90": float(np.percentile(arr, 90)),
        "min": float(arr.min()), "max": float(arr.max()),
        "last_10_values": [float(x) for x in v[-10:]],
    }
    if len(v) >= 10:
        l5, season = float(arr[-5:].mean()), float(arr.mean())
        out["form"] = {"last_5_avg": round(l5, 2), "overall_avg": round(season, 2),
                       "trend": "heating up" if l5 > season * 1.1 else "cooling off" if l5 < season * 0.9 else "steady"}
    if minutes is not None and len(minutes) == len(v) and len(v) >= 5:
        mins = np.asarray(minutes, dtype=float)
        per_min = arr / np.where(mins > 0, mins, np.nan)
        out["minutes"] = {"last_5_avg": round(float(np.nanmean(mins[-5:])), 1),
                          "overall_avg": round(float(np.nanmean(mins)), 1),
                          "per_minute_rate": round(float(np.nanmean(per_min)), 3)}
    if splits:
        out["splits"] = {k: hit_rate(s, line) for k, s in splits.items() if len(s)}

    m = model_prob(v, line)
    out["model"] = m
    if m.get("p_over") is not None:
        p_o, p_u = m["p_over"], m["p_under"]
        denom = p_o + p_u
        out["fair_odds"] = {
            "over": prob_to_american(min(max(p_o / denom, 0.01), 0.99)),
            "under": prob_to_american(min(max(p_u / denom, 0.01), 0.99)),
        }
        market: dict[str, Any] = {}
        if over_odds is not None and under_odds is not None:
            nv = devig([over_odds, under_odds])
            market = {"over_odds": over_odds, "under_odds": under_odds,
                      "no_vig_p_over": round(nv[0], 4), "hold_pct": round((implied_prob(over_odds) + implied_prob(under_odds) - 1) * 100, 2)}
        elif over_odds is not None:
            market = {"over_odds": over_odds, "implied_p_over": round(implied_prob(over_odds), 4)}
        if market:
            if over_odds is not None:
                market["ev_over_pct"] = round(ev_pct(p_o / denom, over_odds), 2)
            if under_odds is not None:
                market["ev_under_pct"] = round(ev_pct(p_u / denom, under_odds), 2)
            out["market"] = market
    return out
