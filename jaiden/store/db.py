"""SQLite persistence: profile, bet log, odds snapshots, chat→session map, HTTP cache."""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from jaiden import config

log = logging.getLogger("jaiden.db")

_lock = threading.RLock()
_initialized: set[str] = set()

SCHEMA = """
CREATE TABLE IF NOT EXISTS profile (
    user_id TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    placed_at TEXT NOT NULL,
    sport TEXT NOT NULL,
    event TEXT NOT NULL,
    event_id TEXT,
    commence_time TEXT,
    market TEXT NOT NULL,
    selection TEXT NOT NULL,
    line REAL,
    odds INTEGER NOT NULL,
    stake REAL NOT NULL,
    book TEXT,
    closing_odds INTEGER,
    closing_line REAL,
    result TEXT DEFAULT 'pending',
    profit REAL,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS odds_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    taken_at TEXT NOT NULL,
    sport TEXT NOT NULL,
    event_id TEXT NOT NULL,
    commence_time TEXT,
    home TEXT,
    away TEXT,
    book TEXT NOT NULL,
    market TEXT NOT NULL,
    outcome TEXT NOT NULL,
    price INTEGER,
    point REAL
);
CREATE INDEX IF NOT EXISTS idx_snap_event ON odds_snapshots(event_id, market, taken_at);
CREATE TABLE IF NOT EXISTS chats (
    chat_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    session_id TEXT,
    title TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS http_cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    age_confirmed_at TEXT,
    plan TEXT NOT NULL DEFAULT 'free',
    stripe_customer_id TEXT,
    stripe_subscription_id TEXT,
    subscription_status TEXT,
    current_period_start TEXT,
    current_period_end TEXT,
    had_trial INTEGER NOT NULL DEFAULT 0,
    is_admin INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_users_customer ON users(stripe_customer_id);
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS password_resets (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    expires_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    chat_id TEXT,
    created_at TEXT NOT NULL,
    plan TEXT,
    agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_user ON usage(user_id, created_at);
CREATE TABLE IF NOT EXISTS stripe_events (
    id TEXT PRIMARY KEY,
    type TEXT,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_stores (
    user_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_usage (
    month TEXT NOT NULL,
    api TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    remaining INTEGER,
    PRIMARY KEY (month, api)
);
"""

DEFAULT_PROFILE: dict[str, Any] = {
    "name": "",
    "sports": ["nfl", "nba", "mlb", "nhl"],
    "books": ["draftkings", "fanduel", "betmgm", "caesars"],
    "bankroll": 1000.0,
    "unit_size": 10.0,
    "kelly_fraction": 0.25,
    "risk_tolerance": "moderate",  # conservative | moderate | aggressive
    "focus": ["sides", "totals", "props"],
    "favorite_teams": [],
    "state": "",
    "min_edge_pct": 2.0,
    "notes": "",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns that older databases lack (CREATE TABLE IF NOT EXISTS won't)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(chats)")}
    if "agent" not in cols:
        conn.execute("ALTER TABLE chats ADD COLUMN agent TEXT")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = config.DB_PATH
    with _lock:
        conn = _connect(path)
        try:
            if str(path) not in _initialized:
                conn.executescript(SCHEMA)
                _migrate(conn)
                _initialized.add(str(path))
            yield conn
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------- profile
def get_profile(user_id: str = "default") -> dict[str, Any]:
    with connect() as c:
        row = c.execute("SELECT data FROM profile WHERE user_id=?", (user_id,)).fetchone()
    data = dict(DEFAULT_PROFILE)
    if row:
        data.update(json.loads(row["data"]))
        if sorted(data.get("sports") or []) == ["mlb", "nba", "nfl"]:  # saved before NHL existed: old default
            data["sports"] = list(DEFAULT_PROFILE["sports"])
    return data


def update_profile(changes: dict[str, Any], user_id: str = "default") -> dict[str, Any]:
    data = get_profile(user_id)
    for k, v in changes.items():
        if k in DEFAULT_PROFILE and v is not None:
            data[k] = v
    with connect() as c:
        c.execute(
            "INSERT INTO profile(user_id, data, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
            (user_id, json.dumps(data), now_iso()),
        )
    return data


# ---------------------------------------------------------------- bets
BET_FIELDS = (
    "sport", "event", "event_id", "commence_time", "market", "selection", "line", "odds",
    "stake", "book", "closing_odds", "closing_line", "result", "profit", "notes",
)


def add_bet(bet: dict[str, Any], user_id: str = "default") -> int:
    cols = [f for f in BET_FIELDS if f in bet]
    with connect() as c:
        cur = c.execute(
            f"INSERT INTO bets(user_id, placed_at, {', '.join(cols)}) VALUES(?, ?, {', '.join('?' for _ in cols)})",
            (user_id, now_iso(), *[bet[f] for f in cols]),
        )
        return int(cur.lastrowid)


def update_bet(bet_id: int, changes: dict[str, Any], user_id: str = "default") -> dict[str, Any] | None:
    cols = [f for f in BET_FIELDS if f in changes]
    with connect() as c:
        if cols:
            c.execute(
                f"UPDATE bets SET {', '.join(f'{f}=?' for f in cols)} WHERE id=? AND user_id=?",
                (*[changes[f] for f in cols], bet_id, user_id),
            )
        row = c.execute("SELECT * FROM bets WHERE id=? AND user_id=?", (bet_id, user_id)).fetchone()
    return dict(row) if row else None


def delete_bet(bet_id: int, user_id: str = "default") -> bool:
    with connect() as c:
        cur = c.execute("DELETE FROM bets WHERE id=? AND user_id=?", (bet_id, user_id))
        return cur.rowcount > 0


def list_bets(user_id: str = "default", status: str | None = None) -> list[dict[str, Any]]:
    q = "SELECT * FROM bets WHERE user_id=?"
    args: list[Any] = [user_id]
    if status == "pending":
        q += " AND result='pending'"
    elif status == "settled":
        q += " AND result!='pending'"
    q += " ORDER BY placed_at DESC"
    with connect() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


# ---------------------------------------------------------------- odds snapshots
def save_snapshots(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    taken = now_iso()
    with connect() as c:
        c.executemany(
            "INSERT INTO odds_snapshots(taken_at, sport, event_id, commence_time, home, away, book, market, outcome, price, point) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    r.get("taken_at", taken), r["sport"], r["event_id"], r.get("commence_time"), r.get("home"),
                    r.get("away"), r["book"], r["market"], r["outcome"], r.get("price"), r.get("point"),
                )
                for r in rows
            ],
        )
    return len(rows)


def get_snapshots(event_id: str, market: str | None = None) -> list[dict[str, Any]]:
    q = "SELECT * FROM odds_snapshots WHERE event_id=?"
    args: list[Any] = [event_id]
    if market:
        q += " AND market=?"
        args.append(market)
    q += " ORDER BY taken_at"
    with connect() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def find_snapshot_events(team: str, sport: str | None = None) -> list[dict[str, Any]]:
    like = f"%{team.lower()}%"
    q = ("SELECT event_id, sport, home, away, commence_time, MAX(taken_at) AS last_seen FROM odds_snapshots "
         "WHERE (lower(home) LIKE ? OR lower(away) LIKE ?)")
    args: list[Any] = [like, like]
    if sport:
        q += " AND sport=?"
        args.append(sport)
    q += " GROUP BY event_id ORDER BY commence_time DESC LIMIT 10"
    with connect() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


# ---------------------------------------------------------------- chats
def create_chat(chat_id: str, user_id: str, title: str, agent: str | None = None) -> None:
    with connect() as c:
        c.execute(
            "INSERT OR IGNORE INTO chats(chat_id, user_id, title, created_at, agent) VALUES(?,?,?,?,?)",
            (chat_id, user_id, title, now_iso(), agent),
        )


def set_chat_session(chat_id: str, session_id: str) -> None:
    with connect() as c:
        c.execute("UPDATE chats SET session_id=? WHERE chat_id=?", (session_id, chat_id))


def get_chat(chat_id: str) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
    return dict(row) if row else None


def list_chats(user_id: str = "default") -> list[dict[str, Any]]:
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM chats WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (user_id,)).fetchall()]


def add_message(chat_id: str, role: str, content: str) -> None:
    with connect() as c:
        c.execute("INSERT INTO messages(chat_id, role, content, created_at) VALUES(?,?,?,?)",
                  (chat_id, role, content, now_iso()))


def get_messages(chat_id: str) -> list[dict[str, Any]]:
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT role, content, created_at FROM messages WHERE chat_id=? ORDER BY id", (chat_id,)).fetchall()]


# ---------------------------------------------------------------- cache
def cache_get(key: str) -> Any | None:
    with connect() as c:
        row = c.execute("SELECT value, expires_at FROM http_cache WHERE key=?", (key,)).fetchone()
    if row and row["expires_at"] > time.time():
        return json.loads(row["value"])
    return None


def cache_get_many(keys: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    now = time.time()
    with connect() as c:
        for i in range(0, len(keys), 500):
            part = keys[i:i + 500]
            q = f"SELECT key, value, expires_at FROM http_cache WHERE key IN ({','.join('?' * len(part))})"
            for row in c.execute(q, part):
                if row["expires_at"] > now:
                    out[row["key"]] = json.loads(row["value"])
    return out


def cache_set(key: str, value: Any, ttl: float) -> None:
    """Cache a value. Caching is optional: oversized values are skipped and write errors (e.g. a full disk)
    are logged, never raised."""
    body = json.dumps(value)
    if len(body) > MAX_CACHE_VALUE:
        log.warning("not caching %s: %d bytes is over the %d-byte limit", key[:120], len(body), MAX_CACHE_VALUE)
        return
    try:
        with connect() as c:
            c.execute(
                "INSERT INTO http_cache(key, value, expires_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, expires_at=excluded.expires_at",
                (key, body, time.time() + ttl),
            )
    except sqlite3.OperationalError as e:
        log.warning("could not cache %s: %s", key[:120], e)


# ---------------------------------------------------------------- API usage
def record_api_usage(api: str, used: int, remaining: int | None) -> None:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    with connect() as c:
        c.execute(
            "INSERT INTO api_usage(month, api, used, remaining) VALUES(?,?,?,?) "
            "ON CONFLICT(month, api) DO UPDATE SET used=used+excluded.used, "
            "remaining=COALESCE(excluded.remaining, remaining)",
            (month, api, used, remaining),
        )


def get_api_usage(api: str) -> dict[str, Any]:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    with connect() as c:
        row = c.execute("SELECT used, remaining FROM api_usage WHERE month=? AND api=?", (month, api)).fetchone()
    return {"month": month, "used": row["used"] if row else 0, "remaining": row["remaining"] if row else None}


# ---------------------------------------------------------------- users (saas mode)
def create_user(user_id: str, email: str, password_hash: str, is_admin: bool = False) -> dict[str, Any]:
    with connect() as c:
        c.execute(
            "INSERT INTO users(id, email, password_hash, created_at, age_confirmed_at, is_admin) VALUES(?,?,?,?,?,?)",
            (user_id, email, password_hash, now_iso(), now_iso(), int(is_admin)),
        )
    return get_user(user_id)  # type: ignore[return-value]


def get_user(user_id: str) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return dict(row) if row else None


def get_user_by_email(email: str) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
    return dict(row) if row else None


def get_user_by_customer(customer_id: str) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM users WHERE stripe_customer_id=?", (customer_id,)).fetchone()
    return dict(row) if row else None


USER_FIELDS = ("password_hash", "plan", "stripe_customer_id", "stripe_subscription_id", "subscription_status",
               "current_period_start", "current_period_end", "had_trial", "is_admin")


def update_user(user_id: str, **changes: Any) -> dict[str, Any] | None:
    cols = [k for k in changes if k in USER_FIELDS]
    if cols:
        with connect() as c:
            c.execute(f"UPDATE users SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                      (*[changes[k] for k in cols], user_id))
    return get_user(user_id)


def list_users(limit: int = 50) -> list[dict[str, Any]]:
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT id, email, created_at, plan, subscription_status, current_period_end, is_admin FROM users "
            "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]


def plan_counts() -> dict[str, int]:
    with connect() as c:
        return {r["plan"]: r["n"] for r in c.execute("SELECT plan, COUNT(*) n FROM users GROUP BY plan").fetchall()}


# auth sessions and password resets store only a hash of the token
def add_auth_session(token_hash: str, user_id: str, expires_at: float) -> None:
    with connect() as c:
        c.execute("INSERT INTO auth_sessions(token_hash, user_id, created_at, expires_at) VALUES(?,?,?,?)",
                  (token_hash, user_id, now_iso(), expires_at))


def get_auth_session(token_hash: str) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM auth_sessions WHERE token_hash=?", (token_hash,)).fetchone()
    return dict(row) if row else None


def touch_auth_session(token_hash: str, expires_at: float) -> None:
    with connect() as c:
        c.execute("UPDATE auth_sessions SET expires_at=? WHERE token_hash=?", (expires_at, token_hash))


def delete_auth_session(token_hash: str) -> None:
    with connect() as c:
        c.execute("DELETE FROM auth_sessions WHERE token_hash=?", (token_hash,))


def delete_user_sessions(user_id: str) -> None:
    with connect() as c:
        c.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))


def add_password_reset(token_hash: str, user_id: str, expires_at: float) -> None:
    with connect() as c:
        c.execute("INSERT INTO password_resets(token_hash, user_id, expires_at) VALUES(?,?,?)",
                  (token_hash, user_id, expires_at))


def use_password_reset(token_hash: str) -> str | None:
    """Mark a reset token used and return its user id, or None if unknown, used or expired."""
    with connect() as c:
        row = c.execute("SELECT * FROM password_resets WHERE token_hash=?", (token_hash,)).fetchone()
        if not row or row["used"] or row["expires_at"] < time.time():
            return None
        c.execute("UPDATE password_resets SET used=1 WHERE token_hash=?", (token_hash,))
        return row["user_id"]


# ---------------------------------------------------------------- question usage
def record_question(user_id: str, chat_id: str | None, plan: str | None, agent: str | None) -> None:
    with connect() as c:
        c.execute("INSERT INTO usage(user_id, chat_id, created_at, plan, agent) VALUES(?,?,?,?,?)",
                  (user_id, chat_id, now_iso(), plan, agent))


def count_questions(user_id: str | None, since_iso: str) -> int:
    with connect() as c:
        if user_id is None:
            row = c.execute("SELECT COUNT(*) n FROM usage WHERE created_at >= ?", (since_iso,)).fetchone()
        else:
            row = c.execute("SELECT COUNT(*) n FROM usage WHERE user_id=? AND created_at >= ?",
                            (user_id, since_iso)).fetchone()
    return int(row["n"])


def questions_by_agent(since_iso: str) -> dict[str, int]:
    with connect() as c:
        return {(r["agent"] or "unknown"): r["n"] for r in c.execute(
            "SELECT agent, COUNT(*) n FROM usage WHERE created_at >= ? GROUP BY agent", (since_iso,)).fetchall()}


# ---------------------------------------------------------------- stripe webhook idempotency
def stripe_event_seen(event_id: str, event_type: str) -> bool:
    """Record a webhook event id; True if it was already processed."""
    with connect() as c:
        cur = c.execute("INSERT OR IGNORE INTO stripe_events(id, type, received_at) VALUES(?,?,?)",
                        (event_id, event_type, now_iso()))
        return cur.rowcount == 0


# ---------------------------------------------------------------- per-user memory stores
def get_memory_store(user_id: str) -> str | None:
    with connect() as c:
        row = c.execute("SELECT store_id FROM memory_stores WHERE user_id=?", (user_id,)).fetchone()
    return row["store_id"] if row else None


def set_memory_store(user_id: str, store_id: str) -> None:
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO memory_stores(user_id, store_id) VALUES(?,?)", (user_id, store_id))


def subscription_counts() -> dict[tuple[str, str], int]:
    """(plan, subscription_status) -> number of users, for revenue figures on the admin page."""
    with connect() as c:
        return {(r["plan"], r["subscription_status"] or ""): r["n"] for r in c.execute(
            "SELECT plan, subscription_status, COUNT(*) n FROM users GROUP BY plan, subscription_status").fetchall()}


def backup_to(target: Path) -> None:
    """Consistent copy of the database using SQLite's online backup (safe while the app is running).

    The HTTP cache is dropped from the copy (it rebuilds itself), except stored historical game lines.
    """
    tmp = target.with_suffix(".tmp")
    with connect() as c:
        dst = sqlite3.connect(tmp)
        try:
            c.backup(dst)
            dst.execute("DELETE FROM http_cache WHERE key NOT LIKE 'espnline:%'")
            dst.commit()
            dst.execute("VACUUM")
        finally:
            dst.close()
    tmp.replace(target)


BIG_BACKUP_BYTES = 200 * 1024 * 1024
MAX_CACHE_VALUE = 2 * 1024 * 1024  # never cache a single value bigger than this
LOW_DISK_BYTES = 100 * 1024 * 1024


def disk_usage() -> dict[str, float]:
    """Usage of the disk holding the database, in MB."""
    u = shutil.disk_usage(config.DB_PATH.parent)
    return {"total_mb": round(u.total / 1e6), "used_mb": round(u.used / 1e6), "free_mb": round(u.free / 1e6)}


def prune_cache(vacuum: bool = True, batch: int = 25) -> dict[str, Any]:
    """Free disk space, in an order that works even when the disk is already full. Never raises.

    1. Delete files that need no free space to remove: an oversized backup, leftover temp files, and
       (only when space is low) downloaded CSVs, which are fetched again on demand.
    2. Delete expired, oversized and old raw-schedule cache rows a few at a time, checkpointing the
       write-ahead log after each batch so SQLite never needs more than a few MB to make progress.
    3. VACUUM so the file actually shrinks.
    """
    out: dict[str, Any] = {"files_removed": [], "rows_removed": 0, "errors": []}
    try:
        out["free_mb_before"] = disk_usage()["free_mb"]
    except OSError:
        pass
    folder = config.DB_PATH.parent
    try:
        backup = config.DB_PATH.with_name(config.DB_PATH.stem + ".backup.db")
        low = shutil.disk_usage(folder).free < LOW_DISK_BYTES
        # an oversized backup always goes; any backup goes when space is low (the nightly job remakes it)
        if backup.exists() and (low or backup.stat().st_size > BIG_BACKUP_BYTES):
            backup.unlink()
            out["files_removed"].append(backup.name)
        for f in folder.glob(config.DB_PATH.stem + "*.tmp"):
            f.unlink()
            out["files_removed"].append(f.name)
        if low and config.CACHE_DIR.exists():
            for f in config.CACHE_DIR.glob("*.csv"):
                f.unlink()
                out["files_removed"].append(f"data_cache/{f.name}")
    except OSError as e:
        out["errors"].append(f"file cleanup: {e}")

    where = ("expires_at <= ? OR key LIKE 'json:%/teams/%/schedule%' "
             "OR (length(value) > ? AND key NOT LIKE 'espnline:%' AND key NOT LIKE 'espnseason:%')")
    try:
        with connect() as c:
            ids = [r[0] for r in c.execute(f"SELECT rowid FROM http_cache WHERE {where}",
                                           (time.time(), MAX_CACHE_VALUE // 2))]
    except Exception as e:
        out["errors"].append(f"listing cache rows: {e}")
        ids = []
    failures = 0
    for i in range(0, len(ids), batch):
        part = ids[i:i + batch]
        try:
            with connect() as c:
                c.execute(f"DELETE FROM http_cache WHERE rowid IN ({','.join('?' * len(part))})", part)
            with connect() as c:
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            out["rows_removed"] += len(part)
        except Exception as e:
            failures += 1
            if failures <= 3:
                out["errors"].append(f"deleting cache rows: {e}")
            if failures > 20:
                break
    if vacuum and out["rows_removed"]:
        try:
            with connect() as c:
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                c.execute("VACUUM")
            out["vacuumed"] = True
        except Exception as e:  # freed pages are reused anyway
            out["errors"].append(f"vacuum: {e}")
    try:
        out["free_mb_after"] = disk_usage()["free_mb"]
    except OSError:
        pass
    if not out["errors"]:
        out.pop("errors")
    return out
    backup = config.DB_PATH.with_name(config.DB_PATH.stem + ".backup.db")
    try:
        if backup.exists() and backup.stat().st_size > BIG_BACKUP_BYTES:
            backup.unlink()
            out["removed_big_backup"] = True
    except OSError as e:  # pragma: no cover
        out["backup_error"] = str(e)
    if vacuum and (out["expired"] or out["raw_schedules"]):
        try:
            with connect() as c:
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                c.execute("VACUUM")
            out["vacuumed"] = True
        except Exception as e:  # pragma: no cover - not enough free space to rebuild the file; rows are freed anyway
            out["vacuum_error"] = str(e)
    return out
