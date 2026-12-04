"""Cross-book market analysis: fair (no-vig) probabilities, best prices, holds and +EV edges."""
from __future__ import annotations

from collections import defaultdict
from statistics import median
from typing import Any

from jaiden.analytics.odds_math import devig, ev_pct, hold, prob_to_american

SHARP = ("pinnacle", "circasports", "betonlineag")


def _pair_key(market: str, o: dict[str, Any]) -> tuple:
    desc = o.get("description")
    pt = o.get("point")
    if market.startswith("spreads") or market.endswith("alternate_spreads"):
        return (desc, abs(pt) if pt is not None else None)
    if market == "h2h":
        return (desc, None)
    return (desc, pt)


def board(event: dict[str, Any], market: str) -> list[dict[str, Any]]:
    """Group every book's prices into two-sided pairs and compute fair odds for each side."""
    pairs: dict[tuple, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: defaultdict(dict))
    for book, mk in event.get("books", {}).items():
        for o in mk.get(market, []):
            pairs[_pair_key(market, o)][book][f"{o['name']}|{o.get('point')}"] = o
    out = []
    for key, by_book in pairs.items():
        side_names: list[str] = sorted({s for b in by_book.values() for s in b})
        fair_by_book: dict[str, dict[str, float]] = {}
        for book, sides in by_book.items():
            if len(sides) == 2 and all(s.get("price") for s in sides.values()):
                names = list(sides)
                try:
                    probs = devig([sides[n]["price"] for n in names])
                except ValueError:
                    continue
                fair_by_book[book] = dict(zip(names, probs))
        sharp = next((b for b in SHARP if b in fair_by_book), None)
        sides_out = []
        for s in side_names:
            prices = {b: sides[s]["price"] for b, sides in by_book.items() if s in sides}
            if sharp:
                fair = fair_by_book[sharp].get(s)
                source = sharp
            else:
                vals = [f[s] for f in fair_by_book.values() if s in f]
                fair = median(vals) if vals else None
                source = f"consensus of {len(vals)} books" if vals else None
            name, point = s.split("|")
            sides_out.append({
                "selection": name, "point": None if point == "None" else float(point),
                "prices": prices, "fair_prob": round(fair, 4) if fair else None,
                "fair_odds": prob_to_american(fair) if fair and 0 < fair < 1 else None, "fair_source": source,
            })
        holds = {b: round(hold([v["price"] for v in sides.values()]) * 100, 2)
                 for b, sides in by_book.items() if len(sides) == 2}
        out.append({"description": key[0], "line": key[1], "books": len(by_book), "sides": sides_out, "hold_pct": holds})
    out.sort(key=lambda p: -p["books"])
    return out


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
            best_any = max(s["prices"].items(), key=lambda kv: _dec(kv[1]))
            mine = {b: v for b, v in s["prices"].items() if not my_books or b in my_books}
            best_mine = max(mine.items(), key=lambda kv: _dec(kv[1])) if mine else None
            sides.append({
                "selection": s["selection"], "point": s["point"], "fair_odds": s["fair_odds"],
                "fair_prob": s["fair_prob"], "fair_source": s["fair_source"],
                "best_price": {"book": best_any[0], "price": best_any[1],
                               "ev_pct": round(ev_pct(s["fair_prob"], best_any[1]), 2) if s["fair_prob"] else None},
                "best_in_my_books": None if not best_mine else {
                    "book": best_mine[0], "price": best_mine[1],
                    "ev_pct": round(ev_pct(s["fair_prob"], best_mine[1]), 2) if s["fair_prob"] else None},
                "all_prices": s["prices"],
            })
        lowest = min(p["hold_pct"].items(), key=lambda kv: kv[1]) if p["hold_pct"] else None
        res.append({"description": p["description"], "line": p["line"], "books": p["books"], "sides": sides,
                    "lowest_hold": {"book": lowest[0], "hold_pct": lowest[1]} if lowest else None})
    other_lines = [p["line"] for p in pairs[1:]][:8]
    return {"market": market, "lines": res, "other_lines_posted": other_lines if not all_lines else None}


def edges(event: dict[str, Any], market: str, my_books: list[str] | None = None,
          min_ev: float = 1.0) -> list[dict[str, Any]]:
    found = []
    for p in board(event, market):
        for s in p["sides"]:
            if not s["fair_prob"]:
                continue
            for book, price in s["prices"].items():
                if book in SHARP and s["fair_source"] == book:
                    continue
                if my_books and book not in my_books:
                    continue
                ev = ev_pct(s["fair_prob"], price)
                if ev >= min_ev:
                    found.append({
                        "event": f"{event.get('away')} @ {event.get('home')}", "event_id": event.get("id"),
                        "commence_time": event.get("commence_time"), "market": market,
                        "player": p["description"], "selection": s["selection"], "point": s["point"],
                        "book": book, "price": price, "fair_odds": s["fair_odds"], "fair_prob": s["fair_prob"],
                        "fair_source": s["fair_source"], "ev_pct": round(ev, 2), "books_in_market": p["books"],
                    })
    return found


def _dec(price: float) -> float:
    return 1 + (price / 100 if price > 0 else 100 / -price)
