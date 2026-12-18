"""Personalization tools: profile, bankroll math, bet log with closing-line value."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from jaiden.analytics import odds_math as om
from jaiden.store import db
from jaiden.tools.registry import tool

PROFILE_PROPS = {
    "name": {"type": "string"},
    "sports": {"type": "array", "items": {"type": "string", "enum": ["nfl", "nba", "mlb", "nhl"]}},
    "books": {"type": "array", "items": {"type": "string"},
              "description": "Odds API book keys, e.g. draftkings, fanduel, betmgm, caesars, espnbet, betrivers, fanatics, hardrockbet, bet365"},
    "bankroll": {"type": "number"}, "unit_size": {"type": "number"},
    "kelly_fraction": {"type": "number", "description": "0.1-1.0; 0.25 = quarter Kelly"},
    "risk_tolerance": {"type": "string", "enum": ["conservative", "moderate", "aggressive"]},
    "focus": {"type": "array", "items": {"type": "string"}, "description": "e.g. sides, totals, props, futures, live"},
    "favorite_teams": {"type": "array", "items": {"type": "string"}},
    "state": {"type": "string", "description": "US state (book availability)"},
    "min_edge_pct": {"type": "number", "description": "Minimum EV% the user wants flagged"},
    "notes": {"type": "string", "description": "Free-text betting style notes"},
}


@tool("get_profile", "The user's betting profile: sports, sportsbooks, bankroll, unit size, Kelly fraction, risk "
                     "tolerance, focus and notes. Read this at the start of a conversation to personalize advice.",
      {}, [])
def get_profile(user_id: str = "default") -> dict[str, Any]:
    p = db.get_profile(user_id)
    pending = db.list_bets(user_id, "pending")
    p["open_bets"] = len(pending)
    p["open_exposure"] = round(sum(b["stake"] for b in pending), 2)
    return p


@tool("update_profile", "Save changes to the user's betting profile when they tell you their books, bankroll, unit "
                        "size, sports, risk tolerance or preferences. Only include fields that changed.",
      PROFILE_PROPS, [])
def update_profile(user_id: str = "default", **changes: Any) -> dict[str, Any]:
    return {"saved": True, "profile": db.update_profile(changes, user_id)}


@tool("bankroll_calc",
      "Bet math: convert odds, remove vig from a two-sided market, compute EV, Kelly stake sizing from the user's "
      "bankroll, parlay pricing (with a correlation warning for same-game legs) and break-even win rates.",
      {"odds": {"type": "integer", "description": "American odds of the bet"},
       "other_side_odds": {"type": "integer", "description": "Opposite side's odds, to compute the no-vig line"},
       "win_prob": {"type": "number", "description": "Your estimated true win probability (0-1)"},
       "fair_odds": {"type": "integer", "description": "Alternative to win_prob: fair American odds"},
       "parlay_legs": {"type": "array", "items": {"type": "integer"}, "description": "American odds of each parlay leg"},
       "same_game_parlay": {"type": "boolean"}},
      ["odds"])
def bankroll_calc(odds: int, other_side_odds: int | None = None, win_prob: float | None = None,
                  fair_odds: int | None = None, parlay_legs: list[int] | None = None,
                  same_game_parlay: bool = False, user_id: str = "default") -> dict[str, Any]:
    prof = db.get_profile(user_id)
    out: dict[str, Any] = {
        "odds": odds, "decimal": round(om.american_to_decimal(odds), 4),
        "implied_prob": round(om.implied_prob(odds), 4), "break_even_win_pct": round(om.implied_prob(odds) * 100, 2),
    }
    if other_side_odds is not None:
        nv = om.devig([odds, other_side_odds])
        out["no_vig"] = {"prob": round(nv[0], 4), "fair_odds": om.prob_to_american(nv[0]),
                         "hold_pct": round(om.hold([odds, other_side_odds]) * 100, 2)}
        win_prob = win_prob or nv[0]
    if fair_odds is not None and win_prob is None:
        win_prob = om.implied_prob(fair_odds)
    if win_prob is not None:
        out["ev_pct"] = round(om.ev_pct(win_prob, odds), 2)
        out["kelly"] = om.kelly_stake(win_prob, odds, prof["bankroll"], prof["kelly_fraction"])
        out["kelly"]["units"] = round(out["kelly"]["stake"] / prof["unit_size"], 2) if prof["unit_size"] else None
    if parlay_legs:
        po = om.parlay_odds(parlay_legs)
        fair = 1.0
        for leg in parlay_legs:
            fair *= om.implied_prob(leg)
        out["parlay"] = {"odds": po, "implied_prob_with_vig": round(fair, 4),
                         "note": "Parlays compound the vig on every leg."}
        if same_game_parlay:
            out["parlay"]["correlation_warning"] = ("Same-game legs are often correlated; books price that in (or cap it). "
                                                    "Multiplying leg probabilities misstates the true odds.")
    out["bankroll"] = prof["bankroll"]
    return out


def _closing(bet: dict[str, Any]) -> tuple[int | None, float | None, int | None]:
    """Last pre-game snapshot price for the bet's selection (same book if possible, else median)."""
    if not bet.get("event_id"):
        return None, None, None
    market = bet["market"] if bet["market"] in ("h2h", "spreads", "totals") or bet["market"].startswith(("player_", "batter_", "pitcher_")) else None
    snaps = db.get_snapshots(bet["event_id"], market)
    if not snaps:
        return None, None, None
    ct = bet.get("commence_time") or snaps[-1]["commence_time"]
    pre = [s for s in snaps if not ct or s["taken_at"] <= ct]
    if not pre:
        return None, None, None
    last_t = max(s["taken_at"] for s in pre)
    last = [s for s in pre if s["taken_at"] == last_t]
    sel = bet["selection"].lower()
    mine = [s for s in last if sel in s["outcome"].lower()]
    other = [s for s in last if sel not in s["outcome"].lower()]
    if not mine:
        return None, None, None
    same_book = [s for s in mine if s["book"] == bet.get("book")]
    pick = same_book[0] if same_book else sorted(mine, key=lambda s: s["price"])[len(mine) // 2]
    opp = [s for s in other if s["book"] == pick["book"]]
    return pick["price"], pick["point"], (opp[0]["price"] if opp else None)


@tool("log_bet", "Record a bet the user placed (so Jaiden can track ROI and closing-line value). Use event_id from "
                 "get_odds/find_edges when available so the closing line can be captured automatically.",
      {"sport": {"type": "string", "enum": ["nfl", "nba", "mlb", "nhl"]}, "event": {"type": "string", "description": "e.g. 'KC @ BUF'"},
       "market": {"type": "string", "description": "h2h, spreads, totals or a prop market key"},
       "selection": {"type": "string", "description": "Team code, Over/Under, or 'Player Over'"},
       "line": {"type": "number"}, "odds": {"type": "integer"}, "stake": {"type": "number"},
       "book": {"type": "string"}, "event_id": {"type": "string"}, "commence_time": {"type": "string"},
       "notes": {"type": "string", "description": "Why the bet was made (angle, edge)"}},
      ["sport", "event", "market", "selection", "odds", "stake"])
def log_bet(user_id: str = "default", **bet: Any) -> dict[str, Any]:
    bid = db.add_bet(bet, user_id)
    return {"logged": True, "bet_id": bid}


@tool("settle_bet", "Mark a logged bet as win/loss/push/void (or half_win/half_loss) and capture its closing line "
                    "for CLV. Closing odds can be supplied manually if Jaiden has no snapshot.",
      {"bet_id": {"type": "integer"},
       "result": {"type": "string", "enum": ["win", "loss", "push", "void", "half_win", "half_loss"]},
       "closing_odds": {"type": "integer"}, "closing_line": {"type": "number"}},
      ["bet_id", "result"])
def settle_bet(bet_id: int, result: str, closing_odds: int | None = None, closing_line: float | None = None,
               user_id: str = "default") -> dict[str, Any]:
    bets = {b["id"]: b for b in db.list_bets(user_id)}
    b = bets.get(bet_id)
    if not b:
        raise ValueError(f"no bet {bet_id}")
    if closing_odds is None:
        closing_odds, cl_line, _ = _closing(b)
        closing_line = closing_line if closing_line is not None else cl_line
    changes = {"result": result, "profit": om.profit(b["odds"], b["stake"], result)}
    if closing_odds is not None:
        changes["closing_odds"] = closing_odds
    if closing_line is not None:
        changes["closing_line"] = closing_line
    return {"settled": db.update_bet(bet_id, changes, user_id)}


MIN_SEGMENT = 10   # bets in a group before it is called a strength or a leak


@tool("my_performance",
      "The user's betting results: record, profit, ROI, average closing-line value (the best predictor of long-run "
      "skill), % of bets that beat the close, and breakdowns by sport, market, book and odds range. Also lists open bets.",
      {}, [])
def my_performance(user_id: str = "default") -> dict[str, Any]:
    bets = db.list_bets(user_id)
    settled = [b for b in bets if b["result"] not in ("pending",)]
    pending = [b for b in bets if b["result"] == "pending"]

    def agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
        graded = [r for r in rows if r["result"] not in ("void",)]
        w = sum(1 for r in graded if r["result"] in ("win", "half_win"))
        l_ = sum(1 for r in graded if r["result"] in ("loss", "half_loss"))
        p = sum(1 for r in graded if r["result"] == "push")
        staked = sum(r["stake"] for r in graded)
        prof = sum(r["profit"] or 0 for r in graded)
        clvs = []
        for r in graded:
            if r.get("closing_odds"):
                clvs.append(om.clv_pct(r["odds"], r["closing_odds"]))
        return {"record": f"{w}-{l_}" + (f"-{p}" if p else ""), "bets": len(graded), "staked": round(staked, 2),
                "profit": round(prof, 2), "roi_pct": round(prof / staked * 100, 2) if staked else None,
                "avg_clv_pct": round(sum(clvs) / len(clvs), 2) if clvs else None,
                "beat_close_pct": round(sum(1 for c in clvs if c > 0) / len(clvs) * 100, 1) if clvs else None,
                "clv_sample": len(clvs)}

    def by(key) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for b in settled:
            groups[str(key(b))].append(b)
        return {k: agg(v) for k, v in groups.items()}

    def odds_band(b: dict[str, Any]) -> str:
        o = b["odds"]
        return "fav -150 or shorter" if o <= -150 else "-149 to +149" if o < 150 else "+150 to +299" if o < 300 else "+300 or longer"

    def insights() -> dict[str, Any]:
        """Where the money is won and lost. Only segments with enough bets to mean something are named."""
        segs: list[tuple[str, str, dict[str, Any]]] = []
        for label, key in (("league", lambda b: b["sport"]), ("market", lambda b: b["market"]),
                           ("book", lambda b: b["book"] or "unknown"), ("odds", odds_band),
                           ("side", lambda b: "favorites" if b["odds"] < 0 else "underdogs")):
            groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for b in settled:
                groups[str(key(b))].append(b)
            segs += [(label, k, agg(v)) for k, v in groups.items() if len([r for r in v if r["result"] != "void"]) >= MIN_SEGMENT]
        leaks = [s for s in segs if (s[2]["roi_pct"] is not None and s[2]["roi_pct"] < -5)
                 or (s[2]["clv_sample"] >= MIN_SEGMENT and (s[2]["avg_clv_pct"] or 0) < -1)]
        leaks.sort(key=lambda s: s[2]["roi_pct"] if s[2]["roi_pct"] is not None else 0)
        best = sorted((s for s in segs if (s[2]["roi_pct"] or 0) > 0), key=lambda s: -(s[2]["roi_pct"] or 0))

        def row(s: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
            return {"kind": s[0], "name": s[1], "bets": s[2]["bets"], "roi_pct": s[2]["roi_pct"],
                    "avg_clv_pct": s[2]["avg_clv_pct"], "profit": s[2]["profit"]}

        return {"min_bets": MIN_SEGMENT, "leaks": [row(s) for s in leaks[:3]], "strengths": [row(s) for s in best[:3]]}

    return {
        "overall": agg(settled), "insights": insights(),
        "by_sport": by(lambda b: b["sport"]), "by_market": by(lambda b: b["market"]),
        "by_book": by(lambda b: b["book"] or "unknown"), "by_odds_band": by(odds_band),
        "open_bets": [{k: b[k] for k in ("id", "event", "market", "selection", "line", "odds", "stake", "book")} for b in pending],
        "open_exposure": round(sum(b["stake"] for b in pending), 2),
        "note": "CLV > 0 on average means you're consistently getting better prices than the market settles at.",
    }
