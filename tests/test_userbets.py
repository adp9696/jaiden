"""Users' own bets: structured logging, automatic grading, closing-line capture and the leak report."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from jaiden import config, tracker
from jaiden.data import espn
from jaiden.store import db
from jaiden.tools import account
from jaiden.web import app as web

NOW = datetime(2026, 1, 10, 17, 0, tzinfo=timezone.utc)
iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S+00:00")  # noqa: E731
START = NOW + timedelta(hours=5)


def bet(**kw):
    base = {"sport": "nba", "event": "NYK @ BOS", "home": "BOS", "away": "NYK", "commence_time": iso(START),
            "market": "h2h", "selection": "BOS", "odds": 150, "stake": 10.0, "book": "draftkings"}
    return {**base, **kw}


def finals(monkeypatch, hs, as_, completed=True):
    g = {"home": "BOS", "away": "NYK", "home_score": hs, "away_score": as_, "completed": completed, "date": iso(START)}
    monkeypatch.setattr(espn, "scoreboard", lambda sport, day=None: [g])


def test_game_bet_is_graded_and_profit_recorded(monkeypatch):
    bid = db.add_bet(bet(), "u1")
    finals(monkeypatch, 100, 90)
    assert tracker.grade_user_bets(now=START + timedelta(hours=2.5))["graded"] == 1
    row = db.list_bets("u1")[0]
    assert row["id"] == bid and row["result"] == "win" and row["profit"] == 15.0


def test_spread_and_total_grade_from_the_users_line(monkeypatch):
    db.add_bet(bet(market="spreads", selection="NYK", line=7.5), "u1")
    db.add_bet(bet(market="totals", selection="Over", line=200.5), "u1")
    finals(monkeypatch, 100, 95)
    tracker.grade_user_bets(now=START + timedelta(hours=5))
    res = {b["market"]: b["result"] for b in db.list_bets("u1")}
    assert res == {"spreads": "win", "totals": "loss"}


def test_bet_waits_while_the_game_is_in_progress(monkeypatch):
    db.add_bet(bet(), "u1")
    finals(monkeypatch, 50, 40, completed=False)
    out = tracker.grade_user_bets(now=START + timedelta(hours=3.5))
    assert out["graded"] == 0 and out["waiting"] == 1
    row = db.list_bets("u1")[0]
    assert row["result"] == "pending" and "in progress" in row["grade_note"]


def test_prop_bet_is_graded_from_the_game_log(monkeypatch):
    db.add_bet(bet(market="prop", selection="Over", line=27.5, player="Jay Tatum", stat="points"), "u1")
    finals(monkeypatch, 100, 90)
    g = {"date": "JAN 10, 2026", "opp": "NYK", "value": 31.0, "minutes": 35.0}
    monkeypatch.setattr(tracker, "_player_log", lambda *a: {"games": [g]})
    tracker.grade_user_bets(now=START + timedelta(hours=3))
    assert db.list_bets("u1")[0]["result"] == "win"


def test_old_free_text_bets_are_left_alone(monkeypatch):
    db.add_bet({"sport": "nba", "event": "KC @ BUF", "market": "spreads", "selection": "KC", "odds": -110, "stake": 5}, "u1")
    assert tracker.grade_user_bets(now=NOW + timedelta(days=3)) == {"graded": 0, "void": 0, "waiting": 0}


def test_unresolvable_bet_is_voided_after_72_hours(monkeypatch):
    db.add_bet(bet(), "u1")
    monkeypatch.setattr(espn, "scoreboard", lambda sport, day=None: [])
    tracker.grade_user_bets(now=START + timedelta(hours=73))
    row = db.list_bets("u1")[0]
    assert row["result"] == "void" and row["profit"] == 0.0


def _closing_event(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    books = {b: {"h2h": [{"name": "BOS", "price": -150, "point": None, "description": None},
                         {"name": "NYK", "price": 130, "point": None, "description": None}]}
             for b in ("pinnacle", "draftkings", "fanduel", "betmgm")}
    ev = {"id": "e1", "sport": "nba", "home": "BOS", "away": "NYK", "commence_time": iso(START), "books": books}
    calls = []
    monkeypatch.setattr(tracker.odds_api, "event_odds", lambda *a, **k: calls.append(a) or ev)
    return calls


def test_closing_line_is_captured_once_per_event_and_shared(monkeypatch):
    calls = _closing_event(monkeypatch)
    db.add_bet(bet(event_id="e1"), "u1")
    db.add_bet(bet(event_id="e1", selection="NYK", odds=140), "u2")
    assert tracker.capture_user_closing(now=START - timedelta(minutes=8)) == 2
    assert len(calls) == 1                                    # one fetch for both users
    row = db.list_bets("u1")[0]
    assert row["closing_odds"] is not None and 0.5 < row["close_fair_prob"] < 0.7
    assert tracker.capture_user_closing(now=START - timedelta(minutes=7)) == 0   # already captured


def test_closing_capture_stops_at_the_daily_credit_cap(monkeypatch):
    calls = _closing_event(monkeypatch)
    monkeypatch.setattr(config, "USER_CLV_DAILY_CREDITS", 0)
    db.add_bet(bet(event_id="e1"), "u1")
    assert tracker.capture_user_closing(now=START - timedelta(minutes=8)) == 0 and calls == []


def test_performance_names_a_leak_only_with_enough_bets():
    for i in range(12):
        db.add_bet(bet(book="hardrockbet", result="loss", profit=-10.0, odds=-110), "u1")
    for i in range(3):
        db.add_bet(bet(sport="nhl", book="fanduel", result="loss", profit=-10.0), "u1")
    ins = account.my_performance("u1")["insights"]
    names = {(r["kind"], r["name"]) for r in ins["leaks"]}
    assert ("book", "hardrockbet") in names and ("book", "fanduel") not in names   # 3 bets is too few


# ------------------------------------------------------------------ API
@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(config, "SAAS", False)
    return TestClient(web.app, headers={"Origin": "http://testserver"})


def test_api_rejects_bets_that_could_never_be_graded(api):
    assert api.post("/api/bets", json=bet(selection="MIA")).status_code == 400          # not one of the two teams
    assert api.post("/api/bets", json=bet(market="totals", selection="Over")).status_code == 400   # no line
    assert api.post("/api/bets", json=bet(odds=50)).status_code == 400
    assert api.post("/api/bets", json=bet(stake=0)).status_code == 400
    assert api.post("/api/bets", json=bet(market="prop", selection="Over", line=5.5, stat="points")).status_code == 400
    ok = api.post("/api/bets", json=bet())
    assert ok.status_code == 200 and ok.json()["auto"] is True


def test_games_endpoint_lists_upcoming_games(api, monkeypatch):
    live = {"espn_id": "1", "home": "BOS", "away": "NYK", "home_name": "Celtics", "away_name": "Knicks", "date": iso(START), "completed": False}
    done = {**live, "espn_id": "2", "completed": True}
    monkeypatch.setattr(espn, "scoreboard", lambda sport, day=None: [live, done])
    out = api.get("/api/games?sport=nba").json()
    assert [g["id"] for g in out] == ["1"]
    assert api.get("/api/games?sport=cricket").status_code == 400


def test_old_database_gains_the_new_bet_columns(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE bets (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, placed_at TEXT NOT NULL, "
              "sport TEXT NOT NULL, event TEXT NOT NULL, event_id TEXT, commence_time TEXT, market TEXT NOT NULL, "
              "selection TEXT NOT NULL, line REAL, odds INTEGER NOT NULL, stake REAL NOT NULL, book TEXT, closing_odds INTEGER, "
              "closing_line REAL, result TEXT DEFAULT 'pending', profit REAL, notes TEXT)")
    c.commit(); c.close()
    monkeypatch.setattr(config, "DB_PATH", path)
    db.add_bet(bet(player="X", stat="points"), "u1")
    assert db.list_bets("u1")[0]["player"] == "X"
