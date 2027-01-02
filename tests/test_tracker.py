"""Public track record: the hash-chained ledger, pick rules, closing lines, grading and the public API."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from jaiden import config, tracker
from jaiden.data import espn
from jaiden.store import db
from jaiden.web import app as web

NOW = datetime(2026, 1, 10, 17, 0, tzinfo=timezone.utc)


def iso(d):
    return d.isoformat(timespec="seconds")


def pick(n=1, **kw):
    start = NOW + timedelta(hours=5)
    base = {"pick_key": f"e{n}|spreads|", "sport": "nba", "kind": "game", "event_id": f"e{n}", "event": "NYK @ BOS",
            "home": "BOS", "away": "NYK", "commence_time": iso(start), "market": "spreads", "player": None, "stat": None,
            "selection": "BOS", "point": -3.5, "book": "draftkings", "price": 105, "fair_prob": 0.5, "fair_odds": 100,
            "fair_source": "pinnacle", "ev_pct": 2.5, "model_prob": None, "model_ev_pct": None, "sample_n": None,
            "created_at": iso(NOW)}
    return {**base, **kw}


def book(home_price, away_price, home_pt=-3.5):
    return {"spreads": [{"name": "BOS", "price": home_price, "point": home_pt, "description": None},
                        {"name": "NYK", "price": away_price, "point": -home_pt, "description": None}]}


def event(eid="e1", books=None, markets=("spreads",)):
    return {"id": eid, "sport": "nba", "commence_time": iso(NOW + timedelta(hours=5)), "home": "BOS", "away": "NYK",
            "books": books or {}}


# ------------------------------------------------------------------ ledger
def test_hash_chain_detects_tampering():
    ids = [db.add_pick(pick(i)) for i in (1, 2, 3)]
    assert all(ids)
    chain = db.verify_pick_chain()
    assert chain["ok"] and chain["picks"] == 3
    with db.connect() as c:  # someone quietly improves a past price
        c.execute("UPDATE picks SET price=200 WHERE id=?", (ids[1],))
    bad = db.verify_pick_chain()
    assert not bad["ok"] and bad["first_bad_id"] == ids[1]


def test_deleting_a_pick_breaks_the_chain():
    ids = [db.add_pick(pick(i)) for i in (1, 2, 3)]
    with db.connect() as c:
        c.execute("DELETE FROM picks WHERE id=?", (ids[1],))
    assert not db.verify_pick_chain()["ok"]


def test_one_pick_per_market_and_results_can_not_be_rewritten():
    pid = db.add_pick(pick(1))
    assert db.add_pick(pick(1, selection="NYK", point=3.5)) is None  # same game and market: already picked
    db.update_pick(pid, {"result": "win", "units": 1.05, "actual": 5, "graded_at": iso(NOW)})
    db.update_pick(pid, {"result": "loss", "units": -1.0})  # a graded pick is final
    db.update_pick(pid, {"price": 500})  # fixed fields are not updatable at all
    row = db.list_picks()[0]
    assert row["result"] == "win" and row["price"] == 105 and db.verify_pick_chain()["ok"]


def test_closing_line_is_captured_once():
    pid = db.add_pick(pick(1))
    db.update_pick(pid, {"close_at": iso(NOW), "clv_pct": 1.0, "close_fair_prob": 0.5})
    db.update_pick(pid, {"close_at": iso(NOW), "clv_pct": 9.0})
    assert db.list_picks()[0]["clv_pct"] == 1.0


def test_units():
    assert tracker.units_for(150, "win") == 1.5
    assert tracker.units_for(-200, "win") == 0.5
    assert tracker.units_for(-110, "loss") == -1.0 and tracker.units_for(-110, "push") == 0.0


# ------------------------------------------------------------------ grading
def finals(monkeypatch, home_score, away_score, completed=True):
    g = {"home": "BOS", "away": "NYK", "home_score": home_score, "away_score": away_score, "completed": completed,
         "date": iso(NOW + timedelta(hours=5))}
    monkeypatch.setattr(espn, "scoreboard", lambda sport, day=None: [g])


@pytest.mark.parametrize("market,sel,pt,hs,as_,expect", [
    ("spreads", "BOS", -3.5, 110, 100, "win"), ("spreads", "BOS", -3.5, 102, 100, "loss"),
    ("spreads", "BOS", -3.0, 103, 100, "push"), ("spreads", "NYK", 3.5, 100, 102, "win"),
    ("totals", "Over", 210.5, 110, 101, "win"), ("totals", "Under", 211.0, 110, 101, "push"),
    ("totals", "Under", 215.5, 110, 101, "win"),
    ("h2h", "BOS", None, 100, 99, "win"), ("h2h", "NYK", None, 100, 99, "loss"),
])
def test_grade_game(monkeypatch, market, sel, pt, hs, as_, expect):
    finals(monkeypatch, hs, as_)
    res = tracker.grade_game(pick(1, market=market, selection=sel, point=pt))
    assert res[0] == expect


def test_game_not_final_stays_pending(monkeypatch):
    finals(monkeypatch, 50, 40, completed=False)
    assert tracker.grade_game(pick(1)) is None


def prop(**kw):
    return pick(1, kind="prop", market="player_points", player="Jay Tatum", stat="points", selection="Over", point=27.5,
                **kw)


def test_grade_prop_nba_by_date_and_minutes(monkeypatch):
    day = (NOW + timedelta(hours=5)).astimezone(tracker.ET).strftime("%b %d, %Y").upper()
    games = [{"date": "JAN 01, 2026", "opp": "NYK", "value": 10.0, "minutes": 30},
             {"date": day, "opp": "NYK", "value": 31.0, "minutes": 35}]
    monkeypatch.setattr(tracker, "_player_log", lambda s, p, st: {"games": games})
    assert tracker.grade_prop(prop())[0] == "win"
    games[1]["minutes"] = 0
    assert tracker.grade_prop(prop())[0] == "void"
    games.pop()
    assert tracker.grade_prop(prop()) is None  # not in the log yet


def test_grade_prop_nhl_under_and_push(monkeypatch):
    d = (NOW + timedelta(hours=5)).astimezone(tracker.ET).date().isoformat()
    games = [{"date": d, "opp": "BOS", "value": 3.0}]
    monkeypatch.setattr(tracker, "_player_log", lambda s, p, st: {"games": games})
    p = prop(); p.update(sport="nhl", stat="shots_on_goal", market="player_shots_on_goal", selection="Under", point=3.5)
    assert tracker.grade_prop(p)[0] == "win"
    p["point"] = 3.0
    assert tracker.grade_prop(p)[0] == "push"


def test_grade_pending_waits_then_voids(monkeypatch):
    pid = db.add_pick(pick(1))
    monkeypatch.setattr(tracker, "grade_game", lambda p: None)
    start = NOW + timedelta(hours=5)
    assert tracker.grade_pending(now=start + timedelta(hours=1)) == {"graded": 0, "void": 0, "waiting": 0}  # too early
    assert tracker.grade_pending(now=start + timedelta(hours=6))["waiting"] == 1
    assert tracker.grade_pending(now=start + timedelta(hours=73))["void"] == 1
    row = db.list_picks()[0]
    assert row["result"] == "void" and row["units"] == 0.0 and "72 hours" in row["grade_note"]
    assert row["close_note"] == "closing line was not captured"


def test_grade_pending_records_result_and_units(monkeypatch):
    db.add_pick(pick(1, price=105))
    monkeypatch.setattr(tracker, "grade_game", lambda p: ("win", 5.0, None))
    assert tracker.grade_pending(now=NOW + timedelta(hours=10))["graded"] == 1
    assert db.list_picks()[0]["units"] == 1.05


def test_waiting_pick_records_why(monkeypatch):
    db.add_pick(pick(1))
    monkeypatch.setattr(espn, "scoreboard", lambda sport, day=None: [])
    start = NOW + timedelta(hours=5)
    assert tracker.grade_pending(now=start + timedelta(hours=6))["waiting"] == 1
    note = db.list_picks()[0]["grade_note"]
    assert note.startswith("waiting:") and "no ESPN game found" in note
    rep = tracker.pending_report(now=start + timedelta(hours=6))
    assert len(rep) == 1 and rep[0]["would_grade"] is None and "no ESPN game found" in rep[0]["reason"]


def test_final_on_espn_grades_before_the_fixed_wait(monkeypatch):
    db.add_pick(pick(1, market="h2h", selection="BOS", point=None))
    finals(monkeypatch, 100, 90)
    start = NOW + timedelta(hours=5)
    assert tracker.grade_pending(now=start + timedelta(hours=1))["graded"] == 0   # before the earliest time
    assert tracker.grade_pending(now=start + timedelta(hours=2.5))["graded"] == 1  # NBA game, ESPN says final


def test_game_in_progress_is_never_graded_early(monkeypatch):
    db.add_pick(pick(1, market="h2h", selection="BOS", point=None))
    finals(monkeypatch, 100, 90, completed=False)
    start = NOW + timedelta(hours=5)
    assert tracker.grade_pending(now=start + timedelta(hours=3.5))["graded"] == 0
    assert "in progress" in db.list_picks()[0]["grade_note"]


# ------------------------------------------------------------------ closing line
def test_capture_closing_records_clv(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    start = NOW + timedelta(hours=5)
    pid = db.add_pick(pick(1, price=105, point=-3.5))
    books = {b: book(-110, -110) for b in ("pinnacle", "draftkings", "fanduel", "betmgm")}
    monkeypatch.setattr(tracker.odds_api, "event_odds", lambda *a, **k: event("e1", books))
    assert tracker.capture_closing(now=start - timedelta(minutes=8)) == 1
    row = db.list_picks()[0]
    assert row["close_fair_prob"] == 0.5 and row["clv_pct"] == pytest.approx(2.5, abs=0.01)
    assert tracker.capture_closing(now=start - timedelta(minutes=7)) == 0  # captured once


def test_capture_closing_when_line_moved_has_no_clv(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    start = NOW + timedelta(hours=5)
    db.add_pick(pick(1, point=-3.5))
    books = {b: book(-110, -110, home_pt=-5.5) for b in ("pinnacle", "draftkings", "fanduel", "betmgm")}
    monkeypatch.setattr(tracker.odds_api, "event_odds", lambda *a, **k: event("e1", books))
    tracker.capture_closing(now=start - timedelta(minutes=8))
    row = db.list_picks()[0]
    assert row["clv_pct"] is None and "moved" in row["close_note"]


def test_a_missing_close_is_retried_until_the_start(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    start = NOW + timedelta(hours=5)
    db.add_pick(pick(1, price=105, point=-3.5))
    at = {"pt": -5.5}
    monkeypatch.setattr(tracker.odds_api, "event_odds", lambda *a, **k: event(
        "e1", {b: book(-110, -110, home_pt=at["pt"]) for b in ("pinnacle", "novig", "draftkings")}))
    assert tracker.capture_closing(now=start - timedelta(minutes=11)) == 0
    row = db.list_picks()[0]
    assert row["close_at"] is None and "moved" in row["close_note"]
    at["pt"] = -3.5
    assert tracker.capture_closing(now=start - timedelta(minutes=6)) == 1
    row = db.list_picks()[0]
    assert row["clv_pct"] == pytest.approx(2.5, abs=0.01) and row["close_note"] is None and row["close_at"]
    assert row["close_source"] == "pinnacle" and json.loads(row["close_refs"]) == {"novig": 0.5, "pinnacle": 0.5}
    assert tracker.summary()["recent"][0]["close_refs"]["novig"] == 0.5 and db.verify_pick_chain()["ok"]


def test_no_closing_price_is_taken_after_the_start(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    start = NOW + timedelta(hours=5)
    db.add_pick(pick(1))
    asked = []
    monkeypatch.setattr(tracker.odds_api, "event_odds", lambda *a, **k: asked.append(1) or event("e1", {"pinnacle": book(-110, -110)}))
    assert tracker.capture_closing(now=start) == tracker.capture_closing(now=start + timedelta(minutes=2)) == 0
    assert asked == [] and db.list_picks()[0]["clv_pct"] is None


def test_a_close_that_never_came_keeps_its_reason(monkeypatch):
    db.update_pick(db.add_pick(pick(1)), {"close_note": tracker.NO_CLOSE})
    monkeypatch.setattr(tracker, "grade_game", lambda p: ("win", 5.0, None))
    tracker.grade_pending(now=NOW + timedelta(hours=10))
    row = db.list_picks()[0]
    assert row["result"] == "win" and row["close_note"] == tracker.NO_CLOSE and row["close_at"]


def test_clv_counts_graded_picks_only():
    for i, (result, clv) in enumerate((("win", 2.0), ("loss", None), ("void", 50.0), ("pending", 50.0)), 1):
        db.update_pick(db.add_pick(pick(i)), {"result": result, "units": 0.0, "close_at": iso(NOW), "clv_pct": clv})
    s = tracker.summary()
    assert (s["overall"]["clv_n"], s["overall"]["graded"], s["overall"]["clv_avg_pct"]) == (1, 2, 2.0)
    assert s["series"][-1]["clv_avg"] == 2.0


def test_an_older_database_gains_the_closing_columns():
    db.add_pick(pick(1))
    with db.connect() as c:
        for col in db.PICK_CLOSE_META:
            c.execute(f"ALTER TABLE picks DROP COLUMN {col}")
    db._initialized.clear()
    db.add_pick(pick(2))
    assert db.verify_pick_chain() == {**db.verify_pick_chain(), "ok": True, "picks": 2}
    assert [r["close_source"] for r in db.list_picks()] == [None, None]


def test_capture_closing_ignores_games_far_away(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    db.add_pick(pick(1))
    assert tracker.capture_closing(now=NOW) == 0


# ------------------------------------------------------------------ daily picks
def edge_event(eid, soft_price, n_books=4):
    """Pinnacle is -110/-110 (fair 50%); one US book hangs `soft_price` on BOS -3.5."""
    books = {"pinnacle": book(-110, -110)}
    for b in ("fanduel", "betmgm", "betrivers")[: n_books - 2]:
        books[b] = book(-110, -110)
    books["draftkings"] = book(soft_price, -125)
    return event(eid, books)


def test_generate_picks_game_edges_only_above_threshold(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    soon = lambda e: {**e, "commence_time": iso(NOW + timedelta(hours=5))}  # noqa: E731
    evs = [soon(edge_event("big", +105)), soon(edge_event("tiny", -108)), soon(edge_event("thin", +105, n_books=3))]
    monkeypatch.setattr(tracker.odds_api, "odds", lambda *a, **k: evs)
    monkeypatch.setattr(tracker.odds_api, "events", lambda sport: [])
    out = tracker.generate(now=NOW, sports=("nba",))
    rows = db.list_picks()
    assert out["nba"]["game"] == 1 and [r["event_id"] for r in rows] == ["big"]
    assert rows[0]["book"] == "draftkings" and rows[0]["price"] == 105 and rows[0]["ev_pct"] >= 2
    again = tracker.generate(now=NOW, sports=("nba",))  # running twice never doubles up
    assert again["nba"]["game"] == 0 and len(db.list_picks()) == 1


def test_generate_skips_games_outside_the_window(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    far = {**edge_event("far", +105), "commence_time": iso(NOW + timedelta(hours=60))}
    monkeypatch.setattr(tracker.odds_api, "odds", lambda *a, **k: [far])
    monkeypatch.setattr(tracker.odds_api, "events", lambda sport: [])
    tracker.generate(now=NOW, sports=("nba",))
    assert db.list_picks() == []


def prop_event(eid, over_soft):
    def pbook(over, under):
        return {"player_points": [{"name": "Over", "price": over, "point": 27.5, "description": "Jay Tatum"},
                                  {"name": "Under", "price": under, "point": 27.5, "description": "Jay Tatum"}]}
    books = {b: pbook(-110, -110) for b in ("pinnacle", "fanduel", "betmgm", "betrivers")}
    books["draftkings"] = pbook(over_soft, -130)
    return {"id": eid, "sport": "nba", "commence_time": iso(NOW + timedelta(hours=5)), "home": "BOS", "away": "NYK",
            "books": books}


def test_prop_pick_needs_model_agreement(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    monkeypatch.setattr(tracker.odds_api, "odds", lambda *a, **k: [])
    monkeypatch.setattr(tracker.odds_api, "events", lambda sport: [{"id": "p1", "commence_time": iso(NOW + timedelta(hours=5))}])
    monkeypatch.setattr(tracker.odds_api, "event_odds", lambda *a, **k: prop_event("p1", +105))
    # model agrees (strong over): pick is made and records both edges
    monkeypatch.setattr(tracker, "model_prop", lambda *a: {"model_prob": 0.58, "model_ev_pct": 18.9, "n": 40})
    assert tracker.generate(now=NOW, sports=("nba",))["nba"]["prop"] == 1
    row = db.list_picks()[0]
    assert row["kind"] == "prop" and row["player"] == "Jay Tatum" and row["selection"] == "Over"
    assert row["model_prob"] == 0.58 and row["sample_n"] == 40 and row["stat"] == "points"


def test_prop_without_model_edge_is_not_a_pick(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    monkeypatch.setattr(tracker.odds_api, "odds", lambda *a, **k: [])
    monkeypatch.setattr(tracker.odds_api, "events", lambda sport: [{"id": "p1", "commence_time": iso(NOW + timedelta(hours=5))}])
    monkeypatch.setattr(tracker.odds_api, "event_odds", lambda *a, **k: prop_event("p1", +105))
    monkeypatch.setattr(tracker, "model_prop", lambda *a: {"model_prob": 0.48, "model_ev_pct": -1.0, "n": 40})
    assert tracker.generate(now=NOW, sports=("nba",))["nba"]["prop"] == 0
    monkeypatch.setattr(tracker, "model_prop", lambda *a: None)  # not enough game-log history
    assert tracker.generate(now=NOW, sports=("nba",))["nba"]["prop"] == 0
    assert db.list_picks() == []


def test_credit_budget_stops_the_run(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    db.record_api_usage("odds_api", 10, 40)  # only 40 credits left, below the reserve kept for users
    paid = []
    monkeypatch.setattr(tracker.odds_api, "odds", lambda *a, **k: paid.append("odds") or [])
    monkeypatch.setattr(tracker.odds_api, "events", lambda sport: [{"id": "p1", "commence_time": iso(NOW + timedelta(hours=5))}])
    monkeypatch.setattr(tracker.odds_api, "event_odds", lambda *a, **k: paid.append("event") or prop_event("p1", +105))
    out = tracker.generate(now=NOW, sports=("nba",))
    assert paid == [] and out["nba"] == {"game": 0, "prop": 0}


# ------------------------------------------------------------------ public numbers and page
def test_summary_math():
    a, b, c = (db.add_pick(pick(i, price=100)) for i in (1, 2, 3))
    db.update_pick(a, {"result": "win", "units": 1.0, "graded_at": iso(NOW), "close_at": iso(NOW), "clv_pct": 2.0})
    db.update_pick(b, {"result": "loss", "units": -1.0, "graded_at": iso(NOW), "close_at": iso(NOW), "clv_pct": 4.0})
    s = tracker.summary()
    o = s["overall"]
    assert (o["picks"], o["graded"], o["wins"], o["losses"], o["pending"]) == (3, 2, 1, 1, 1)
    assert o["units"] == 0.0 and o["roi_pct"] == 0.0
    assert o["clv_avg_pct"] == 3.0 and o["clv_positive_pct"] == 100.0 and o["clv_n"] == 2
    assert s["by_sport"]["nba"]["picks"] == 3 and s["by_sport"]["nfl"]["picks"] == 0
    assert s["ledger"]["ok"] and s["ledger"]["picks"] == 3 and len(s["recent"]) == 3
    assert s["series"][-1]["units"] == 0.0


def test_public_api_needs_no_login_and_csv_has_hashes():
    web._track_cache["data"] = None
    db.add_pick(pick(1))
    c = TestClient(web.app)
    r = c.get("/api/track-record")
    assert r.status_code == 200 and r.json()["overall"]["picks"] == 1 and r.json()["ledger"]["ok"]
    csv_text = c.get("/api/track-record/picks.csv").text
    assert csv_text.splitlines()[0].startswith("id,created_at") and "draftkings" in csv_text
    assert c.get("/track-record").status_code == 200


def test_scheduler_registers_tracker_jobs(monkeypatch):
    monkeypatch.setattr(config, "TRACKER_ENABLED", True)
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    sched = tracker_sched()
    ids = {j.id for j in sched.get_jobs()}
    assert {"track_generate", "track_close", "track_grade"} <= ids
    sched.shutdown(wait=False)


def tracker_sched():
    from jaiden import scheduler
    return scheduler.start()


def test_nba_name_with_suffix_finds_the_right_player(monkeypatch):
    from jaiden.data import nba
    idx = {"derrick jones jr.": {"id": "1", "name": "Derrick Jones Jr.", "team": "LAC"},
           "tre jones": {"id": "2", "name": "Tre Jones", "team": "CHI"},
           "tyus jones": {"id": "3", "name": "Tyus Jones", "team": "DEN"}}
    monkeypatch.setattr(nba, "_espn_roster_index", lambda: idx)
    assert nba._espn_find_player("Derrick Jones")["id"] == "1"
    assert nba._espn_find_player("Derrick Jones Jr.")["id"] == "1"
    with pytest.raises(ValueError):
        nba._espn_find_player("Marcus Jones")


def test_prop_voids_when_game_is_final_and_player_has_no_row(monkeypatch):
    monkeypatch.setattr(tracker, "_player_log", lambda *a: {"games": []})
    finals(monkeypatch, 100, 90)
    p = prop()
    monkeypatch.setattr(tracker, "_now", lambda: NOW + timedelta(hours=5 + 30))
    assert tracker.grade_prop(p)[0] == "void"
    monkeypatch.setattr(tracker, "_now", lambda: NOW + timedelta(hours=5 + 6))
    assert tracker.grade_prop(p) is None   # too soon: the log may just be late


def test_audit_flags_a_graded_prop_whose_result_differs(monkeypatch):
    pid = db.add_pick(prop())
    db.update_pick(pid, {"result": "loss", "actual": 20.0, "units": -1.0, "graded_at": iso(NOW)})
    g = {"date": "JAN 10, 2026", "opp": "BOS", "value": 30.0, "minutes": 30.0}
    monkeypatch.setattr(tracker, "_player_log", lambda *a: {"games": [g]})
    out = tracker.audit_graded()
    assert out["checked"] == 1 and out["differences"][0]["now"] == "win"


def test_one_book_cannot_fill_the_slate(monkeypatch):
    monkeypatch.setattr(config, "ODDS_API_KEY", "k")
    monkeypatch.setattr(config, "TRACKER_MAX_PER_BOOK", 2)
    soon = lambda e: {**e, "commence_time": iso(NOW + timedelta(hours=5))}  # noqa: E731
    monkeypatch.setattr(tracker.odds_api, "odds", lambda *a, **k: [soon(edge_event(f"g{i}", +105)) for i in range(4)])
    monkeypatch.setattr(tracker.odds_api, "events", lambda sport: [])
    tracker.generate(now=NOW, sports=("nba",))
    assert len(db.list_picks()) == 2          # all four edges are at DraftKings; only two are taken
    tracker.generate(now=NOW + timedelta(hours=1), sports=("nba",))
    assert len(db.list_picks()) == 2          # the cap is per day, so a second run adds nothing


def test_summary_breaks_results_down_by_book():
    db.add_pick(pick(1))
    db.add_pick(pick(2, book="hardrockbet", pick_key="e2|spreads|"))
    s = tracker.summary()
    assert set(s["by_book"]) == {"draftkings", "hardrockbet"} and s["by_book"]["hardrockbet"]["picks"] == 1
    assert s["rules"]["max_per_book_per_day"] == config.TRACKER_MAX_PER_BOOK
    assert "fair_prob" in s["recent"][0] and "sample_n" in s["recent"][0]
