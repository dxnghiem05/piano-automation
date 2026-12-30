"""Standalone YouTube stats collector - records snapshots even when the dashboard is closed.

Why this exists
---------------
Until now the only thing sampling YouTube stats was a background thread inside
dashboard.py, so history was only collected while the dashboard happened to be
running.  That left real holes in logs/youtube_stats_history.csv (Aug 13-21,
Sep 6-28, and everything after Oct 10 2026), and a hole in the history is a hole
in every chart, forecast and weekly dataset built from it.

This script does exactly what that thread did - one call to
stats_tracker.refresh_youtube_stats_history(), which appends one row per video to
the same CSV in the same format - but as its own process, so launchd can run it
on a schedule whether or not the dashboard is open.

It is safe to run alongside the dashboard:
  * it skips the sample when the newest row in the history is younger than
    --min-age-minutes, so the two never double-sample;
  * a lock file keeps two collectors from overlapping;
  * it only ever appends, exactly like the dashboard's own snapshot;
  * it never opens a browser and never deletes token.json (noninteractive_auth).

It never uploads, never publishes, never edits a video: the YouTube call behind
it is videos().list, which is read-only.

Usage
-----
    python stats_collector.py                 one snapshot if one is due
    python stats_collector.py --force         snapshot even if one is recent
    python stats_collector.py --status        print what it would do, change nothing
    python stats_collector.py --dry-run       check wiring without calling YouTube
    python stats_collector.py --loop          stay running and sample on a timer

Install it on a schedule with "Install Stats Collector.command" (launchd, every
30 minutes).  Options live in config.py: STATS_COLLECTOR_*.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402

LOG_PATH = Path(config.LOGS_DIR) / "stats_collector.log"
LOCK_PATH = Path(config.LOGS_DIR) / "stats_collector.lock"
LOCK_STALE_SECONDS = 3600

logger = logging.getLogger("stats_collector")


def _cfg(name: str, default):
    return getattr(config, name, default)


def setup_logging(verbose: bool = True) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(handler)
    if verbose:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(stream)
    logger.setLevel(logging.INFO)
    logger.propagate = False


# --------------------------------------------------------------------- lock
class _Lock:
    """Best-effort single-instance lock. A lock older than an hour is ignored."""

    def __init__(self, path: Path):
        self.path = path
        self.held = False

    def __enter__(self) -> "_Lock":
        try:
            if self.path.exists():
                age = time.time() - self.path.stat().st_mtime
                if age < LOCK_STALE_SECONDS:
                    pid = self.path.read_text(encoding="utf-8").strip()
                    logger.info("Another collector is running (pid %s, %.0fs old); exiting.", pid, age)
                    return self
                logger.warning("Ignoring a stale lock file (%.0f minutes old).", age / 60)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(str(os.getpid()), encoding="utf-8")
            self.held = True
        except OSError as exc:
            logger.warning("Could not take the lock file (%s); continuing without it.", exc)
            self.held = True
        return self

    def __exit__(self, *exc) -> None:
        if self.held:
            try:
                self.path.unlink()
            except OSError:
                pass


# ------------------------------------------------------------------ helpers
def latest_checked_at():
    """Newest snapshot timestamp in the history, via the index (no full CSV read)."""
    try:
        from history_store import get_store

        return get_store().latest_checked_at()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read the stats index (%s); falling back to the CSV tail.", exc)
    return _tail_checked_at()


def _tail_checked_at():
    """Read the last line of the history CSV directly - a fallback that needs no index."""
    path = Path(config.YOUTUBE_STATS_HISTORY_FILE)
    if not path.exists():
        return None
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            block = min(size, 8192)
            fh.seek(size - block)
            lines = [line for line in fh.read().splitlines() if line.strip()]
        if not lines:
            return None
        return datetime.fromisoformat(lines[-1].split(b",", 1)[0].decode("utf-8", "replace"))
    except (OSError, ValueError, IndexError):
        return None


def inside_window(now: datetime) -> bool:
    start = int(_cfg("STATS_COLLECTOR_START_HOUR", 8))
    end = int(_cfg("STATS_COLLECTOR_END_HOUR", 23))
    return start <= now.hour <= end


def snapshot_due(now: datetime, min_age_minutes: int):
    latest = latest_checked_at()
    if latest is None:
        return True, "no snapshots on record yet"
    reference = datetime.now(latest.tzinfo) if latest.tzinfo else datetime.now()
    age = reference - latest
    if age >= timedelta(minutes=min_age_minutes):
        return True, f"newest snapshot is {age.total_seconds() / 60:.0f} min old"
    return False, (f"newest snapshot is only {age.total_seconds() / 60:.0f} min old "
                   f"(need {min_age_minutes})")


# ------------------------------------------------------------------- action
def take_snapshot(dry_run: bool = False) -> int:
    """Append one snapshot. Returns the number of rows written."""
    if dry_run:
        from youtube_upload import read_upload_records

        videos = [r for r in read_upload_records() if r.youtube_video_id]
        logger.info("Dry run: would ask YouTube for %d video(s) and append that many rows.", len(videos))
        return 0

    import youtube_upload
    from stats_tracker import refresh_youtube_stats_history

    started = time.time()
    # Unattended: never open a browser, never delete token.json. A token that
    # cannot refresh raises here and is reported, instead of hanging a launchd job.
    with youtube_upload.noninteractive_auth():
        snapshots = refresh_youtube_stats_history()
    logger.info("Snapshot written: %d row(s) in %.1fs -> %s",
                len(snapshots), time.time() - started, config.YOUTUBE_STATS_HISTORY_FILE.name)
    return len(snapshots)


def run_once(force: bool = False, dry_run: bool = False,
             min_age_minutes: Optional[int] = None) -> int:
    zone = ZoneInfo(_cfg("TIMEZONE", "America/Los_Angeles"))
    now = datetime.now(zone)
    min_age = int(min_age_minutes if min_age_minutes is not None
                  else _cfg("STATS_COLLECTOR_MIN_AGE_MINUTES", 25))

    if not force and not inside_window(now):
        logger.info("Outside the collection window (%s-%s); nothing to do at %s.",
                    _cfg("STATS_COLLECTOR_START_HOUR", 8), _cfg("STATS_COLLECTOR_END_HOUR", 23),
                    now.strftime("%H:%M %Z"))
        return 0

    due, why = snapshot_due(now, min_age)
    if not force and not due:
        logger.info("Skipping: %s.", why)
        return 0
    logger.info("Collecting: %s.", "forced" if force else why)

    with _Lock(LOCK_PATH) as lock:
        if not lock.held:
            return 0
        try:
            return take_snapshot(dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Snapshot failed: %s", exc)
            return 0


def run_loop(interval_minutes: int) -> None:
    logger.info("Collector loop started (every %d min, %s:00-%s:59 %s).",
                interval_minutes, _cfg("STATS_COLLECTOR_START_HOUR", 8),
                _cfg("STATS_COLLECTOR_END_HOUR", 23), _cfg("TIMEZONE", "local"))
    while True:
        try:
            run_once()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Collector loop error: %s", exc)
        time.sleep(max(60, interval_minutes * 60))


def print_status() -> None:
    zone = ZoneInfo(_cfg("TIMEZONE", "America/Los_Angeles"))
    now = datetime.now(zone)
    latest = latest_checked_at()
    min_age = int(_cfg("STATS_COLLECTOR_MIN_AGE_MINUTES", 25))
    due, why = snapshot_due(now, min_age)
    print(f"Now:                 {now.strftime('%Y-%m-%d %H:%M %Z')}")
    print(f"Newest snapshot:     {latest.strftime('%Y-%m-%d %H:%M %Z') if latest else 'none'}")
    print(f"Collection window:   {_cfg('STATS_COLLECTOR_START_HOUR', 8)}:00-"
          f"{_cfg('STATS_COLLECTOR_END_HOUR', 23)}:59  (in window: {inside_window(now)})")
    print(f"Would collect now:   {due and inside_window(now)}  ({why})")
    print(f"Log file:            {LOG_PATH}")
    if LOCK_PATH.exists():
        print(f"Lock file present:   {LOCK_PATH} (pid {LOCK_PATH.read_text(encoding='utf-8').strip()})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Append a YouTube stats snapshot to the history CSV.")
    parser.add_argument("--force", action="store_true", help="collect even if a recent snapshot exists")
    parser.add_argument("--dry-run", action="store_true", help="check wiring without calling YouTube")
    parser.add_argument("--status", action="store_true", help="report what it would do and exit")
    parser.add_argument("--loop", action="store_true", help="keep running and sample on a timer")
    parser.add_argument("--interval-minutes", type=int,
                        default=int(_cfg("STATS_COLLECTOR_INTERVAL_MINUTES", 30)))
    parser.add_argument("--min-age-minutes", type=int, default=None,
                        help="only collect when the newest snapshot is at least this old")
    parser.add_argument("--quiet", action="store_true", help="log to the file only")
    args = parser.parse_args()

    setup_logging(verbose=not args.quiet)

    if args.status:
        print_status()
        return
    if args.loop:
        run_loop(args.interval_minutes)
        return
    run_once(force=args.force, dry_run=args.dry_run, min_age_minutes=args.min_age_minutes)


if __name__ == "__main__":
    main()
