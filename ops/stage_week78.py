"""Apply the Week 7-8 staging plan: rename fresh clips, hardlink reuploads.

Imported by plan_week78.py when run with --apply. Every mutation is additive
or a rename of a clip that has never been uploaded, so nothing already live on
YouTube is touched.
"""

from __future__ import annotations

import csv
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config

REPOST_LOG = config.LOGS_DIR / "repost_log.csv"
REPOST_FIELDS = [
    "created_at",
    "source_clip",
    "new_clip",
    "source_week",
    "source_youtube_video_id",
    "source_current_views",
    "source_views_24h",
    "original_caption",
    "new_caption",
    "file_method",
    "reason",
]
REASON = "week_7_8_frequency_test_fill"
HASHTAGS = " ".join(config.HASHTAGS)


def read_metadata() -> tuple[list[dict], list[str]]:
    with config.METADATA_FILE.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        return list(reader), list(reader.fieldnames or [])


def write_metadata(rows: list[dict], fieldnames: list[str]) -> None:
    with config.METADATA_FILE.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def tracker_lookup() -> dict[str, dict]:
    with config.PROJECT_DATASET_CSV_FILE.open(encoding="utf-8") as handle:
        return {row["clip_id"]: row for row in csv.DictReader(handle)}


def link_or_copy(source: Path, destination: Path) -> str:
    """Hardlink when possible so reuploads cost no extra disk."""
    try:
        os.link(source, destination)
        return "hardlink"
    except OSError:
        shutil.copy2(source, destination)
        return "copy"


def apply_plan(plan: list[dict]) -> None:
    metadata_rows, fieldnames = read_metadata()
    metadata_by_name = {row["filename"]: row for row in metadata_rows}
    tracker = tracker_lookup()

    # Guard: never overwrite an existing clip file or metadata row.
    for row in plan:
        target = config.CLIPS_DIR / row["new_clip"]
        if target.exists():
            raise SystemExit(f"refusing to overwrite existing clip: {target}")
        if row["new_clip"] in metadata_by_name:
            raise SystemExit(f"metadata row already exists for {row['new_clip']}")

    renamed = 0
    linked = 0
    repost_rows: list[dict] = []
    now = datetime.now(ZoneInfo(config.TIMEZONE)).isoformat()

    for row in plan:
        source_name = row["source_clip"]
        new_name = row["new_clip"]
        source_path = config.CLIPS_DIR / source_name
        target_path = config.CLIPS_DIR / new_name

        if not source_path.exists():
            raise SystemExit(f"source clip missing: {source_path}")

        if row["method"] == "rename_fresh":
            source_path.rename(target_path)
            entry = metadata_by_name.get(source_name)
            if entry is None:
                raise SystemExit(f"no metadata row for fresh clip {source_name}")
            entry["filename"] = new_name
            renamed += 1
            continue

        method = link_or_copy(source_path, target_path)
        caption = row["new_caption"]
        new_row = {name: "" for name in fieldnames}
        new_row["filename"] = new_name
        new_row["title"] = f"{caption} \U0001f343 {HASHTAGS}"
        new_row["description"] = HASHTAGS
        metadata_rows.append(new_row)
        metadata_by_name[new_name] = new_row
        linked += 1

        source_stats = tracker.get(source_name, {})
        repost_rows.append(
            {
                "created_at": now,
                "source_clip": source_name,
                "new_clip": new_name,
                "source_week": row["source_week"],
                "source_youtube_video_id": source_stats.get("youtube_video_id", ""),
                "source_current_views": source_stats.get("current_views", ""),
                "source_views_24h": row["source_views_24h"],
                "original_caption": row["original_caption"],
                "new_caption": caption,
                "file_method": method,
                "reason": REASON,
            }
        )

    # Keep metadata.csv in clip-number order so it stays readable.
    metadata_rows.sort(key=lambda item: item["filename"])
    write_metadata(metadata_rows, fieldnames)

    write_header = not REPOST_LOG.exists()
    with REPOST_LOG.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPOST_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerows(repost_rows)

    print(f"\nSTAGED: {renamed} fresh clips renamed, {linked} reuploads linked")
    print(f"  metadata rows now: {len(metadata_rows)}")
    print(f"  repost_log entries added: {len(repost_rows)}")
