"""Jaiden's research tools: odds, line movement, edges, trends, props, matchups, slate scans."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from jaiden import config
from jaiden.analytics import market, props, scanner, trends
from jaiden.data import cache, espn, history, mlb, nba, nfl, nhl, odds_api, teams, weather
from jaiden.store import db
from jaiden.tools.registry import tool

SPORT = {"type": "string", "enum": list(config.SPORTS), "description": "League: nfl, nba, mlb or nhl"}


def _team(sport: str, name: str | None) -> str | None:
    if not name:
        return None
    code = teams.resolve(sport, name)
    if not code:
        raise ValueError(f"could not identify {sport.upper()} team {name!r}; use a team code like "
                         f"{', '.join(list(teams.TEAMS[sport])[:6])}...")
    return code


def _teams_in(sport: str, text: str | None) -> list[str]:
    if not text:
        return []
    found = []
    for part in [p for p in text.replace(" vs. ", "|").replace(" vs ", "|").replace(" @ ", "|").replace(" at ", "|").replace(",", "|").split("|") if p.strip()]:
        c = teams.resolve(sport, part.strip())
        if c:
            found.append(c)
    if not found:
        c = teams.resolve(sport, text)
        found = [c] if c else []
    return found


def _profile(user_id: str) -> dict[str, Any]:
    prof = db.get_profile(user_id)
    prof["books"] = list(dict.fromkeys(odds_api.book_key(b) for b in prof.get("books") or []))  # "caesars" -> "williamhill_us"
    return prof


def _match_events(evs: list[dict[str, Any]], codes: list[str]) -> list[dict[str, Any]]:
    if not codes:
        return evs
    return [e for e in evs if all(c in (e.get("home"), e.get("away")) for c in codes)] or \
           [e for e in evs if any(c in (e.get("home"), e.get("away")) for c in codes)]


# ------------------------------------------------------------------ odds
@tool("get_odds",
      "Live odds for upcoming games across sportsbooks (The Odds API): every book's price, the best available price "
      "overall and in the user's books, the no-vig fair line (Pinnacle for game lines when available, else a blend; fair_source names it), each book's "
      "hold, and EV% of the best price. Saves a snapshot for line-movement history. Costs 1 API credit per market.",
      {"sport": SPORT,
       "matchup": {"type": "string", "description": "Optional team or matchup, e.g. 'Chiefs' or 'BOS vs NYK'. Omit for the full slate."},
       "markets": {"type": "array", "items": {"type": "string", "enum": ["h2h", "spreads", "totals"]},
                   "description": "Default all three. h2h = moneyline."},
       "all_lines": {"type": "boolean", "description": "Include alternate lines books are posting, not just the main line."}},
      ["sport"])
def get_odds(sport: str, matchup: str | None = None, markets: list[str] | None = None, all_lines: bool = False,
             user_id: str = "default") -> dict[str, Any]:
    markets = markets or ["h2h", "spreads", "totals"]
    prof = _profile(user_id)
    evs = odds_api.odds(sport, ",".join(markets), books=prof["books"])
    for e in evs:
        db.save_snapshots(odds_api.snapshot_rows(e), min_gap_minutes=30)
    evs = _match_events(evs, _teams_in(sport, matchup))
    out = []
    for e in evs[:16 if not matchup else 4]:
        out.append({"event": f"{e['away']} @ {e['home']}", "event_id": e["id"], "commence_time": e["commence_time"],
                    "books_quoting": len(e["books"]),
                    "markets": [market.summarize(e, m, prof["books"], all_lines) for m in markets]})
    return {"sport": sport, "games": out, "user_books": prof["books"], "credits": odds_api.credits(),
            "sources": ["The Odds API"]}


@tool("line_movement",
      "How a game's line has moved, from Jaiden's own odds snapshots: opening vs current consensus spread/total/moneyline, "
      "range, per-book current prices, a compressed timeline, and flags for big moves (steam) and moves through key numbers.",
      {"sport": SPORT, "team": {"type": "string", "description": "Either team in the game"},
       "market": {"type": "string", "enum": ["spreads", "totals", "h2h"], "description": "Default spreads"}},
      ["sport", "team"])
def line_movement(sport: str, team: str, market: str = "spreads", user_id: str = "default") -> dict[str, Any]:
    code = _team(sport, team)
    evs = [e for e in db.find_snapshot_events(code, sport)
           if not e["commence_time"] or e["commence_time"] >= (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()]
    if not evs:
        return {"note": f"no stored snapshots for {code} yet. Call get_odds now to start tracking; the scheduler "
                        "also snapshots the user's sports automatically.", "sources": ["Jaiden snapshot DB"]}
    ev = evs[-1] if len(evs) == 1 else sorted(evs, key=lambda e: e["commence_time"] or "")[0]
    snaps = pd.DataFrame(db.get_snapshots(ev["event_id"], market))
    if snaps.empty:
        return {"note": f"no {market} snapshots for this game"}
    if market == "spreads":
        side = snaps[snaps["outcome"] == ev["home"]]
        val_col, label = "point", f"{ev['home']} spread"
    elif market == "totals":
        side = snaps[snaps["outcome"] == "Over"]
        val_col, label = "point", "total"
    else:
        side = snaps[snaps["outcome"] == ev["home"]]
        val_col, label = "price", f"{ev['home']} moneyline"
    series = side.groupby("taken_at")[val_col].median().sort_index()
    juice = side.groupby("taken_at")["price"].median().sort_index()
    open_v, cur_v = float(series.iloc[0]), float(series.iloc[-1])
    move = cur_v - open_v
    flags = []
    key_numbers = {"nfl": [3, 7, 10, 14], "nba": [5, 7]}.get(sport, [])
    if market == "spreads":
        for k in key_numbers:
            for kk in (k, -k):
                if (open_v - kk) * (cur_v - kk) < 0:
                    flags.append(f"moved through key number {kk}")
        diffs = series.diff().abs()
        if (diffs >= 1.5).any():
            flags.append("steam: 1.5+ point consensus jump between two snapshots")
    if market == "totals" and abs(move) >= (0.5 if sport in config.ML_SPORTS else 2):
        flags.append(f"total moved {move:+.1f}")
    if market == "h2h" and abs(move) >= 20:
        flags.append(f"moneyline moved {move:+.0f} cents")
    latest = side[side["taken_at"] == side["taken_at"].max()]
    step = max(1, len(series) // 12)
    return {
        "event": f"{ev['away']} @ {ev['home']}", "commence_time": ev["commence_time"], "measure": label,
        "open": open_v, "current": cur_v, "move": round(move, 2), "low": float(series.min()), "high": float(series.max()),
        "current_juice_median": float(juice.iloc[-1]),
        "snapshots": int(series.size), "first_snapshot": series.index[0], "last_snapshot": series.index[-1],
        "timeline": [{"t": t, "value": float(v)} for t, v in list(series.items())[::step]],
        "current_by_book": {r.book: {"point": r.point, "price": r.price} for r in latest.itertuples()},
        "flags": flags or ["no significant movement"],
        "interpretation_hint": "Moves against the side the public is on (check betting % via web search) suggest sharp money.",
        "sources": ["Jaiden snapshot DB (The Odds API)"],
    }


@tool("find_edges",
      "Scan a league's upcoming games for +EV bets: compares every book's price with the no-vig fair price "
      "(Pinnacle for game lines; a weighted blend of sharp books for player props; a book never judges its own price) and ranks positive expected-value bets at every book quoting "
      "the game (each edge names its book). Set only_my_books=true only if the user asks to limit results to their "
      "profile's books. Pass `event` (a team) with `prop_markets` to scan player props for one game.",
      {"sport": SPORT,
       "markets": {"type": "array", "items": {"type": "string", "enum": ["h2h", "spreads", "totals"]}},
       "min_ev_pct": {"type": "number", "description": "Minimum EV% to report (default: user's profile min_edge_pct)"},
       "only_my_books": {"type": "boolean", "description": "Limit to the user's profile books (default false: every book)"},
       "event": {"type": "string", "description": "Team in the game whose props to scan"},
       "prop_markets": {"type": "array", "items": {"type": "string"},
                        "description": "Prop stats, e.g. ['points','rebounds'] (NBA), ['passing_yards'] (NFL), ['strikeouts'] (MLB)"}},
      ["sport"])
def find_edges(sport: str, markets: list[str] | None = None, min_ev_pct: float | None = None, only_my_books: bool = False,
               event: str | None = None, prop_markets: list[str] | None = None, user_id: str = "default") -> dict[str, Any]:
    prof = _profile(user_id)
    min_ev = prof["min_edge_pct"] if min_ev_pct is None else min_ev_pct
    my_books = prof["books"] if only_my_books else None
    found: list[dict[str, Any]] = []
    if prop_markets:
        if not event:
            raise ValueError("prop scans need `event` (a team in the game) to limit API credit use")
        keys = [odds_api.PROP_MARKETS[sport].get(m, m) for m in prop_markets]
        ev = _match_events(odds_api.events(sport), _teams_in(sport, event))
        if not ev:
            return {"note": f"no upcoming {sport.upper()} event found for {event}"}
        e = odds_api.event_odds(sport, ev[0]["id"], ",".join(keys), books=prof["books"])
        db.save_snapshots(odds_api.snapshot_rows(e), min_gap_minutes=30)
        for k in keys:
            found.extend(market.edges(e, k, my_books, min_ev))
    else:
        markets = markets or ["h2h", "spreads", "totals"]
        evs = odds_api.odds(sport, ",".join(markets), books=prof["books"])
        for e in evs:
            db.save_snapshots(odds_api.snapshot_rows(e), min_gap_minutes=30)
            for m in markets:
                found.extend(market.edges(e, m, my_books, min_ev))
    found = [f for f in found if f["book"] not in config.EXCHANGES or f["book"] in prof["books"]]
    for f in found:
        f.pop("refs", None)
    found.sort(key=lambda x: -x["ev_pct"])
    bank = prof["bankroll"]
    from jaiden.analytics.odds_math import kelly_stake
    for f in found[:25]:
        f["suggested_stake"] = kelly_stake(f["fair_prob"], f["price"], bank, prof["kelly_fraction"])["stake"]
    return {"sport": sport, "min_ev_pct": min_ev, "edges": found[:25], "count": len(found),
            "caveat": "EV is measured against other books' no-vig prices (see fair_source); edges usually come from stale or outlier books - "
                      "bet quickly and verify the price is still up.",
            "credits": odds_api.credits(), "sources": ["The Odds API"]}


# ------------------------------------------------------------------ trends
@tool("team_trends",
      "Historical betting records (ATS, over/under, moneyline or straight-up) for a team or the whole league under "
      "situational filters, with sample size, ROI at -110, binomial p-value against the 52.4% break-even, 95% "
      "confidence interval, chronological split-half stability, last-3-seasons record and a plain verdict. "
      "NFL history goes back 20 seasons (nflverse closing lines); NBA/MLB/NHL use ESPN results with DraftKings lines from ESPN's game pages (6 seasons; the oldest games may lack lines). MLB/NHL are moneyline sports: 'ats' becomes 'ml'. "
      "Filters: " + "; ".join(f"{k}: {v}" for k, v in trends.FILTER_DOCS.items()),
      {"sport": SPORT,
       "team": {"type": "string", "description": "Team name/code; omit for league-wide systems"},
       "bet_type": {"type": "string", "enum": ["ats", "ou", "ml", "su"], "description": "Default ats"},
       "side": {"type": "string", "enum": ["over", "under"], "description": "For bet_type ou (default over)"},
       "filters": {"type": "object", "description": "Situational filters (see tool description)"},
       "seasons_back": {"type": "integer", "description": "How many seasons of history (default 20 NFL, 6 NBA/MLB/NHL)"},
       "compare_league": {"type": "boolean", "description": "Also show the league-wide record in the same situation (default true when team given)"}},
      ["sport"])
def team_trends(sport: str, team: str | None = None, bet_type: str = "ats", side: str = "over",
                filters: dict[str, Any] | None = None, seasons_back: int | None = None,
                compare_league: bool | None = None, user_id: str = "default") -> dict[str, Any]:
    if sport in config.ML_SPORTS and bet_type == "ats":
        bet_type = "ml"
    g = history.games(sport, seasons_back)
    filters = dict(filters or {})
    code = _team(sport, team) if team else None
    if code:
        g = history.ensure_team_lines(sport, g, [code], seasons_back=seasons_back)
    t = trends.team_rows(g)
    base = trends.apply_filters(t, filters, sport)
    out: dict[str, Any] = {"sport": sport, "team": code or "league-wide", "filters": filters,
                           "seasons": f"{int(g['season'].min())}-{int(g['season'].max())}" if len(g) else None}
    rows = base[base["team"] == code] if code else base
    out["result"] = trends.evaluate(rows, bet_type, side, min_n=15 if code else 30)
    if code and (compare_league is None or compare_league):
        league = trends.evaluate(base, bet_type, side)
        league.pop("recent_games", None)
        league.pop("by_season", None)
        out["league_same_situation"] = league
    out["sources"] = ["nflverse schedules (closing lines)" if sport == "nfl" else "ESPN scoreboards (lines) + Jaiden closing snapshots"]
    return out


@tool("scan_slate",
      "Automatic trend discovery for upcoming games: describes each team's situation, tests every combination of 1-3 "
      "situational conditions against league history (and the team's own last 5 seasons) for ATS, over and under, "
      "applies a false-discovery-rate correction and a split-half stability check, and returns only angles that "
      "survive plus clearly labelled exploratory leans. Use this for 'what are the best angles today/this week'.",
      {"sport": SPORT,
       "date": {"type": "string", "description": "YYYY-MM-DD start date (default today)"},
       "days": {"type": "integer", "description": "Days to cover (default 1; NFL default 7)"},
       "team": {"type": "string", "description": "Optional: only this team's game"},
       "use_live_odds": {"type": "boolean", "description": "Refresh lines from The Odds API first (2 credits). Default true if a key is configured."}},
      ["sport"])
def scan_slate(sport: str, date: str | None = None, days: int | None = None, team: str | None = None,
               use_live_odds: bool | None = None, user_id: str = "default") -> dict[str, Any]:
    days = days or (7 if sport == "nfl" else 1)
    g = history.games(sport)
    if sport != "nfl":
        # make sure today's games (with ESPN lines) are present
        start = pd.Timestamp(date) if date else pd.Timestamp.now(tz="America/New_York").tz_localize(None)
        extra = []
        for i in range(days):
            extra.extend(espn.scoreboard(sport, (start + pd.Timedelta(days=i)).date()))
        if extra:
            new = espn.to_games_frame(extra, sport)
            g = pd.concat([g[~g["game_id"].isin(new["game_id"])], new], ignore_index=True)
            g = espn.add_rest(g.sort_values("date"))
    live_used = False
    if (use_live_odds is None and config.ODDS_API_KEY) or use_live_odds:
        try:
            live = odds_api.odds(sport, "h2h,totals" if sport in config.ML_SPORTS else "spreads,totals", books=_profile(user_id)["books"])
            for e in live:
                db.save_snapshots(odds_api.snapshot_rows(e), min_gap_minutes=30)
            g = history.apply_live_lines(g, live)
            live_used = True
        except cache.SourceError:
            pass
    t = trends.team_rows(g)
    start = (pd.Timestamp(date) if date else pd.Timestamp.now(tz="America/New_York").tz_localize(None)).normalize()
    up = t[(~t["played"]) & (t["date"] >= start) & (t["date"] < start + pd.Timedelta(days=days))]
    if team:
        code = _team(sport, team)
        up = up[(up["team"] == code) | (up["opp"] == code)]
    if up.empty:
        return {"note": f"no upcoming {sport.upper()} games in that window", "sources": []}
    res = scanner.scan(t, up, sport)
    res["games_scanned"] = sorted({(f"{r.opp} @ {r.team}" if r.is_home else f"{r.team} @ {r.opp}") for r in up.itertuples()})
    res["lines_source"] = "live consensus (The Odds API)" if live_used else ("nflverse" if sport == "nfl" else "ESPN")
    res["sources"] = ["nflverse" if sport == "nfl" else "ESPN", "Jaiden scanner"]
    return res


# ------------------------------------------------------------------ props
@tool("player_prop_analysis",
      "Deep player-prop analysis from real game logs: hit rate vs the line over last 5/10/20 games and full sample, "
      "home/away and vs-opponent splits, distribution (mean, median, percentiles), form trend, minutes (NBA), "
      "a recency-weighted model probability with fair odds, and - when `team` is given and an Odds API key is set - "
      "the live market line, prices and EV for over and under.",
      {"sport": SPORT, "player": {"type": "string"},
       "stat": {"type": "string", "description": "NBA: points, rebounds, assists, threes, pra, points_rebounds, steals, blocks... "
                                                  "NFL: passing_yards, rushing_yards, receiving_yards, receptions, passing_tds, anytime_td... "
                                                  "MLB: hits, total_bases, home_runs, rbis, strikeouts, pitcher_outs, earned_runs... "
                                                  "NHL skaters: points, goals, assists, shots_on_goal, power_play_points, anytime_goal; "
                                                  "NHL goalies: saves, goals_against (starts only)"},
       "line": {"type": "number", "description": "Prop line; if omitted Jaiden uses the market line (needs team) or the median"},
       "opponent": {"type": "string", "description": "Tonight's opponent for the vs-opponent split"},
       "team": {"type": "string", "description": "Player's team (or game) to pull the live prop market"},
       "over_odds": {"type": "integer"}, "under_odds": {"type": "integer"}},
      ["sport", "player", "stat"])
def player_prop_analysis(sport: str, player: str, stat: str, line: float | None = None, opponent: str | None = None,
                         team: str | None = None, over_odds: int | None = None, under_odds: int | None = None,
                         user_id: str = "default") -> dict[str, Any]:
    if sport == "nba":
        log = nba.player_log(player, stat)
    elif sport == "nfl":
        log = nfl.player_log(player, stat)
    elif sport == "nhl":
        log = nhl.player_log(player, stat)
    else:
        log = mlb.player_log(player, stat)
    games = log["games"]
    if sport == "nba":
        games = [g for g in games if g.get("minutes", 1) > 0]
    vals = [g["value"] for g in games]
    market_info = None
    if team and config.ODDS_API_KEY:
        try:
            key = odds_api.PROP_MARKETS[sport].get(stat.lower(), None)
            if key:
                ev = _match_events(odds_api.events(sport), _teams_in(sport, team))
                if ev:
                    e = odds_api.event_odds(sport, ev[0]["id"], key, books=_profile(user_id)["books"])
                    last = log["player"].split()[-1].lower()
                    pairs = [p for p in market.board(e, key) if p["description"] and last in p["description"].lower()]
                    if pairs:
                        p = pairs[0]
                        market_info = {"line": p["line"], "books": p["books"], "sides": p["sides"]}
                        yes_no = p["line"] is None and any(s["selection"] in ("Yes", "No") for s in p["sides"])
                        if yes_no:  # anytime goal / TD: "Yes" is the over 0.5, "No" (rarely offered) the under
                            market_info["line"] = 0.5
                            market_info["note"] = "Yes/No market: Yes = 1 or more, judged as over 0.5"
                        if line is None:
                            line = 0.5 if yes_no else p["line"]
                        if over_odds is None or under_odds is None:
                            for s in p["sides"]:
                                best = max(market.bettable(s["prices"], _profile(user_id)["books"]).values(), key=lambda x: 1 + (x / 100 if x > 0 else 100 / -x))
                                if s["selection"] in ("Over", "Yes") and over_odds is None:
                                    over_odds = best
                                if s["selection"] in ("Under", "No") and under_odds is None:
                                    under_odds = best
        except cache.SourceError as e:
            market_info = {"error": str(e)}
    if line is None and stat.lower() in ("anytime_goal", "goal_scorer", "anytime_td"):
        line = 0.5
    if line is None:
        line = float(pd.Series(vals).median()) + 0.5 if vals else 0.5
    opp_code = _team(sport, opponent) if opponent else None
    splits = {"home": [g["value"] for g in games if g.get("home")], "away": [g["value"] for g in games if g.get("home") is False]}
    if opp_code:
        splits[f"vs_{opp_code}"] = [g["value"] for g in games if g.get("opp") == opp_code]
    mins = [g.get("minutes") for g in games] if sport in ("nba", "nhl") else None
    res = props.analyze_prop(vals, line, over_odds=over_odds, under_odds=under_odds, splits=splits, minutes=mins)
    res.update({"player": log["player"], "stat": log["stat"], "sport": sport,
                "recent_games": games[-8:], "live_market": market_info,
                "sources": [{"nba": "ESPN game logs" if log.get("source") == "espn" else "stats.nba.com (nba_api)", "nfl": "nflverse weekly stats",
                             "mlb": "MLB Stats API", "nhl": "NHL.com game logs (api-web.nhle.com)"}[sport]]
                + (["The Odds API"] if market_info else [])})
    return res


# ------------------------------------------------------------------ context
def _res(v: Any) -> str:
    return "-" if v is None or (isinstance(v, float) and pd.isna(v)) or v == "" else str(v)


def _find_game(sport: str, code: str) -> dict[str, Any] | None:
    if sport == "nfl":
        up = nfl.upcoming(days=10)
        m = up[(up["home"] == code) | (up["away"] == code)].sort_values("date")
        if m.empty:
            return None
        r = m.iloc[0]
        kickoff = pd.Timestamp(f"{r['date'].date()} {r['gametime']}").tz_localize("America/New_York").tz_convert("UTC")
        return {"home": r["home"], "away": r["away"], "commence_time": kickoff.isoformat(), "home_spread": r["home_spread"],
                "total_line": r["total_line"], "home_ml": r["home_ml"], "away_ml": r["away_ml"],
                "home_rest": r["home_rest"], "away_rest": r["away_rest"], "div_game": bool(r["div_game"]),
                "roof": r["roof"], "referee": r["referee"], "home_qb": r["home_qb"], "away_qb": r["away_qb"],
                "stadium": r["stadium"], "week": int(r["week"])}
    today = datetime.now(timezone.utc).date()
    for i in range(0, 4):
        for e in espn.scoreboard(sport, today + timedelta(days=i)):
            if code in (e["home"], e["away"]) and not e["completed"]:
                e["commence_time"] = e["date"]
                return e
    return None


@tool("matchup_report",
      "Full pre-game research packet for a team's next game: lines, both teams' season SU/ATS/O-U records and splits, "
      "recent form, rest, head-to-head history with ATS results, efficiency (NFL EPA, NBA pace/ratings incl. last 10), "
      "MLB probable pitchers, NHL standings form and both teams' goalies, injuries for both sides, referee/QBs (NFL) and "
      "game-time weather for outdoor venues.",
      {"sport": SPORT, "team": {"type": "string", "description": "Either team in the game"}},
      ["sport", "team"])
def matchup_report(sport: str, team: str, user_id: str = "default") -> dict[str, Any]:
    code = _team(sport, team)
    game = _find_game(sport, code)
    if not game:
        return {"note": f"no upcoming {sport.upper()} game found for {code} in the next few days"}
    home, away = game["home"], game["away"]
    out: dict[str, Any] = {"game": f"{away} @ {home}", "details": game, "unavailable": []}
    g = history.ensure_team_lines(sport, history.games(sport), [home, away], limit=120)
    t = trends.team_rows(g)
    season = int(t[t["played"]]["season"].max())
    for side in (away, home):
        tt = t[(t["team"] == side) & (t["season"] == season) & t["played"]]
        if tt.empty:
            continue
        ats = {"mlb": "run_line", "nhl": "puck_line"}.get(sport, "ats")
        pts = {"mlb": "runs", "nhl": "goals"}.get(sport, "points")
        out[f"{side}_season"] = {
            "su": trends.evaluate(tt, "su")["record"], ats: trends.evaluate(tt, "ats")["record"],
            "over_under": trends.evaluate(tt, "ou", "over")["record"],
            f"{pts}_per_game": round(float(tt["pts"].mean()), 1), f"opp_{pts}_per_game": round(float(tt["opp_pts"].mean()), 1),
            f"home_{ats}": trends.evaluate(tt[tt["is_home"]], "ats")["record"],
            f"away_{ats}": trends.evaluate(tt[~tt["is_home"]], "ats")["record"],
            "last_5": [f"{r.su} {int(r.pts)}-{int(r.opp_pts)} {'vs' if r.is_home else '@'} {r.opp} (ATS {_res(r.ats)}, O/U {_res(r.ou)})"
                       for r in tt.tail(5).itertuples()],
        }
    h2h = t[(t["team"] == home) & (t["opp"] == away) & t["played"]].sort_values("date").tail(8)
    out["head_to_head_last_8"] = [f"{r.date.date()} {home} {int(r.pts)}-{int(r.opp_pts)} {'(home)' if r.is_home else '(away)'} "
                                  f"line {r.spread if not pd.isna(r.spread) else '-'} ATS {_res(r.ats)} O/U {_res(r.ou)}"
                                  for r in h2h.itertuples()]

    def section(name: str, fn):
        try:
            out[name] = fn()
        except Exception as e:  # each section is independent
            out["unavailable"].append(f"{name}: {e}")

    if sport == "nfl":
        section("efficiency", lambda: {away: nfl.epa_summary(away), home: nfl.epa_summary(home)})
    elif sport == "nba":
        def adv():
            s, l10 = nba.team_advanced(0), nba.team_advanced(10)
            return {k: {"season": s.get(k), "last_10": l10.get(k)} for k in (away, home)}
        section("efficiency", adv)
    elif sport == "nhl":
        def form():
            st = nhl.standings()
            return {k: st.get(k) for k in (away, home)}
        section("standings_form", form)
        section("goalies", lambda: nhl.goalie_matchup(home, away, str(pd.Timestamp(game["commence_time"]).tz_convert("America/New_York").date())))
    else:
        def pitchers():
            games_ = [x for x in mlb.schedule(str(pd.Timestamp(game["commence_time"]).date())) if x["home"] == home]
            if not games_:
                return None
            x = games_[0]
            return {"away_probable": x["away_probable"], "home_probable": x["home_probable"],
                    "away_profile": mlb.pitcher_profile(x["away_probable_id"]) if x["away_probable_id"] else None,
                    "home_profile": mlb.pitcher_profile(x["home_probable_id"]) if x["home_probable_id"] else None,
                    "mlb_weather": x["weather"]}
        section("pitching", pitchers)
    section("injuries", lambda: {away: espn.injuries(sport, away), home: espn.injuries(sport, home)})
    if sport in ("nfl", "mlb"):
        section("weather", lambda: weather.forecast(sport, home, game["commence_time"]))
    out["sources"] = ["nflverse" if sport == "nfl" else "ESPN", "ESPN injuries", "Open-Meteo",
                      {"nfl": "nflverse player stats", "nba": "stats.nba.com", "mlb": "MLB Stats API", "nhl": "NHL.com API"}[sport]]
    return out


@tool("injuries", "Current injury report from ESPN for a league or one team (status, detail, last update).",
      {"sport": SPORT, "team": {"type": "string"}}, ["sport"])
def injuries(sport: str, team: str | None = None, user_id: str = "default") -> dict[str, Any]:
    code = _team(sport, team) if team else None
    rows = espn.injuries(sport, code)
    return {"sport": sport, "team": code, "count": len(rows), "injuries": rows[:120], "sources": ["ESPN"]}


@tool("weather", "Game-time forecast (temp, wind speed/gusts/direction, precipitation) for an NFL or MLB home team's "
                 "venue, with a betting-impact note. Domes return 'not a factor'.",
      {"sport": {"type": "string", "enum": ["nfl", "mlb"]}, "home_team": {"type": "string"},
       "kickoff_utc": {"type": "string", "description": "ISO time; omit to use the team's next game"}},
      ["sport", "home_team"])
def weather_tool(sport: str, home_team: str, kickoff_utc: str | None = None, user_id: str = "default") -> dict[str, Any]:
    code = _team(sport, home_team)
    if not kickoff_utc:
        g = _find_game(sport, code)
        if not g:
            raise ValueError(f"no upcoming game found for {code}; pass kickoff_utc")
        if g["home"] != code:
            code = g["home"]
        kickoff_utc = g["commence_time"]
    res = weather.forecast(sport, code, kickoff_utc)
    res.update({"home_team": code, "kickoff_utc": kickoff_utc, "sources": ["Open-Meteo"]})
    return res


@tool("schedule", "Games for a date with status, scores, records, ESPN consensus lines, TV, MLB probable pitchers and NHL "
                 "probable goalies (ESPN's projection; confirm close to puck drop).",
      {"sport": SPORT, "date": {"type": "string", "description": "YYYY-MM-DD (default today)"}}, ["sport"])
def schedule(sport: str, date: str | None = None, user_id: str = "default") -> dict[str, Any]:
    evs = espn.scoreboard(sport, date)
    keep = ("home", "away", "date", "status", "home_score", "away_score", "home_record", "away_record", "home_spread",
            "total_line", "home_ml", "away_ml", "broadcasts", "venue", "probables")
    return {"sport": sport, "date": date or "today", "games": [{k: e.get(k) for k in keep} for e in evs], "sources": ["ESPN"]}


@tool("odds_api_credits", "Remaining Odds API credits this month (free tier = 500).", {}, [])
def credits_tool(user_id: str = "default") -> dict[str, Any]:
    return odds_api.credits()

