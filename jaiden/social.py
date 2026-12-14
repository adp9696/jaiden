"""Post the daily track-record picks to X, right after they are made.

Picks are priced when `tracker.generate` runs (12:30 pm ET), so posting from the same job gets the tweets out
within moments of that price. Three modes, set with JAIDEN_X_POST:

  off   (default) nothing is drafted or posted
  dry   the thread is drafted and stored for the admin page to preview; nothing is sent
  live  the thread is posted to the account whose tokens are set in the environment

Safeguards: at most one thread per ET day (recorded before the first tweet goes out, so a failure half way can't
cause a double post), only picks made today for games played today, and nothing is posted if there are none.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from jaiden import config
from jaiden.store import db

log = logging.getLogger("jaiden.social")
ET = ZoneInfo("America/New_York")
API_URL = "https://api.x.com/2/tweets"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
ME_URL = "https://api.x.com/2/users/me"
MAX_LEN = 280
LINK_LEN = 23      # X counts every link as 23 characters

BOOKS = {
    "hardrockbet": "Hard Rock", "betmgm": "BetMGM", "betrivers": "BetRivers", "draftkings": "DraftKings",
    "fanduel": "FanDuel", "williamhill_us": "Caesars", "espnbet": "ESPN BET", "fanatics": "Fanatics",
    "ballybet": "Bally Bet", "betparx": "betPARX", "fliff": "Fliff", "circa": "Circa", "pinnacle": "Pinnacle",
    "betonlineag": "BetOnline", "bovada": "Bovada", "betus": "BetUS", "unibet_us": "Unibet", "wynnbet": "WynnBET",
}
STATS = {
    "points": "pts", "rebounds": "reb", "assists": "ast", "threes": "3PM", "shots_on_goal": "SOG", "saves": "saves",
    "receptions": "rec", "passing_yards": "pass yds", "rushing_yards": "rush yds", "receiving_yards": "rec yds",
    "strikeouts": "K", "hits": "hits", "total_bases": "TB",
}
SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "v"}
PARTICLES = {"st", "st.", "de", "van", "von", "der", "den", "del", "di", "da", "la", "le"}   # "Amon-Ra St. Brown"
TWO_WORD_NICKNAMES = {"maple leafs", "red wings", "blue jackets", "golden knights", "trail blazers", "red sox",
                      "white sox", "blue jays", "timberwolves"}


# ------------------------------------------------------------------ drafting
def _num(x: Any) -> str:
    x = float(x)
    return str(int(x)) if x == int(x) else f"{x:g}"


def _price(p: int) -> str:
    return f"+{p}" if p > 0 else str(p)


def _signed(x: Any) -> str:
    x = float(x)
    return ("+" if x > 0 else "") + _num(x)


def last_name(full: str) -> str:
    """Surname for a tweet: drops Jr./III, keeps a leading particle ("Amon-Ra St. Brown" -> "St. Brown")."""
    parts = (full or "").replace(",", " ").split()
    while len(parts) > 1 and parts[-1].lower() in SUFFIXES:
        parts.pop()
    if not parts:
        return ""
    i = len(parts) - 1
    while i > 1 and parts[i - 1].lower() in PARTICLES:    # keep "Van", "De", "St." with the name, never the first name
        i -= 1
    return " ".join(parts[i:])


def nickname(team: str) -> str:
    words = (team or "").split()
    if len(words) >= 2 and " ".join(words[-2:]).lower() in TWO_WORD_NICKNAMES:
        return " ".join(words[-2:])
    return words[-1] if words else ""


def matchup(p: dict[str, Any]) -> str:
    """"OKC/LAL": away team first. Falls back to nicknames if a pick holds full team names."""
    def short(t: str) -> str:
        return t if len(t) <= 4 else nickname(t)
    return f"{short(p['away'] or '')}/{short(p['home'] or '')}"


def pick_line(p: dict[str, Any]) -> str:
    book = BOOKS.get(p["book"], (p["book"] or "").replace("_", " ").title())
    tail = f"({_price(int(p['price']))}) @ {book}"
    game = matchup(p)
    if p["kind"] == "prop":
        side = "O" if str(p["selection"]).lower().startswith("o") else "U"
        stat = STATS.get(p.get("stat") or "", (p.get("stat") or "").replace("_", " "))
        return f"{last_name(p['player'])} ({game}) {side}{_num(p['point'])} {stat} {tail}"
    if p["market"] == "h2h":
        return f"{nickname(p['selection'])} ({game}) ML {tail}"
    if p["market"] == "spreads":
        return f"{nickname(p['selection'])} ({game}) {_signed(p['point'])} {tail}"
    side = "O" if str(p["selection"]).lower().startswith("o") else "U"
    return f"{game} {side}{_num(p['point'])} {tail}"        # a total already names both teams


def track_day(now: datetime) -> int:
    """Day 1 is the day of the first pick in the ledger (ET); a day with no picks still counts."""
    first = db.list_picks(order="id", limit=1)
    if not first:
        return 1
    start = datetime.fromisoformat(first[0]["created_at"]).astimezone(ET).date()
    return max(1, (now.astimezone(ET).date() - start).days + 1)


def _pack(lines: list[str], cap: int) -> list[list[str]]:
    """Fill posts in order, then spread the lines evenly so no post is left nearly empty."""
    chunks: list[list[str]] = [[]]
    size = 0
    for ln in lines:
        add = len(ln) + (1 if chunks[-1] else 0)
        if chunks[-1] and size + add > cap:
            chunks.append([])
            size, add = 0, len(ln)
        chunks[-1].append(ln)
        size += add
    n = len(chunks)
    if n > 1:
        q, r = divmod(len(lines), n)
        even, i = [], 0
        for k in range(n):
            take = q + (1 if k < r else 0)
            even.append(lines[i:i + take])
            i += take
        if all(len("\n".join(c)) <= cap for c in even):
            return even
    return chunks


def build_thread(picks: list[dict[str, Any]], now: datetime, link: str | None = None,
                 max_len: int | None = None, day_n: int | None = None, max_picks: int | None = None) -> list[str]:
    """Turn today's picks into one post, or several if they exceed `max_len`.

    Only the `max_picks` highest-EV picks are used, listed soonest game first. Every post starts
    "Jaiden top 5 picks, Dec 12, Day 2" ("Jaiden picks" when nothing was left out). A link is only added if configured."""
    max_len = config.X_MAX_LEN if max_len is None else max_len
    cap_picks = config.X_MAX_PICKS if max_picks is None else max_picks
    trimmed = bool(cap_picks) and len(picks) > cap_picks
    if trimmed:
        picks = sorted(picks, key=lambda p: (-(p.get("ev_pct") or 0), -(p.get("model_ev_pct") or 0), p["id"]))[:cap_picks]
    picks = sorted(picks, key=lambda p: (p["commence_time"], p["id"]))
    lines = [pick_line(p) for p in picks]
    et = now.astimezone(ET)
    label = f"Jaiden top {cap_picks} picks" if trimmed else "Jaiden picks"
    head = f"{label}, {et.strftime('%b')} {et.day}, Day {track_day(now) if day_n is None else day_n}"
    link = config.X_LINK if link is None else link
    footer_cost = (len("Full ledger: ") + LINK_LEN + 2) if link else 0
    cap = max_len - len(head + " (10/10)") - 2 - footer_cost
    chunks = _pack(lines, cap)
    n = len(chunks)
    posts = []
    for i, ch in enumerate(chunks, 1):
        title = head if n == 1 else f"{head} ({i}/{n})"
        body = title + "\n\n" + "\n".join(ch)
        if link and i == n:
            body += f"\n\nFull ledger: {link}"
        posts.append(body)
    return posts


def todays_picks(now: datetime) -> list[dict[str, Any]]:
    """Pending picks made today (ET) for games that start later today (ET)."""
    today = now.astimezone(ET).date()
    out = []
    for p in db.list_picks("result='pending'", order="commence_time"):
        made = datetime.fromisoformat(p["created_at"]).astimezone(ET).date()
        start = datetime.fromisoformat(p["commence_time"])
        if made == today and start.astimezone(ET).date() == today and start > now:
            out.append(p)
    return out


# ------------------------------------------------------------------ posting
# X apps made after Dec 1, 2026 use OAuth 2.0 user tokens: an access token that lasts about two hours and a
# single-use refresh token. Each refresh returns a new refresh token, so the latest pair is kept in the database;
# the values in the environment only seed it (and reset it if you generate new tokens in the console).
TOKEN_KEY = "x:tokens"
TOKEN_TTL = 400 * 86400
REFRESH_MARGIN = 600           # refresh when fewer than 10 minutes of life are left


def _configured() -> bool:
    return all((config.X_CLIENT_ID, config.X_ACCESS_TOKEN, config.X_REFRESH_TOKEN))


def _seed(refresh: str) -> str:
    return hashlib.sha256(refresh.encode()).hexdigest()[:12]


def _refresh(state: dict[str, Any]) -> dict[str, Any]:
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if config.X_CLIENT_SECRET:     # an app with a client secret is a confidential client
        basic = base64.b64encode(f"{config.X_CLIENT_ID}:{config.X_CLIENT_SECRET}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
    r = httpx.post(TOKEN_URL, headers=headers, timeout=20, data={
        "grant_type": "refresh_token", "refresh_token": state["refresh"], "client_id": config.X_CLIENT_ID})
    if r.status_code >= 300:
        raise RuntimeError("X refused the refresh token: generate a new access token in the developer console and "
                           f"update X_ACCESS_TOKEN and X_REFRESH_TOKEN ({r.status_code}: {r.text[:160]})")
    d = r.json()
    new = {"seed": state["seed"], "access": d["access_token"], "refresh": d.get("refresh_token") or state["refresh"],
           "expires_at": time.time() + int(d.get("expires_in", 7200))}
    db.cache_set(TOKEN_KEY, new, TOKEN_TTL)      # saved before use: the old refresh token is spent
    return new


def _access_token() -> str:
    if not _configured():
        raise RuntimeError("X tokens are not set")
    seed = _seed(config.X_REFRESH_TOKEN)
    state = db.cache_get(TOKEN_KEY)
    if not state or state.get("seed") != seed:       # first run, or new tokens were put in the environment
        state = {"seed": seed, "access": config.X_ACCESS_TOKEN, "refresh": config.X_REFRESH_TOKEN, "expires_at": 0}
    if state["expires_at"] - time.time() < REFRESH_MARGIN:
        state = _refresh(state)
    return state["access"]


def send_post(text: str, reply_to: str | None = None) -> str:
    body: dict[str, Any] = {"text": text}
    if reply_to:
        body["reply"] = {"in_reply_to_tweet_id": reply_to}
    r = httpx.post(API_URL, json=body, timeout=20, headers={"Authorization": f"Bearer {_access_token()}"})
    if r.status_code >= 300:
        raise RuntimeError(f"X returned {r.status_code}: {r.text[:200]}")
    return str(r.json()["data"]["id"])


def check() -> dict[str, Any]:
    """Prove the tokens work (refreshing them if needed) by asking X who we are. Posts nothing."""
    try:
        r = httpx.get(ME_URL, timeout=20, headers={"Authorization": f"Bearer {_access_token()}"})
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}
    if r.status_code >= 300:
        return {"ok": False, "error": f"X returned {r.status_code}: {r.text[:200]}"}
    return {"ok": True, "account": "@" + str(r.json().get("data", {}).get("username", "?"))}


def post_daily(now: datetime | None = None, force: bool = False) -> dict[str, Any]:
    """Draft today's thread and, in live mode, post it. Safe to call more than once a day."""
    mode = config.X_POST_MODE
    if mode == "off":
        return {"skipped": "posting is off (set JAIDEN_X_POST to dry or live)"}
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(ET).date().isoformat()
    key = f"x:thread:{day}"
    if mode == "live" and not force and db.cache_get(key):
        return {"skipped": "today's thread was already posted"}
    picks = todays_picks(now)
    if not picks:
        return {"skipped": "no picks for today's games"}
    posts = build_thread(picks, now)
    preview = {"day": day, "mode": mode, "posts": posts, "drafted_at": now.isoformat(timespec="seconds")}
    db.cache_set("x:last_draft", preview, 30 * 86400)
    if mode != "live":
        return {"drafted": len(posts), "mode": "dry", "posts": posts}
    if not _configured():
        return {"error": "JAIDEN_X_POST is live but X_CLIENT_ID, X_ACCESS_TOKEN and X_REFRESH_TOKEN are not all set",
                "posts": posts}
    state: dict[str, Any] = {"day": day, "total": len(posts), "ids": [], "started_at": now.isoformat(timespec="seconds")}
    db.cache_set(key, state, 5 * 86400)       # record first: a crash half way must not lead to a double post
    reply_to = None
    try:
        try:
            reply_to = send_post(posts[0], None)
        except RuntimeError as e:
            # X may refuse a long post (account without long-post access): retry once as 280-character posts
            if "X returned 4" not in str(e) or max(len(t) for t in posts) <= MAX_LEN:
                raise
            log.warning("long post refused (%s); splitting into %d-character posts", str(e)[:120], MAX_LEN)
            posts = build_thread(picks, now, max_len=MAX_LEN)
            state["total"] = len(posts)
            reply_to = send_post(posts[0], None)
        state["ids"].append(reply_to)
        db.cache_set(key, state, 5 * 86400)
        for text in posts[1:]:
            time.sleep(1)
            reply_to = send_post(text, reply_to)
            state["ids"].append(reply_to)
            db.cache_set(key, state, 5 * 86400)
    except Exception as e:
        state["error"] = str(e)[:300]
        db.cache_set(key, state, 5 * 86400)
        log.error("posting to X failed after %d of %d posts: %s", len(state["ids"]), len(posts), e)
        return {"error": state["error"], "posted": len(state["ids"]), "total": len(posts)}
    log.info("posted %d tweets for %s", len(posts), day)
    return {"posted": len(posts), "ids": state["ids"]}


def status() -> dict[str, Any]:
    day = datetime.now(timezone.utc).astimezone(ET).date().isoformat()
    return {"mode": config.X_POST_MODE, "keys_set": _configured(), "today": db.cache_get(f"x:thread:{day}"),
            "last_draft": db.cache_get("x:last_draft")}
