"""Daily X thread: drafting, limits, once-a-day safety and the OAuth signature."""
from datetime import datetime, timedelta, timezone

import pytest

from jaiden import config, social
from jaiden.store import db

NOW = datetime(2026, 12, 12, 17, 30, tzinfo=timezone.utc)   # 12:30 pm ET


def _pick(i, kind="prop", start="2026-12-13T00:10:00+00:00", **kw):
    row = dict(id=i, kind=kind, sport="nhl", event="Edmonton Oilers @ Ottawa Senators", home="Ottawa Senators",
               away="Edmonton Oilers", commence_time=start, market="player_points", player="Thomas Chabot",
               stat="points", selection="Over", point=0.5, book="betmgm", price=155)
    row.update(kw)
    return row


def test_pick_lines_use_the_tweet_style():
    assert social.pick_line(_pick(1)) == "Chabot O0.5 points".replace("points", "pts") + " (+155) @ BetMGM"
    assert social.pick_line(_pick(2, stat="shots_on_goal", selection="Under", point=1.5, book="hardrockbet", price=105,
                                  player="Casey Mittelstadt")) == "Mittelstadt U1.5 SOG (+105) @ Hard Rock"
    assert social.pick_line(_pick(3, player="Jaylen Brown Jr.", stat="rebounds", point=3.5, price=-124, book="betrivers")) \
        == "Brown O3.5 reb (-124) @ BetRivers"
    g = dict(kind="game", market="h2h", player=None, stat=None, selection="Boston Bruins", point=None, price=150,
             book="williamhill_us")
    assert social.pick_line(_pick(4, **g)) == "Bruins ML (+150) @ Caesars"
    assert social.pick_line(_pick(5, **{**g, "market": "spreads", "selection": "Toronto Maple Leafs", "point": -1.5,
                                        "price": -120})) == "Maple Leafs -1.5 (-120) @ Caesars"
    assert social.pick_line(_pick(6, **{**g, "market": "totals", "selection": "Under", "point": 6, "price": -110,
                                        "away": "New Jersey Devils", "home": "Boston Bruins"})) \
        == "Devils/Bruins U6 (-110) @ Caesars"


def test_thread_is_ordered_chunked_and_within_280():
    picks = [_pick(i, start=f"2026-12-13T0{i % 5}:10:00+00:00", player=f"Player Number{i}") for i in range(1, 14)]
    posts = social.build_thread(picks, NOW, link="https://x.example/track-record")
    assert all(len(p) <= 280 for p in posts), [len(p) for p in posts]
    assert posts[0].startswith("Jaiden picks, Dec 12 (1/") and f"/{len(posts)})" in posts[0]
    assert posts[-1].endswith("Research, not advice. 21+.") and "Full ledger: https://x.example/track-record" in posts[-1]
    body = "\n".join(posts)
    assert sum(1 for p in picks if f"Number{p['id']} " in body) == 13          # every pick appears once
    assert body.index("Number5 ") < body.index("Number1 ")                       # starts 00:10, before Number1's 01:10


def test_thread_without_link_and_single_post():
    posts = social.build_thread([_pick(1)], NOW, link="")
    assert len(posts) == 1 and "Full ledger" not in posts[0] and posts[0].endswith("21+.")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db.init() if hasattr(db, "init") else None
    from jaiden.store.db import PICK_FIXED

    def add(key, start, made=NOW, **kw):
        row = {k: None for k in PICK_FIXED}
        row.update(pick_key=key, sport="nhl", kind="prop", event_id=key, event="A @ B", home="B", away="A",
                   commence_time=start, market="player_points", player="Some Player", stat="points",
                   selection="Over", point=0.5, book="betmgm", price=120, created_at=made.isoformat(timespec="seconds"))
        row.update(kw)
        return db.add_pick(row)
    return add


def test_only_todays_new_picks_for_todays_games(ledger):
    ledger("today-night", "2026-12-13T00:10:00+00:00")          # 7:10 pm ET today
    ledger("tomorrow", "2026-12-13T18:00:00+00:00")             # 1 pm ET tomorrow
    ledger("started", "2026-12-12T16:00:00+00:00")              # already under way
    ledger("old-pick", "2026-12-13T01:00:00+00:00", made=NOW - timedelta(days=1))   # priced yesterday
    assert [p["pick_key"] for p in social.todays_picks(NOW)] == ["today-night"]


def test_modes_and_once_a_day(ledger, monkeypatch):
    ledger("a", "2026-12-13T00:10:00+00:00")
    ledger("b", "2026-12-13T01:40:00+00:00")
    sent = []
    monkeypatch.setattr(social.time, "sleep", lambda s: None)
    monkeypatch.setattr(social, "send_post", lambda text, reply_to=None: sent.append((text, reply_to)) or f"id{len(sent)}")
    monkeypatch.setattr(config, "X_POST_MODE", "off")
    assert "skipped" in social.post_daily(NOW) and not sent
    monkeypatch.setattr(config, "X_POST_MODE", "dry")
    r = social.post_daily(NOW)
    assert r["mode"] == "dry" and r["drafted"] == 1 and not sent
    monkeypatch.setattr(config, "X_POST_MODE", "live")
    monkeypatch.setattr(config, "X_API_KEY", "k"); monkeypatch.setattr(config, "X_API_SECRET", "s")
    monkeypatch.setattr(config, "X_ACCESS_TOKEN", "t"); monkeypatch.setattr(config, "X_ACCESS_SECRET", "ts")
    assert social.post_daily(NOW)["posted"] == 1 and len(sent) == 1
    assert "skipped" in social.post_daily(NOW) and len(sent) == 1           # second run does nothing
    assert social.post_daily(NOW, force=True)["posted"] == 1 and len(sent) == 2


def test_failure_half_way_never_posts_twice(ledger, monkeypatch):
    for i in range(14):
        ledger(f"p{i}", "2026-12-13T00:10:00+00:00", player=f"Longname Playerone{i}")
    monkeypatch.setattr(social.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "X_POST_MODE", "live")
    for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.setattr(config, k, "x")
    calls = []

    def flaky(text, reply_to=None):
        calls.append(reply_to)
        if len(calls) == 2:
            raise RuntimeError("X returned 503")
        return f"id{len(calls)}"
    monkeypatch.setattr(social, "send_post", flaky)
    r = social.post_daily(NOW)
    assert r["error"] and r["posted"] == 1
    assert calls == [None, "id1"]                                           # the second post replied to the first
    assert "skipped" in social.post_daily(NOW)                              # no automatic retry, so no duplicates


def test_live_without_keys_posts_nothing(ledger, monkeypatch):
    ledger("a", "2026-12-13T00:10:00+00:00")
    monkeypatch.setattr(config, "X_POST_MODE", "live")
    for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"):
        monkeypatch.setattr(config, k, "")
    assert "keys" in social.post_daily(NOW)["error"]


def test_oauth_signature_matches_a_reference_implementation():
    oauthlib = pytest.importorskip("oauthlib.oauth1")
    creds = {"api_key": "ck", "api_secret": "cs", "access_token": "at", "access_secret": "as"}
    mine = social.oauth_header("POST", social.API_URL, creds, nonce="abc123", ts="1700000000")
    c = oauthlib.Client("ck", client_secret="cs", resource_owner_key="at", resource_owner_secret="as",
                        nonce="abc123", timestamp="1700000000", signature_type=oauthlib.SIGNATURE_TYPE_AUTH_HEADER)
    _, headers, _ = c.sign(social.API_URL, http_method="POST")
    theirs = dict(p.strip().split("=", 1) for p in headers["Authorization"][6:].split(","))
    sig = dict(p.strip().split("=", 1) for p in mine[6:].split(","))["oauth_signature"]
    assert sig == theirs["oauth_signature"]
