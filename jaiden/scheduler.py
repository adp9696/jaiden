"""Background odds snapshots so Jaiden can show line movement and closing lines.

Budget-aware: The Odds API free tier is 500 credits/month. Each snapshot costs 2 credits
(two markets). A snapshot is only taken for a sport with a game starting soon, and is skipped
whenever this month's usage is ahead of a straight-line pace toward the monthly budget.
"""
from __future__ import annotations

import calendar
import logging
import threading
from datetime import datetime, timedelta, timezone

from jaiden import config
from jaiden.data import cache, odds_api
from jaiden.store import db

log = logging.getLogger("jaiden.scheduler")
SNAPSHOT_MARKETS = {"nfl": "spreads,totals", "nba": "spreads,totals", "mlb": "h2h,totals", "nhl": "h2h,totals"}


_ratings_lock = threading.Lock()


def memory_mb() -> int | None:
    """Memory this process holds right now (Linux), or None."""
    try:
        with open("/proc/self/status") as f:
            return next(int(line.split()[1]) // 1024 for line in f if line.startswith("VmRSS:"))
    except (OSError, StopIteration, ValueError):
        return None


def _log_memory(event) -> None:
    from apscheduler.events import EVENT_JOB_SUBMITTED

    when = "starting" if event.code == EVENT_JOB_SUBMITTED else "finished"
    log.info("job %s %s, memory %s MB", event.job_id, when, memory_mb())


def within_budget(cost: int = 2, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    used = db.get_api_usage("odds_api")["used"]
    days = calendar.monthrange(now.year, now.month)[1]
    pace = config.MONTHLY_ODDS_BUDGET * (now.day / days)
    return used + cost <= min(pace + 15, config.MONTHLY_ODDS_BUDGET)


def snapshot(sport: str, horizon_hours: int = 30) -> int:
    if not config.ODDS_API_KEY:
        return 0
    try:
        evs = odds_api.events(sport)  # free
    except cache.SourceError as e:
        log.warning("events failed for %s: %s", sport, e)
        return 0
    now = datetime.now(timezone.utc)
    soon = [e for e in evs if e.get("commence_time")
            and now < datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00")) < now + timedelta(hours=horizon_hours)]
    if not soon:
        return 0
    if not within_budget():
        log.info("skipping %s snapshot: ahead of monthly credit pace", sport)
        return 0
    books = None if config.SAAS else db.get_profile()["books"]  # saas: the shared book list
    n_books = len(odds_api._books_param(books).split(","))
    cost = len(SNAPSHOT_MARKETS[sport].split(",")) * -(-n_books // 10)  # 1 credit per market per 10 books
    if not within_budget(cost):
        log.info("skipping %s snapshot: not enough credit budget for %d credits", sport, cost)
        return 0
    try:
        data = odds_api.odds(sport, SNAPSHOT_MARKETS[sport], books=books, ttl=0)
    except cache.SourceError as e:
        log.warning("odds snapshot failed for %s: %s", sport, e)
        return 0
    n = sum(db.save_snapshots(odds_api.snapshot_rows(e)) for e in data)
    log.info("saved %d %s snapshot rows", n, sport)
    return n


def run_cycle(horizon_hours: int = 30) -> dict[str, int]:
    out = {}
    sports = config.SPORTS if config.SAAS else db.get_profile().get("sports", config.SPORTS)
    for sport in sports:
        out[sport] = snapshot(sport, horizon_hours)
    return out


def backfill_lines() -> dict[str, int]:
    """Nightly: fill in historical closing lines for ESPN-based sports (free; ESPN only)."""
    from jaiden.data import history

    out = {}
    for sport in ("nba", "nhl", "mlb"):
        try:
            out[sport] = history.backfill_lines(sport)
        except Exception as e:  # pragma: no cover - logged for the operator
            log.warning("line backfill failed for %s: %s", sport, e)
    return out


def warm_history() -> None:
    """Build each league's games table ahead of time so the first trend or matchup question is quick."""
    from jaiden.data import history

    for sport in ("nhl", "nba", "mlb"):  # NFL is one quick CSV; one league at a time keeps memory low
        try:
            history.games(sport)
        except Exception as e:  # pragma: no cover - logged for the operator
            log.warning("history warm-up failed for %s: %s", sport, e)


def ratings_error(sport: str) -> str | None:
    """Why the league's last ratings build failed, or None."""
    return db.cache_get(f"ratings_error:{sport}") or None


def build_ratings(sports: tuple[str, ...] = config.SPORTS, wait: bool = False) -> dict[str, dict]:
    """Nightly: the team ratings behind the model builder. One league at a time keeps memory low."""
    from jaiden.models import ratings

    out: dict[str, dict] = {}
    if not _ratings_lock.acquire(blocking=wait):
        return out                               # already running
    try:
        for sport in sports:
            try:
                out[sport] = ratings.refresh(sport)
                error = ""
            except Exception as e:
                log.warning("ratings build failed for %s: %s", sport, e)
                error = f"{type(e).__name__}: {e}"[:200]
                out[sport] = {"error": error}
            db.cache_set(f"ratings_error:{sport}", error, 7 * 86400)
    finally:
        _ratings_lock.release()
    log.info("ratings built: %s", out)
    return out


def _build_missing_ratings(sports: tuple[str, ...] = config.SPORTS) -> None:
    """After a deploy: only leagues whose file is missing or more than a day old."""
    import time

    from jaiden.data import cache

    old = lambda p: not p.exists() or time.time() - p.stat().st_mtime > 26 * 3600  # noqa: E731
    todo = tuple(s for s in sports if old(cache.path_for(f"ratings_{s}.npz")))
    if todo:
        build_ratings(todo, wait=True)


def nightly_maintenance() -> dict:
    """Everything that grows over time gets capped here: cache rows, old odds snapshots (rolled up into one
    closing-line row per game first), expired sign-in sessions."""
    out: dict = {}
    for name, fn in (("cache", db.prune_cache), ("storage", db.maintenance)):
        try:
            out[name] = fn()
        except Exception as e:  # pragma: no cover - logged for the operator
            log.warning("%s maintenance failed: %s", name, e)
    log.info("nightly maintenance: %s", out)
    return out


DISK_MIN_FREE_MB = 150
DISK_MIN_FREE_FRACTION = 0.15


def disk_guard() -> bool:
    """Every 30 minutes: when free disk space runs low, clean up right away instead of waiting for the night.
    Returns True when it had to act."""
    try:
        u = db.disk_usage()
    except OSError:
        return False
    if u["free_mb"] >= max(DISK_MIN_FREE_MB, DISK_MIN_FREE_FRACTION * u["total_mb"]):
        db.ensure_reserve()
        return False
    log.warning("low disk space (%s MB free of %s MB): cleaning up", u["free_mb"], u["total_mb"])
    db.prune_cache()
    db.expire_snapshots(days=3)
    return True


def backup_db() -> str | None:
    """Copy the data worth keeping to a second, small database file next to the live one (hosted, nightly)."""
    target = config.DB_PATH.with_name(config.DB_PATH.stem + ".backup.db")
    try:
        if not db.backup_to(target):
            return None
    except Exception as e:  # pragma: no cover - logged for the operator
        log.error("database backup failed: %s", e)
        return None
    log.info("database backed up to %s", target)
    return str(target)


def track_generate() -> None:
    from jaiden import tracker

    try:
        tracker.generate()
    except Exception as e:  # pragma: no cover - logged for the operator
        log.error("track record generation failed: %s", e)
    try:
        from jaiden import social

        social.post_daily()   # straight after the picks are priced, so the tweets carry the same prices
    except Exception as e:  # pragma: no cover - logged for the operator
        log.error("posting to X failed: %s", e)


def track_close() -> None:
    from jaiden import tracker

    try:
        tracker.capture_closing()
    except Exception as e:  # pragma: no cover - logged for the operator
        log.error("closing-line capture failed: %s", e)
    try:
        tracker.capture_user_closing()
    except Exception as e:  # pragma: no cover
        log.error("bet closing-line capture failed: %s", e)


def track_grade() -> None:
    from jaiden import tracker

    try:
        tracker.grade_pending()
    except Exception as e:  # pragma: no cover - logged for the operator
        log.error("pick grading failed: %s", e)
    try:
        tracker.grade_user_bets()
    except Exception as e:  # pragma: no cover
        log.error("bet grading failed: %s", e)


def _add_tracker_jobs(sched, prices: bool) -> None:
    """Track record: grading needs no Odds API credits; picks and closing lines do."""
    sched.add_job(track_grade, "interval", minutes=10, id="track_grade", replace_existing=True)
    if prices:
        sched.add_job(track_generate, "cron", hour=12, minute=30, id="track_generate", replace_existing=True)
        sched.add_job(track_close, "interval", minutes=5, id="track_close", replace_existing=True)


def start():
    """Start the background scheduler (returns it, or None when there is nothing to schedule)."""
    snapshots = config.SNAPSHOTS_ENABLED and config.ODDS_API_KEY
    from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_SUBMITTED
    from apscheduler.schedulers.background import BackgroundScheduler

    sched = BackgroundScheduler(timezone="America/New_York")
    # if the server runs out of memory, the last "starting" line in the log names the job
    sched.add_listener(_log_memory, EVENT_JOB_SUBMITTED | EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
    # historical lines: a few batches overnight until every season is filled in, then it costs nothing
    for hour in (2, 3, 5):
        sched.add_job(backfill_lines, "cron", hour=hour, minute=11, id=f"lines_{hour}", replace_existing=True)
    sched.add_job(warm_history, "cron", hour=6, minute=7, id="warm_history", replace_existing=True)
    if config.MODELS_ENABLED:
        sched.add_job(build_ratings, "cron", hour=6, minute=38, id="ratings", replace_existing=True)
    if config.MODELS_ENABLED and config.SAAS:
        # the NFL is one quick download; the others wait until the history warm-up is over, to keep memory low
        for minutes, sports in ((3, ("nfl",)), (12, ("nba", "mlb", "nhl"))):
            sched.add_job(_build_missing_ratings, "date", run_date=datetime.now(timezone.utc) + timedelta(minutes=minutes),
                          args=[sports], id=f"ratings_now_{minutes}")
    sched.add_job(nightly_maintenance, "cron", hour=3, minute=41, id="maintenance", replace_existing=True)
    sched.add_job(nightly_maintenance, "date", run_date=datetime.now(timezone.utc) + timedelta(minutes=1), id="maintenance_now")
    sched.add_job(disk_guard, "interval", minutes=30, id="disk_guard", replace_existing=True)
    if config.SAAS:  # also right after a deploy
        sched.add_job(warm_history, "date", run_date=datetime.now(timezone.utc) + timedelta(minutes=2), id="warm_now")
    if config.SAAS:
        sched.add_job(backup_db, "cron", hour=4, minute=17, id="db_backup", replace_existing=True)
    if config.TRACKER_ENABLED:
        _add_tracker_jobs(sched, prices=bool(config.ODDS_API_KEY))
    if not snapshots:
        sched.start()
        return sched
    # morning (overnight moves), afternoon, and just before most first pitches/tip-offs/kickoffs
    for hour, minute in ((10, 5), (15, 35), (18, 40)):
        sched.add_job(run_cycle, "cron", hour=hour, minute=minute, id=f"snap_{hour}", replace_existing=True)
    # NFL lines move all week: a mid-week snapshot when games are within a week
    sched.add_job(lambda: snapshot("nfl", horizon_hours=24 * 7), "cron", day_of_week="tue,thu,sat", hour=11, minute=20,
                  id="snap_nfl_week", replace_existing=True)
    sched.start()
    log.info("odds snapshot scheduler started")
    return sched
