import json

import pytest

from jaiden import tools
from jaiden.data import history
from tests.conftest import make_games


@pytest.fixture
def fake_history(monkeypatch):
    g = make_games()
    g["home"] = g["home"].map({"AAA": "KC", "BBB": "BUF", "CCC": "DAL", "DDD": "PHI", "EEE": "SF", "FFF": "DET"})
    g["away"] = g["away"].map({"AAA": "KC", "BBB": "BUF", "CCC": "DAL", "DDD": "PHI", "EEE": "SF", "FFF": "DET"})
    monkeypatch.setattr(history, "games", lambda sport, seasons_back=None, max_age=0: g)
    return g


def test_all_tools_have_valid_schemas():
    defs = tools.definitions()
    names = {d["name"] for d in defs}
    assert {"get_odds", "team_trends", "scan_slate", "player_prop_analysis", "find_edges", "log_bet", "my_performance"} <= names
    for d in defs:
        assert d["type"] == "custom" and d["input_schema"]["type"] == "object"
        assert len(d["description"]) > 30
        json.dumps(d)


def test_team_trends_tool(fake_history):
    text, err = tools.run("team_trends", {"sport": "nfl", "team": "Chiefs", "filters": {"location": "home"}})
    assert not err, text
    d = json.loads(text)
    assert d["team"] == "KC" and d["result"]["n"] > 0 and "league_same_situation" in d and "as_of" in d


def test_validation_errors_are_reported():
    text, err = tools.run("team_trends", {"sport": "nfl", "bogus": 1})
    assert err and "unknown argument" in text
    text, err = tools.run("team_trends", {"sport": "cricket"})
    assert err
    text, err = tools.run("team_trends", {"sport": "nfl", "team": "Not A Team"})
    assert err and "could not identify" in text


def test_odds_without_key_is_clean_error():
    text, err = tools.run("get_odds", {"sport": "nba"})
    assert err and "ODDS_API_KEY" in text


def test_profile_bets_and_performance_roundtrip():
    text, err = tools.run("update_profile", {"bankroll": 2000, "books": ["draftkings"]})
    assert not err
    assert json.loads(tools.run("get_profile", {})[0])["bankroll"] == 2000
    bid = json.loads(tools.run("log_bet", {"sport": "nfl", "event": "BUF @ KC", "market": "spreads", "selection": "KC",
                                           "line": -3, "odds": -105, "stake": 50, "book": "draftkings"})[0])["bet_id"]
    text, err = tools.run("settle_bet", {"bet_id": bid, "result": "win", "closing_odds": -125})
    assert not err, text
    perf = json.loads(tools.run("my_performance", {})[0])
    assert perf["overall"]["record"] == "1-0"
    assert perf["overall"]["profit"] == pytest.approx(47.62)
    assert perf["overall"]["avg_clv_pct"] > 0


def test_bankroll_calc():
    d = json.loads(tools.run("bankroll_calc", {"odds": 120, "other_side_odds": -140})[0])
    assert d["no_vig"]["hold_pct"] > 0
    d = json.loads(tools.run("bankroll_calc", {"odds": 120, "win_prob": 0.5})[0])
    assert d["ev_pct"] == pytest.approx(10.0) and d["kelly"]["stake"] > 0


def test_find_edges_scans_every_book_by_default(monkeypatch):
    """A +EV price at a book outside the user's profile must still be reported (and named)."""
    from jaiden.data import odds_api
    from tests.test_market import event

    ev = event()
    ev["sport"] = "nfl"
    ev["books"]["betrivers"] = ev["books"].pop("fanduel")  # the outlier price now lives at a book the user didn't list
    monkeypatch.setattr(odds_api, "odds", lambda sport, markets, books=None, ttl=None: [ev])
    tools.run("update_profile", {"books": ["draftkings"], "min_edge_pct": 1.0})

    d = json.loads(tools.run("find_edges", {"sport": "nfl", "markets": ["spreads"]})[0])
    assert any(x["book"] == "betrivers" and x["selection"] == "BUF" for x in d["edges"])

    mine = json.loads(tools.run("find_edges", {"sport": "nfl", "markets": ["spreads"], "only_my_books": True})[0])
    assert all(x["book"] == "draftkings" for x in mine["edges"])
