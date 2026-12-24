"""Cross-book market analysis: fair (no-vig) probabilities, best prices, holds and +EV edges.

The fair price depends on the market (weights and limits are in config):
* Player props: a weighted average of the no-vig probabilities of several good books at the same line. No single book
  is reliable on props, so at least two must quote the line.
* Game lines: Pinnacle's no-vig price; other sharp books only confirm it, or stand in when Pinnacle has no line.
A book never votes on its own price, and an edge must also hold against the voters one by one, not just on average.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from statistics import median
from typing import Any

from jaiden import config
from jaiden.analytics.odds_math import devig, ev_pct, hold, prob_to_american

PROP_PREFIXES = ("player_", "batter_", "pitcher_")


def is_prop(market: str) -> bool:
    return market.startswith(PROP_PREFIXES)


def player_key(name: str | None) -> str | None:
    """Books spell players differently ("Tim Stützle" / "Tim Stutzle", "Jones Jr." / "Jones"); this matches them."""
    if not name:
        return None
    t = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    parts = re.sub(r"[^a-z0-9 ]", "", t.replace("-", " ")).split()
    while len(parts) > 2 and parts[-1] in ("jr", "sr", "ii", "iii", "iv", "v"):
        parts.pop()
    return " ".join(parts) or name


def _pair_key(market: str, o: dict[str, Any]) -> tuple:
    desc = player_key(o.get("description")) if is_prop(market) else o.get("description")
    pt = o.get("point")
    if market.startswith("spreads") or market.endswith("alternate_spreads"):
        return (desc, abs(pt) if pt is not None else None)
    if market == "h2h":
        return (desc, None)
    return (desc, pt)


def fair_for(pair: dict[str, Any], side: str, market: str, exclude: str | None = None) -> dict[str, Any] | None:
    """The fair probability of one side ("Over|2.5") of a `board` pair: {prob, source, voters: {book: prob}}, or
    None when too few reference books quote both sides of this exact line. `exclude` is the book being judged."""
    lo, hi = config.VOTER_HOLD_RANGE
    weights = config.PROP_WEIGHTS if is_prop(market) else config.GAME_REFERENCES
    voters = {b: probs[side] for b, probs in pair["novig"].items()
              if b in weights and b != exclude and side in probs and lo <= pair["hold_pct"].get(b, 99) <= hi}
    voters = dict(sorted(voters.items(), key=lambda kv: (-weights[kv[0]], kv[0])))
    if not is_prop(market) and config.GAME_ANCHOR in voters:
        return {"prob": voters[config.GAME_ANCHOR], "source": config.GAME_ANCHOR, "voters": voters}
    total = sum(weights[b] for b in voters)
    if len(voters) < config.MIN_VOTERS or (is_prop(market) and total < config.PROP_MIN_WEIGHT):
        return None
    prob = sum(weights[b] * p for b, p in voters.items()) / total
    return {"prob": prob, "source": "blend: " + "+".join(voters), "voters": voters}


def agrees(fair: dict[str, Any], price: float) -> bool:
    """Do the voters back this price one by one? Blends need more than half; next to Pinnacle, one other sharp book."""
    votes = {b: ev_pct(p, price) > 0 for b, p in fair["voters"].items()}
    if fair["source"] == config.GAME_ANCHOR:
        others = [v for b, v in votes.items() if b != config.GAME_ANCHOR]
        return not others or any(others)
    return sum(votes.values()) * 2 > len(votes)


def board(event: dict[str, Any], market: str) -> list[dict[str, Any]]:
    """Group every book's prices into two-sided pairs and compute fair odds for each side.

    `novig` holds each book's own no-vig probabilities, for `fair_for`. The `fair_*` fields on a side are for display:
    where too few reference books quote the line they fall back to the median of all books, labelled "consensus"."""
    pairs: dict[tuple, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: defaultdict(dict))
    names: dict[tuple, Counter] = defaultdict(Counter)
    for book, mk in event.get("books", {}).items():
        for o in mk.get(market, []):
            key = _pair_key(market, o)
            pairs[key][book][f"{o['name']}|{o.get('point')}"] = o
            names[key][o.get("description")] += 1
    out = []
    for key, by_book in pairs.items():
        side_names: list[str] = sorted({s for b in by_book.values() for s in b})
        novig: dict[str, dict[str, float]] = {}
        for book, sides in by_book.items():
            if len(sides) == 2 and all(s.get("price") for s in sides.values()):
                try:
                    novig[book] = dict(zip(sides, devig([v["price"] for v in sides.values()])))
                except ValueError:
                    continue
        holds = {b: round(hold([v["price"] for v in by_book[b].values()]) * 100, 2) for b in novig}
        pair = {"description": names[key].most_common(1)[0][0], "line": key[1], "books": len(by_book), "sides": [],
                "hold_pct": holds, "novig": novig}
        for s in side_names:
            fair = fair_for(pair, s, market)
            prob, source = (fair["prob"], fair["source"]) if fair else (None, None)
            if prob is None:
                vals = [f[s] for f in novig.values() if s in f]
                if vals:
                    prob, source = median(vals), f"consensus of {len(vals)} book{'s' if len(vals) != 1 else ''}"
            name, point = s.split("|")
            pair["sides"].append({
                "key": s, "selection": name, "point": None if point == "None" else float(point),
                "prices": {b: sides[s]["price"] for b, sides in by_book.items() if s in sides},
                "fair_prob": round(prob, 4) if prob else None,
                "fair_odds": prob_to_american(prob) if prob and 0 < prob < 1 else None, "fair_source": source,
            })
        out.append(pair)
    out.sort(key=lambda p: -p["books"])
    return out


def bettable(prices: dict[str, float], my_books: list[str] | None = None) -> dict[str, float]:
    """Prices worth recommending: exchanges (which charge commission) only for users who have an account there."""
    keep = {b: v for b, v in prices.items() if b not in config.EXCHANGES or b in (my_books or [])}
    return keep or prices


def _price_ev(pair: dict[str, Any], side: dict[str, Any], market: str, book: str, price: float) -> float | None:
    fair = fair_for(pair, side["key"], market, exclude=book)
    prob = fair["prob"] if fair else side["fair_prob"]
    return round(ev_pct(prob, price), 2) if prob else None


def summarize(event: dict[str, Any], market: str, my_books: list[str] | None = None,
              all_lines: bool = False) -> dict[str, Any]:
    pairs = board(event, market)
    if not pairs:
        return {"market": market, "note": "no prices posted"}
    use = pairs if all_lines else pairs[:1]
    res = []
    for p in use:
        sides = []
        for s in p["sides"]:
            best_any = max(bettable(s["prices"], my_books).items(), key=lambda kv: _dec(kv[1]))
            mine = {b: v for b, v in s["prices"].items() if not my_books or b in my_books}
            best_mine = max(mine.items(), key=lambda kv: _dec(kv[1])) if mine else None
            sides.append({
                "selection": s["selection"], "point": s["point"], "fair_odds": s["fair_odds"],
                "fair_prob": s["fair_prob"], "fair_source": s["fair_source"],
                "best_price": {"book": best_any[0], "price": best_any[1],
                               "ev_pct": _price_ev(p, s, market, *best_any)},
                "best_in_my_books": None if not best_mine else {
                    "book": best_mine[0], "price": best_mine[1],
                    "ev_pct": _price_ev(p, s, market, *best_mine)},
                "all_prices": s["prices"],
            })
        lowest = min(p["hold_pct"].items(), key=lambda kv: kv[1]) if p["hold_pct"] else None
        res.append({"description": p["description"], "line": p["line"], "books": p["books"], "sides": sides,
                    "lowest_hold": {"book": lowest[0], "hold_pct": lowest[1]} if lowest else None})
    other_lines = [p["line"] for p in pairs[1:]][:8]
    return {"market": market, "lines": res, "other_lines_posted": other_lines if not all_lines else None}


def edges(event: dict[str, Any], market: str, my_books: list[str] | None = None,
          min_ev: float = 1.0) -> list[dict[str, Any]]:
    """Prices that beat the fair price of the other books by at least `min_ev` percent, and that the voters agree on."""
    found = []
    for p in board(event, market):
        for s in p["sides"]:
            for book, price in s["prices"].items():
                if my_books and book not in my_books:
                    continue
                fair = fair_for(p, s["key"], market, exclude=book)
                if not fair or not price:
                    continue
                ev = ev_pct(fair["prob"], price)
                if ev < min_ev or not agrees(fair, price):
                    continue
                found.append({
                    "event": f"{event.get('away')} @ {event.get('home')}", "event_id": event.get("id"),
                    "commence_time": event.get("commence_time"), "market": market,
                    "player": p["description"], "selection": s["selection"], "point": s["point"],
                    "book": book, "price": price, "fair_odds": prob_to_american(fair["prob"]),
                    "fair_prob": round(fair["prob"], 4), "fair_source": fair["source"], "ev_pct": round(ev, 2),
                    "books_in_market": p["books"],
                    # every other book's no-vig probability of this side, kept to learn which books are right
                    "refs": {b: round(f[s["key"]], 4) for b, f in p["novig"].items() if b != book and s["key"] in f},
                })
    return found


def _dec(price: float) -> float:
    return 1 + (price / 100 if price > 0 else 100 / -price)
