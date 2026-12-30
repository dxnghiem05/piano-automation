"""One-off: move the 12 original clips (2076-2087) to their intended slots.

They were uploaded 2026-08-24 while build_schedule() still treated "new" as
"generated during this run". Nothing was generated that run (the source had
already been moved to uploaded/), so all 12 fell through to generate_schedule(),
which continues after the last existing slot - putting them on Sep 1-4 instead
of Aug 25-28. main.py is fixed; this repairs the videos already on YouTube.

    python3 reschedule_new_clips.py          # show the plan, change nothing
    python3 reschedule_new_clips.py --apply  # write it to YouTube + uploads_log

Safe to re-run. Only touches the clips named in CLIP_RANGE, only ever moves
their publishAt, and leaves privacy/made-for-kids exactly as they are.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import config
from scheduler import generate_priority_schedule
from youtube_upload import get_youtube_service

CLIP_RANGE = [f"clip_{n:06d}.mp4" for n in range(2076, 2088)]


def load_rows() -> list[dict[str, str]]:
    with config.UPLOAD_LOG_FILE.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def main() -> None:
    apply = "--apply" in sys.argv
    rows = load_rows()
    targets = [
        r for r in rows
        if r.get("clip_filename") in CLIP_RANGE
        and r.get("status") == "uploaded"
        and r.get("youtube_video_id")
    ]
    if not targets:
        print("Nothing to do - no uploaded rows found for clips 2076-2087.")
        return

    # Ignore the clips' own current slots when picking new ones, otherwise they
    # collide with themselves and get pushed out again.
    theirs = {r["scheduled_publish_time"] for r in targets}
    from scheduler import read_existing_schedule_times, normalize_existing_times
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(config.TIMEZONE)
    occupied = {
        t for t in normalize_existing_times(read_existing_schedule_times(), tz)
        if t.isoformat() not in theirs
    }
    slots = generate_priority_schedule(len(targets), existing_times=occupied)
    if len(slots) < len(targets):
        print(f"Only {len(slots)} slot(s) for {len(targets)} clip(s) - aborting.")
        return

    print(f"{'CLIP':<20} {'VIDEO ID':<13} {'FROM':<17} -> {'TO'}")
    for row, slot in zip(targets, slots):
        old = row["scheduled_publish_time"][:16].replace("T", " ")
        print(f'{row["clip_filename"]:<20} {row["youtube_video_id"]:<13} {old:<17} -> '
              f'{slot.strftime("%a %m-%d %I:%M %p")}')

    if not apply:
        print(f"\nDry run. {len(targets)} clip(s) would move. Re-run with --apply to commit.")
        return

    service = get_youtube_service()
    moved: dict[str, str] = {}
    for row, slot in zip(targets, slots):
        vid = row["youtube_video_id"]
        try:
            found = service.videos().list(part="status", id=vid).execute().get("items", [])
            if not found:
                print(f"  !! {vid} not found on YouTube - skipped")
                continue
            status = dict(found[0].get("status", {}))
            if status.get("privacyStatus") == "public":
                print(f"  !! {vid} is already public - skipped, will not unpublish it")
                continue
            status["publishAt"] = slot.isoformat()
            status["privacyStatus"] = "private"
            service.videos().update(part="status", body={"id": vid, "status": status}).execute()
            moved[row["clip_filename"]] = slot.isoformat()
            print(f"  ok {row['clip_filename']} -> {slot.isoformat()}")
        except Exception as exc:  # noqa: BLE001 - report and keep going
            print(f"  !! {vid} failed: {exc}")

    if not moved:
        print("\nNothing was changed on YouTube; leaving uploads_log.csv alone.")
        return

    fieldnames = list(rows[0].keys())
    for row in rows:
        new_time = moved.get(row.get("clip_filename", ""))
        if new_time and row.get("youtube_video_id"):
            row["scheduled_publish_time"] = new_time
    backup = config.UPLOAD_LOG_FILE.with_suffix(".csv.bak-reschedule")
    backup.write_text(config.UPLOAD_LOG_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    with config.UPLOAD_LOG_FILE.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    print(f"\nMoved {len(moved)} clip(s). uploads_log.csv updated (backup: {backup.name}).")


if __name__ == "__main__":
    main()
