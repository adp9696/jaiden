"""Everything that grows over time is capped: snapshots, rolled-up closing lines, sessions, backups, disk guard."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pandas as pd

from jaiden import scheduler
from jaiden.data import history
from jaiden.store import db


def iso(dt):
    return dt.isoformat(timespec="seconds")


def snap_rows(event="e1", home="BOS", away="NYK", commence="2099-01-01T00:00:00Z", taken=None,
              spreads=(-3.5, -4.0, -4.5), total=220.5, extra_markets=()):
    rows = []
    for book, sp in zip(("dk", "fd", "mgm"), spreads):
        base = {"sport": "nba", "event_id": event, "commence_time": commence, "home": home, "away": away, "book": book}
        if taken:
            base["taken_at"] = taken
        rows += [dict(base, market="spreads", outcome=home, price=-110, point=sp),
                 dict(base, market="spreads", outcome=away, price=-110, point=-sp),
                 dict(base, market="totals", outcome="Over", price=-110, point=total),
                 dict(base, market="totals", outcome="Under", price=-110, point=total),
                 dict(base, market="h2h", outcome=home, price=-150 - 10 * len(rows) // 5),
                 dict(base, market="h2h", outcome=away, price=130)]
        for m in extra_markets:
            rows.append(dict(base, market=m, outcome="Some Player|Over", price=-115, point=24.5))
    return rows


def count(table="odds_snapshots"):
    with db.connect() as c:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_props_never_stored_and_tool_saves_are_throttled():
    rows = snap_rows(extra_markets=("player_points", "batter_hits"))
    assert db.save_snapshots(rows, min_gap_minutes=30) == 18  # 3 books x 6 game rows, no props
    with db.connect() as c:
        assert {r[0] for r in c.execute("SELECT DISTINCT market FROM odds_snapshots")} == {"h2h", "spreads", "totals"}
    assert db.save_snapshots(rows, min_gap_minutes=30) == 0  # same event+markets just stored
    assert db.save_snapshots(snap_rows(event="e2"), min_gap_minutes=30) == 18  # a different event is fine
    assert db.save_snapshots(rows) == 18  # the scheduler always saves
    assert count() == 18 * 3


def test_old_event_gap_allows_a_new_tool_snapshot():
    old = iso(datetime.now(timezone.utc) - timedelta(minutes=45))
    db.save_snapshots(snap_rows(taken=old))
    assert db.save_snapshots(snap_rows(), min_gap_minutes=30) == 18


def test_rollup_expiry_and_history_use_closing_lines():
    now = datetime.now(timezone.utc)
    commence = (now - timedelta(days=3)).replace(hour=18, minute=0, second=0, microsecond=0)
    ct = commence.strftime("%Y-%m-%dT%H:%M:%SZ")
    # early snapshot (different numbers) and the last pre-game one: medians of -4.0/-4.5/-5.0 and total 221
    db.save_snapshots(snap_rows(event="recent", commence=ct, taken=iso(commence - timedelta(hours=5)),
                                spreads=(-1, -1, -1), total=200.0))
    db.save_snapshots(snap_rows(event="recent", commence=ct, taken=iso(commence - timedelta(minutes=20)),
                                spreads=(-4.0, -4.5, -5.0), total=221.0))
    ancient = (now - timedelta(days=20)).replace(hour=18, minute=0, second=0, microsecond=0)
    db.save_snapshots(snap_rows(event="ancient", home="LAL", away="GS", commence=ancient.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                taken=iso(ancient - timedelta(hours=1)), spreads=(2.5, 2.5, 3.5), total=230.0))
    db.save_snapshots(snap_rows(event="upcoming", commence="2099-01-01T00:00:00Z"))
    before = count()
    out = db.maintenance()
    assert out["closing_lines"] == 2  # recent + ancient; the upcoming game is not finished
    with db.connect() as c:
        cl = {r["event_id"]: dict(r) for r in c.execute("SELECT * FROM closing_lines")}
    assert cl["recent"]["spread"] == -4.5 and cl["recent"]["total"] == 221.0 and cl["recent"]["home_ml"] is not None
    assert cl["ancient"]["spread"] == 2.5 and cl["ancient"]["total"] == 230.0
    assert out["snapshots_expired"] == 18 and count() == before - 18  # only the 20-day-old rows went
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM odds_snapshots WHERE event_id='ancient'").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM odds_snapshots WHERE event_id IN ('recent','upcoming')").fetchone()[0] > 0
    assert db.maintenance()["closing_lines"] == 0  # idempotent

    # trend history still sees the old game's closing line after its snapshots are gone
    day = lambda dt: pd.Timestamp(dt).tz_convert("America/New_York").tz_localize(None)
    g = pd.DataFrame([
        {"home": "LAL", "away": "GS", "date": day(ancient), "home_spread": -9.0, "total_line": 100.0},
        {"home": "BOS", "away": "NYK", "date": day(commence), "home_spread": -9.0, "total_line": 100.0},
        {"home": "MIA", "away": "ORL", "date": day(commence), "home_spread": -2.0, "total_line": 210.0},
    ])
    out = history._attach_closing_lines(g, "nba")
    assert list(out["home_spread"]) == [2.5, -4.5, -2.0] and list(out["total_line"]) == [230.0, 221.0, 210.0]


def test_expired_sessions_and_resets_are_deleted():
    now = datetime.now(timezone.utc).timestamp()
    with db.connect() as c:
        c.execute("INSERT INTO auth_sessions VALUES('old','u',?,?)", (iso(datetime.now(timezone.utc)), now - 10))
        c.execute("INSERT INTO auth_sessions VALUES('live','u',?,?)", (iso(datetime.now(timezone.utc)), now + 1000))
        c.execute("INSERT INTO password_resets VALUES('used','u',?,1)", (now + 1000,))
        c.execute("INSERT INTO password_resets VALUES('fresh','u',?,0)", (now + 1000,))
    out = db.maintenance()
    assert out["sessions_expired"] == 1 and out["resets_expired"] == 1
    with db.connect() as c:
        assert [r[0] for r in c.execute("SELECT token_hash FROM auth_sessions")] == ["live"]
        assert [r[0] for r in c.execute("SELECT token_hash FROM password_resets")] == ["fresh"]


def test_low_disk_skips_optional_writes(monkeypatch):
    mb = 1024 * 1024
    monkeypatch.setattr(db, "_free_bytes", lambda: 30 * mb)
    assert db.save_snapshots(snap_rows(), min_gap_minutes=30) == 0  # tool writes stop under 50 MB
    assert db.save_snapshots(snap_rows(event="sched")) == 18  # the scheduler keeps going until 20 MB
    monkeypatch.setattr(db, "_free_bytes", lambda: 10 * mb)
    assert db.save_snapshots(snap_rows(event="sched2")) == 0
    assert count() == 18


def test_disk_guard_cleans_up_only_when_space_is_low(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "prune_cache", lambda *a, **k: calls.append("prune") or {})
    monkeypatch.setattr(db, "expire_snapshots", lambda days=14, **k: calls.append(f"expire{days}") or 0)
    monkeypatch.setattr(db, "disk_usage", lambda: {"total_mb": 5000, "used_mb": 2000, "free_mb": 3000})
    assert scheduler.disk_guard() is False and calls == []
    monkeypatch.setattr(db, "disk_usage", lambda: {"total_mb": 5000, "used_mb": 4400, "free_mb": 600})  # under 15%
    assert scheduler.disk_guard() is True and calls == ["prune", "expire3"]
    calls.clear()
    monkeypatch.setattr(db, "disk_usage", lambda: {"total_mb": 1000, "used_mb": 880, "free_mb": 120})  # under 150 MB
    assert scheduler.disk_guard() is True


def test_vacuum_is_skipped_when_there_is_no_room(monkeypatch):
    db.cache_set("json:x", {"a": "y" * 1000}, -1)
    monkeypatch.setattr(db, "_free_bytes", lambda: 1024)
    out = db.prune_cache()
    assert out["rows_removed"] == 1 and "vacuumed" not in out and "vacuum_skipped" in out and "errors" not in out


def test_backup_is_small_and_skipped_on_a_nearly_full_disk(monkeypatch, tmp_path):
    db.save_snapshots(snap_rows())
    db.add_message("c1", "user", "keep me")
    db.cache_set("espnline:nba:1", {"total_line": 220.5}, 10_000)
    db.cache_set("json:other", {"a": 1}, 10_000)
    with db.connect() as c:
        c.execute("INSERT INTO closing_lines VALUES('nba','x','BOS','NYK','2026-01-01T00:00:00Z',-3.5,220.5,-150)")
    target = tmp_path / "b.db"
    assert db.backup_to(target) is True
    b = sqlite3.connect(target)
    assert b.execute("SELECT COUNT(*) FROM odds_snapshots").fetchone()[0] == 0
    assert b.execute("SELECT content FROM messages").fetchone()[0] == "keep me"
    assert b.execute("SELECT COUNT(*) FROM closing_lines").fetchone()[0] == 1
    assert [r[0] for r in b.execute("SELECT key FROM http_cache")] == ["espnline:nba:1"]
    b.close()
    monkeypatch.setattr(db, "_free_bytes", lambda: 10 * 1024 * 1024)
    other = tmp_path / "c.db"
    assert db.backup_to(other) is False and not other.exists()


def test_storage_report_for_the_admin_page():
    db.save_snapshots(snap_rows())
    rep = db.storage_report()
    assert rep["rows"]["odds_snapshots"] == 18 and rep["disk"]["free_mb"] > 0 and rep["db_mb"] >= 0


def test_emergency_reserve_is_released_for_cleanup_and_rebuilt(monkeypatch):
    mb = 1024 * 1024
    monkeypatch.setattr(db, "RESERVE_BYTES", 2 * mb)
    assert db.ensure_reserve() is True and db._reserve_path().stat().st_size == 2 * mb
    db.cache_set("json:x", {"a": 1}, -1)  # something for the cleanup to remove
    real = db._free_bytes
    state = {"low": True}
    monkeypatch.setattr(db, "_free_bytes", lambda: (10 * mb if db._reserve_path().exists() else 5 * mb)
                        if state["low"] else real())
    out = db.prune_cache()
    assert "disk_reserve.bin" in out["files_removed"] and out["rows_removed"] == 1
    assert db._reserve_path().exists() is False  # not rebuilt while the disk is still tight
    state["low"] = False
    assert db.ensure_reserve() is True
    monkeypatch.setattr(db, "_free_bytes", lambda: 1 * mb)  # not enough room: never create one
    db._reserve_path().unlink()
    assert db.ensure_reserve() is False and not db._reserve_path().exists()
