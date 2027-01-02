"""SQLite persistence: profile, bet log, odds snapshots, chat→session map, HTTP cache."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
CREATE TABLE IF NOT EXISTS picks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pick_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    sport TEXT NOT NULL,
    kind TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event TEXT,
    home TEXT,
    away TEXT,
    commence_time TEXT NOT NULL,
    market TEXT NOT NULL,
    player TEXT,
    stat TEXT,
    selection TEXT NOT NULL,
    point REAL,
    book TEXT NOT NULL,
    price INTEGER NOT NULL,
    fair_prob REAL,
    fair_odds INTEGER,
    fair_source TEXT,
    ev_pct REAL,
    model_prob REAL,
    model_ev_pct REAL,
    sample_n INTEGER,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL,
    close_at TEXT,
    close_fair_prob REAL,
    close_point REAL,
    clv_pct REAL,
    close_note TEXT,
    result TEXT NOT NULL DEFAULT 'pending',
    actual REAL,
    units REAL,
    graded_at TEXT,
    grade_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_picks_commence ON picks(commence_time);
CREATE INDEX IF NOT EXISTS idx_picks_result ON picks(result);
CREATE TABLE IF NOT EXISTS closing_lines (
    sport TEXT NOT NULL,
    event_id TEXT NOT NULL,
    home TEXT,
    away TEXT,
    commence_time TEXT,
    spread REAL,
    total REAL,
    home_ml INTEGER,
    PRIMARY KEY (sport, event_id)
);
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
CREATE TABLE IF NOT EXISTS waitlist (
    email TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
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
    agent TEXT,
    cost_cents INTEGER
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
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_id INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    sport TEXT NOT NULL,
    weights TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_models_user ON models(user_id, status);
CREATE TABLE IF NOT EXISTS api_usage (
    month TEXT NOT NULL,
    api TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    remaining INTEGER,
    PRIMARY KEY (month, api)
);
"""

FOCUS_OPTIONS = ("sides", "totals", "props", "futures", "live")


def clean_profile(data: dict[str, Any]) -> dict[str, Any]:
    """Make the preference lists mean the same thing to the form, the agent and the matching code."""
    from jaiden import books, config
    from jaiden.data import teams

    if "books" in data:
        data["books"] = books.normalize_list(data["books"] if isinstance(data["books"], list) else [])
    if "sports" in data:
        data["sports"] = [s for s in dict.fromkeys(str(x).lower() for x in data["sports"] or []) if s in config.SPORTS]
    if "focus" in data:
        data["focus"] = [f for f in dict.fromkeys(str(x).lower() for x in data["focus"] or []) if f in FOCUS_OPTIONS]
    if "favorite_teams" in data:
        out: list[str] = []
        for t in data["favorite_teams"] or []:
            code = str(t).strip().upper()
            if code not in {c for table in teams.TEAMS.values() for c in table}:
                code = next((r for s in teams.TEAMS if (r := teams.resolve(s, str(t)))), "")
            if code and code not in out:
                out.append(code)
        data["favorite_teams"] = out
    return data


DEFAULT_PROFILE: dict[str, Any] = {
    "name": "",
    "sports": ["nfl", "nba", "mlb", "nhl"],
    "books": ["draftkings", "fanduel", "betmgm", "williamhill_us"],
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
    if "cost_cents" not in cols:
        conn.execute("ALTER TABLE chats ADD COLUMN cost_cents INTEGER")
    ucols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    if "billing_interval" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN billing_interval TEXT")
    if "cost_cents" not in {r["name"] for r in conn.execute("PRAGMA table_info(usage)")}:
        conn.execute("ALTER TABLE usage ADD COLUMN cost_cents INTEGER")
    pcols = {r["name"] for r in conn.execute("PRAGMA table_info(picks)")}
    for col in (*PICK_META, *PICK_CLOSE_META):
        if col not in pcols:
            conn.execute(f"ALTER TABLE picks ADD COLUMN {col} TEXT")
    bcols = {r["name"] for r in conn.execute("PRAGMA table_info(bets)")}
    for col, typ in (("player", "TEXT"), ("stat", "TEXT"), ("home", "TEXT"), ("away", "TEXT"),
                     ("close_fair_prob", "REAL"), ("grade_note", "TEXT")):
        if col not in bcols:
            conn.execute(f"ALTER TABLE bets ADD COLUMN {col} {typ}")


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
        data = clean_profile(data)      # old profiles stored typed names such as "caesars"
    return data


def update_profile(changes: dict[str, Any], user_id: str = "default") -> dict[str, Any]:
    data = get_profile(user_id)
    unit = changes.get("unit_size")
    # The form asks only for the usual bet. Until someone sets a bankroll of their own it stays 100 usual bets,
    # so suggested stakes follow the bet size they gave.
    if isinstance(unit, (int, float)) and unit > 0 and changes.get("bankroll") is None \
            and data["bankroll"] == 100 * data["unit_size"]:
        data["bankroll"] = 100.0 * unit
    for k, v in changes.items():
        if k in DEFAULT_PROFILE and v is not None:
            data[k] = v
    data = clean_profile(data)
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
    "player", "stat", "home", "away", "close_fair_prob", "grade_note",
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


def pending_bets_all() -> list[dict[str, Any]]:
    """Every user's open bets (for the grader and the closing-line capture)."""
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM bets WHERE result='pending' ORDER BY commence_time").fetchall()]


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
GAME_MARKETS = ("h2h", "spreads", "totals")
SNAPSHOT_RETENTION_DAYS = 14
TOOL_WRITE_FLOOR_MB = 50  # below this much free disk, optional writes made while answering a question stop
SCHEDULER_WRITE_FLOOR_MB = 20


def _free_bytes() -> int:
    return shutil.disk_usage(config.DB_PATH.parent).free


def _low_disk(floor_mb: int) -> bool:
    try:
        return _free_bytes() < floor_mb * 1024 * 1024
    except OSError:
        return False


def save_snapshots(rows: list[dict[str, Any]], min_gap_minutes: int | None = None) -> int:
    """Store odds snapshots (game markets only: nothing reads player-prop history).

    The background scheduler saves everything (default). Tool calls made while answering a question pass
    `min_gap_minutes`: an event+market that already has a snapshot newer than that is skipped, since the
    prices are the same cached ones. Snapshots are optional: a full disk skips them instead of failing.
    """
    rows = [r for r in rows if r.get("market") in GAME_MARKETS]
    if not rows:
        return 0
    if _low_disk(TOOL_WRITE_FLOOR_MB if min_gap_minutes else SCHEDULER_WRITE_FLOOR_MB):
        log.warning("low disk space: not saving %d odds snapshot rows", len(rows))
        return 0
    taken = now_iso()
    try:
        with connect() as c:
            if min_gap_minutes:
                cutoff = (datetime.now(timezone.utc) - timedelta(minutes=min_gap_minutes)).isoformat(timespec="seconds")
                ids = sorted({r["event_id"] for r in rows})
                recent = {(r["event_id"], r["market"]) for r in c.execute(
                    f"SELECT event_id, market FROM odds_snapshots WHERE event_id IN ({','.join('?' * len(ids))}) "
                    "AND taken_at > ? GROUP BY event_id, market", [*ids, cutoff])}
                rows = [r for r in rows if (r["event_id"], r["market"]) not in recent]
                if not rows:
                    return 0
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
    except sqlite3.OperationalError as e:
        log.warning("could not save odds snapshots: %s", e)
        return 0
    return len(rows)


def rollup_closing_lines(now: datetime | None = None) -> int:
    """One small row per finished game (consensus closing spread, total, home moneyline), taken from the
    game's last pre-game snapshot. Lets old snapshots be deleted without losing the closing lines."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=1)).isoformat(timespec="seconds")
    made = 0
    with connect() as c:
        events = c.execute(
            "SELECT event_id, sport, home, away, commence_time, MAX(taken_at) AS t FROM odds_snapshots "
            "WHERE commence_time < ? AND taken_at <= commence_time GROUP BY event_id "
            "HAVING event_id NOT IN (SELECT event_id FROM closing_lines)", (cutoff,)).fetchall()
        for e in events:
            snap = c.execute("SELECT market, outcome, point, price FROM odds_snapshots WHERE event_id=? AND taken_at=?",
                             (e["event_id"], e["t"])).fetchall()

            def med(market: str, outcome: str, col: str) -> float | None:
                vals = sorted(r[col] for r in snap if r["market"] == market and r["outcome"] == outcome and r[col] is not None)
                if not vals:
                    return None
                mid = len(vals) // 2
                return float(vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2)
            ml = med("h2h", e["home"], "price")
            c.execute("INSERT OR REPLACE INTO closing_lines VALUES(?,?,?,?,?,?,?,?)",
                      (e["sport"], e["event_id"], e["home"], e["away"], e["commence_time"],
                       med("spreads", e["home"], "point"), med("totals", "Over", "point"),
                       None if ml is None else int(round(ml))))
            made += 1
    return made


def expire_snapshots(days: float = SNAPSHOT_RETENTION_DAYS, batch: int = 20000) -> int:
    """Delete snapshots older than `days` (in batches, so a tight disk is never asked for much at once)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    total = 0
    while True:
        try:
            with connect() as c:
                n = c.execute("DELETE FROM odds_snapshots WHERE id IN "
                              "(SELECT id FROM odds_snapshots WHERE taken_at < ? LIMIT ?)", (cutoff, batch)).rowcount
            with connect() as c:
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError as e:
            log.warning("could not expire odds snapshots: %s", e)
            break
        total += n
        if n < batch:
            break
    return total


def maintenance() -> dict[str, int]:
    """Nightly housekeeping for everything that grows over time."""
    out = {"closing_lines": rollup_closing_lines(), "snapshots_expired": expire_snapshots()}
    with connect() as c:
        now = time.time()
        out["sessions_expired"] = c.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (now,)).rowcount
        out["resets_expired"] = c.execute("DELETE FROM password_resets WHERE used=1 OR expires_at < ?", (now,)).rowcount
    return out


def storage_report() -> dict[str, Any]:
    """Disk, database and big-table sizes for the admin page."""
    out: dict[str, Any] = {}
    try:
        out["disk"] = disk_usage()
    except OSError:
        out["disk"] = None
    def mb(p: Path) -> float:
        try:
            return round(p.stat().st_size / 1e6, 1)
        except OSError:
            return 0.0
    out["db_mb"] = mb(config.DB_PATH)
    out["backup_mb"] = mb(config.DB_PATH.with_name(config.DB_PATH.stem + ".backup.db"))
    with connect() as c:
        out["rows"] = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                       for t in ("odds_snapshots", "closing_lines", "http_cache", "messages", "chats", "usage")}
    return out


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


def delete_chat(chat_id: str) -> None:
    """Remove a chat and its messages. The usage rows stay, so deleting chats doesn't hand questions back."""
    with connect() as c:
        c.execute("DELETE FROM messages WHERE chat_id=?", (chat_id,))
        c.execute("DELETE FROM chats WHERE chat_id=?", (chat_id,))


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
               "current_period_start", "current_period_end", "had_trial", "is_admin", "billing_interval")


def update_user(user_id: str, **changes: Any) -> dict[str, Any] | None:
    cols = [k for k in changes if k in USER_FIELDS]
    if cols:
        with connect() as c:
            c.execute(f"UPDATE users SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                      (*[changes[k] for k in cols], user_id))
    return get_user(user_id)


def add_waitlist(email: str) -> bool:
    """Save an email for the paid-plan waitlist. False when it was already there."""
    with connect() as c:
        cur = c.execute("INSERT OR IGNORE INTO waitlist(email, created_at) VALUES(?,?)", (email.strip().lower(), now_iso()))
        return cur.rowcount > 0


def list_waitlist() -> list[dict[str, Any]]:
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT email, created_at FROM waitlist ORDER BY created_at").fetchall()]


def waitlist_count() -> int:
    with connect() as c:
        return int(c.execute("SELECT COUNT(*) AS n FROM waitlist").fetchone()["n"])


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
def record_question(user_id: str, chat_id: str | None, plan: str | None, agent: str | None) -> int:
    with connect() as c:
        cur = c.execute("INSERT INTO usage(user_id, chat_id, created_at, plan, agent) VALUES(?,?,?,?,?)",
                        (user_id, chat_id, now_iso(), plan, agent))
        return int(cur.lastrowid)


def count_questions(user_id: str | None, since_iso: str, agent: str | None = None) -> int:
    sql, args = "SELECT COUNT(*) n FROM usage WHERE created_at >= ?", [since_iso]
    if user_id is not None:
        sql += " AND user_id=?"
        args.append(user_id)
    if agent is not None:
        sql += " AND agent=?"
        args.append(agent)
    with connect() as c:
        return int(c.execute(sql, args).fetchone()["n"])


def set_question_cost(usage_id: int, cents: int) -> None:
    with connect() as c:
        c.execute("UPDATE usage SET cost_cents=? WHERE id=?", (max(0, int(cents)), usage_id))


def chat_cost_cents(chat_id: str) -> int:
    with connect() as c:
        row = c.execute("SELECT cost_cents FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
    return int(row["cost_cents"] or 0) if row else 0


def set_chat_cost_cents(chat_id: str, cents: int) -> None:
    with connect() as c:
        c.execute("UPDATE chats SET cost_cents=? WHERE chat_id=?", (int(cents), chat_id))


def cost_report(since_iso: str) -> dict[str, dict[str, Any]]:
    """Per model: questions asked, questions with a measured cost, and measured spend (cents)."""
    with connect() as c:
        rows = c.execute(
            "SELECT COALESCE(agent,'unknown') agent, COUNT(*) n, COUNT(cost_cents) measured, "
            "COALESCE(SUM(cost_cents),0) cents FROM usage WHERE created_at >= ? GROUP BY agent", (since_iso,)).fetchall()
    return {r["agent"]: {"questions": r["n"], "measured": r["measured"], "cents": r["cents"]} for r in rows}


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


# ---------------------------------------------------------------- server settings
def get_setting(key: str) -> Any | None:
    with connect() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else None


def set_setting(key: str, value: Any) -> None:
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO settings(key, value, updated_at) VALUES(?,?,?)", (key, json.dumps(value), now_iso()))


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


def yearly_paying() -> dict[str, int]:
    """plan -> number of actively paying (not trialing) users on a yearly price."""
    with connect() as c:
        return {r["plan"]: r["n"] for r in c.execute(
            "SELECT plan, COUNT(*) n FROM users WHERE billing_interval='year' AND subscription_status='active' "
            "GROUP BY plan").fetchall()}


# ---------------------------------------------------------------- betting models
# A saved model's sliders never change: new sliders are a new row (same root_id, next version) with its own record, and
# the old row is marked "replaced". Deleting marks it "retired". Rows are never removed.
def _model(row: sqlite3.Row) -> dict[str, Any]:
    return {**dict(row), "weights": json.loads(row["weights"])}


def add_model(user_id: str, name: str, sport: str, weights: dict[str, int], limit: int) -> dict[str, Any] | None:
    """Save a new model, or return None when the user already has `limit` active ones."""
    with connect() as c:
        n = c.execute("SELECT COUNT(*) FROM models WHERE user_id=? AND status='active'", (user_id,)).fetchone()[0]
        if n >= limit:
            return None
        cur = c.execute("INSERT INTO models(user_id, name, sport, weights, created_at) VALUES(?,?,?,?,?)",
                        (user_id, name, sport, json.dumps(weights), now_iso()))
        c.execute("UPDATE models SET root_id=id WHERE id=?", (cur.lastrowid,))
        return _model(c.execute("SELECT * FROM models WHERE id=?", (cur.lastrowid,)).fetchone())


def get_model(model_id: int) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM models WHERE id=?", (model_id,)).fetchone()
    return _model(row) if row else None


def list_models(user_id: str | None = None, status: str = "active") -> list[dict[str, Any]]:
    sql, args = "SELECT * FROM models WHERE status=?", [status]
    if user_id is not None:
        sql, args = sql + " AND user_id=?", [*args, user_id]
    with connect() as c:
        return [_model(r) for r in c.execute(sql + " ORDER BY id DESC", args).fetchall()]


def change_model(model_id: int, name: str, weights: dict[str, int]) -> dict[str, Any] | None:
    """Rename an active model, or start its next version when the sliders changed. None if it isn't active."""
    with connect() as c:
        row = c.execute("SELECT * FROM models WHERE id=? AND status='active'", (model_id,)).fetchone()
        if not row:
            return None
        if json.loads(row["weights"]) == weights:
            c.execute("UPDATE models SET name=? WHERE id=?", (name, model_id))
            new_id = model_id
        else:
            now = now_iso()
            c.execute("UPDATE models SET status='replaced', ended_at=? WHERE id=?", (now, model_id))
            new_id = c.execute(
                "INSERT INTO models(root_id, version, user_id, name, sport, weights, created_at) VALUES(?,?,?,?,?,?,?)",
                (row["root_id"], row["version"] + 1, row["user_id"], name, row["sport"], json.dumps(weights), now)).lastrowid
        return _model(c.execute("SELECT * FROM models WHERE id=?", (new_id,)).fetchone())


def retire_model(model_id: int) -> bool:
    with connect() as c:
        return c.execute("UPDATE models SET status='retired', ended_at=? WHERE id=? AND status='active'",
                         (now_iso(), model_id)).rowcount == 1


# ---------------------------------------------------------------- track record (picks)
# Fields fixed at creation. They are covered by the hash chain, so they can never be edited without the chain breaking.
PICK_FIXED = ("created_at", "sport", "kind", "event_id", "event", "home", "away", "commence_time", "market", "player",
              "stat", "selection", "point", "book", "price", "fair_prob", "fair_odds", "fair_source", "ev_pct",
              "model_prob", "model_ev_pct", "sample_n")
# Which books set the closing price. Added later than the table, so older picks have none.
PICK_CLOSE_META = ("close_source", "close_refs")
PICK_RESULT_FIELDS = ("close_at", "close_fair_prob", "close_point", "clv_pct", "close_note", *PICK_CLOSE_META,
                      "result", "actual", "units", "graded_at", "grade_note")
# Not part of the hash, so rows from before these columns existed still verify. Written once, never updated.
PICK_META = ("method", "refs")
GENESIS = "genesis"


def pick_hash(prev_hash: str, pick: dict[str, Any]) -> str:
    body = json.dumps({k: pick.get(k) for k in PICK_FIXED}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{prev_hash}|{pick['pick_key']}|{body}".encode()).hexdigest()


def add_pick(pick: dict[str, Any]) -> int | None:
    """Append one pick to the ledger. Returns its id, or None when that event+market(+player) was already picked."""
    with connect() as c:
        if c.execute("SELECT 1 FROM picks WHERE pick_key=?", (pick["pick_key"],)).fetchone():
            return None
        row = c.execute("SELECT hash FROM picks ORDER BY id DESC LIMIT 1").fetchone()
        prev = row["hash"] if row else GENESIS
        pick = {**pick, "created_at": pick.get("created_at") or now_iso()}
        digest = pick_hash(prev, pick)
        cols = ["pick_key", *PICK_FIXED, *PICK_META, "prev_hash", "hash"]
        cur = c.execute(f"INSERT INTO picks({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                        (pick["pick_key"], *[pick.get(k) for k in (*PICK_FIXED, *PICK_META)], prev, digest))
        return int(cur.lastrowid)


def update_pick(pick_id: int, changes: dict[str, Any]) -> None:
    """Record a closing line or a result. Only result fields can change, and a graded pick is final."""
    cols = [k for k in changes if k in PICK_RESULT_FIELDS]
    if not cols:
        return
    with connect() as c:
        row = c.execute("SELECT result, close_at FROM picks WHERE id=?", (pick_id,)).fetchone()
        if not row:
            return
        if row["result"] != "pending" and any(k in cols for k in ("result", "actual", "units", "graded_at", "grade_note")):
            return  # already graded
        if row["close_at"] and "close_at" in cols:
            return  # the closing line is captured once
        c.execute(f"UPDATE picks SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                  (*[changes[k] for k in cols], pick_id))


LATE_VOID = "no final result was available after 72 hours"   # how a pick voided for missing data is noted


def correct_void(pick_id: int, changes: dict[str, Any]) -> bool:
    """The one exception to "a graded pick is final": a pick voided only because its result wasn't available can be
    graded once it is. Only result fields change, and the note on the pick says it was corrected."""
    cols = [k for k in ("result", "actual", "units", "graded_at", "grade_note") if k in changes]
    with connect() as c:
        cur = c.execute(f"UPDATE picks SET {', '.join(f'{k}=?' for k in cols)} WHERE id=? AND result='void' "
                        "AND grade_note LIKE ?", (*[changes[k] for k in cols], pick_id, LATE_VOID + "%"))
        return cur.rowcount == 1


def list_picks(where: str = "", args: tuple = (), order: str = "id", limit: int | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM picks" + (f" WHERE {where}" if where else "") + f" ORDER BY {order}"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with connect() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def verify_pick_chain() -> dict[str, Any]:
    """Recompute every hash in order. ok=False (and the first bad pick id) means a past row was altered."""
    prev, n = GENESIS, 0
    with connect() as c:
        for r in c.execute("SELECT * FROM picks ORDER BY id"):
            r = dict(r)
            if r["prev_hash"] != prev or pick_hash(prev, r) != r["hash"]:
                return {"ok": False, "picks": n, "first_bad_id": r["id"], "head": prev}
            prev, n = r["hash"], n + 1
    return {"ok": True, "picks": n, "head": prev}


BACKUP_MIN_FREE_MB = 50


def backup_to(target: Path) -> bool:
    """Copy the data worth keeping (accounts, bets, chats, profiles, closing lines, stored game lines) into a
    fresh, small database. Odds snapshots and the HTTP cache are left out: they rebuild themselves.
    Skipped (False) when the disk is nearly full. Safe while the app is running."""
    if _low_disk(BACKUP_MIN_FREE_MB):
        log.warning("low disk space: skipping the database backup")
        return False
    tmp = target.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    skip = {"odds_snapshots", "http_cache", "sqlite_sequence"}
    dst = sqlite3.connect(tmp)
    dst.row_factory = sqlite3.Row
    try:
        dst.executescript(SCHEMA)
        _migrate(dst)
        dst.execute("ATTACH DATABASE ? AS src", (str(config.DB_PATH),))
        names = [r[0] for r in dst.execute("SELECT name FROM src.sqlite_master WHERE type='table'")]
        for t in names:
            if t in skip or t.startswith("sqlite_"):
                continue
            cols = [r["name"] for r in dst.execute(f"PRAGMA main.table_info({t})")]
            have = {r["name"] for r in dst.execute(f"PRAGMA src.table_info({t})")}
            cols = [c for c in cols if c in have]
            dst.execute(f"INSERT INTO main.{t}({','.join(cols)}) SELECT {','.join(cols)} FROM src.{t}")
        dst.execute("INSERT INTO main.http_cache SELECT * FROM src.http_cache WHERE key LIKE 'espnline:%'")
        dst.commit()
        dst.execute("DETACH DATABASE src")
    except Exception:
        dst.close()
        tmp.unlink(missing_ok=True)
        raise
    dst.close()
    tmp.replace(target)
    return True


BIG_BACKUP_BYTES = 200 * 1024 * 1024
MAX_CACHE_VALUE = 2 * 1024 * 1024  # never cache a single value bigger than this
LOW_DISK_BYTES = 100 * 1024 * 1024


def disk_usage() -> dict[str, float]:
    """Usage of the disk holding the database, in MB."""
    u = shutil.disk_usage(config.DB_PATH.parent)
    return {"total_mb": round(u.total / 1e6), "used_mb": round(u.used / 1e6), "free_mb": round(u.free / 1e6)}


RESERVE_BYTES = 64 * 1024 * 1024


def _reserve_path() -> Path:
    return config.DB_PATH.with_name("disk_reserve.bin")


def ensure_reserve() -> bool:
    """Keep a placeholder file of real (zero) bytes on the disk. When the disk fills up, deleting it gives the
    cleanup room to work: SQLite needs some free space even to delete rows. Only created with plenty of room."""
    path = _reserve_path()
    if path.exists():
        return True
    try:
        if _free_bytes() < RESERVE_BYTES * 3:
            return False
        chunk = b"\0" * (1024 * 1024)
        with open(path, "wb") as f:
            for _ in range(RESERVE_BYTES // len(chunk)):
                f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
        return True
    except OSError:
        path.unlink(missing_ok=True)
        return False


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
        low = _free_bytes() < LOW_DISK_BYTES
        if low and _reserve_path().exists():  # the emergency reserve: gives SQLite room to delete rows
            _reserve_path().unlink()
            out["files_removed"].append(_reserve_path().name)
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
                live = (c.execute("PRAGMA page_count").fetchone()[0] - c.execute("PRAGMA freelist_count").fetchone()[0]) \
                    * c.execute("PRAGMA page_size").fetchone()[0]
                if _free_bytes() >= live * 1.2 + 5 * 1024 * 1024:  # VACUUM writes a full copy of the live data
                    c.execute("VACUUM")
                    out["vacuumed"] = True
                else:
                    out["vacuum_skipped"] = "not enough free space; freed pages will be reused"
        except Exception as e:  # freed pages are reused anyway
            out["errors"].append(f"vacuum: {e}")
    out["reserve"] = ensure_reserve()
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
