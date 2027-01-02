"""Public track record: a daily, automatic, tamper-evident ledger of Jaiden's own picks.

Every day a fixed rule picks the best-priced game lines and player props for NFL, NBA, MLB and NHL:

* Game lines: a price at a US book whose expected value against Pinnacle's no-vig line is at least
  `TRACKER_MIN_EV["game"]` percent, backed by another sharp book when one quotes the line.
* Player props: a price whose edge against a blend of reference books (see analytics/market.py) is at least
  `prop_market` percent, that most of those books agree on one by one, AND whose edge
  against Jaiden's own game-log model is at least `prop_model` percent, on the same side.

Each pick is one flat unit, stored with its price, book and fair line, and chained to the previous pick by a hash, so a
past pick can't be edited or removed without breaking the chain. Minutes before the game the closing line is captured
(closing-line value is the earliest honest sign of skill), and after the game the pick is graded from final results.
Nothing is ever chosen after the fact: picks are never removed, and void or ungradable picks are counted and shown.
"""
from __future__ import annotations

import contextvars
import csv
import io
import json
import logging
import math
import statistics
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from jaiden import config
from jaiden.analytics import market, props
from jaiden.analytics import odds_math as om
from jaiden.data import cache, espn, mlb, nba, nfl, nhl, odds_api
from jaiden.store import db

log = logging.getLogger("jaiden.tracker")
ET = ZoneInfo("America/New_York")
GAME_MARKETS = ("h2h", "spreads", "totals")
# Earliest we try to grade after the scheduled start, by league (hours).
MIN_HOURS_TO_GRADE = {"nba": 3.0, "nfl": 4.0, "mlb": 4.0, "nhl": 3.0}   # without a final from ESPN, wait this long
DNP_AFTER_HOURS = 24.0   # a final game with no log row this long after the start means the player did not play
EARLIEST_HOURS = {"nba": 2.0, "nfl": 2.5, "mlb": 2.5, "nhl": 2.0}        # with ESPN saying "final", grade from here
VOID_AFTER = timedelta(hours=72)
CLOSE_WINDOW_BEFORE = timedelta(minutes=12)
CLOSE_WINDOW_AFTER = timedelta(minutes=3)        # users' logged bets only; picks never use a price from after the start


# ------------------------------------------------------------------ helpers
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


def _books_csv() -> str:
    return ",".join(dict.fromkeys(config.TRACKER_PICK_BOOKS + config.TRACKER_FAIR_BOOKS))


def _cost(n_markets: int) -> int:
    return odds_api.request_cost(n_markets, _books_csv())


def units_for(price: float, result: str) -> float:
    """Profit in units for a flat 1-unit stake."""
    if result == "win":
        return round(om.american_to_decimal(price) - 1, 4)
    if result == "loss":
        return -1.0
    return 0.0


class Budget:
    """Odds API credits the tracker may spend. Keeps a reserve for users' questions."""

    def __init__(self) -> None:
        self.start = db.get_api_usage("odds_api")["used"]

    def spent(self) -> int:
        return db.get_api_usage("odds_api")["used"] - self.start

    def ok(self, cost: int, daily: bool = True) -> bool:
        remaining = db.get_api_usage("odds_api")["remaining"]
        if remaining is not None and remaining - cost < config.TRACKER_CREDIT_RESERVE:
            return False
        return (not daily) or self.spent() + cost <= config.TRACKER_DAILY_CREDITS


def _in_horizon(commence: str | None, now: datetime) -> bool:
    d = _parse(commence)
    return bool(d) and now + timedelta(minutes=15) < d < now + timedelta(hours=config.TRACKER_HORIZON_HOURS)


def _eligible(c: dict[str, Any], kind: str) -> bool:
    lo, hi = config.TRACKER_PRICE_RANGE
    return (c.get("price") is not None and lo <= c["price"] <= hi
            and (c.get("books_in_market") or 0) >= config.TRACKER_MIN_BOOKS[kind])


def _book_counts(now: datetime) -> dict[str, int]:
    """Picks already made at each sportsbook today (Eastern day), so no one book fills the whole slate."""
    day = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    counts: dict[str, int] = {}
    for r in db.list_picks("created_at >= ?", (_iso(day),)):
        counts[r["book"]] = counts.get(r["book"], 0) + 1
    return counts


def _has_room(book: str, counts: dict[str, int]) -> bool:
    cap = config.TRACKER_MAX_PER_BOOK
    return not cap or counts.get(book, 0) < cap


def _pick_row(sport: str, kind: str, c: dict[str, Any], e: dict[str, Any], stat: str | None = None,
              model: dict[str, Any] | None = None) -> dict[str, Any]:
    commence = _parse(e.get("commence_time")) or _now()
    player = c.get("player") or None
    return {
        "pick_key": f"{e['id']}|{c['market']}|{player or ''}",
        "sport": sport, "kind": kind, "event_id": e["id"],
        "event": f"{e.get('away')} @ {e.get('home')}", "home": e.get("home"), "away": e.get("away"),
        "commence_time": _iso(commence), "market": c["market"], "player": player, "stat": stat,
        "selection": c["selection"], "point": c.get("point"), "book": c["book"], "price": int(c["price"]),
        "fair_prob": c.get("fair_prob"), "fair_odds": c.get("fair_odds"), "fair_source": c.get("fair_source"),
        "ev_pct": c.get("ev_pct"),
        "model_prob": None if not model else round(model["model_prob"], 4),
        "model_ev_pct": None if not model else model["model_ev_pct"],
        "sample_n": None if not model else model["n"],
        "method": config.TRACKER_METHOD, "refs": json.dumps(c.get("refs") or {}, sort_keys=True),
    }


# ------------------------------------------------------------------ 1. daily picks
def _game_picks(sport: str, now: datetime, budget: Budget) -> int:
    if not budget.ok(_cost(len(GAME_MARKETS))):
        log.info("tracker: skipping %s game lines (credit budget)", sport)
        return 0
    evs = odds_api.odds(sport, ",".join(GAME_MARKETS), books_csv=_books_csv(), ttl=0)
    found: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for e in evs:
        if not _in_horizon(e.get("commence_time"), now):
            continue
        for m in GAME_MARKETS:
            cands = [c for c in market.edges(e, m, config.TRACKER_PICK_BOOKS, config.TRACKER_MIN_EV["game"])
                     if _eligible(c, "game")]
            if cands:
                found.append((max(cands, key=lambda c: c["ev_pct"]), e))
    found.sort(key=lambda t: -t[0]["ev_pct"])
    added = 0
    counts = _book_counts(now)
    for c, e in found:
        if added >= config.TRACKER_MAX_PICKS["game"]:
            break
        if not _has_room(c["book"], counts):
            continue
        if db.add_pick(_pick_row(sport, "game", c, e)):
            added += 1
            counts[c["book"]] = counts.get(c["book"], 0) + 1
    return added


def _player_log(sport: str, player: str, stat: str) -> dict[str, Any]:
    return {"nba": nba.player_log, "nfl": nfl.player_log, "mlb": mlb.player_log, "nhl": nhl.player_log}[sport](player, stat)


def model_prop(sport: str, player: str, stat: str, line: float, side: str, price: int) -> dict[str, Any] | None:
    """Jaiden's own game-log estimate for one side of a prop, or None when there isn't enough history."""
    games = _player_log(sport, player, stat)["games"]
    if sport == "nba":
        games = [g for g in games if g.get("minutes", 1) > 0]
    vals = [g["value"] for g in games]
    if len(vals) < config.TRACKER_MIN_GAMES:
        return None
    m = props.model_prob(vals, line)
    if m.get("p_over") is None:
        return None
    po, pu = m["p_over"], m["p_under"]
    p = (po if side == "Over" else pu) / max(po + pu, 1e-9)
    return {"model_prob": p, "model_ev_pct": round(om.ev_pct(p, price), 2), "n": len(vals)}


def _prop_picks(sport: str, now: datetime, budget: Budget) -> int:
    stats = config.TRACKER_PROPS[sport]
    key_by_stat = {s: odds_api.PROP_MARKETS[sport][s] for s in stats}
    stat_by_key = {v: k for k, v in key_by_stat.items()}
    keys = list(key_by_stat.values())
    evs = [e for e in odds_api.events(sport) if _in_horizon(e.get("commence_time"), now)]
    evs.sort(key=lambda e: e["commence_time"])
    cands: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for ev in evs[: config.TRACKER_PROP_EVENTS]:
        if not budget.ok(_cost(len(keys))):
            log.info("tracker: stopping %s props (credit budget)", sport)
            break
        try:
            e = odds_api.event_odds(sport, ev["id"], ",".join(keys), books_csv=_books_csv(), ttl=0)
        except cache.SourceError as err:
            log.warning("tracker: props for %s failed: %s", ev.get("id"), err)
            continue
        for k in keys:
            for c in market.edges(e, k, config.TRACKER_PICK_BOOKS, config.TRACKER_MIN_EV["prop_market"]):
                if c.get("player") and c["selection"] in ("Over", "Under") and c.get("point") is not None \
                        and _eligible(c, "prop"):
                    c["stat"] = stat_by_key[k]
                    cands.append((c, e))
    # best price per player, strongest market edges first; then check each against the game-log model
    best: dict[tuple, tuple[dict[str, Any], dict[str, Any]]] = {}
    for c, e in cands:
        k = (e["id"], market.player_key(c["player"]))
        if k not in best or c["ev_pct"] > best[k][0]["ev_pct"]:
            best[k] = (c, e)
    ranked = sorted(best.values(), key=lambda t: -t[0]["ev_pct"])[: config.TRACKER_MAX_PICKS["prop"] * 4]
    picks: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for c, e in ranked:
        try:
            m = model_prop(sport, c["player"], c["stat"], c["point"], c["selection"], c["price"])
        except Exception as err:  # unknown player name, stat not available: not a pick
            log.info("tracker: no model for %s %s: %s", c["player"], c["stat"], err)
            continue
        if m and m["model_ev_pct"] >= config.TRACKER_MIN_EV["prop_model"]:
            picks.append((c, e, m))
    picks.sort(key=lambda t: -(t[0]["ev_pct"] + t[2]["model_ev_pct"]))
    added = 0
    counts = _book_counts(now)
    # a book can respell a name between runs, so compare names the same way the fair price does
    taken = {(r["event_id"], r["market"], market.player_key(r["player"])) for r in db.list_picks("result='pending' AND kind='prop'")}
    for c, e, m in picks:
        if (e["id"], c["market"], market.player_key(c["player"])) in taken:
            continue
        if added >= config.TRACKER_MAX_PICKS["prop"]:
            break
        if not _has_room(c["book"], counts):
            continue
        if db.add_pick(_pick_row(sport, "prop", c, e, stat=c["stat"], model=m)):
            added += 1
            counts[c["book"]] = counts.get(c["book"], 0) + 1
    return added


def generate(now: datetime | None = None, sports: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Make today's picks. Safe to run more than once a day: a market that already has a pick is skipped."""
    if not config.ODDS_API_KEY:
        return {"skipped": "ODDS_API_KEY is not set"}
    now = now or _now()
    budget = Budget()
    out: dict[str, Any] = {}
    for sport in sports or config.SPORTS:
        res = {"game": 0, "prop": 0}
        for kind, fn in (("game", _game_picks), ("prop", _prop_picks)):
            try:
                res[kind] = fn(sport, now, budget)
            except cache.SourceError as err:
                log.warning("tracker: %s %s picks failed: %s", sport, kind, err)
                res[f"{kind}_error"] = str(err)[:120]
        out[sport] = res
    out["credits_used"] = budget.spent()
    out["ran_at"] = _iso(now)
    db.cache_set("tracker:last_run", out, 400 * 86400)
    log.info("tracker run: %s", out)
    return out


# ------------------------------------------------------------------ 2. closing line
def _closing_fair(event: dict[str, Any], pick: dict[str, Any]) -> dict[str, Any] | None:
    """The fair closing price (see market.fair_for) of the picked side at the picked line, judged by the same rules as the pick (the
    book we bet at doesn't vote). None if that line is gone or too few reference books still quote it."""
    for p in market.board(event, pick["market"]):
        if market.player_key(p["description"]) != market.player_key(pick["player"]):
            continue
        if pick["market"] == "totals" or pick["market"] not in ("h2h", "spreads"):
            same = p["line"] is not None and abs(p["line"] - pick["point"]) < 1e-9
        elif pick["market"] == "spreads":
            same = p["line"] is not None and abs(abs(p["line"]) - abs(pick["point"])) < 1e-9
        else:
            same = True
        if not same:
            continue
        for s in p["sides"]:
            if s["selection"] == pick["selection"] and (pick["market"] == "h2h" or s["point"] == pick["point"]):
                return market.fair_for(p, s["key"], pick["market"], exclude=pick.get("book"))
    return None


NO_CLOSE = "line moved, was pulled, or too few reference books quoted it at the close"


def capture_closing(now: datetime | None = None) -> int:
    """Run every few minutes: for picks about to start, record the closing no-vig price of the picked side. A line that
    isn't there is looked for again on the next run, until the game starts. Returns how many closes were found."""
    if not config.ODDS_API_KEY:
        return 0
    now = now or _now()
    rows = db.list_picks("close_at IS NULL AND result='pending' AND commence_time > ? AND commence_time <= ?",
                         (_iso(now), _iso(now + CLOSE_WINDOW_BEFORE)))
    if not rows:
        return 0
    budget = Budget()
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault((r["sport"], r["event_id"]), []).append(r)
    done = 0
    for (sport, event_id), picks in groups.items():
        markets = sorted({p["market"] for p in picks})
        if not budget.ok(_cost(len(markets)), daily=False):
            continue
        try:
            e = odds_api.event_odds(sport, event_id, ",".join(markets), books_csv=_books_csv(), ttl=60)
        except cache.SourceError as err:
            log.warning("tracker: closing odds for %s failed: %s", event_id, err)
            continue
        for p in picks:
            fair = _closing_fair(e, p)
            if not fair:                         # no close_at, so the next run tries again
                db.update_pick(p["id"], {"close_note": NO_CLOSE})
                continue
            db.update_pick(p["id"], {
                "close_at": _iso(now), "close_fair_prob": round(fair["prob"], 4), "close_point": p["point"],
                "clv_pct": round(om.ev_pct(fair["prob"], p["price"]), 2), "close_note": None, "close_source": fair["source"],
                "close_refs": json.dumps({b: round(v, 4) for b, v in fair["voters"].items()}, sort_keys=True)})
            done += 1
    return done


# ------------------------------------------------------------------ 3. grading
def _result(actual: float, point: float, side: str) -> str:
    if actual == point:
        return "push"
    return "win" if (actual > point) == (side == "Over") else "loss"


# Why the last grading attempt returned None, so a pick that stays pending can say what it is waiting for.
_why: contextvars.ContextVar[str | None] = contextvars.ContextVar("grade_why", default=None)


def _waiting(reason: str) -> None:
    _why.set(reason)


# During one grading run each ESPN scoreboard day is fetched once and shared between picks.
_memo: contextvars.ContextVar[dict | None] = contextvars.ContextVar("scoreboard_memo", default=None)


def _scoreboard(sport: str, day: date) -> list[dict[str, Any]]:
    memo = _memo.get()
    if memo is not None and (sport, day) in memo:
        return memo[(sport, day)]
    with cache.fresh():
        games = espn.scoreboard(sport, day)
    if memo is not None:
        memo[(sport, day)] = games
    return games


def _find_final(pick: dict[str, Any]) -> dict[str, Any] | None:
    start = _parse(pick["commence_time"])
    days = {start.date(), (start - timedelta(days=1)).date(), start.astimezone(ET).date()}
    failed = 0
    for d in sorted(days):
        try:
            games = _scoreboard(pick["sport"], d)
        except cache.SourceError:
            failed += 1
            continue
        for g in games:
            when = _parse(g.get("date"))
            if g["home"] == pick["home"] and g["away"] == pick["away"] and when and abs(when - start) < timedelta(hours=14):
                return g
    if failed == len(days):
        _waiting("ESPN scoreboard could not be reached")
    else:
        _waiting(f"no ESPN game found for {pick['away']} @ {pick['home']}")
    return None


def grade_game(pick: dict[str, Any]) -> tuple[str, float, str | None] | None:
    g = _find_final(pick)
    if not g:
        return None
    if not g.get("completed") or g.get("home_score") is None:
        _waiting(f"ESPN does not show {pick['away']} @ {pick['home']} as final yet ({g.get('status') or 'status unknown'})")
        return None
    hs, as_ = float(g["home_score"]), float(g["away_score"])
    m, sel = pick["market"], pick["selection"]
    if m == "totals":
        return _result(hs + as_, pick["point"], sel), hs + as_, None
    mine, theirs = (hs, as_) if sel == pick["home"] else (as_, hs)
    if m == "h2h":
        return ("push" if mine == theirs else "win" if mine > theirs else "loss"), mine - theirs, None
    margin = mine - theirs + pick["point"]
    return ("push" if margin == 0 else "win" if margin > 0 else "loss"), mine - theirs, None


def _to_date(s: str | None) -> date | None:
    """Game-log dates come as 2026-03-05 (NHL, MLB) or MAR 05, 2026 (NBA)."""
    s = (s or "").strip()
    for text, fmt in ((s[:10], "%Y-%m-%d"), (s, "%b %d, %Y")):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _nfl_week(pick: dict[str, Any]) -> tuple[int, int] | None:
    g = nfl.games()
    when = _parse(pick["commence_time"]).astimezone(ET).date()
    sub = g[(g["home"] == pick["home"]) & (g["away"] == pick["away"])]
    for r in sub.itertuples():
        if abs((r.date.date() - when).days) <= 1:
            return int(r.season), int(r.week)
    return None


def grade_prop(pick: dict[str, Any]) -> tuple[str, float, str | None] | None:
    try:
        with cache.fresh():
            log_ = _player_log(pick["sport"], pick["player"], pick["stat"])
    except Exception as err:
        _waiting(f"could not read {pick['player']}'s {pick['stat']} game log: {str(err)[:120]}")
        raise
    games = log_["games"]
    start = _parse(pick["commence_time"])
    teams_ = {pick["home"], pick["away"]}
    if pick["sport"] == "nfl":
        sw = _nfl_week(pick)
        if not sw:
            _waiting(f"NFL schedule has no week for {pick['away']} @ {pick['home']}")
            return None
        hit = [g for g in games if (g.get("season"), g.get("week")) == sw]
    else:
        want = start.astimezone(ET).date()
        hit = []
        for g in games:
            d = _to_date(g.get("date"))
            if d and abs((d - want).days) <= 1 and g.get("opp") in teams_:
                hit.append(g)
    if not hit:
        last = max((d for d in (_to_date(g.get("date")) for g in games) if d), default=None)
        if pick["sport"] != "nfl" and _now() >= start + timedelta(hours=DNP_AFTER_HOURS):
            g = _find_final(pick)    # the game is long over and the player has no row: he did not play
            if g is not None and g.get("completed"):
                return "void", 0.0, "did not play (no entry in the game log)"
        _waiting(f"no {pick['stat'].replace('_', ' ')} row for {pick['player']} in the game log yet"
                 + (f" (latest game logged: {last})" if last else " (no games in the log)"))
        return None  # not in the log yet (or the player did not play)
    if len(hit) > 1:
        return "void", 0.0, "two games against the same opponent that day; not graded"
    g = hit[0]
    if pick["sport"] == "nba" and not g.get("minutes"):
        return "void", 0.0, "did not play"
    return _result(g["value"], pick["point"], pick["selection"]), float(g["value"]), None


def _attempt(p: dict[str, Any]) -> tuple[tuple[str, float, str | None] | None, str | None]:
    """Try to grade one pick: (result, None) when graded, (None, reason) when it is still waiting."""
    _why.set(None)
    try:
        res = grade_game(p) if p["kind"] == "game" else grade_prop(p)
    except Exception as err:  # source down, player not found: try again next time
        res = None
        if _why.get() is None:
            _waiting(f"grading failed: {str(err)[:140]}")
    return res, (None if res else _why.get() or "no result found yet")


def _ready(p: dict[str, Any], now: datetime) -> tuple[bool, str | None]:
    """Is the game over, as far as we can tell? ESPN saying "final" lets a pick be graded early; without it we
    wait the old fixed time. A game ESPN still shows in progress is never graded (a live stat line is not final)."""
    start = _parse(p["commence_time"])
    sport = p["sport"]
    if now < start + timedelta(hours=EARLIEST_HOURS[sport]):
        return False, None
    _why.set(None)
    g = _find_final(p)
    if g is not None and not g.get("completed"):
        return False, f"ESPN still shows {p['event']} in progress ({g.get('status') or 'not final'})"
    if g is None and now < start + timedelta(hours=MIN_HOURS_TO_GRADE[sport]):
        return False, None
    return True, None


def grade_pending(now: datetime | None = None) -> dict[str, int]:
    """Grade every pick whose game is over. Picks that can't be graded 72 hours after the start are voided
    (and shown as void), never silently dropped. A pick that has to wait records why in its grade note."""
    now = now or _now()
    out = {"graded": 0, "void": 0, "waiting": 0}
    token = _memo.set({})
    try:
        for p in db.list_picks("result='pending'", order="commence_time"):
            start = _parse(p["commence_time"])
            ready, reason = _ready(p, now)
            if not ready and now < start + VOID_AFTER:
                if reason:
                    out["waiting"] += 1
                    note = f"waiting: {reason}"[:240]
                    if note != p.get("grade_note"):
                        db.update_pick(p["id"], {"grade_note": note})
                continue
            res, reason2 = (None, reason) if not ready else _attempt(p)
            reason = reason2 or reason
            ch: dict[str, Any] = {}
            if res is None:
                if now < start + VOID_AFTER:
                    out["waiting"] += 1
                    note = f"waiting: {reason}"[:240]
                    if note != p.get("grade_note"):
                        db.update_pick(p["id"], {"grade_note": note})   # shows as the tooltip on the public Result cell
                    if now >= start + timedelta(hours=MIN_HOURS_TO_GRADE[p["sport"]] + 6):
                        log.warning("tracker: pick %s (%s) still ungraded %dh after the start: %s", p["id"],
                                    p["event"], (now - start).total_seconds() // 3600, reason)
                    continue
                res = ("void", 0.0, db.LATE_VOID + (f" ({reason})" if reason else ""))
            result, actual, note = res
            ch.update(result=result, actual=actual, units=units_for(p["price"], result), graded_at=_iso(now),
                      grade_note=note)
            if not p["close_at"]:
                ch.update(close_at=_iso(now), close_note=p["close_note"] or "closing line was not captured")
            db.update_pick(p["id"], ch)
            out["void" if result == "void" else "graded"] += 1
    finally:
        _memo.reset(token)
    return out


_report_lock = threading.Lock()


def pending_report(now: datetime | None = None) -> list[dict[str, Any]]:
    """`_pending_report`, one at a time: reloading the page must not stack up memory-hungry reports."""
    with _report_lock:
        return _pending_report(now)


def _pending_report(now: datetime | None = None) -> list[dict[str, Any]]:
    """Every pending pick whose game should be over, with what it is waiting for. Changes nothing."""
    now = now or _now()
    rows = []
    token = _memo.set({})
    try:
        for p in db.list_picks("result='pending'", order="commence_time"):
            start = _parse(p["commence_time"])
            if now < start + timedelta(hours=EARLIEST_HOURS[p["sport"]]):
                continue
            ready, reason = _ready(p, now)
            res = None
            if ready:
                res, reason = _attempt(p)
            elif reason is None:
                reason = "ESPN has not marked the game final yet"
            rows.append({"id": p["id"], "sport": p["sport"], "event": p["event"], "player": p["player"],
                         "stat": p["stat"], "selection": p["selection"], "point": p["point"], "start": p["commence_time"],
                         "hours_since_start": round((now - start).total_seconds() / 3600, 1),
                         "would_grade": None if res is None else res[0], "reason": reason})
    finally:
        _memo.reset(token)
    return rows


def regrade_voids(apply: bool = False, now: datetime | None = None) -> dict[str, Any]:
    """Grade picks that were voided only because their result hadn't loaded, wins and losses alike. Without `apply`
    it only reports what would change. A pick that is void for a real reason (did not play) stays void."""
    now = now or _now()
    changes, unchanged = [], []
    token = _memo.set({})
    try:
        for p in db.list_picks("result='void' AND grade_note LIKE ?", (db.LATE_VOID + "%",), order="commence_time"):
            res, reason = _attempt(p)
            row = {"id": p["id"], "sport": p["sport"], "event": p["event"], "player": p["player"], "stat": p["stat"],
                   "selection": p["selection"], "point": p["point"], "price": p["price"]}
            if res is None or res[0] == "void":
                unchanged.append({**row, "reason": reason or res[2]})
                continue
            result, actual, _ = res
            row.update(result=result, actual=actual, units=units_for(p["price"], result))
            if apply and not db.correct_void(p["id"], {
                    "result": result, "actual": actual, "units": row["units"], "graded_at": _iso(now),
                    "grade_note": f"Corrected {now.astimezone(ET):%b %d, %Y}: first voided because the result "
                                  "had not loaded."}):
                continue
            changes.append(row)
    finally:
        _memo.reset(token)
    return {"applied": apply, "count": len(changes), "units": round(sum(c["units"] for c in changes), 2),
            "record": {k: sum(c["result"] == k for c in changes) for k in ("win", "loss", "push")},
            "changes": changes, "still_void": unchanged}


# ------------------------------------------------------------------ 4. what the public page shows
def _mean_se(xs: list[float]) -> tuple[float | None, float | None]:
    if not xs:
        return None, None
    m = statistics.fmean(xs)
    se = statistics.stdev(xs) / math.sqrt(len(xs)) if len(xs) > 1 else None
    return m, se


def _block(rows: list[dict[str, Any]]) -> dict[str, Any]:
    done = [r for r in rows if r["result"] in ("win", "loss", "push")]
    units = [r["units"] for r in done]
    clv = [r["clv_pct"] for r in done if r["clv_pct"] is not None]      # graded picks only, like the units
    mean_u, se_u = _mean_se(units)
    mean_c, se_c = _mean_se(clv)
    return {
        "picks": len(rows), "graded": len(done),
        "wins": sum(r["result"] == "win" for r in done), "losses": sum(r["result"] == "loss" for r in done),
        "pushes": sum(r["result"] == "push" for r in done),
        "void": sum(r["result"] == "void" for r in rows), "pending": sum(r["result"] == "pending" for r in rows),
        "units": round(sum(units), 2),
        "roi_pct": None if mean_u is None else round(mean_u * 100, 1),
        "roi_ci95": None if se_u is None else round(1.96 * se_u * 100, 1),
        "clv_n": len(clv),
        "clv_avg_pct": None if mean_c is None else round(mean_c, 2),
        "clv_ci95": None if se_c is None else round(1.96 * se_c, 2),
        "clv_positive_pct": None if not clv else round(sum(c > 0 for c in clv) / len(clv) * 100, 1),
    }


def summary(recent: int = 150) -> dict[str, Any]:
    rows = db.list_picks(order="id")
    chain = db.verify_pick_chain()
    by_sport = {s: _block([r for r in rows if r["sport"] == s]) for s in config.SPORTS}
    by_kind = {k: _block([r for r in rows if r["kind"] == k]) for k in ("game", "prop")}
    books = sorted({r["book"] for r in rows}, key=lambda b: -sum(r["book"] == b for r in rows))
    by_book = {b: _block([r for r in rows if r["book"] == b]) for b in books}
    v2 = [r for r in rows if r["method"]]
    by_method = {"before": _block([r for r in rows if not r["method"]]), "after": _block(v2)}
    series, units, clv_sum, clv_n = [], 0.0, 0.0, 0
    daily: dict[str, dict[str, float]] = {}
    for r in sorted(rows, key=lambda r: r["commence_time"]):
        day = _parse(r["commence_time"]).astimezone(ET).date().isoformat()
        d = daily.setdefault(day, {"units": 0.0, "clv": 0.0, "clv_n": 0, "picks": 0})
        d["picks"] += 1
        if r["result"] in ("win", "loss", "push"):
            d["units"] += r["units"]
            if r["clv_pct"] is not None:
                d["clv"] += r["clv_pct"]
                d["clv_n"] += 1
    for day in sorted(daily):
        d = daily[day]
        units += d["units"]
        clv_sum += d["clv"]
        clv_n += d["clv_n"]
        series.append({"date": day, "picks": d["picks"], "units": round(units, 2),
                       "clv_avg": None if not clv_n else round(clv_sum / clv_n, 2)})
    shown = [{k: r[k] for k in ("id", "created_at", "sport", "kind", "event", "commence_time", "market", "player", "stat",
                                "selection", "point", "book", "price", "fair_odds", "fair_source", "ev_pct", "model_prob",
                                "model_ev_pct", "sample_n", "fair_prob", "close_fair_prob", "clv_pct", "close_note", "result", "actual", "units",
                                "grade_note", "close_source", "hash")}
             | {"refs": json.loads(r["refs"] or "{}"), "close_refs": json.loads(r["close_refs"] or "{}")} for r in reversed(rows[-recent:] if recent else [])]
    return {
        "since": rows[0]["created_at"] if rows else None,
        "overall": _block(rows), "by_sport": by_sport, "by_kind": by_kind, "by_book": by_book,
        "by_method": by_method, "method_since": v2[0]["created_at"] if v2 else None, "series": series, "recent": shown,
        "ledger": {"ok": chain["ok"], "picks": chain["picks"], "head": chain["head"]},
        "rules": {"stake": "1 unit flat", "game_min_ev_pct": config.TRACKER_MIN_EV["game"],
                  "prop_min_market_ev_pct": config.TRACKER_MIN_EV["prop_market"],
                  "prop_min_model_ev_pct": config.TRACKER_MIN_EV["prop_model"],
                  "max_per_league": config.TRACKER_MAX_PICKS, "max_per_book_per_day": config.TRACKER_MAX_PER_BOOK, "books": config.TRACKER_PICK_BOOKS,
                  "horizon_hours": config.TRACKER_HORIZON_HOURS, "prop_weights": config.PROP_WEIGHTS},
    }


CSV_FIELDS = ("id", "created_at", "sport", "kind", "event", "commence_time", "market", "player", "stat", "selection",
              "point", "book", "price", "fair_prob", "fair_source", "ev_pct", "model_prob", "model_ev_pct", "sample_n",
              "close_fair_prob", "clv_pct", "result", "actual", "units", "graded_at", "prev_hash", "hash", "close_source")


def export_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_FIELDS)
    for r in db.list_picks(order="id"):
        w.writerow([r.get(k) for k in CSV_FIELDS])
    return buf.getvalue()


def audit_graded(limit: int = 300) -> dict[str, Any]:
    """Re-grade already graded props with today's player lookup and list any whose stored result differs.
    Read-only: the ledger is never changed (graded picks are final)."""
    rows = [p for p in db.list_picks("kind='prop' AND result!='pending'", order="commence_time")][-limit:]
    diffs, errors = [], 0
    token = _memo.set({})
    try:
        for p in rows:
            res, why = _attempt(p)
            if res is None:
                errors += 1
                if p["result"] != "void":
                    diffs.append({"id": p["id"], "player": p["player"], "event": p["event"], "stored": p["result"],
                                  "stored_actual": p["actual"], "now": None, "note": why})
                continue
            if res[0] != p["result"] or (res[1] != p["actual"] and p["result"] != "void"):
                diffs.append({"id": p["id"], "player": p["player"], "event": p["event"], "stored": p["result"],
                              "stored_actual": p["actual"], "now": res[0], "now_actual": res[1]})
    finally:
        _memo.reset(token)
    return {"checked": len(rows), "could_not_recheck": errors, "differences": diffs}


# ------------------------------------------------------------------ users' own bets
def voter_report() -> dict[str, Any]:
    """Which books' prices matched what happened, on graded picks made with the blended price (admin only).

    Lower Brier score is better. `vs_blend` compares a book with the blend on the same picks: negative means the book was
    closer. These are only picks we made, where the blend already liked the price, so read small gaps as noise."""
    rows = [r for r in db.list_picks("method IS NOT NULL")]
    done = [r for r in rows if r["result"] in ("win", "loss") and r["fair_prob"]]
    books: dict[str, list[tuple[float, float, int]]] = {}
    for r in done:
        won = int(r["result"] == "win")
        for b, p in json.loads(r["refs"] or "{}").items():
            books.setdefault(b, []).append((p, r["fair_prob"], won))
    voters = []
    for b, v in books.items():
        brier = sum((p - w) ** 2 for p, _, w in v) / len(v)
        blend = sum((f - w) ** 2 for _, f, w in v) / len(v)
        voters.append({"book": b, "weight": config.PROP_WEIGHTS.get(b, 0), "picks": len(v),
                       "said_pct": round(sum(p for p, _, _ in v) / len(v) * 100, 1),
                       "won_pct": round(sum(w for _, _, w in v) / len(v) * 100, 1),
                       "brier": round(brier, 4), "vs_blend": round(brier - blend, 4)})
    voters.sort(key=lambda x: (-x["picks"], x["brier"]))
    old = [r for r in db.list_picks() if not r["method"]]

    def split(rs: list[dict[str, Any]]) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in rs:
            side = r["selection"].lower() if r["selection"] in ("Over", "Under") else "team"
            groups.setdefault(f"{r['sport']} {r['kind']} {side}", []).append(r)
        return {k: _block(g) for k, g in sorted(groups.items())}

    return {"graded_picks": len(done), "enough_to_judge": len(done) >= 300, "voters": voters,
            "after_change": split(rows), "before_change": split(old),
            "old_by_reference": {src: _block([r for r in old if r["fair_source"] == src])
                                 for src in sorted({r["fair_source"] or "unknown" for r in old})}}


def coverage(sport: str) -> dict[str, Any]:
    """One upcoming game: which books quote both sides of each prop, and how many lines can be judged. Costs credits."""
    evs = [e for e in odds_api.events(sport) if _in_horizon(e.get("commence_time"), _now())]
    if not evs:
        return {"sport": sport, "note": "no games in the next day or so; nothing was spent"}
    ev = min(evs, key=lambda e: e["commence_time"])
    keys = {s: odds_api.PROP_MARKETS[sport][s] for s in config.TRACKER_PROPS[sport]}
    if not Budget().ok(_cost(len(keys)), daily=False):
        return {"sport": sport, "note": "too few Odds API credits left"}
    e = odds_api.event_odds(sport, ev["id"], ",".join(keys.values()), books_csv=_books_csv(), ttl=60)
    table: dict[str, dict[str, int]] = {b: dict.fromkeys(keys, 0) for b in _books_csv().split(",")}
    lines = {}
    for stat, k in keys.items():
        pairs = market.board(e, k)
        for p in pairs:
            for b in p["novig"]:
                table.setdefault(b, dict.fromkeys(keys, 0))[stat] += 1
        lines[stat] = {"posted": len(pairs),
                       "can_be_judged": sum(any(market.fair_for(p, s["key"], k) for s in p["sides"]) for p in pairs)}
    return {"sport": sport, "event": f"{ev['away']} @ {ev['home']}", "start": ev["commence_time"], "lines": lines,
            "two_sided_lines_by_book": {b: {"weight": config.PROP_WEIGHTS.get(b, 0), **v} for b, v in table.items()},
            "reference_books_with_no_props": [b for b, v in table.items() if b in config.PROP_WEIGHTS and not any(v.values())],
            "max_credits_used": _cost(len(keys))}


def bet_as_pick(b: dict[str, Any]) -> dict[str, Any] | None:
    """A logged bet in the shape the grader and closing-line code use, or None when it has no game attached."""
    if not (b.get("home") and b.get("away") and b.get("commence_time")):
        return None
    prop = b["market"] == "prop"
    market = b["market"]
    if prop:
        market = odds_api.PROP_MARKETS.get(b["sport"], {}).get(b.get("stat") or "")
        if not market or not b.get("player"):
            return None
    if b["market"] in ("totals", "prop") and b.get("line") is None:
        return None
    if b["market"] == "spreads" and b.get("line") is None:
        return None
    return {"kind": "prop" if prop else "game", "sport": b["sport"], "event": b["event"], "event_id": b.get("event_id"),
            "home": b["home"], "away": b["away"], "commence_time": b["commence_time"], "market": market,
            "player": b.get("player") if prop else None, "stat": b.get("stat") if prop else None,
            "selection": b["selection"], "point": b.get("line"), "price": b["odds"], "book": b.get("book")}


def grade_user_bets(now: datetime | None = None) -> dict[str, int]:
    """Settle users' open bets from final results (same sources and rules as the track record)."""
    now = now or _now()
    out = {"graded": 0, "void": 0, "waiting": 0}
    token = _memo.set({})
    try:
        for b in db.pending_bets_all():
            p = bet_as_pick(b)
            if p is None or b["sport"] not in EARLIEST_HOURS:
                continue
            start = _parse(p["commence_time"])
            if not start:
                continue
            ready, reason = _ready(p, now)
            res = None
            if ready:
                res, reason = _attempt(p)
            if res is None:
                if now >= start + VOID_AFTER:
                    res = ("void", 0.0, "no final result was available after 72 hours")
                else:
                    out["waiting"] += 1
                    note = f"waiting: {reason}"[:240] if reason else None
                    if note and note != b.get("grade_note"):
                        db.update_bet(b["id"], {"grade_note": note}, b["user_id"])
                    continue
            result, actual, note = res
            db.update_bet(b["id"], {"result": result, "profit": om.profit(b["odds"], b["stake"], result),
                                    "grade_note": note}, b["user_id"])
            out["void" if result == "void" else "graded"] += 1
    finally:
        _memo.reset(token)
    return out


def resolve_event_id(sport: str, home: str, away: str, commence: str | None) -> str | None:
    """The Odds API event id for a game (free endpoint), so its closing line can be captured later."""
    if not config.ODDS_API_KEY:
        return None
    start = _parse(commence)
    try:
        for e in odds_api.events(sport):
            when = _parse(e.get("commence_time"))
            if e.get("home") == home and e.get("away") == away and (not start or not when or abs(when - start) < timedelta(hours=6)):
                return e["id"]
    except cache.SourceError:
        pass
    return None


def _clv_credits_left(cost: int, now: datetime) -> bool:
    used = (db.cache_get(f"userclv:{now.astimezone(ET).date()}") or 0)
    return used + cost <= config.USER_CLV_DAILY_CREDITS


def _clv_credits_spend(cost: int, now: datetime) -> None:
    key = f"userclv:{now.astimezone(ET).date()}"
    db.cache_set(key, (db.cache_get(key) or 0) + cost, 2 * 86400)


def capture_user_closing(now: datetime | None = None) -> int:
    """For users' open bets about to start, store the no-vig closing price of their side (for CLV). One fetch per
    event is shared by every user, and a daily credit cap keeps the cost bounded."""
    if not config.ODDS_API_KEY:
        return 0
    now = now or _now()
    lo, hi = now - CLOSE_WINDOW_AFTER, now + CLOSE_WINDOW_BEFORE
    groups: dict[tuple[str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for b in db.pending_bets_all():
        p = bet_as_pick(b)
        start = _parse(b.get("commence_time"))
        if p is None or not b.get("event_id") or b.get("closing_odds") is not None or b.get("close_fair_prob") is not None \
                or not start or not lo < start <= hi:
            continue
        groups.setdefault((b["sport"], b["event_id"]), []).append((b, p))
    budget, done = Budget(), 0
    for (sport, event_id), items in groups.items():
        markets = sorted({p["market"] for _, p in items})
        if not budget.ok(_cost(len(markets)), daily=False) or not _clv_credits_left(_cost(len(markets)), now):
            continue
        try:
            e = odds_api.event_odds(sport, event_id, ",".join(markets), books_csv=_books_csv(), ttl=60)
        except cache.SourceError as err:
            log.warning("tracker: closing odds for bet event %s failed: %s", event_id, err)
            continue
        _clv_credits_spend(_cost(len(markets)), now)
        for b, p in items:
            fair = _closing_fair(e, p)
            prob = fair["prob"] if fair else None
            if prob and 0 < prob < 1:
                db.update_bet(b["id"], {"close_fair_prob": round(prob, 4), "closing_odds": om.prob_to_american(prob),
                                        "closing_line": p["point"]}, b["user_id"])
                done += 1
    return done
