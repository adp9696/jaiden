"""The short paragraph that goes with the bet of the day on X.

The post is about the price: what the book pays, our fair price, and what that gap is worth on a $100 bet. One trend may
support it but is never the reason. The fair price is Jaiden's own number (`fair_odds`, several books with their margins
removed), so the post must never call it the market's or another book's price.

Every statement comes from `facts()`: the pick's own prices, the player's game log and recent results. Claude only
arranges those facts into a paragraph; `problems()` then rejects any text that breaks these rules or has a number that
isn't in the facts, and after three tries a ready-made paragraph built from the same facts is used, so a post is
never missed or invented.
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from statistics import fmean
from typing import Any
from zoneinfo import ZoneInfo

from jaiden import config
from jaiden.analytics import odds_math as om
from jaiden.data import cache, nfl, nhl, teams

log = logging.getLogger("jaiden.writeup")
ET = ZoneInfo("America/New_York")
MIN_WORDS, MAX_WORDS = 35, 80
NHL_AVG_SHOTS = 27.5          # shots a team allows in a typical game, to tell a busy opponent from a quiet one
STAT_WORDS = {
    "points": "points", "rebounds": "rebounds", "assists": "assists", "threes": "threes",
    "shots_on_goal": "shots on goal", "saves": "saves", "receptions": "catches", "passing_yards": "passing yards",
    "rushing_yards": "rushing yards", "receiving_yards": "receiving yards", "strikeouts": "strikeouts", "hits": "hits",
    "total_bases": "total bases",
}
WORD_NUMBERS = {w: str(n) for n, w in enumerate(
    "two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen "
    "nineteen twenty".split(), 2)}
BANNED = re.compile(r"\b(locks?|locked in|guarantee[ds]?|can'?t (lose|miss)|sure thing|no[- ]brainer|risk[- ]free|"
                    r"free money|easy money|injur\w+|revenge|parlay)\b|https?:|[#@]", re.I)


# The fair price is ours, so nothing may present it as what the market or other books are offering.
MARKET_TALK = re.compile(r"\b(market\w*|(other|most|many|all the|rival|competing|sharp\w*) (sports ?)?books?|sportsbooks|books|"
                         r"(every|any)(one|where|body)? else|elsewhere|the rest of|consensus|going rate)\b", re.I)
TREND_TALK = re.compile(r"\b(games|(a|per) (game|night)|season|averag\w+|lately|recent\w*|last (few|\d+)|streak|meetings?|"
                        r"outscor\w+|allow\w*|giving up|given up|minutes|\d+ (out )?of)\b", re.I)
REASON_TALK = re.compile(r"\b(because|since|why|reasons?|so|therefore|thanks to|that makes|which makes)\b", re.I)


# ------------------------------------------------------------------ facts
def _num(x: float) -> str:
    return f"{float(x):g}"


def _price(p: float) -> str:
    return f"{int(round(p)):+d}"


def wins_on_100(p: float) -> int:
    """Profit in whole dollars on a winning $100 bet."""
    return round(p if p > 0 else 10000 / -p)


def _day(s: Any) -> date | None:
    from jaiden.tracker import _to_date
    return _to_date(s if isinstance(s, str) else None)


def _short(sport: str, code: str) -> str:
    from jaiden.social import nickname
    return nickname(teams.full_name(sport, code or ""))


def _goal(point: float, over: bool) -> str:
    """What the player has to do: Over 1.5 -> "2 or more", Under 2.5 -> "2 or fewer"."""
    need = int(point // 1) + 1 if over else int(-(-point // 1)) - 1
    if not over and need <= 0:
        return "0"
    return f"{need} or {'more' if over else 'fewer'}"


def _opponent(pick: dict[str, Any], log_: dict[str, Any]) -> str | None:
    pair = [pick["home"], pick["away"]]
    team = teams.resolve(pick["sport"], log_.get("team"))
    if not team and pick["sport"] == "nba":
        from jaiden.data import nba
        try:
            team = teams.resolve("nba", nba._espn_find_player(pick["player"])["team"])
        except Exception:
            team = None
    if team not in pair:      # never guess which side the player is on
        return None
    return pair[1] if team == pair[0] else pair[0]


def _before(pick: dict[str, Any], games: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(all games before this one, this season's games before this one), oldest first."""
    day = datetime.fromisoformat(pick["commence_time"]).astimezone(ET).date()
    if pick["sport"] == "nfl":
        from jaiden.tracker import _nfl_week
        season, week = _nfl_week(pick) or (nfl.current_season(day), 99)
        past = [g for g in games if (g["season"], g["week"]) < (season, week)]
        return past, [g for g in past if g["season"] == season]
    past = [g for g in games if (d := _day(g.get("date"))) and d < day]
    first = date(day.year, 1, 1) if pick["sport"] == "mlb" else date(day.year if day.month >= 8 else day.year - 1, 8, 1)
    return past, [g for g in past if _day(g["date"]) >= first]


def _nhl_shots(team: str, day: date, allowed: bool, n: int = 10) -> float | None:
    """Average shots on goal a team allowed (or took) over its last `n` games before `day`."""
    code = {v: k for k, v in teams.NHL_ALIASES.items() if k in ("LAK", "NJD", "SJS", "TBL", "UTA")}.get(team, team)
    end = nhl.current_season(day)
    games = cache.get_json(f"{nhl.BASE}/club-schedule-season/{code}/{nhl.season_id(end)}", ttl=cache.TTL_GAMELOG)["games"]
    done = [g for g in games if g.get("gameType") == 2 and g.get("gameState") in ("OFF", "FINAL")
            and g["gameDate"] < day.isoformat()][-n:]

    def shots(g: dict[str, Any]) -> float | None:
        b = cache.get_json(f"{nhl.BASE}/gamecenter/{g['id']}/boxscore", ttl=cache.TTL_HISTORY)
        home = b["homeTeam"]["abbrev"] == code
        return b["homeTeam" if home != allowed else "awayTeam"].get("sog")

    with ThreadPoolExecutor(4) as ex:
        vals = [v for v in ex.map(shots, done) if v is not None]
    return fmean(vals) if len(vals) >= 5 else None


def _results(sport: str, day: date):
    """This season's finished games before `day`."""
    from jaiden.data import history
    g = history.games(sport)
    g = g[g["home_score"].notna() & (g["date"].dt.date < day)]
    return g[g["season"] == g["season"].max()].sort_values("date") if len(g) else g


def _team_games(g, team: str) -> list[tuple[float, float]]:
    """[(points for, points against)] oldest first."""
    t = g[(g["home"] == team) | (g["away"] == team)]
    return [(r.home_score, r.away_score) if r.home == team else (r.away_score, r.home_score) for r in t.itertuples()]


def _allowed_fact(pick: dict[str, Any], opp: str, log_: dict[str, Any], over: bool, day: date) -> str | None:
    """What the opponent has been giving up lately, only when it points the same way as the bet."""
    sport, stat, name = pick["sport"], pick["stat"], _short(pick["sport"], opp)
    if sport == "nhl" and stat in ("shots_on_goal", "saves"):
        avg = _nhl_shots(opp, day, allowed=stat == "shots_on_goal")
        verb = "allowed" if stat == "shots_on_goal" else "taken"
        if avg is not None and (avg > NHL_AVG_SHOTS) == over:
            return f"The {name} have {verb} {avg:.1f} shots a game over their last 10 (about {avg:.0f})."
    elif sport == "nfl" and log_.get("position") in ("QB", "RB", "WR", "TE"):
        from jaiden.tracker import _nfl_week
        sw = _nfl_week(pick)
        if not sw:
            return None
        df = nfl.player_weekly(sw[0])
        df = df[(df["week"] < sw[1]) & (df["position"] == log_["position"])]
        by = df.groupby(["opponent_team", "week"])[nfl.PROP_STATS[stat]].sum()
        recent = by.groupby("opponent_team").apply(lambda s: s.tail(5).mean())
        who = {"QB": "quarterbacks", "RB": "running backs", "WR": "receivers", "TE": "tight ends"}[log_["position"]]
        if opp in recent and (recent[opp] > recent.mean()) == over:
            v = float(recent[opp])
            return f"The {name} have allowed {v:.1f} {STAT_WORDS[stat]} a game to {who} over their last 5 (about {v:.0f})."
    elif stat == "points" and sport in ("nba", "nhl"):
        g = _results(sport, day)
        mine = [a for _, a in _team_games(g, opp)][-10:]
        if len(mine) == 10:
            usual = (g["home_score"].mean() + g["away_score"].mean()) / 2
            avg = fmean(mine)
            if (avg > usual) == over:
                unit = "points" if sport == "nba" else "goals"
                return f"The {name} have allowed {avg:.1f} {unit} a game over their last 10 (about {avg:.0f})."
    return None


SUPPORT = {"opponent": 1.0, "average": 0.5, "margin": 0.5, "minutes": 0.3}


def _rate(out: dict[str, Any], kind: str, text: str, h: int, n: int, needed: float) -> None:
    """Add a hit rate with its strength: how far it beats the rate the price needs, given how many games it covers.
    27 of 30 outranks 3 of 3."""
    out["helps"].append((kind, text))
    out["pairs"].add((h, n))
    strength = (h / n - needed) / (needed * (1 - needed) / n) ** 0.5
    out["_strength"][text] = strength - (0.5 if kind == "recent" else 0)      # the season says more than a hot streak


def _rank(out: dict[str, Any]) -> None:
    """Strongest first. Only the strongest goes in the post, and it must be there when it is a clearly good hit rate."""
    strength = out["_strength"]
    out["helps"].sort(key=lambda x: -strength.get(x[1], SUPPORT.get(x[0], 0)))
    if out["helps"]:
        t = out["trend"] = out["helps"][0][1]
        if strength.get(t, 0) >= 1.0:
            out["must"][t] = tuple(int(x) for x in re.search(r"(\d+) of \D*(\d+)", t).groups())


def _prop_facts(pick: dict[str, Any], out: dict[str, Any]) -> None:
    from jaiden import tracker

    log_ = tracker._player_log(pick["sport"], pick["player"], pick["stat"])
    past, season = _before(pick, log_["games"])
    if pick["sport"] == "nba":
        past, season = ([g for g in x if g.get("minutes")] for x in (past, season))
    over = str(pick["selection"]).lower().startswith("o")
    line, stat = float(pick["point"]), STAT_WORDS.get(pick["stat"], pick["stat"].replace("_", " "))
    hit = lambda g: g["value"] > line if over else g["value"] < line  # noqa: E731
    last = out["subject"]
    goal = _goal(line, over)

    def add(kind: str, games: list[dict[str, Any]], tail: str) -> None:
        h, n = sum(map(hit, games)), len(games)
        if h / n > out["_break_even"]:
            _rate(out, kind, f"{last} has had {goal} {stat} in {h} of {tail}.", h, n, out["_break_even"])

    day = datetime.fromisoformat(pick["commence_time"]).astimezone(ET).date()
    opp = _opponent(pick, log_)
    vs = [g for g in past if g.get("opp") == opp][-5:] if opp else []
    if len(vs) >= 3:
        add("versus", vs, f"the last {len(vs)} games against the {_short(pick['sport'], opp)}")
    if opp:
        try:
            fact = _allowed_fact(pick, opp, log_, over, day)
            if fact:
                out["helps"].append(("opponent", fact))
        except Exception as e:      # an extra: the post works without it
            log.warning("no opponent fact for pick %s: %s", pick.get("id"), e)
    if len(season) >= 5:
        add("season", season, f"{len(season)} games this season")
    if len(season) >= 10:
        add("recent", season[-10:], "the last 10 games")
        avg = fmean(g["value"] for g in season)
        if (avg > line) == over:
            out["helps"].append(("average", f"{last} is averaging {avg:.1f} {stat} a game this season."))
        mins = [g["minutes"] for g in season[-10:] if g.get("minutes")]
        if over and len(mins) == 10 and pick["sport"] in ("nba", "nhl") and pick["stat"] != "saves":
            out["helps"].append(("minutes", f"{last} has played about {fmean(mins):.0f} minutes a night over the last 10 games."))
    if len(season) >= 5 and (h := sum(map(hit, season[-5:]))) <= 1:
        out["caution"] = (f"{last} has had {goal} {stat} in only {h} of the last 5 games." if h else
                          f"{last} hasn't had {goal} {stat} in any of the last 5 games.")
        out["pairs"].add((h, 5))


def _game_facts(pick: dict[str, Any], out: dict[str, Any]) -> None:
    sport = pick["sport"]
    g = _results(sport, datetime.fromisoformat(pick["commence_time"]).astimezone(ET).date())
    unit = {"nhl": "goals", "mlb": "runs"}.get(sport, "points")
    n = 5 if sport == "nfl" else 10
    if pick["market"] == "totals":
        over = str(pick["selection"]).lower().startswith("o")
        for t in (pick["away"], pick["home"]):
            games = _team_games(g, t)[-n:]
            hits = sum((a + b > pick["point"]) if over else (a + b < pick["point"]) for a, b in games)
            if len(games) == n and hits / n > 0.5:
                _rate(out, "form", f"{'More' if over else 'Fewer'} than {_num(pick['point'])} {unit} were scored in "
                                   f"{hits} of the {_short(sport, t)}' last {n} games.", hits, n, 0.5)
        return
    mine = pick["selection"]
    other = pick["home"] if mine == pick["away"] else pick["away"]
    for t, good in ((mine, True), (other, False)):
        games = _team_games(g, t)[-n:]
        wins = sum(a > b for a, b in games)
        k = wins if good else n - wins
        if len(games) == n and k > n / 2:
            _rate(out, "form", f"The {_short(sport, t)} have {'won' if good else 'lost'} {k} of their last {n} games.", k, n, 0.5)
        if len(games) == n and good:
            diff = fmean(a - b for a, b in games)
            if diff > 0:
                out["helps"].append(("margin", f"The {_short(sport, t)} have outscored opponents by {diff:.1f} {unit} a game "
                                               f"over their last {n}."))


def facts(pick: dict[str, Any]) -> dict[str, Any]:
    """Everything the post may say about this pick. Whatever can't be fetched is left out, never guessed."""
    from jaiden.social import BOOKS, last_name

    sport, prop = pick["sport"], pick["kind"] == "prop"
    if prop:
        subject = last_name(pick["player"])
    elif pick["market"] == "totals":
        subject = f"{'over' if str(pick['selection']).lower().startswith('o') else 'under'} {_num(pick['point'])}"
    else:
        subject = f"the {_short(sport, pick['selection'])}"
    out: dict[str, Any] = {
        "subject": subject, "bet": bet_line(pick), "sport": sport, "book": BOOKS.get(pick["book"], pick["book"]),
        "price": _price(pick["price"]), "fair": _price(pick["fair_odds"]) if pick.get("fair_odds") else None,
        "wins": None, "fair_wins": None, "helps": [], "trend": None, "must": {}, "_strength": {}, "caution": None, "pairs": set(), "_break_even": om.implied_prob(pick["price"]),
    }
    if pick.get("fair_odds") and (w := wins_on_100(pick["price"])) > (fw := wins_on_100(pick["fair_odds"])):
        out["wins"], out["fair_wins"] = w, fw
    try:
        (_prop_facts if prop else _game_facts)(pick, out)
    except Exception as e:
        log.warning("could not gather stats for pick %s: %s", pick.get("id"), e)
    _rank(out)
    return out


def bet_line(pick: dict[str, Any]) -> str:
    from jaiden.social import matchup

    sport, sel = pick["sport"], str(pick["selection"])
    game = matchup(pick)
    if pick["kind"] == "prop":
        stat = {"receptions": "receptions"}.get(pick["stat"]) or STAT_WORDS.get(pick["stat"], pick["stat"].replace("_", " "))
        return f"{pick['player']} ({game}) {sel} {_num(pick['point'])} {stat}"
    if pick["market"] == "h2h":
        return f"{_short(sport, sel)} ({game}) to win"
    if pick["market"] == "spreads":
        return f"{_short(sport, sel)} ({game}) {float(pick['point']):+g}"
    return f"{game} {sel} {_num(pick['point'])}"


# ------------------------------------------------------------------ writing
SYSTEM = """You write the paragraph under Jaiden's bet of the day on X. Jaiden is a sports-betting research product, \
and readers are everyday fans.

The post is about one thing: the sportsbook is paying more than our fair price, and that gap is why we're betting. \
Followers read these every day, so make each one feel freshly written. Sound like a friendly, knowledgeable friend, not a report.

Say it in this order:
1. The sportsbook and its price.
2. Our fair price. Always call it "our fair price". It is our own number, so never say or hint that it is what the market, \
other books or anyone else is offering.
3. Why the gap makes it worth a bet, using the $100 bet: what it wins at the sportsbook, then what it would win at our fair price.
4. If you are given a trend, one sentence about it, as extra support. Never call it the reason for the bet, and never use words \
like "because", "so" or "that's why" with it. If there is a cold run, say so honestly in that same sentence.
You may end with a few words about the price.

Rules:
- One paragraph, 40 to 65 words, plain everyday language. Say "we".
- Use only the facts you are given, and don't add causes, news, health, motivation or opinions about form.
- Copy numbers exactly. You may round an average to the "about" figure. Write numbers as digits.
- At most one exclamation mark. No emojis, hashtags, links, dashes as punctuation, or betting jargon such as EV or no-vig.
- Never promise a win or call it a lock.

Examples of the style. Match their order, tone and length, but don't copy their phrases:

Hard Rock is paying +120 on this one, and our fair price is +108. A $100 bet there wins $120, when we think $108 would be a fair \
payout for the risk. That extra $12 is why we're betting it. Granlund has also had 1 shot or fewer in 7 of the last 10 games.

You can get Chase at -110 on BetRivers today, and our fair price is -127. That's $91 in winnings on a $100 bet, where we'd \
call $79 fair. We'll happily take the extra $12! He's had 6 or more catches in 9 of 14 games this season too, though only \
1 of the last 5.

Reply with the paragraph only."""


def _prompt(f: dict[str, Any], recent: list[str]) -> str:
    lines = [f"Bet: {f['bet']}", f"Sportsbook and price: {f['book']} at {f['price']}", f"Our fair price: {f['fair']}"]
    if f["wins"]:
        lines.append(f"A winning $100 bet pays ${f['wins']} at {f['book']}. At our fair price it would pay ${f['fair_wins']}. "
                     f"The gap is ${f['wins'] - f['fair_wins']}.")
    if f["trend"]:
        lines.append(f"Trend, for one supporting sentence{' (must mention)' if f['trend'] in f['must'] else ''}: {f['trend']}")
    if f["caution"]:
        lines.append(f"Cold run, to admit in that same sentence: {f['caution']}")
    if recent:
        lines += ["", "Our recent posts, newest last. Open, close and phrase things differently from these, and follow the "
                  "order above even where they don't:"] + [f"- {t}" for t in recent]
    return "\n".join(lines)


def _digits(text: str) -> str:
    text = text.replace("\u2212", "-").replace("\u2019", "'")
    return re.sub(r"\b(" + "|".join(WORD_NUMBERS) + r")\b", lambda m: WORD_NUMBERS[m[0].lower()], text, flags=re.I)


def problems(text: str, f: dict[str, Any]) -> list[str]:
    """Why this paragraph can't be posted (empty when it can)."""
    out = []
    t = _digits(text)
    words = len(text.split())
    if not MIN_WORDS <= words <= MAX_WORDS:
        out.append(f"it has {words} words; write 40 to 65")
    if text.count("!") > 1:
        out.append("more than one exclamation mark")
    if m := BANNED.search(t):
        out.append(f"don't use {m[0]!r}")
    prices = {f["price"], f["fair"]}
    said = f"{f['trend'] or ''} {f['caution'] or ''}"
    numbers = {float(x) for x in re.findall(r"\d+(?:\.\d+)?", f"{f['bet']} {said}")} | {float(p[1:]) for p in prices if p}
    dollars = {100, f["wins"], f["fair_wins"], f["wins"] - f["fair_wins"]} if f["wins"] else set()
    numbers |= dollars
    pairs = {(h, n) for h, n in f["pairs"] if {h, n} - {0} <= numbers}
    for x in re.findall(r"\d+(?:\.\d+)?", t):
        if float(x) not in numbers:
            out.append(f"{x} is not in the facts")
    for x in re.findall(r"(?<![\w.])[+-]\d{3,}", t):
        if x not in prices:
            out.append(f"{x} is not one of the prices")
    for p in prices - {None}:
        if p not in t:
            out.append(f"the price {p} is missing")
    for h, n in re.findall(r"\b(\d+) (?:out )?of (?:(?:his|their|the|her|its|last|past) )*(\d+)\b", t):
        if (int(h), int(n)) not in pairs:
            out.append(f"\"{h} of {n}\" is not in the facts")
    if not any(h == n for h, n in pairs) and re.search(r"\b(every (single )?(game|time|one|meeting|matchup)|all (of )?(\w+ )?\d+|never|always)\b", t, re.I):
        out.append("don't say every or all: no record in the facts is perfect")
    seen = {float(x) for x in re.findall(r"\d+(?:\.\d+)?", t)}
    for fact, (h, n) in f["must"].items():
        if not (n in seen and (h in seen or h == 0)):
            out.append(f"it must mention: {fact}")
    if f["caution"] and not any(re.search(r"only|just \d|none|hasn't|quiet|cold|slow|missed", x, re.I)
                                for x in _sentences(t) if TREND_TALK.search(x)):
        out.append("the cold run is missing")
    return list(dict.fromkeys(out + _off_message(text, t, f, dollars)))


def _off_message(text: str, t: str, f: dict[str, Any], dollars: set[int]) -> list[str]:
    """Breaks of the post's shape: the book's price, our fair price, what the gap is worth, then at most one trend."""
    out = []
    if m := MARKET_TALK.search(t):
        out.append(f"don't say {m[0]!r}: {f['fair']} is our fair price, not what anyone else offers")
    first, fair = t.find(f["price"]), t.find(f["fair"] or f["price"])
    if f["fair"]:
        if not any("our fair price" in x.lower() and f["fair"] in x for x in _sentences(t)):
            out.append(f'call {f["fair"]} "our fair price" in the same sentence')
        if first > fair:
            out.append("give the sportsbook's price before our fair price")
    for d in re.findall(r"\$(\d+)", t):
        if int(d) not in dollars:
            out.append(f"${d} is not in the facts")
    if f["wins"]:
        at = [m.start() if (m := re.search(rf"\${n}\b(?! (bet|stake|wager))", t)) else -1 for n in (f["wins"], f["fair_wins"])]
        if "$100" not in t or min(at) < 0:
            out.append(f"explain the gap on a $100 bet: it wins ${f['wins']} there and ${f['fair_wins']} at our fair price")
        elif at[0] > at[1]:
            out.append("give the sportsbook's payout before the payout at our fair price")
    trends = [x for x in _sentences(t) if TREND_TALK.search(x)]
    if len(trends) > 1:
        out.append("keep the trend to one sentence")
    if trends:
        start = t.find(trends[0])
        if start < max(first, fair, *(at if f["wins"] else [0])):
            out.append("the price and the payouts come before the trend")
        if m := REASON_TALK.search(t[start:]):
            out.append(f"the trend isn't the reason for the bet: drop {m[0]!r} there")
    return out


def _plain(text: str) -> list[str]:
    return re.findall(r"[a-z']+", text.lower().replace("\u2019", "'"))


def _sentences(text: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?])\s+", text.strip()) if x]


def repeats(text: str, recent: list[str]) -> list[str]:
    """Where the wording copies a recent post. Sentences that state a number are free to sound alike: a strong reason
    must never be dropped because it was also the reason last time."""
    out = []
    runs = lambda t: {tuple(w[i:i + 6]) for x in _sentences(t) if not re.search(r"\d", _digits(x))  # noqa: E731
                      for w in [_plain(x)] for i in range(len(w) - 5)}
    for old in recent:
        if _plain(text)[:3] == _plain(old)[:3]:
            out.append(f"it opens like a recent post (\"{' '.join(text.split()[:3])}\")")
        if _plain(text)[-4:] == _plain(old)[-4:]:
            out.append(f"it ends like a recent post (\"{_sentences(text)[-1]}\")")
        for run in sorted(runs(text) & runs(old))[:1]:
            out.append(f"it repeats \"{' '.join(run)}\" from a recent post")
    return list(dict.fromkeys(out))


def _ask(messages: list[dict[str, Any]]) -> str:
    import anthropic

    client = anthropic.Anthropic(timeout=90, max_retries=2)
    r = client.messages.create(model=config.MODELS["opus"], max_tokens=4000, system=SYSTEM, messages=messages)
    return " ".join("".join(b.text for b in r.content if b.type == "text").split())


OPENERS = ["{book} is paying {price} on {s}, and our fair price is {fair}.",
           "You can get {price} on {s} at {book}, and our fair price is {fair}.",
           "This one starts with the price: {price} on {s} at {book}, against our fair price of {fair}.",
           "There's a gap we like on {s}: {price} at {book}, when our fair price is {fair}.",
           "Look at the {price} on {s} at {book}, then look at our fair price of {fair}.",
           "We're getting {price} on {s} at {book}, and our fair price is {fair}.",
           "Today's biggest gap is {price} on {s} at {book}, compared with our fair price of {fair}.",
           "At {price}, {book} beats our fair price of {fair} on {s}."]
GAP = ["A $100 bet there wins ${wins}, when we think ${fair_wins} would be a fair payout for the risk. That extra ${gap} is why we're betting it.",
       "Bet $100 and you'd win ${wins}. We'd call ${fair_wins} fair for the risk, and the ${gap} in between is what we're after.",
       "On a $100 bet that's ${wins} in winnings, and we only need ${fair_wins} to call it fair. The extra ${gap} makes it worth a bet.",
       "That works out to ${wins} on a winning $100 bet, compared with the ${fair_wins} we'd call fair. We're betting it for that ${gap}."]
NO_GAP = "It pays a little more than we think the risk is worth, and that small gap is the whole case for betting it today."
CLOSERS = ["We'll take that price all day!", "Good number, and we're on it.", "Sign us up at that price.", "That's a gap worth betting.",
           "We like what we're being paid here.", "The price is right for us.", "Count us in at that number!",
           "That's better than we'd ask for."]


def _least_used(options: list[str], recent: list[str]) -> str:
    """The option used longest ago (or never). `recent` is oldest first."""
    def last_use(o: str) -> int:
        said = re.compile(".{1,40}?".join(re.escape(x) for x in re.split(r"\{\w+\}", o)))
        return max((i for i, t in enumerate(recent) if said.search(t)), default=-1)
    return min(options, key=last_use)


def _he(text: str, subject: str) -> str:
    """"Seider has had ..." -> "he's had ..." once the post has named the player."""
    if not text.startswith(subject + " "):
        return text
    return re.sub(r"^he (has|is) ", "he's ", "he" + text[len(subject):])


def template(f: dict[str, Any], recent: list[str] | None = None) -> str:
    """The same post without Claude, with openings and closings that rotate."""
    recent = recent or []
    use = lambda options, **kw: _least_used(options, recent).format(**kw)  # noqa: E731
    if not f["fair"]:
        return f"{f['book']} has {f['subject']} at {f['price']} today. {use(CLOSERS)}"
    parts = [use(OPENERS, s=f["subject"], book=f["book"], price=f["price"], fair=f["fair"]),
             use(GAP, wins=f["wins"], fair_wins=f["fair_wins"], gap=f["wins"] - f["fair_wins"]) if f["wins"] else NO_GAP]
    cold = _he(f["caution"], f["subject"]) if f["caution"] else None
    if f["trend"]:
        t = re.sub(r"\d+\.\d (.*) \((about \d+)\)\.$", r"\2 \1.", f["trend"])
        t = re.sub(r"\b(\d+) of the last \1 games", r"each of the last \1 games", t)
        t = re.sub(r"\b(\d+) of \1 games", r"all \1 games", t)
        t = re.sub(r"^he's ", "he's also ", _he(t, f["subject"]))
        parts.append(t[0].upper() + t[1:-1] + (f", though {cold}" if cold else "."))
    elif cold:
        parts.append(f"Worth knowing: {cold}")
    return " ".join([*(x[0].upper() + x[1:] for x in parts), use(CLOSERS)])


def write(pick: dict[str, Any], recent: list[str] | None = None) -> dict[str, Any]:
    """{text, by: "claude" or "template", facts, rejected}. `recent` holds the last posts' paragraphs, oldest first:
    they change how things are said, never which reasons are used."""
    f = facts(pick)
    recent = recent or []
    rejected: list[str] = []
    spare = None
    done = lambda text, by: {"text": text, "by": by, "facts": [f["trend"]] if f["trend"] else [], "rejected": rejected}  # noqa: E731
    if f["helps"] and f["fair"]:
        prompt = _prompt(f, recent)
        for _ in range(3):
            try:
                text = _ask([{"role": "user", "content": prompt}])
            except Exception as e:
                rejected.append(f"Claude could not be reached: {type(e).__name__}")
                log.warning("write-up call failed: %s", str(e)[:200])
                break
            wrong, stale = problems(text, f), repeats(text, recent)
            if not wrong and not stale:
                return done(text, "claude")
            if not wrong:
                spare = text          # true but familiar: still better than the ready-made paragraph
            rejected.append(f"{'; '.join(wrong + stale)} | {text}"[:600])
            log.info("write-up rejected: %s", "; ".join(wrong + stale))
            prompt += "\n\nAn earlier draft was rejected because: " + "; ".join(wrong + stale) + ". Avoid that."
    return done(spare, "claude") if spare else done(template(f, recent), "template")
