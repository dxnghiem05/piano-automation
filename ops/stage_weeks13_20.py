"""Apply the Weeks 13-20 growth-plan staging batch.

Reads metadata/weeks13_20_staging_plan.csv and, for every row:
  * hardlinks the source clip to its new clip_XXXXXX.mp4 name (no extra disk)
  * appends a metadata.csv row so generate_metadata does not invent a title
  * records the clip's content_type in clip_content_type.csv
  * appends a repost_log.csv row

Every mutation is additive. Nothing already uploaded to YouTube is touched, and
the batch is not live until "Run Now" is pressed in the dashboard. Re-running is
safe: rows whose new clip already exists are skipped.

Usage:  python3 ops/stage_weeks13_20.py --dry-run [--limit N]
        python3 ops/stage_weeks13_20.py --apply   [--limit N]
"""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config

PLAN_FILE = config.METADATA_DIR / "weeks13_20_staging_plan.csv"
CLIP_CONTENT_TYPE_FILE = config.METADATA_DIR / "clip_content_type.csv"
REPOST_LOG = config.LOGS_DIR / "repost_log.csv"
REPOST_FIELDS = [
    "created_at", "source_clip", "new_clip", "source_week", "source_youtube_video_id",
    "source_current_views", "source_views_24h", "original_caption", "new_caption",
    "file_method", "reason",
]
REASON = "weeks_13_20_growth_plan"
HASHTAGS = " ".join(config.HASHTAGS)
LEAF = "\U0001f343"


def read_plan() -> list[dict]:
    with PLAN_FILE.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def read_metadata() -> tuple[list[dict], list[str]]:
    with config.METADATA_FILE.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        return rows, list(reader.fieldnames or ["filename", "title", "description"])


def read_clip_content_types() -> dict[str, str]:
    if not CLIP_CONTENT_TYPE_FILE.exists():
        return {}
    with CLIP_CONTENT_TYPE_FILE.open(encoding="utf-8", newline="") as handle:
        return {r["clip_filename"]: r["content_type"] for r in csv.DictReader(handle) if r.get("clip_filename")}


def link_or_copy(source: Path, destination: Path) -> str:
    try:
        os.link(source, destination)
        return "hardlink"
    except OSError:
        shutil.copy2(source, destination)
        return "copy"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0, help="only process the first N rows")
    args = parser.parse_args()
    if not (args.apply or args.dry_run):
        raise SystemExit("pass --dry-run or --apply")

    plan = read_plan()
    if args.limit:
        plan = plan[: args.limit]

    metadata_rows, fieldnames = read_metadata()
    metadata_by_name = {row["filename"]: row for row in metadata_rows}
    labels = read_clip_content_types()

    todo, skipped = [], 0
    for row in plan:
        new_clip = row["new_clip"]
        source = config.CLIPS_DIR / row["source_clip"]
        target = config.CLIPS_DIR / new_clip
        if target.exists() and new_clip in metadata_by_name:
            skipped += 1
            continue
        if target.exists() != (new_clip in metadata_by_name):
            raise SystemExit(f"half-staged row, fix by hand: {new_clip}")
        if not source.exists():
            raise SystemExit(f"source clip missing: {source}")
        todo.append(row)

    print(f"plan rows        : {len(plan)}")
    print(f"already staged   : {skipped}")
    print(f"to stage         : {len(todo)}")
    if todo:
        print(f"first            : {todo[0]['new_clip']}  <- {todo[0]['source_clip']}  @ {todo[0]['slot']}")
        print(f"last             : {todo[-1]['new_clip']} <- {todo[-1]['source_clip']} @ {todo[-1]['slot']}")
    if args.dry_run or not todo:
        print("\nDRY RUN - nothing written" if args.dry_run else "\nnothing to do")
        return

    now = datetime.now(ZoneInfo(config.TIMEZONE)).isoformat()
    repost_rows, linked = [], 0
    for row in todo:
        new_clip = row["new_clip"]
        method = link_or_copy(config.CLIPS_DIR / row["source_clip"], config.CLIPS_DIR / new_clip)
        entry = {name: "" for name in fieldnames}
        entry["filename"] = new_clip
        entry["title"] = f"{row['caption_word']} {LEAF} {HASHTAGS}"
        entry["description"] = HASHTAGS
        metadata_rows.append(entry)
        metadata_by_name[new_clip] = entry
        labels[new_clip] = row["content_type"]
        linked += 1
        repost_rows.append({
            "created_at": now,
            "source_clip": row["source_clip"],
            "new_clip": new_clip,
            "source_week": "",
            "source_youtube_video_id": "",
            "source_current_views": "",
            "source_views_24h": row.get("score", ""),
            "original_caption": "",
            "new_caption": row["caption_word"],
            "file_method": method,
            "reason": REASON,
        })

    metadata_rows.sort(key=lambda item: item["filename"])
    with config.METADATA_FILE.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(metadata_rows)

    with CLIP_CONTENT_TYPE_FILE.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["clip_filename", "content_type"])
        writer.writeheader()
        for name in sorted(labels):
            writer.writerow({"clip_filename": name, "content_type": labels[name]})

    write_header = not REPOST_LOG.exists()
    with REPOST_LOG.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPOST_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerows(repost_rows)

    highest = max(int(name[5:11]) for name in metadata_by_name if name.startswith("clip_"))
    config.CLIP_COUNTER_FILE.write_text(str(highest), encoding="utf-8")

    print(f"\nSTAGED {linked} clips")
    print(f"  metadata rows now      : {len(metadata_rows)}")
    print(f"  content-type labels now: {len(labels)}")
    print(f"  clip counter set to    : {highest}")


if __name__ == "__main__":
    main()
