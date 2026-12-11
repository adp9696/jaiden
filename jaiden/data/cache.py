"""HTTP helpers with a SQLite-backed TTL cache, plus a disk cache for large files."""
from __future__ import annotations

import contextvars
import hashlib
import io
import json
import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx
import pandas as pd

from jaiden import config
from jaiden.store import db

# TTLs in seconds
TTL_ODDS = 180
TTL_LIVE = 300
TTL_GAMELOG = 6 * 3600
TTL_DAY = 24 * 3600
TTL_HISTORY = 7 * 24 * 3600
TTL_FOREVER = 365 * 24 * 3600

FILE_CACHE_DIR = config.CACHE_DIR
log = logging.getLogger("jaiden.data")


_fresh = contextvars.ContextVar("jaiden_fresh_reads", default=False)


@contextmanager
def fresh() -> Iterator[None]:
    """Inside this block cached responses are ignored (results are still stored): used when grading finished games."""
    token = _fresh.set(True)
    try:
        yield
    finally:
        _fresh.reset(token)


class SourceError(RuntimeError):
    """A data source failed (network, auth, bad response). Message is safe to show the agent."""


_shared: httpx.Client | None = None
_shared_lock = threading.Lock()


class _Borrowed:
    """Context manager handing out the one shared client without closing it on exit."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def __enter__(self) -> httpx.Client:
        return self.client

    def __exit__(self, *exc: Any) -> None:
        return None


def _client() -> _Borrowed:
    """One thread-safe HTTP client for the whole process. A new client per request builds a new SSL
    context each time, which costs tens of MB of native memory when many requests run in parallel."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = httpx.Client(
                timeout=config.HTTP_TIMEOUT,
                headers={"User-Agent": config.USER_AGENT, "Accept": "application/json, text/plain, */*"},
                follow_redirects=True,
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            )
        return _Borrowed(_shared)


def get_json(url: str, params: dict[str, Any] | None = None, ttl: float = TTL_LIVE,
             headers: dict[str, str] | None = None, cache_key: str | None = None,
             on_response: Callable[[httpx.Response], None] | None = None) -> Any:
    key = cache_key or "json:" + url + "?" + json.dumps(params or {}, sort_keys=True)
    if ttl > 0 and not _fresh.get():
        hit = db.cache_get(key)
        if hit is not None:
            return hit
    try:
        with _client() as c:
            r = c.get(url, params=params, headers=headers)
    except httpx.HTTPError as e:
        log.warning("GET %s params=%s failed: %s: %s", url, params, type(e).__name__, e)
        raise SourceError(f"network error reaching {httpx.URL(url).host}: {type(e).__name__}") from e
    if on_response:
        on_response(r)
    if r.status_code >= 400:
        log.warning("GET %s params=%s returned HTTP %s: %s", url, params, r.status_code, r.text[:300])
        raise SourceError(f"{httpx.URL(url).host} returned HTTP {r.status_code}: {r.text[:200]}")
    try:
        data = r.json()
    except ValueError as e:
        log.warning("GET %s params=%s returned non-JSON (%s): %s", url, params,
                    r.headers.get("content-type"), r.text[:300])
        raise SourceError(f"{httpx.URL(url).host} returned something other than JSON") from e
    if ttl > 0:
        db.cache_set(key, data, ttl)
    return data


def get_csv(url: str, ttl: float = TTL_DAY, **read_kwargs: Any) -> pd.DataFrame:
    """Download a CSV once per TTL into data_cache/ and return it as a DataFrame."""
    FILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha1(url.encode()).hexdigest()[:16] + ".csv"
    path = FILE_CACHE_DIR / name
    if not path.exists() or (time.time() - path.stat().st_mtime) > ttl or _fresh.get():
        try:
            with _client() as c:
                r = c.get(url)
        except httpx.HTTPError as e:
            if path.exists():
                return pd.read_csv(path, **read_kwargs)
            raise SourceError(f"network error downloading {url}: {type(e).__name__}") from e
        if r.status_code >= 400:
            if path.exists():
                return pd.read_csv(path, **read_kwargs)
            raise SourceError(f"download failed ({r.status_code}) for {url}")
        path.write_bytes(r.content)
    return pd.read_csv(path, **read_kwargs) if path.stat().st_size else pd.DataFrame()


def read_csv_bytes(data: bytes, **kw: Any) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(data), **kw)


def memo(key: str, ttl: float, fn: Callable[[], Any]) -> Any:
    """Cache any JSON-serialisable function result."""
    hit = db.cache_get("memo:" + key)
    if hit is not None:
        return hit
    val = fn()
    db.cache_set("memo:" + key, val, ttl)
    return val


def path_for(name: str) -> Path:
    FILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return FILE_CACHE_DIR / name
