"""Post the daily track-record picks to X, right after they are made.

Picks are priced when `tracker.generate` runs (12:30 pm ET), so posting from the same job gets the tweets out
within moments of that price. Three modes, set with JAIDEN_X_POST:

  off   (default) nothing is drafted or posted
  dry   the thread is drafted and stored for the admin page to preview; nothing is sent
  live  the thread is posted to the account whose keys are set in the environment

Safeguards: at most one thread per ET day (recorded before the first tweet goes out, so a failure half way can't
cause a double post), only picks made today for games played today, and nothing is posted if there are none.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from jaiden import config
from jaiden.store import db

log = logging.getLogger("jaiden.social")
ET = ZoneInfo("America/New_York")
API_URL = "https://api.x.com/2/tweets"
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
    parts = (full or "").replace(",", " ").split()
    while len(parts) > 1 and parts[-1].lower() in SUFFIXES:
        parts.pop()
    return parts[-1] if parts else ""


def nickname(team: str) -> str:
    words = (team or "").split()
    if len(words) >= 2 and " ".join(words[-2:]).lower() in TWO_WORD_NICKNAMES:
        return " ".join(words[-2:])
    return words[-1] if words else ""


def pick_line(p: dict[str, Any]) -> str:
    book = BOOKS.get(p["book"], (p["book"] or "").replace("_", " ").title())
    tail = f"({_price(int(p['price']))}) @ {book}"
    if p["kind"] == "prop":
        side = "O" if str(p["selection"]).lower().startswith("o") else "U"
        stat = STATS.get(p.get("stat") or "", (p.get("stat") or "").replace("_", " "))
        return f"{last_name(p['player'])} {side}{_num(p['point'])} {stat} {tail}"
    if p["market"] == "h2h":
        return f"{nickname(p['selection'])} ML {tail}"
    if p["market"] == "spreads":
        return f"{nickname(p['selection'])} {_signed(p['point'])} {tail}"
    side = "O" if str(p["selection"]).lower().startswith("o") else "U"
    return f"{nickname(p['away'])}/{nickname(p['home'])} {side}{_num(p['point'])} {tail}"


def build_thread(picks: list[dict[str, Any]], now: datetime, link: str | None = None) -> list[str]:
    """Turn today's picks (soonest game first) into posts of at most 280 characters each."""
    picks = sorted(picks, key=lambda p: (p["commence_time"], p["id"]))
    lines = [pick_line(p) for p in picks]
    et = now.astimezone(ET)
    day = f"{et.strftime('%b')} {et.day}"       # "Dec 12" (strftime's %-d is not portable)
    link = config.X_LINK if link is None else link
    footer = (f"Full ledger: {link}\n\n" if link else "") + "Research, not advice. 21+."
    footer_len = (len(f"Full ledger: ") + LINK_LEN + 2 if link else 0) + len("Research, not advice. 21+.")
    reserve = len(f"Jaiden picks, {day} (10/10)\n\n")    # worst-case header
    chunks: list[list[str]] = [[]]
    size = 0
    for ln in lines:
        add = len(ln) + (1 if chunks[-1] else 0)
        if chunks[-1] and size + add > MAX_LEN - reserve:
            chunks.append([])
            size, add = 0, len(ln)
        chunks[-1].append(ln)
        size += add
    last_body = sum(len(x) + 1 for x in chunks[-1])
    if last_body + reserve + 2 + footer_len > MAX_LEN:
        chunks.append([])                                   # the footer gets a post of its own
    n = len(chunks)
    posts = []
    for i, ch in enumerate(chunks, 1):
        head = f"Jaiden picks, {day} ({i}/{n})" if i == 1 else f"({i}/{n})"
        body = head + ("\n\n" + "\n".join(ch) if ch else "")
        if i == n:
            body += "\n\n" + footer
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
def _enc(s: str) -> str:
    return quote(str(s), safe="~")


def oauth_header(method: str, url: str, creds: dict[str, str], nonce: str | None = None, ts: str | None = None) -> str:
    """OAuth 1.0a user-context header. A JSON body is not part of the signature."""
    params = {
        "oauth_consumer_key": creds["api_key"], "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1", "oauth_timestamp": ts or str(int(time.time())),
        "oauth_token": creds["access_token"], "oauth_version": "1.0",
    }
    base = "&".join([method.upper(), _enc(url), _enc("&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(params.items())))])
    key = f"{_enc(creds['api_secret'])}&{_enc(creds['access_secret'])}"
    params["oauth_signature"] = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{_enc(k)}="{_enc(v)}"' for k, v in sorted(params.items()))


def _creds() -> dict[str, str] | None:
    c = {"api_key": config.X_API_KEY, "api_secret": config.X_API_SECRET,
         "access_token": config.X_ACCESS_TOKEN, "access_secret": config.X_ACCESS_SECRET}
    return c if all(c.values()) else None


def send_post(text: str, reply_to: str | None = None) -> str:
    creds = _creds()
    if not creds:
        raise RuntimeError("X keys are not set")
    body: dict[str, Any] = {"text": text}
    if reply_to:
        body["reply"] = {"in_reply_to_tweet_id": reply_to}
    r = httpx.post(API_URL, json=body, timeout=20, headers={"Authorization": oauth_header("POST", API_URL, creds)})
    if r.status_code >= 300:
        raise RuntimeError(f"X returned {r.status_code}: {r.text[:200]}")
    return str(r.json()["data"]["id"])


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
    if not _creds():
        return {"error": "JAIDEN_X_POST is live but the four X keys are not all set", "posts": posts}
    state: dict[str, Any] = {"day": day, "total": len(posts), "ids": [], "started_at": now.isoformat(timespec="seconds")}
    db.cache_set(key, state, 5 * 86400)       # record first: a crash half way must not lead to a double post
    reply_to = None
    try:
        for text in posts:
            reply_to = send_post(text, reply_to)
            state["ids"].append(reply_to)
            db.cache_set(key, state, 5 * 86400)
            time.sleep(1)
    except Exception as e:
        state["error"] = str(e)[:300]
        db.cache_set(key, state, 5 * 86400)
        log.error("posting to X failed after %d of %d posts: %s", len(state["ids"]), len(posts), e)
        return {"error": state["error"], "posted": len(state["ids"]), "total": len(posts)}
    log.info("posted %d tweets for %s", len(posts), day)
    return {"posted": len(posts), "ids": state["ids"]}


def status() -> dict[str, Any]:
    day = datetime.now(timezone.utc).astimezone(ET).date().isoformat()
    return {"mode": config.X_POST_MODE, "keys_set": _creds() is not None, "today": db.cache_get(f"x:thread:{day}"),
            "last_draft": db.cache_get("x:last_draft")}
