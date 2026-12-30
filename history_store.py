"""Compact, incrementally-synced index of ``logs/youtube_stats_history.csv``.

Why this exists
---------------
The stats history CSV is append-only and grows ~15-25k rows a day (it passed
270 MB / 1.4M rows).  Loading it into Python dicts costs ~2.3 GB of RAM and
every page that needed a number from it re-walked all of those rows.

This module keeps the CSV exactly as it is (it stays the source of truth and
every other script keeps reading/appending it) and maintains a *derived*
SQLite index next to it (``logs/stats_index.sqlite3``).  The index:

* is built once (about half a minute for the current file) and then only ever
  ingests the newly appended tail of the CSV (a few ms per snapshot);
* stores the numeric series compactly (~60 MB on disk instead of ~2.3 GB RAM);
* pre-aggregates per-snapshot totals, so "channel total at time T" is a binary
  search instead of a scan of every row;
* keeps the newest row per video, so "latest stats" is ~1,100 rows, not 1.4M;
* is safe to delete at any time - it is simply rebuilt from the CSV.

Nothing here ever writes to the CSV.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import config

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 3
CHUNK_BYTES = 16 * 1024 * 1024
# A snapshot is appended row-by-row in a few milliseconds.  If the file was
# touched within this window a writer may still be mid-snapshot, so we wait
# rather than index half a snapshot.
SETTLE_SECONDS = 1.5
FINGERPRINT_BYTES = 2048
OBS_BATCH = 50_000

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ONE_US = timedelta(microseconds=1)


def _to_us(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(config.TIMEZONE))
    return (dt - _EPOCH) // _ONE_US


def _parse_ts(value: str) -> Optional[int]:
    if not value:
        return None
    try:
        return _to_us(datetime.fromisoformat(value))
    except ValueError:
        return None


def _int(value) -> int:
    try:
        return int(str(value).replace(",", "").strip() or "0")
    except ValueError:
        return 0


def _num(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if number != number else number


class SnapshotIndex:
    """Snapshot-level view of the history: when snapshots happened and the
    channel total (latest views per video, carried forward) after each one."""

    __slots__ = ("ts_us", "carry", "_times")

    def __init__(self, ts_us: list[int], carry: list[int]):
        self.ts_us = ts_us
        self.carry = carry
        self._times: Optional[list[datetime]] = None

    def __len__(self) -> int:
        return len(self.ts_us)

    def times(self) -> list[datetime]:
        """Aware UTC datetimes of every snapshot, oldest first."""
        if self._times is None:
            self._times = [_EPOCH + timedelta(microseconds=us) for us in self.ts_us]
        return self._times

    def newest(self) -> Optional[datetime]:
        return _EPOCH + timedelta(microseconds=self.ts_us[-1]) if self.ts_us else None

    def oldest(self) -> Optional[datetime]:
        return _EPOCH + timedelta(microseconds=self.ts_us[0]) if self.ts_us else None

    def total_at(self, cutoff: datetime) -> int:
        """Channel views using the latest snapshot per video at/before ``cutoff``."""
        i = bisect_right(self.ts_us, _to_us(cutoff))
        return self.carry[i - 1] if i else 0


class SnapshotSeries:
    """One video's snapshots, oldest first, behaving like a read-only list of
    small string dicts. Rows are turned into dicts only when touched, so code
    that looks at the first few rows and the last one (checkpoint lookups)
    never pays for the other ~1,000."""

    __slots__ = ("_rows", "_video_id", "_snap_str", "_strs")

    def __init__(self, rows: list, video_id: str, snap_str: dict, strs: dict):
        self._rows, self._video_id, self._snap_str, self._strs = rows, video_id, snap_str, strs

    def _make(self, row: tuple) -> dict[str, str]:
        snap, views, likes, comments, priv, ust = row
        return {
            "checked_at": self._snap_str[snap], "youtube_video_id": self._video_id,
            "view_count": str(views), "like_count": str(likes), "comment_count": str(comments),
            "privacy_status": self._strs.get(priv, ""), "upload_status": self._strs.get(ust, ""),
        }

    def __len__(self) -> int:
        return len(self._rows)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self._make(r) for r in self._rows[index]]
        return self._make(self._rows[index])

    def __iter__(self):
        for row in self._rows:
            yield self._make(row)


class HistoryStore:
    def __init__(self, csv_path: Path, db_path: Path):
        self.csv_path = Path(csv_path)
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._seen: Optional[tuple[int, int]] = None
        self._cache: dict[str, object] = {}
        self._cache_rev = -1
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------------ db
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=120, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA mmap_size=268435456")
            self._local.conn = conn
        return conn

    _SCHEMA = (
        "CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)",
        "CREATE TABLE IF NOT EXISTS vids(id INTEGER PRIMARY KEY, video_id TEXT UNIQUE)",
        "CREATE TABLE IF NOT EXISTS strs(id INTEGER PRIMARY KEY, s TEXT UNIQUE)",
        "CREATE TABLE IF NOT EXISTS snaps(id INTEGER PRIMARY KEY, checked_at TEXT UNIQUE, ts_us INTEGER,"
        " sum_views REAL NOT NULL DEFAULT 0, n_rows INTEGER NOT NULL DEFAULT 0,"
        " carry_total INTEGER, row_lo INTEGER, row_hi INTEGER)",
        "CREATE TABLE IF NOT EXISTS obs(snap INTEGER NOT NULL, vid INTEGER NOT NULL, views INTEGER NOT NULL,"
        " likes INTEGER NOT NULL, comments INTEGER NOT NULL, priv INTEGER, ustat INTEGER)",
        "CREATE TABLE IF NOT EXISTS latest(vid INTEGER PRIMARY KEY, first_row INTEGER NOT NULL,"
        " checked_at TEXT NOT NULL, row_json TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS carry(vid INTEGER PRIMARY KEY, views INTEGER NOT NULL)",
    )

    @classmethod
    def _create_schema(cls, c: sqlite3.Connection) -> None:
        # NB: executescript() would silently COMMIT the surrounding transaction.
        for statement in cls._SCHEMA:
            c.execute(statement)

    @staticmethod
    def _drop_all(c: sqlite3.Connection) -> None:
        for table in ("obs", "latest", "carry", "snaps", "strs", "vids", "meta"):
            c.execute(f"DROP TABLE IF EXISTS {table}")

    @staticmethod
    def _meta(c: sqlite3.Connection) -> dict[str, str]:
        try:
            return dict(c.execute("SELECT k, v FROM meta").fetchall())
        except sqlite3.OperationalError:
            return {}

    def _fingerprint(self) -> str:
        with self.csv_path.open("rb") as handle:
            return hashlib.sha1(handle.read(FINGERPRINT_BYTES)).hexdigest()

    # ---------------------------------------------------------------- sync
    def ensure(self) -> None:
        """Bring the index up to date with the CSV. Near-free when unchanged."""
        try:
            st = os.stat(self.csv_path)
        except OSError:
            return
        key = (st.st_size, st.st_mtime_ns)
        if key == self._seen:
            return
        with self._lock:
            try:
                st = os.stat(self.csv_path)
            except OSError:
                return
            key = (st.st_size, st.st_mtime_ns)
            if key == self._seen:
                return
            if time.time() - st.st_mtime < SETTLE_SECONDS and self._has_data():
                return  # a writer may be mid-snapshot; the next call picks it up
            try:
                self._sync_locked()
                self._seen = key
                self.last_error = None
            except sqlite3.DatabaseError as exc:
                # Corrupt/locked-out index file: it is derived data, so throw it
                # away and rebuild from the CSV once.
                logger.warning("History index unreadable (%s); rebuilding from CSV", exc)
                self._reset_db_files()
                self._sync_locked()
                self._seen = key
                self.last_error = None
            except Exception as exc:  # noqa: BLE001 - never take the dashboard down
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("History index sync failed")
                if not self._has_data():
                    raise

    def _reset_db_files(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None
        for path in self.db_path.parent.glob(self.db_path.name + "*"):
            try:
                path.unlink()
            except OSError:
                pass

    def _has_data(self) -> bool:
        try:
            return bool(self._meta(self._conn()).get("offset"))
        except sqlite3.Error:
            return False

    def _sync_locked(self, force_rebuild: bool = False) -> None:
        try:
            self._sync_once(force_rebuild)
        except _NeedRebuild:
            logger.warning("History index: a snapshot was extended after indexing; rebuilding cleanly")
            self._sync_once(True)

    def _sync_once(self, force_rebuild: bool) -> None:
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            meta = self._meta(c)
            size = os.stat(self.csv_path).st_size
            fingerprint = self._fingerprint()
            offset = int(meta.get("offset", "0") or 0)
            rebuild = (
                force_rebuild
                or meta.get("schema") != str(SCHEMA_VERSION)
                or meta.get("fingerprint") != fingerprint
                or offset > size
            )
            if rebuild:
                if meta:
                    logger.info("History index: rebuilding from CSV (%s)", "changed/rotated" if offset else "first build")
                self._drop_all(c)
                self._create_schema(c)
                meta, offset = {}, 0
            else:
                self._create_schema(c)
            if offset >= size:
                c.execute("COMMIT")
                return

            started = time.time()
            state = self._load_state(c, meta)
            total_rows_before = state["rows"]
            consumed_total = 0
            with self.csv_path.open("rb") as handle:
                handle.seek(offset)
                carry_over = b""
                while True:
                    block = handle.read(CHUNK_BYTES)
                    if not block:
                        break
                    block = carry_over + block
                    cut = block.rfind(b"\n") + 1
                    if cut == 0:
                        carry_over = block
                        continue
                    carry_over = block[cut:]
                    self._ingest(c, block[:cut], state, is_first=(offset == 0 and consumed_total == 0))
                    consumed_total += cut
            self._finish(c, state, offset + consumed_total, fingerprint)
            c.execute("COMMIT")
            if rebuild or state["rows"] - total_rows_before > 200_000:
                try:  # fold the big write-ahead log back so the file stays small
                    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
            self._cache.clear()
            added = state["rows"] - total_rows_before
            if added > 20_000 or rebuild:
                logger.info("History index: ingested %d rows in %.1fs", added, time.time() - started)
        except BaseException:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    # ------------------------------------------------------------ ingestion
    def _load_state(self, c: sqlite3.Connection, meta: dict[str, str]) -> dict:
        header = json.loads(meta["header"]) if meta.get("header") else None
        return {
            "header": header,
            "ix": None,
            "rows": int(meta.get("rows", "0") or 0),
            "vid_ids": dict(c.execute("SELECT video_id, id FROM vids")),
            "strs": dict(c.execute("SELECT s, id FROM strs")),
            "snap_ids": {ca: [sid, ts] for sid, ca, ts in c.execute("SELECT id, checked_at, ts_us FROM snaps")},
            "latest": {
                vid_s: [first_row, checked_at]
                for vid_s, first_row, checked_at in c.execute(
                    "SELECT v.video_id, l.first_row, l.checked_at FROM latest l JOIN vids v ON v.id = l.vid"
                )
            },
            "carry": dict(c.execute("SELECT vid, views FROM carry")),
            "carry_total": int(meta.get("carry_total", "0") or 0),
            "carry_ts": int(meta.get("carry_ts", "-9223372036854775807") or -9223372036854775807),
            "max_ts": int(meta.get("max_ts", "-9223372036854775807") or -9223372036854775807),
            "next_snap": (c.execute("SELECT COALESCE(MAX(id), 0) FROM snaps").fetchone()[0] or 0) + 1,
            "next_vid": (c.execute("SELECT COALESCE(MAX(id), 0) FROM vids").fetchone()[0] or 0) + 1,
            "next_str": (c.execute("SELECT COALESCE(MAX(id), 0) FROM strs").fetchone()[0] or 0) + 1,
            "next_rowid": (c.execute("SELECT COALESCE(MAX(rowid), 0) FROM obs").fetchone()[0] or 0) + 1,
            "agg": {},          # snap id -> [sum, n, row_lo, row_hi, is_new, checked_at, ts]
            "dirty_latest": {}, # video_id -> fields
            "new_vids": [], "new_strs": [],
            "changed_carry": set(),
            "carry_by_snap": {},
            "disorder": False,
            "reopened": False,
            "cur": None,        # working set of the snapshot currently being read
        }

    def _finalize_snapshot(self, state: dict) -> None:
        cur = state["cur"]
        if cur is None:
            return
        state["cur"] = None
        sid, ts, pending = cur["sid"], cur["ts"], cur["pending"]
        if ts is None:
            return
        if ts < state["carry_ts"]:
            state["disorder"] = True
            return
        carry, total = state["carry"], state["carry_total"]
        changed = state["changed_carry"]
        for vid, views in pending.items():
            total += views - carry.get(vid, 0)
            carry[vid] = views
            changed.add(vid)
        state["carry_total"] = total
        state["carry_ts"] = ts
        state["carry_by_snap"][sid] = total

    def _ingest(self, c: sqlite3.Connection, data: bytes, state: dict, is_first: bool) -> None:
        reader = csv.reader(io.StringIO(data.decode("utf-8", "replace"), newline=""))
        if state["header"] is None:
            header = next(reader, None)
            if not header:
                return
            state["header"] = header
        header = state["header"]
        ncols = len(header)
        ix = {name: i for i, name in enumerate(header)}
        i_chk, i_vid = ix["checked_at"], ix["youtube_video_id"]
        i_view, i_like, i_com = ix["view_count"], ix["like_count"], ix["comment_count"]
        i_priv, i_ust = ix["privacy_status"], ix["upload_status"]
        pad = [""] * ncols

        vid_ids, strs, snap_ids = state["vid_ids"], state["strs"], state["snap_ids"]
        latest, dirty = state["latest"], state["dirty_latest"]
        agg = state["agg"]
        new_vids, new_strs = state["new_vids"], state["new_strs"]
        obs_batch: list[tuple] = []
        rows = state["rows"]
        next_rowid = state["next_rowid"]
        ts_cache: dict[str, Optional[int]] = {}

        def code(text: str) -> int:
            found = strs.get(text)
            if found is None:
                found = state["next_str"]
                state["next_str"] += 1
                strs[text] = found
                new_strs.append((found, text))
            return found

        for fields in reader:
            if not fields:
                continue
            rows += 1
            nf = len(fields)
            if nf < ncols:
                fields = fields + pad[: ncols - nf]
            elif nf > ncols:
                fields = fields[:ncols]
            checked_at = fields[i_chk]
            video_id = fields[i_vid]

            if video_id:
                prev = latest.get(video_id)
                if prev is None:
                    latest[video_id] = [rows, checked_at]
                    dirty[video_id] = fields
                elif checked_at > prev[1]:
                    prev[1] = checked_at
                    dirty[video_id] = fields

            info = snap_ids.get(checked_at)
            if info is None:
                ts = ts_cache.get(checked_at, False)
                if ts is False:
                    ts = _parse_ts(checked_at)
                    ts_cache[checked_at] = ts
                sid = state["next_snap"]
                state["next_snap"] += 1
                info = [sid, ts]
                snap_ids[checked_at] = info
                agg[sid] = [0.0, 0, None, None, True, checked_at, ts]
                if ts is not None:
                    if ts < state["max_ts"]:
                        state["disorder"] = True
                    else:
                        state["max_ts"] = ts
            sid, ts = info

            cur = state["cur"]
            if cur is None or cur["sid"] != sid:
                self._finalize_snapshot(state)
                a = agg.get(sid)
                if a is None:
                    # a snapshot indexed by an earlier sync received more rows
                    a = agg[sid] = [0.0, 0, None, None, False, checked_at, ts]
                    state["reopened"] = True
                elif a[2] is not None or a[1]:
                    # started earlier in this sync and now interleaved with another
                    state["disorder"] = True
                cur = state["cur"] = {"sid": sid, "ts": ts, "seen": set(), "pending": {}}
            a = agg[sid]

            if ts is not None:
                a[0] += _num(fields[i_view])
                a[1] += 1
            if video_id and video_id not in cur["seen"]:
                cur["seen"].add(video_id)
                vid = vid_ids.get(video_id)
                if vid is None:
                    vid = state["next_vid"]
                    state["next_vid"] += 1
                    vid_ids[video_id] = vid
                    new_vids.append((vid, video_id))
                views = _int(fields[i_view])
                obs_batch.append(
                    (sid, vid, views, _int(fields[i_like]), _int(fields[i_com]), code(fields[i_priv]), code(fields[i_ust]))
                )
                if ts is not None:
                    cur["pending"][vid] = views
                if a[2] is None:
                    a[2] = next_rowid
                a[3] = next_rowid
                next_rowid += 1
                if len(obs_batch) >= OBS_BATCH:
                    c.executemany("INSERT INTO obs VALUES (?,?,?,?,?,?,?)", obs_batch)
                    obs_batch.clear()

        if obs_batch:
            c.executemany("INSERT INTO obs VALUES (?,?,?,?,?,?,?)", obs_batch)
        state["rows"] = rows
        state["next_rowid"] = next_rowid

    def _finish(self, c: sqlite3.Connection, state: dict, new_offset: int, fingerprint: str) -> None:
        self._finalize_snapshot(state)
        if state["reopened"]:
            # An already-indexed snapshot received more rows (a writer was slower
            # than SETTLE_SECONDS). Aggregates would be off, so start clean.
            raise _NeedRebuild()
        header = state["header"]
        c.executemany("INSERT OR IGNORE INTO vids(id, video_id) VALUES (?,?)", state["new_vids"])
        c.executemany("INSERT OR IGNORE INTO strs(id, s) VALUES (?,?)", state["new_strs"])
        for sid, (sum_views, n_rows, lo, hi, is_new, checked_at, ts) in state["agg"].items():
            if is_new:
                c.execute(
                    "INSERT INTO snaps(id, checked_at, ts_us, sum_views, n_rows, carry_total, row_lo, row_hi)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (sid, checked_at, ts, sum_views, n_rows, state["carry_by_snap"].get(sid), lo, hi),
                )
            else:
                c.execute(
                    "UPDATE snaps SET sum_views = sum_views + ?, n_rows = n_rows + ?, row_hi = COALESCE(?, row_hi),"
                    " row_lo = COALESCE(row_lo, ?) WHERE id = ?",
                    (sum_views, n_rows, hi, lo, sid),
                )
        vid_ids = state["vid_ids"]
        c.executemany(
            "INSERT OR REPLACE INTO latest(vid, first_row, checked_at, row_json) VALUES (?,?,?,?)",
            [
                (vid_ids[video_id], state["latest"][video_id][0], state["latest"][video_id][1], json.dumps(fields, ensure_ascii=False))
                for video_id, fields in state["dirty_latest"].items()
            ],
        )
        if state["disorder"]:
            self._recompute_carry(c, state)
        else:
            c.executemany(
                "INSERT OR REPLACE INTO carry(vid, views) VALUES (?,?)",
                [(vid, state["carry"][vid]) for vid in state["changed_carry"]],
            )
            for sid, total in state["carry_by_snap"].items():
                c.execute("UPDATE snaps SET carry_total = ? WHERE id = ?", (total, sid))
        c.execute("CREATE INDEX IF NOT EXISTS obs_vid ON obs(vid, snap, views, likes, comments, priv, ustat)")
        c.execute("CREATE INDEX IF NOT EXISTS snaps_ts ON snaps(ts_us)")
        rev = int(self._meta(c).get("rev", "0") or 0) + 1
        items = {
            "schema": str(SCHEMA_VERSION), "offset": str(new_offset), "fingerprint": fingerprint,
            "header": json.dumps(header), "rows": str(state["rows"]), "rev": str(rev),
            "carry_total": str(state["carry_total"]), "carry_ts": str(state["carry_ts"]),
            "max_ts": str(state["max_ts"]), "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        c.executemany("INSERT OR REPLACE INTO meta(k, v) VALUES (?,?)", list(items.items()))

    def _recompute_carry(self, c: sqlite3.Connection, state: dict) -> None:
        """Slow path for out-of-order snapshots: rebuild carried totals in true time order."""
        logger.warning("History index: out-of-order snapshots detected, recomputing carried totals")
        carry: dict[int, int] = {}
        total = 0
        last_ts = -9223372036854775807
        updates = []
        for sid, ts, lo, hi in c.execute(
            "SELECT id, ts_us, row_lo, row_hi FROM snaps WHERE ts_us IS NOT NULL ORDER BY ts_us, id"
        ).fetchall():
            if lo is not None:
                for vid, views in c.execute(
                    "SELECT vid, views FROM obs WHERE rowid BETWEEN ? AND ? AND snap = ? ORDER BY rowid", (lo, hi, sid)
                ).fetchall():
                    total += views - carry.get(vid, 0)
                    carry[vid] = views
            updates.append((total, sid))
            last_ts = ts
        c.executemany("UPDATE snaps SET carry_total = ? WHERE id = ?", updates)
        c.execute("DELETE FROM carry")
        c.executemany("INSERT INTO carry(vid, views) VALUES (?,?)", list(carry.items()))
        state["carry_total"], state["carry_ts"] = total, last_ts

    # ------------------------------------------------------------- queries
    def _read(self):
        self.ensure()
        c = self._conn()
        row = c.execute("SELECT v FROM meta WHERE k = 'rev'").fetchone()
        rev = int(row[0]) if row else 0
        if rev != self._cache_rev:
            self._cache.clear()
            self._cache_rev = rev
        return c

    def version(self) -> int:
        """Bumps whenever the indexed data changes (syncs first).

        Use this - not the CSV's mtime - as a cache key for anything derived
        from the index: the index can lag the file by a moment while a writer
        is mid-append, and a file-mtime key would pin that stale answer.
        """
        self._read()
        return self._cache_rev

    def info(self) -> dict:
        c = self._read()
        meta = self._meta(c)
        return {
            "rows": int(meta.get("rows", "0") or 0),
            "snapshots": c.execute("SELECT COUNT(*) FROM snaps").fetchone()[0],
            "videos": c.execute("SELECT COUNT(*) FROM vids").fetchone()[0],
            "csv_bytes": self.csv_path.stat().st_size if self.csv_path.exists() else 0,
            "index_bytes": sum(p.stat().st_size for p in self.db_path.parent.glob(self.db_path.name + "*") if p.is_file()),
            "updated_at": meta.get("updated_at", ""),
            "last_error": self.last_error,
        }

    def latest_rows(self) -> list[dict[str, str]]:
        """Newest row per video, in first-seen order (same shape the CSV reader gave)."""
        c = self._read()
        cached = self._cache.get("latest")
        if cached is None:
            header = json.loads(self._meta(c).get("header", "[]"))
            cached = [
                dict(zip(header, json.loads(row_json)))
                for (row_json,) in c.execute("SELECT row_json FROM latest ORDER BY first_row")
            ]
            self._cache["latest"] = cached
        return cached  # type: ignore[return-value]

    def latest_checked_at(self) -> Optional[datetime]:
        c = self._read()
        row = c.execute("SELECT checked_at FROM snaps WHERE ts_us IS NOT NULL ORDER BY ts_us DESC, id LIMIT 1").fetchone()
        if not row:
            return None
        try:
            return datetime.fromisoformat(row[0])
        except ValueError:
            return None

    def snapshot_index(self) -> SnapshotIndex:
        c = self._read()
        cached = self._cache.get("index")
        if cached is None:
            ts, carry = [], []
            for us, total in c.execute("SELECT ts_us, carry_total FROM snaps WHERE ts_us IS NOT NULL ORDER BY ts_us, id"):
                ts.append(us)
                carry.append(total or 0)
            cached = self._cache["index"] = SnapshotIndex(ts, carry)
        return cached  # type: ignore[return-value]

    def snapshot_sums(self) -> list[tuple[str, int, float, int]]:
        """(checked_at, ts_us, sum of every row's view_count, row count) per snapshot, file order."""
        c = self._read()
        cached = self._cache.get("sums")
        if cached is None:
            cached = self._cache["sums"] = c.execute(
                "SELECT checked_at, ts_us, sum_views, n_rows FROM snaps WHERE ts_us IS NOT NULL ORDER BY id"
            ).fetchall()
        return cached  # type: ignore[return-value]

    def video_snapshots(self, video_id: str) -> "SnapshotSeries | list":
        """All saved snapshots for one video, oldest first (lazy string dicts)."""
        c = self._read()
        row = c.execute("SELECT id FROM vids WHERE video_id = ?", (video_id,)).fetchone()
        if not row:
            return []
        snap_str = self._cache.get("snap_str")
        if snap_str is None:
            snap_str = self._cache["snap_str"] = dict(c.execute("SELECT id, checked_at FROM snaps"))
        str_by_id = self._cache.get("str_by_id")
        if str_by_id is None:
            str_by_id = self._cache["str_by_id"] = dict(c.execute("SELECT id, s FROM strs"))
        rows = c.execute(
            "SELECT snap, views, likes, comments, priv, ustat FROM obs WHERE vid = ? ORDER BY snap", (row[0],)
        ).fetchall()
        rows.sort(key=lambda r: snap_str[r[0]])  # stable: ties keep file order
        return SnapshotSeries(rows, video_id, snap_str, str_by_id)


class _NeedRebuild(Exception):
    pass


_STORES: dict[str, HistoryStore] = {}
_STORES_LOCK = threading.Lock()


def get_store() -> HistoryStore:
    """Process-wide store for the configured history file."""
    key = str(config.YOUTUBE_STATS_HISTORY_FILE)
    store = _STORES.get(key)
    if store is None:
        with _STORES_LOCK:
            store = _STORES.get(key)
            if store is None:
                db = Path(config.YOUTUBE_STATS_HISTORY_FILE).with_name("stats_index.sqlite3")
                store = _STORES[key] = HistoryStore(Path(config.YOUTUBE_STATS_HISTORY_FILE), db)
    return store


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "info"
    store = get_store()
    t0 = time.time()
    if cmd == "rebuild":
        for p in store.db_path.parent.glob(store.db_path.name + "*"):
            p.unlink()
    store.ensure()
    info = store.info()
    print(json.dumps(info, indent=2), f"\n({time.time() - t0:.1f}s)")
