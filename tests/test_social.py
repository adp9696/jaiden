"""Daily X thread: drafting, limits, once-a-day safety and the OAuth signature."""
from datetime import datetime, timedelta, timezone

import pytest

from jaiden import config, social
from jaiden.store import db

@pytest.fixture(autouse=True)
def list_style(monkeypatch):
    monkeypatch.setattr(config, "X_STYLE", "list")      # the write-up style is covered in test_writeup.py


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
    row = dict(id=i, kind=kind, sport="nhl", event="EDM @ OTT", home="OTT",
               away="EDM", ev_pct=3.0, commence_time=start, market="player_points", player="Thomas Chabot",
               stat="points", selection="Over", point=0.5, book="betmgm", price=155)
    row.update(kw)
    return row


def test_pick_lines_have_the_matchup_after_the_name():
    assert social.pick_line(_pick(1)) == "Chabot (EDM/OTT) O0.5 pts (+155) @ BetMGM"
    assert social.pick_line(_pick(2, stat="shots_on_goal", selection="Under", point=1.5, book="hardrockbet", price=105,
                                  player="Casey Mittelstadt")) == "Mittelstadt (EDM/OTT) U1.5 SOG (+105) @ Hard Rock"
    assert social.pick_line(_pick(3, player="Jaylen Brown Jr.", stat="rebounds", point=3.5, price=-124, book="betrivers",
                                  away="OKC", home="LAL")) == "Brown (OKC/LAL) O3.5 reb (-124) @ BetRivers"
    g = dict(kind="game", market="h2h", player=None, stat=None, selection="BOS", point=None, price=150,
             book="williamhill_us", away="NJ", home="BOS")
    assert social.pick_line(_pick(4, **g)) == "BOS (NJ/BOS) ML (+150) @ Caesars"
    assert social.pick_line(_pick(5, **{**g, "market": "spreads", "selection": "TOR", "point": -1.5,
                                        "price": -120})) == "TOR (NJ/BOS) -1.5 (-120) @ Caesars"
    assert social.pick_line(_pick(6, **{**g, "market": "totals", "selection": "Under", "point": 6, "price": -110})) \
        == "NJ/BOS U6 (-110) @ Caesars"                            # a total already names both teams
    # full team names (should not happen) fall back to nicknames
    assert social.matchup(_pick(7, away="New Jersey Devils", home="Boston Bruins")) == "Devils/Bruins"


def test_last_names_keep_particles_and_drop_suffixes():
    ln = social.last_name
    assert ln("Amon-Ra St. Brown") == "St. Brown"
    assert ln("Jaylen Brown") == "Brown" and ln("Jaren Jackson Jr.") == "Jackson"
    assert ln("Karl-Anthony Towns") == "Towns" and ln("Shai Gilgeous-Alexander") == "Gilgeous-Alexander"
    assert ln("Jarrett Van Der Berg") == "Van Der Berg" and ln("Cooper De Jong III") == "De Jong"
    assert ln("Madonna") == "Madonna" and ln("") == ""


def test_only_the_top_five_by_ev_are_posted_soonest_first():
    picks = [_pick(i, start=f"2026-12-13T0{i % 5}:10:00+00:00", player=f"Player Number{i}", ev_pct=float(i)) for i in range(1, 11)]
    posts = social.build_thread(picks, NOW, link="", day_n=3, max_picks=5)
    assert len(posts) == 1 and posts[0].startswith("Jaiden top 5 picks, Dec 12, Day 3\n\n")
    lines = posts[0].removesuffix("\n\n21+").split("\n")[2:]
    assert len(lines) == 5
    kept = sorted(int(x.split("Number")[1].split()[0]) for x in lines)
    assert kept == [6, 7, 8, 9, 10]                                              # the five highest EV
    starts = [int(x.split("Number")[1].split()[0]) % 5 for x in lines]
    assert starts == sorted(starts)                                              # then soonest game first


def test_five_or_fewer_picks_are_all_posted_and_the_header_is_not_top_five():
    picks = [_pick(i, ev_pct=float(i)) for i in range(1, 6)]
    head = social.build_thread(picks, NOW, link="", day_n=1, max_picks=5)[0].split("\n")[0]
    assert head == "Jaiden picks, Dec 12, Day 1"
    assert len(social.build_thread(picks, NOW, link="", day_n=1, max_picks=5)[0].split("\n")) == 9   # title, blank, 5 picks, blank, 21+


def test_ev_ties_fall_back_to_the_model_edge():
    picks = [_pick(i, ev_pct=2.0, model_ev_pct=float(i)) for i in range(1, 5)]
    body = social.build_thread(picks, NOW, link="", day_n=1, max_picks=2)[0]
    assert body.count("(EDM/OTT)") == 2 and body.startswith("Jaiden top 2 picks")


def test_thread_is_one_post_with_day_header_and_no_footer():
    picks = [_pick(i, start=f"2026-12-13T0{i % 5}:10:00+00:00", player=f"Player Number{i}") for i in range(1, 14)]
    posts = social.build_thread(picks, NOW, link="", day_n=2, max_picks=0)
    assert len(posts) == 1
    assert posts[0].startswith("Jaiden picks, Dec 12, Day 2\n\n") and "(1/" not in posts[0]
    assert "Research, not advice" not in posts[0] and "http" not in posts[0] and "Full ledger" not in posts[0]
    lines = posts[0].removesuffix("\n\n21+").split("\n")[2:]
    assert len(lines) == 13 and all(f"Number{i} " in "\n".join(lines) for i in range(1, 14))
    assert posts[0].index("Number5 ") < posts[0].index("Number1 ")            # 00:10 start before 01:10


def test_long_day_splits_evenly_and_every_post_keeps_the_header():
    picks = [_pick(i, player=f"Player Number{i}") for i in range(1, 14)]
    posts = social.build_thread(picks, NOW, link="", max_len=280, day_n=3, max_picks=0)
    assert len(posts) > 1 and all(len(p) <= 280 for p in posts)
    n = len(posts)
    assert all(p.startswith(f"Jaiden picks, Dec 12, Day 3 ({i}/{n})") for i, p in enumerate(posts, 1))
    assert posts[-1].endswith("\n\n21+") and not any("21+" in p for p in posts[:-1])
    counts = [len(p.removesuffix("\n\n21+").split("\n")) - 2 for p in posts]
    assert max(counts) - min(counts) <= 1 and sum(counts) == 13


def test_a_link_is_only_added_when_configured():
    assert "Full ledger: https://x.example/t" in social.build_thread([_pick(1)], NOW, link="https://x.example/t", day_n=1)[-1]
    assert "http" not in social.build_thread([_pick(1)], NOW, link="", day_n=1)[0]
    assert social.build_thread([_pick(1)], NOW, link="https://x.example/t", day_n=1)[-1].endswith("\n\n21+")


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
    monkeypatch.setattr(config, "X_MAX_LEN", 280)     # a free account, so the day is split into several posts
    monkeypatch.setattr(config, "X_MAX_PICKS", 0)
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


def test_day_number_counts_calendar_days_from_the_first_pick(ledger):
    ledger("first", "2026-12-12T01:00:00+00:00", made=NOW - timedelta(days=1))          # made Dec 11
    assert social.track_day(NOW) == 2                                                    # Dec 12 is Day 2
    assert social.track_day(NOW + timedelta(days=1)) == 3
    assert social.track_day(NOW + timedelta(days=5)) == 7                                # a skipped day still counts


def test_games_after_midnight_et_are_not_todays(ledger):
    ledger("late", "2026-12-13T05:10:00+00:00")        # 12:10 am ET on Dec 13: tomorrow's game
    ledger("tonight", "2026-12-13T04:30:00+00:00")     # 11:30 pm ET on Dec 12: still today
    assert [p["pick_key"] for p in social.todays_picks(NOW)] == ["tonight"]


def test_a_refused_long_post_falls_back_to_short_posts_once(ledger, monkeypatch):
    for i in range(14):
        ledger(f"p{i}", "2026-12-13T00:10:00+00:00", player=f"Longname Playerone{i}")
    monkeypatch.setattr(social.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "X_POST_MODE", "live")
    monkeypatch.setattr(config, "X_MAX_PICKS", 0)
    _tokens(monkeypatch)
    sent = []

    def fake(text, reply_to=None):
        sent.append(text)
        if len(text) > 280:
            raise RuntimeError("X returned 403: tweet too long")
        return f"id{len(sent)}"
    monkeypatch.setattr(social, "send_post", fake)
    r = social.post_daily(NOW)
    assert r["posted"] >= 2 and len(sent[0]) > 280 and all(len(t) <= 280 for t in sent[1:])
    assert "skipped" in social.post_daily(NOW)
