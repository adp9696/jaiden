"""How the fair ("true") price is built: a blend for props, Pinnacle for game lines, and no book judging itself."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from jaiden import config, tracker
from jaiden.analytics import market
from jaiden.data import cache, odds_api
from jaiden.store import db
from jaiden.web import app as web

NOW = datetime(2026, 1, 10, 17, 0, tzinfo=timezone.utc)
START = (NOW + timedelta(hours=5)).isoformat()
K = "player_shots_on_goal"


def prop(over, under, name="Tim Stutzle", pt=2.5):
    return {K: [{"name": "Over", "price": over, "point": pt, "description": name},
                {"name": "Under", "price": under, "point": pt, "description": name}]}


def ml(home, away):
    return {"h2h": [{"name": "BOS", "price": home, "point": None, "description": None},
                    {"name": "NYK", "price": away, "point": None, "description": None}]}


def ev(books, sport="nhl"):
    return {"id": "e1", "sport": sport, "home": "BOS", "away": "NYK", "commence_time": START, "books": books}


def at(edges, book):
    return [e for e in edges if e["book"] == book]


def test_props_use_the_weighted_average():
    pair = market.board(ev({"fanduel": prop(-150, 120), "betonlineag": prop(100, -120), "pinnacle": prop(-110, -110),
                            "hardrockbet": prop(300, -500)}), K)[0]
    nv = {b: p["Over|2.5"] for b, p in pair["novig"].items()}
    f = market.fair_for(pair, "Over|2.5", K)
    assert f["prob"] == pytest.approx((3 * nv["fanduel"] + 2 * nv["pinnacle"] + nv["betonlineag"]) / 6)
    assert f["source"] == "blend: fanduel+pinnacle+betonlineag"      # Hard Rock can be bet but doesn't vote
    assert f["prob"] + market.fair_for(pair, "Under|2.5", K)["prob"] == pytest.approx(1)


def test_one_reference_book_is_not_enough_for_a_prop():
    soft = {b: prop(-110, -110) for b in ("betmgm", "betrivers", "espnbet")}
    assert market.edges(ev({"betonlineag": prop(-150, 120), "hardrockbet": prop(120, -150), **soft}), K) == []
    # two light voters are not enough weight either
    assert market.edges(ev({"betonlineag": prop(-150, 120), "circasports": prop(-150, 120), "hardrockbet": prop(120, -150)}), K) == []
    assert at(market.edges(ev({"fanduel": prop(-150, 120), "pinnacle": prop(-150, 120), "hardrockbet": prop(120, -150)}), K), "hardrockbet")


def test_a_book_never_votes_on_its_own_price():
    e = at(market.edges(ev({"fanduel": prop(120, -150), "novig": prop(-120, 110), "pinnacle": prop(-125, 105)}), K), "fanduel")[0]
    assert e["fair_source"] == "blend: novig+pinnacle" and "fanduel" not in e["refs"]
    # FanDuel plus one other book: FanDuel's own price can't be judged
    assert at(market.edges(ev({"fanduel": prop(120, -150), "novig": prop(-120, 110)}), K), "fanduel") == []


def test_most_voters_must_agree_not_only_the_average():
    # one extreme book drags the average up, but the other two say +100 is no bargain
    books = {"fanduel": prop(-400, 300), "pinnacle": prop(104, -124), "draftkings": prop(104, -124), "hardrockbet": prop(100, -120)}
    pair = market.board(ev(books), K)[0]
    assert market.fair_for(pair, "Over|2.5", K)["prob"] > 0.55
    assert not [e for e in market.edges(ev(books), K) if e["book"] == "hardrockbet" and e["selection"] == "Over"]


def test_wide_or_crossed_quotes_do_not_vote():
    books = {"novig": prop(-200, -150), "fanduel": prop(-110, -110), "pinnacle": prop(-110, -110), "kalshi": prop(150, 150)}
    f = market.fair_for(market.board(ev(books), K)[0], "Over|2.5", K)
    assert set(f["voters"]) == {"fanduel", "pinnacle"}


def test_only_the_same_line_counts_and_spellings_match():
    pairs = market.board(ev({"fanduel": prop(-110, -110, "Tim Stützle"), "pinnacle": prop(-110, -110),
                             "novig": prop(-110, -110, pt=3.5)}), K)
    main = next(p for p in pairs if p["line"] == 2.5)
    assert set(main["novig"]) == {"fanduel", "pinnacle"} and len(pairs) == 2
    assert market.player_key("Derrick Jones Jr.") == market.player_key("Derrick Jones")
    assert market.player_key("Tre Jones") != market.player_key("Tyus Jones")


def test_game_lines_follow_pinnacle_with_a_second_opinion():
    pin, soft = ml(-150, 130), ml(100, -120)
    e = at(market.edges(ev({"pinnacle": pin, "hardrockbet": soft}), "h2h"), "hardrockbet")
    assert e and e[0]["fair_source"] == "pinnacle"                    # nobody else quotes it: Pinnacle is enough
    agree = {"pinnacle": pin, "novig": ml(-140, 130), "betonlineag": ml(110, -130), "hardrockbet": soft}
    got = at(market.edges(ev(agree), "h2h"), "hardrockbet")[0]
    pair = market.board(ev(agree), "h2h")[0]
    assert got["fair_prob"] == round(pair["novig"]["pinnacle"]["BOS|None"], 4)   # still Pinnacle's own number
    against = {"pinnacle": pin, "novig": ml(110, -120), "betonlineag": ml(110, -130), "hardrockbet": soft}
    assert at(market.edges(ev(against), "h2h"), "hardrockbet") == []


def test_game_lines_without_pinnacle_need_two_sharp_books():
    soft = ml(100, -120)
    assert market.edges(ev({"novig": ml(-150, 130), "hardrockbet": soft, "fanduel": ml(-150, 130)}), "h2h") == []
    e = at(market.edges(ev({"novig": ml(-150, 140), "betonlineag": ml(-150, 130), "hardrockbet": soft}), "h2h"), "hardrockbet")
    assert e and e[0]["fair_source"] == "blend: betonlineag+novig"


def test_exchange_prices_are_recommended_only_to_people_who_use_them():
    prices = {"novig": 130, "draftkings": 110}
    assert market.bettable(prices, ["draftkings"]) == {"draftkings": 110}
    assert market.bettable(prices, ["novig"]) == prices and market.bettable({"kalshi": 120}) == {"kalshi": 120}


# ------------------------------------------------------------------ tracker
def _pick(**kw):
    return {"pick_key": "e1|x|", "sport": "nhl", "kind": "prop", "event_id": "e1", "event": "NYK @ BOS", "home": "BOS",
            "away": "NYK", "commence_time": START, "market": K, "player": "Tim Stützle", "stat": "shots_on_goal",
            "selection": "Over", "point": 2.5, "book": "fanduel", "price": 120, "fair_prob": 0.5, "fair_odds": 100,
            "fair_source": "blend: novig+pinnacle", "ev_pct": 5.0, **kw}


def test_closing_price_ignores_the_book_we_bet_at():
    e = ev({"fanduel": prop(300, -500), "novig": prop(-110, -110), "pinnacle": prop(-110, -110)})
    assert tracker._closing_fair(e, _pick())["prob"] == pytest.approx(0.5)
    assert tracker._closing_fair(ev({"fanduel": prop(120, -150), "novig": prop(-110, -110)}), _pick()) is None


def test_credit_cost_counts_groups_of_ten_books():
    assert odds_api.request_cost(3, ",".join("abcdefghij")) == 3
    assert odds_api.request_cost(3, ",".join("abcdefghijk")) == 6
    assert tracker._cost(1) == 2                                      # 14 books today


def test_generated_pick_records_voters_and_method(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    e = ev({"fanduel": prop(-150, 120), "novig": prop(-140, 130), "pinnacle": prop(-150, 120), "hardrockbet": prop(115, -145)})
    monkeypatch.setattr(odds_api, "odds", lambda *a, **k: [])
    monkeypatch.setattr(odds_api, "events", lambda sport: [{"id": "e1", "commence_time": START}])
    monkeypatch.setattr(odds_api, "event_odds", lambda *a, **k: e)
    monkeypatch.setattr(tracker, "model_prop", lambda *a: {"model_prob": 0.6, "model_ev_pct": 20.0, "n": 40})
    tracker.generate(now=NOW, sports=("nhl",))
    r = db.list_picks()[0]
    assert r["book"] == "hardrockbet" and r["method"] == "v2" and r["fair_source"].startswith("blend: fanduel+novig")
    assert set(tracker.summary()["recent"][0]["refs"]) == {"fanduel", "novig", "pinnacle"}
    e["books"] = {b: {K: [{**o, "description": "Tim Stützle"} for o in m[K]]} for b, m in e["books"].items()}
    tracker.generate(now=NOW, sports=("nhl",))
    assert len(db.list_picks()) == 1 and db.verify_pick_chain()["ok"]  # respelled name is the same bet


def test_old_ledger_still_verifies_and_is_reported_separately():
    db.add_pick(_pick(pick_key="old", fair_source="betonlineag"))
    with sqlite3.connect(config.DB_PATH) as c:                         # what a ledger from before this change looks like
        c.execute("ALTER TABLE picks DROP COLUMN method")
        c.execute("ALTER TABLE picks DROP COLUMN refs")
    db._initialized.clear()
    new = db.add_pick(_pick(pick_key="new", method="v2", refs='{"novig": 0.7, "pinnacle": 0.4}'))
    db.update_pick(new, {"result": "win", "units": 1.2})
    assert db.verify_pick_chain()["ok"]
    s = tracker.summary()
    assert s["by_method"]["before"]["picks"] == 1 and s["by_method"]["after"]["wins"] == 1 and s["method_since"]
    rep = tracker.voter_report()
    by = {v["book"]: v for v in rep["voters"]}
    assert by["novig"]["vs_blend"] < 0 < by["pinnacle"]["vs_blend"] and not rep["enough_to_judge"]
    assert rep["old_by_reference"]["betonlineag"]["picks"] == 1


def test_coverage_check(monkeypatch):
    monkeypatch.setattr(config, "SAAS", False)
    monkeypatch.setattr(odds_api, "events", lambda sport: [])
    api = TestClient(web.app, headers={"Origin": "http://testserver"})
    assert "nothing was spent" in api.get("/api/admin/odds/coverage?sport=nhl").json()["note"]
    soon = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    monkeypatch.setattr(odds_api, "events", lambda sport: [{"id": "e1", "home": "BOS", "away": "NYK", "commence_time": soon}])
    monkeypatch.setattr(odds_api, "event_odds", lambda *a, **k: ev({"fanduel": prop(-110, -110), "pinnacle": prop(-110, -110)}))
    out = api.get("/api/admin/odds/coverage?sport=nhl").json()
    assert out["two_sided_lines_by_book"]["fanduel"]["shots_on_goal"] == 1
    assert out["lines"]["shots_on_goal"] == {"posted": 1, "can_be_judged": 1}
    assert "kalshi" in out["reference_books_with_no_props"]

    def down(*a, **k):
        raise cache.SourceError("INVALID_BOOKMAKERS")
    monkeypatch.setattr(odds_api, "event_odds", down)
    assert api.get("/api/admin/odds/coverage?sport=nhl").status_code == 502
    assert api.get("/api/admin/odds/coverage?sport=golf").status_code == 400
