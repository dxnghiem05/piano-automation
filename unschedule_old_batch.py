"""Force the 102 Aug-22 duplicate uploads to stay unpublished.

uploads_log.csv still lists them as scheduled to publish 14/day across
2026-08-25 to 09-01 - exactly the days the paired test runs. Dustin set them to
Private in Studio, but the local log cannot see that and the YouTube API reports
a scheduled video as "private" either way, so neither source can confirm it.

This asks YouTube directly, clip by clip: if a publishAt is still set, it is
removed and the video is left private. Anything already unscheduled is reported
and skipped. Idempotent - safe to run whether or not the Studio edit worked.

    python3 unschedule_old_batch.py          # report only, change nothing
    python3 unschedule_old_batch.py --apply  # clear any schedules found

Never touches the 24 paired-test clips, and never makes anything public.
"""

from __future__ import annotations

import csv
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import config
from youtube_upload import get_youtube_service

PROTECTED = {f"clip_{n:06d}.mp4" for n in range(2076, 2088)}


def load_targets() -> list[dict[str, str]]:
    with open(config.REPOST_ALLOWLIST_FILE, newline="", encoding="utf-8") as fh:
        PROTECTED.update(r["new_clip"] for r in csv.DictReader(fh))
    now = datetime.now(ZoneInfo(config.TIMEZONE)).isoformat()
    with open(config.UPLOAD_LOG_FILE, newline="", encoding="utf-8") as fh:
        return [
            r for r in csv.DictReader(fh)
            if r.get("status") == "uploaded"
            and r.get("youtube_video_id")
            and r.get("scheduled_publish_time", "") > now
            and r["clip_filename"] not in PROTECTED
        ]


def main() -> None:
    apply = "--apply" in sys.argv
    targets = load_targets()
    if not targets:
        print("Nothing to check - no old batch entries are scheduled in the future.")
        return

    print(f"Checking {len(targets)} old-batch video(s) against YouTube.")
    print(f"({len(PROTECTED)} paired-test clips are protected and excluded.)\n")

    service = get_youtube_service()
    still_scheduled, already_clear, made_public, failed = [], [], [], []

    for i in range(0, len(targets), 50):
        batch = targets[i:i + 50]
        ids = ",".join(r["youtube_video_id"] for r in batch)
        found = {it["id"]: it for it in
                 service.videos().list(part="status", id=ids).execute().get("items", [])}
        for row in batch:
            vid = row["youtube_video_id"]
            item = found.get(vid)
            if not item:
                failed.append((row["clip_filename"], "not found"))
                continue
            status = item.get("status", {})
            if status.get("privacyStatus") == "public":
                made_public.append(row["clip_filename"])
            elif status.get("publishAt"):
                still_scheduled.append((row, dict(status)))
            else:
                already_clear.append(row["clip_filename"])

    print(f"  already unscheduled ... {len(already_clear)}")
    print(f"  STILL SCHEDULED ...... {len(still_scheduled)}")
    print(f"  already public ....... {len(made_public)}")
    if failed:
        print(f"  not found ............ {len(failed)}")

    if made_public:
        print("\n  NOTE: these already went public and are NOT touched:")
        for c in made_public[:10]:
            print(f"     {c}")

    if not still_scheduled:
        print("\nAll clear - the Studio edit worked. Nothing to do.")
        return

    print("\n  the ones still set to publish:")
    for row, st in still_scheduled[:10]:
        print(f"     {row['clip_filename']}  {st['publishAt'][:16].replace('T',' ')}")
    if len(still_scheduled) > 10:
        print(f"     ... and {len(still_scheduled)-10} more")

    if not apply:
        print(f"\nReport only. Re-run with --apply to clear {len(still_scheduled)} schedule(s).")
        return

    print()
    cleared = 0
    for row, status in still_scheduled:
        vid = row["youtube_video_id"]
        try:
            status.pop("publishAt", None)          # removing this cancels the schedule
            status["privacyStatus"] = "private"    # and it stays unpublished
            service.videos().update(part="status", body={"id": vid, "status": status}).execute()
            cleared += 1
            print(f"  ok {row['clip_filename']} unscheduled")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! {vid} failed: {exc}")

    print(f"\nCleared {cleared} of {len(still_scheduled)}.")
    print("uploads_log.csv is left as-is on purpose: its rows still record what was")
    print("uploaded and when it was meant to go out, and rewriting status there would")
    print("make these clips eligible for upload all over again.")


if __name__ == "__main__":
    main()
