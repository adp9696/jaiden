"""SQLite persistence: profile, bet log, odds snapshots, chat→session map, HTTP cache."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from jaiden import config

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
    "sports": ["nfl", "nba", "mlb"],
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


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = config.DB_PATH
    with _lock:
        conn = _connect(path)
        try:
            if str(path) not in _initialized:
                conn.executescript(SCHEMA)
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
def create_chat(chat_id: str, user_id: str, title: str) -> None:
    with connect() as c:
        c.execute(
            "INSERT OR IGNORE INTO chats(chat_id, user_id, title, created_at) VALUES(?,?,?,?)",
            (chat_id, user_id, title, now_iso()),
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


def cache_set(key: str, value: Any, ttl: float) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO http_cache(key, value, expires_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, expires_at=excluded.expires_at",
            (key, json.dumps(value), time.time() + ttl),
        )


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
