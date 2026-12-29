from datetime import datetime, timedelta, timezone

from jaiden import tracker
from jaiden.store import db

NOW = datetime(2026, 12, 30, 17, 0, tzinfo=timezone.utc)


def _add(i, note, price=100):
    pick_id = db.add_pick({"pick_key": f"k{i}", "sport": "nfl", "kind": "prop", "event_id": f"e{i}", "event": "A @ B",
                           "home": "B", "away": "A", "commence_time": (NOW - timedelta(days=10)).isoformat(),
                           "market": "player_receptions", "player": f"P{i}", "stat": "receptions", "selection": "Over",
                           "point": 2.5, "book": "draftkings", "price": price, "fair_prob": 0.5, "fair_odds": 100,
                           "fair_source": "pinnacle", "ev_pct": 2.0})
    db.update_pick(pick_id, {"result": "void", "actual": 0.0, "units": 0.0, "graded_at": NOW.isoformat(),
                             "grade_note": note})
    return pick_id


def test_only_late_voids_are_corrected(monkeypatch):
    late = f"{db.LATE_VOID} (waiting: no row yet)"
    win, loss, missing, real = _add(1, late), _add(2, late), _add(3, late), _add(4, "did not play")
    answers = {"P1": ("win", 5.0, None), "P2": ("loss", 1.0, None), "P3": None, "P4": ("win", 9.0, None)}
    monkeypatch.setattr(tracker, "grade_prop", lambda p: answers[p["player"]])

    preview = tracker.regrade_voids(now=NOW)
    assert preview["record"] == {"win": 1, "loss": 1, "push": 0} and preview["units"] == 0.0
    assert [r["id"] for r in preview["still_void"]] == [missing]
    assert {r["result"] for r in db.list_picks()} == {"void"}                 # preview changes nothing

    assert tracker.regrade_voids(apply=True, now=NOW)["count"] == 2
    rows = {r["id"]: r for r in db.list_picks()}
    assert (rows[win]["result"], rows[loss]["result"]) == ("win", "loss")
    assert rows[win]["grade_note"].startswith("Corrected Dec 30, 2026")
    assert rows[missing]["result"] == rows[real]["result"] == "void"
    assert db.verify_pick_chain()["ok"]
    assert tracker.regrade_voids(apply=True, now=NOW)["count"] == 0
    assert not db.correct_void(real, {"result": "loss"})
