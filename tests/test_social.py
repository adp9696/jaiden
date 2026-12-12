"""Daily X thread: drafting, limits, once-a-day safety and the OAuth signature."""
from datetime import datetime, timedelta, timezone

import pytest

from jaiden import config, social
from jaiden.store import db

NOW = datetime(2026, 12, 12, 17, 30, tzinfo=timezone.utc)   # 12:30 pm ET


def _tokens(monkeypatch, value="seed"):
    for k, v in (("X_CLIENT_ID", "cid"), ("X_CLIENT_SECRET", "csecret"), ("X_ACCESS_TOKEN", "access0"),
                 ("X_REFRESH_TOKEN", "refresh0")):
        monkeypatch.setattr(config, k, v if value else "")


class FakeResp:
    def __init__(self, code=200, body=None):
        self.status_code, self._body, self.text = code, body or {}, str(body)

    def json(self):
        return self._body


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
    _tokens(monkeypatch)
    assert social.post_daily(NOW)["posted"] == 1 and len(sent) == 1
    assert "skipped" in social.post_daily(NOW) and len(sent) == 1           # second run does nothing
    assert social.post_daily(NOW, force=True)["posted"] == 1 and len(sent) == 2


def test_failure_half_way_never_posts_twice(ledger, monkeypatch):
    for i in range(14):
        ledger(f"p{i}", "2026-12-13T00:10:00+00:00", player=f"Longname Playerone{i}")
    monkeypatch.setattr(social.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "X_POST_MODE", "live")
    _tokens(monkeypatch)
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
    _tokens(monkeypatch, "")
    assert "not all set" in social.post_daily(NOW)["error"]


def test_refresh_rotates_and_saves_the_new_refresh_token(ledger, monkeypatch):
    _tokens(monkeypatch)
    seen = []

    def fake_post(url, **kw):
        seen.append((url, kw))
        if url == social.TOKEN_URL:
            n = sum(1 for u, _ in seen if u == social.TOKEN_URL)
            return FakeResp(200, {"access_token": f"access{n}", "refresh_token": f"refresh{n}", "expires_in": 7200})
        return FakeResp(200, {"data": {"id": "t1"}})
    monkeypatch.setattr(social.httpx, "post", fake_post)
    assert social.send_post("hello") == "t1"
    url, kw = seen[0]
    assert url == social.TOKEN_URL and kw["data"] == {"grant_type": "refresh_token", "refresh_token": "refresh0", "client_id": "cid"}
    import base64
    assert kw["headers"]["Authorization"] == "Basic " + base64.b64encode(b"cid:csecret").decode()
    assert seen[1][1]["headers"]["Authorization"] == "Bearer access1"        # the post used the refreshed token
    assert db.cache_get(social.TOKEN_KEY)["refresh"] == "refresh1"           # rotated token saved
    social.send_post("again")                                                # still fresh: no second refresh
    assert sum(1 for u, _ in seen if u == social.TOKEN_URL) == 1
    # new tokens generated in the console replace the saved ones
    monkeypatch.setattr(config, "X_REFRESH_TOKEN", "brand-new")
    social.send_post("third")
    assert [kw["data"]["refresh_token"] for u, kw in seen if u == social.TOKEN_URL] == ["refresh0", "brand-new"]


def test_refused_refresh_posts_nothing_and_says_what_to_do(ledger, monkeypatch):
    _tokens(monkeypatch)
    ledger("a", "2026-12-13T00:10:00+00:00")
    monkeypatch.setattr(config, "X_POST_MODE", "live")
    monkeypatch.setattr(social.httpx, "post", lambda url, **kw: FakeResp(400, {"error": "invalid_grant"}))
    r = social.post_daily(NOW)
    assert r["posted"] == 0 and "generate a new access token" in r["error"]


def test_check_reports_the_account_without_posting(ledger, monkeypatch):
    _tokens(monkeypatch)
    posts = []
    monkeypatch.setattr(social.httpx, "post", lambda url, **kw: posts.append(url) or FakeResp(
        200, {"access_token": "a1", "refresh_token": "r1", "expires_in": 7200}))
    monkeypatch.setattr(social.httpx, "get", lambda url, **kw: FakeResp(200, {"data": {"username": "JaidenBets"}}))
    assert social.check() == {"ok": True, "account": "@JaidenBets"}
    assert posts == [social.TOKEN_URL]                                       # only a token refresh, never a tweet
    _tokens(monkeypatch, "")
    assert social.check()["ok"] is False
