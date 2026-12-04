"""Odds conversions, vig removal, expected value, Kelly sizing and closing-line value."""
from __future__ import annotations

import math
from typing import Sequence

from scipy.optimize import brentq

BREAKEVEN_110 = 110 / 210  # 0.5238...


def american_to_decimal(odds: float) -> float:
    if odds == 0:
        raise ValueError("American odds cannot be 0")
    return 1 + (odds / 100 if odds > 0 else 100 / -odds)


def decimal_to_american(dec: float) -> int:
    if dec <= 1:
        raise ValueError("decimal odds must be > 1")
    return int(round((dec - 1) * 100)) if dec >= 2 else int(round(-100 / (dec - 1)))


def implied_prob(odds: float) -> float:
    """Implied probability of American odds (includes vig)."""
    return 1 / american_to_decimal(odds)


def prob_to_american(p: float) -> int:
    if not 0 < p < 1:
        raise ValueError("probability must be in (0, 1)")
    return decimal_to_american(1 / p)


def hold(odds: Sequence[float]) -> float:
    """Bookmaker margin of a complete market (e.g. both sides of a spread)."""
    return sum(implied_prob(o) for o in odds) - 1


def devig_multiplicative(odds: Sequence[float]) -> list[float]:
    raw = [implied_prob(o) for o in odds]
    s = sum(raw)
    return [r / s for r in raw]


def devig_power(odds: Sequence[float]) -> list[float]:
    """Power method: find k with sum(p_i^k)=1. Handles favourite-longshot bias better."""
    raw = [implied_prob(o) for o in odds]
    if abs(sum(raw) - 1) < 1e-9:
        return raw
    k = brentq(lambda k: sum(p ** k for p in raw) - 1, 0.5, 3.0)
    return [p ** k for p in raw]


def devig(odds: Sequence[float], method: str = "power") -> list[float]:
    if len(odds) < 2:
        raise ValueError("need both sides of a market to remove the vig")
    return devig_power(odds) if method == "power" else devig_multiplicative(odds)


def ev_pct(true_prob: float, odds: float) -> float:
    """Expected profit per 1 unit staked, as a percentage."""
    return (true_prob * american_to_decimal(odds) - 1) * 100


def kelly_fraction(true_prob: float, odds: float) -> float:
    """Full-Kelly fraction of bankroll (0 when there is no edge)."""
    b = american_to_decimal(odds) - 1
    f = (b * true_prob - (1 - true_prob)) / b
    return max(0.0, f)


def kelly_stake(true_prob: float, odds: float, bankroll: float, fraction: float = 0.25,
                max_pct: float = 0.05) -> dict:
    full = kelly_fraction(true_prob, odds)
    pct = min(full * fraction, max_pct)
    return {
        "full_kelly_pct": round(full * 100, 2),
        "fraction_used": fraction,
        "stake_pct": round(pct * 100, 2),
        "stake": round(bankroll * pct, 2),
        "capped": full * fraction > max_pct,
    }


def profit(odds: float, stake: float, result: str) -> float:
    if result == "win":
        return round(stake * (american_to_decimal(odds) - 1), 2)
    if result == "loss":
        return -stake
    if result == "half_win":
        return round(stake * (american_to_decimal(odds) - 1) / 2, 2)
    if result == "half_loss":
        return -stake / 2
    return 0.0  # push / void


def clv_pct(bet_odds: float, closing_odds: float, closing_other_side: float | None = None) -> float:
    """Closing line value: how much better your price was than the (no-vig if possible) close."""
    if closing_other_side is not None:
        close_p = devig([closing_odds, closing_other_side])[0]
    else:
        close_p = implied_prob(closing_odds)
    return round((close_p * american_to_decimal(bet_odds) - 1) * 100, 2)


def parlay_odds(legs: Sequence[float]) -> int:
    dec = math.prod(american_to_decimal(o) for o in legs)
    return decimal_to_american(dec)
