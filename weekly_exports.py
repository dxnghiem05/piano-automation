"""Automatic weekly datasets, built from the stats index.

For every calendar week (Monday 00:00 -> Monday 00:00 in config.TIMEZONE) this writes
into ``metadata/weekly_datasets/``:

    week_YYYY-Www_YYYY-MM-DD.csv          every stats snapshot taken that week, one row
                                          per video per check (opens straight in Excel)
    week_YYYY-Www_YYYY-MM-DD_videos.csv   one row per video: views at the start and end
                                          of the week, views gained, likes/comments

e.g. ``week_2026-W45_2026-11-02.csv`` - ISO year + week number, then that week's Monday.

A new week starts a new file automatically; nothing to configure and nothing to run out
of. (Until 2026-11-02 these were numbered against the 12-week project, which has
finished - see _retire_legacy_files below.)

Safety:
  * Read-only on the history CSV and the index. It only ever creates/replaces files in
    its own folder (temp file + atomic rename), so nothing else in the project changes.
  * Idempotent: a week is rewritten only when its data changed (signature = snapshot
    row count + newest timestamp, kept in .manifest.json). Finished weeks are written once.
  * Never raises into the dashboard; failures are logged and retried on the next pass.

CLI:  python weekly_exports.py            export whatever is missing/changed
      python weekly_exports.py --force    rewrite every week
      python weekly_exports.py --xlsx     also write week_....xlsx (2 sheets) per week
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import config
from history_store import HistoryStore, get_store

logger = logging.getLogger(__name__)

EXPORT_DIR_NAME = "weekly_datasets"
MANIFEST_NAME = ".manifest.json"
FORMAT_VERSION = 2  # bumped 2026-11-02: project weeks -> ISO calendar weeks

SNAPSHOT_COLUMNS = [
    "checked_at", "checked_date", "week", "youtube_video_id", "clip_filename", "title",
    "scheduled_publish_time", "view_count", "like_count", "comment_count",
    "privacy_status", "upload_status",
]
VIDEO_COLUMNS = [
    "week", "youtube_video_id", "clip_filename", "title", "scheduled_publish_time",
    "snapshots_in_week", "first_check", "last_check", "views_first", "views_last",
    "views_gained_in_week", "likes_last", "comments_last", "privacy_status", "upload_status",
]

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_run_lock = threading.Lock()


def export_dir() -> Path:
    return Path(config.METADATA_DIR) / EXPORT_DIR_NAME


def _tz() -> ZoneInfo:
    return ZoneInfo(getattr(config, "TIMEZONE", "America/Los_Angeles"))


def week_start(day: date) -> date:
    """The Monday of the calendar week a date falls in."""
    return day - timedelta(days=day.weekday())


def week_key(day: date) -> str:
    """ISO year-week label for a date, e.g. '2026-W45'. Sorts chronologically."""
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _us(day: date) -> int:
    """Local midnight on a date, as microseconds since the epoch (the index's key)."""
    local = datetime(day.year, day.month, day.day, tzinfo=_tz())
    return (local.astimezone(timezone.utc) - _EPOCH) // timedelta(microseconds=1)


def _base_name(monday: date) -> str:
    return f"week_{week_key(monday)}_{monday.isoformat()}"


# ------------------------------------------------------------------ reading
def _weeks_present(conn) -> dict:
    """{monday: (snapshot_rows, newest_ts_us)} for every calendar week with data."""
    out = {}
    tz = _tz()
    for ts_us, n_rows in conn.execute("SELECT ts_us, n_rows FROM snaps WHERE ts_us IS NOT NULL"):
        local = (_EPOCH + timedelta(microseconds=ts_us)).astimezone(tz).date()
        cur = out.setdefault(week_start(local), [0, 0])
        cur[0] += n_rows
        cur[1] = max(cur[1], ts_us)
    return {monday: (v[0], v[1]) for monday, v in out.items()}


def _video_meta(store: HistoryStore) -> dict[str, dict[str, str]]:
    return {r.get("youtube_video_id", ""): r for r in store.latest_rows()}


def _week_rows(conn, lo_us: int, hi_us: int):
    return conn.execute(
        "SELECT s.checked_at, v.video_id, o.views, o.likes, o.comments, p.s, u.s "
        "FROM obs o JOIN snaps s ON s.id = o.snap JOIN vids v ON v.id = o.vid "
        "LEFT JOIN strs p ON p.id = o.priv LEFT JOIN strs u ON u.id = o.ustat "
        "WHERE s.ts_us >= ? AND s.ts_us < ? ORDER BY s.ts_us, o.rowid",
        (lo_us, hi_us),
    )


# ------------------------------------------------------------------ writing
def _tmp(path: Path) -> Path:
    return path.with_name(path.name + f".tmp{os.getpid()}")


def _write_week(conn, meta: dict, monday: date, out_dir: Path) -> tuple:
    lo, hi = _us(monday), _us(monday + timedelta(days=7))
    label = week_key(monday)
    base = _base_name(monday)
    snap_path, vid_path = out_dir / f"{base}.csv", out_dir / f"{base}_videos.csv"
    snap_tmp, vid_tmp = _tmp(snap_path), _tmp(vid_path)

    per_video: dict = {}
    n = 0
    with open(snap_tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(SNAPSHOT_COLUMNS)
        for checked_at, vid, views, likes, comments, priv, ustat in _week_rows(conn, lo, hi):
            m = meta.get(vid, {})
            w.writerow([
                checked_at, checked_at[:10], label, vid, m.get("clip_filename", ""), m.get("title", ""),
                m.get("scheduled_publish_time", ""), views, likes, comments, priv or "", ustat or "",
            ])
            n += 1
            agg = per_video.get(vid)
            if agg is None:
                per_video[vid] = {"n": 1, "first": checked_at, "last": checked_at, "v0": views, "v1": views,
                                  "likes": likes, "comments": comments, "priv": priv or "", "ustat": ustat or ""}
            else:
                agg["n"] += 1
                agg["last"], agg["v1"], agg["likes"], agg["comments"] = checked_at, views, likes, comments
                agg["priv"], agg["ustat"] = priv or "", ustat or ""
    with open(vid_tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(VIDEO_COLUMNS)
        for vid, a in per_video.items():
            m = meta.get(vid, {})
            w.writerow([
                label, vid, m.get("clip_filename", ""), m.get("title", ""), m.get("scheduled_publish_time", ""),
                a["n"], a["first"], a["last"], a["v0"], a["v1"], a["v1"] - a["v0"], a["likes"], a["comments"],
                a["priv"], a["ustat"],
            ])
    os.replace(snap_tmp, snap_path)
    os.replace(vid_tmp, vid_path)
    return n, len(per_video)


def _write_xlsx(monday: date, out_dir: Path) -> None:
    from openpyxl import Workbook  # optional dependency; only used for --xlsx

    base = _base_name(monday)
    numeric = {"": {2, 7, 8, 9}, "_videos": {0, 5, 8, 9, 10, 11, 12}}
    wb = Workbook(write_only=True)
    for sheet, suffix in (("Snapshots", ""), ("Videos", "_videos")):
        ws = wb.create_sheet(sheet)
        with open(out_dir / f"{base}{suffix}.csv", newline="", encoding="utf-8") as fh:
            for i, row in enumerate(csv.reader(fh)):
                if i:
                    row = [int(v) if j in numeric[suffix] and v.lstrip("-").isdigit() else v
                           for j, v in enumerate(row)]
                ws.append(row)
    target = out_dir / f"{base}.xlsx"
    tmp = _tmp(target)
    wb.save(tmp)
    os.replace(tmp, target)


def _load_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("format") == FORMAT_VERSION and isinstance(data.get("weeks"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"format": FORMAT_VERSION, "weeks": {}}


# ------------------------------------------------------------------ public
def _retire_legacy_files(out_dir: Path) -> int:
    """Move the old project-week files (week_07_...) into _superseded/.

    These were numbered against the 12-week project, which finished on 2026-09-06.
    Their rows are reproduced byte-for-byte by the calendar-week files beside them,
    so they are moved (never deleted) into a subfolder, once.
    """
    moved = 0
    legacy = re.compile(r"^week_\d{2}_\d{4}-\d{2}-\d{2}(_videos)?\.(csv|xlsx)$")
    targets = [p for p in out_dir.glob("week_*") if legacy.match(p.name)]
    if not targets:
        return 0
    attic = out_dir / "_superseded_project_weeks"
    try:
        attic.mkdir(exist_ok=True)
        for path in targets:
            os.replace(path, attic / path.name)
            moved += 1
    except OSError as exc:
        logger.warning("Could not move the old project-week files aside: %s", exc)
    if moved:
        logger.info("Moved %d file(s) numbered by the finished 12-week project into %s",
                    moved, attic)
    return moved


def export_weekly(force: bool = False, xlsx: bool = False, store=None) -> list:
    """Write every missing/changed week. Returns the week labels that were (re)written."""
    store = store or get_store()
    with _run_lock:
        store.ensure()
        conn = store._read()
        out_dir = export_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        _retire_legacy_files(out_dir)
        man_path = out_dir / MANIFEST_NAME
        manifest = _load_manifest(man_path)
        present = _weeks_present(conn)
        meta = _video_meta(store)
        written = []
        for monday in sorted(present):
            sig = list(present[monday])
            label = week_key(monday)
            base = _base_name(monday)
            files_ok = (out_dir / f"{base}.csv").exists() and (out_dir / f"{base}_videos.csv").exists()
            if not force and files_ok and manifest["weeks"].get(label) == sig:
                if xlsx and not (out_dir / f"{base}.xlsx").exists():
                    _write_xlsx(monday, out_dir)
                continue
            _write_week(conn, meta, monday, out_dir)
            if xlsx:
                _write_xlsx(monday, out_dir)
            manifest["weeks"][label] = sig
            written.append(label)
            tmp = _tmp(man_path)
            tmp.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
            os.replace(tmp, man_path)  # progress survives an interrupted first run
            time.sleep(0.05)  # stay polite to the dashboard threads during the one-time backfill
        return written


def start_background_exporter(interval_seconds: int = 900) -> threading.Thread:
    """Keep the weekly files current while the live dashboard runs (daemon thread)."""

    def loop() -> None:
        last_version = None
        while True:
            try:
                version = get_store().version()
                if version != last_version:
                    weeks = export_weekly()
                    last_version = version
                    if weeks:
                        logger.info("Weekly datasets updated: weeks %s -> %s", weeks, export_dir())
            except Exception:
                logger.exception("Weekly dataset export failed; will retry")
            time.sleep(interval_seconds)

    t = threading.Thread(target=loop, name="weekly-exporter", daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = set(sys.argv[1:])
    t0 = time.time()
    done = export_weekly(force="--force" in args, xlsx="--xlsx" in args)
    print(f"Weekly datasets: {len(done)} week(s) written ({', '.join(done) or 'nothing to do'}) "
          f"in {time.time() - t0:.1f}s -> {export_dir()}")
