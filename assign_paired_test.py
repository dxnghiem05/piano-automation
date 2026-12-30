"""Lay the 12 originals and 12 control reposts into one paired 6-day grid.

Aug 25-30, four slots a day (17:15 / 18:15 / 20:15 / 21:15 PT), two clips from
each arm per day. The arms swap slot pairs on alternate days so neither one
inherits the stronger hours over the run.

    python3 assign_paired_test.py          # show the grid, change nothing
    python3 assign_paired_test.py --apply  # write it to YouTube + uploads_log

Safe to re-run. Only touches the 24 clips named below, only moves publishAt,
and skips anything already public.
"""

from __future__ import annotations

import csv
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import config
from youtube_upload import get_youtube_service

ORIGINALS = [f"clip_{n:06d}.mp4" for n in range(2076, 2088)]
START_DATE = (2026, 8, 25)
SLOTS = [(17, 15), (18, 15), (20, 15), (21, 15)]


def control_arm() -> list[str]:
    with open(config.REPOST_ALLOWLIST_FILE, newline="", encoding="utf-8") as fh:
        return [r["new_clip"] for r in csv.DictReader(fh)]


def build_grid(originals: list[str], reposts: list[str]) -> list[tuple[str, str, datetime]]:
    """Return (clip, arm, when). Arms swap slot pairs on alternate days."""
    tz = ZoneInfo(config.TIMEZONE)
    day0 = datetime(*START_DATE, tzinfo=tz)
    o, r = list(originals), list(reposts)
    out: list[tuple[str, str, datetime]] = []
    day = 0
    while o or r:
        base = day0 + timedelta(days=day)
        # even days: originals take slots 1 and 3; odd days they take 2 and 4
        order = ["O", "R", "O", "R"] if day % 2 == 0 else ["R", "O", "R", "O"]
        for arm, (hh, mm) in zip(order, SLOTS):
            pool = o if arm == "O" else r
            if not pool:
                continue
            out.append((pool.pop(0), arm, base.replace(hour=hh, minute=mm)))
        day += 1
    return out


def main() -> None:
    apply = "--apply" in sys.argv
    rows = list(csv.DictReader(open(config.UPLOAD_LOG_FILE, newline="", encoding="utf-8")))
    by_clip = {r["clip_filename"]: r for r in rows if r.get("status") == "uploaded"}

    reposts = control_arm()
    missing = [c for c in ORIGINALS + reposts if c not in by_clip]
    if missing:
        print("These clips are not uploaded yet - press Clip + Upload first:")
        for c in missing:
            print("   ", c)
        return

    grid = build_grid(ORIGINALS, reposts)
    tz = ZoneInfo(config.TIMEZONE)
    now = datetime.now(tz)
    past = [(c, w) for c, _, w in grid if w <= now + timedelta(minutes=30)]
    if past:
        print(f"WARNING: {len(past)} slot(s) are already in the past or imminent.")
        print("         Edit START_DATE and re-run.\n")

    print(f"{'WHEN':<24} {'ARM':<10} {'CLIP':<18} VIDEO ID")
    last = None
    for clip, arm, when in grid:
        if last and when.date() != last:
            print()
        last = when.date()
        label = "original" if arm == "O" else "repost"
        print(f'{when.strftime("%a %m-%d  %I:%M %p"):<24} {label:<10} {clip:<18} '
              f'{by_clip[clip]["youtube_video_id"]}')

    n_o = sum(1 for _, a, _ in grid if a == "O")
    print(f"\n{len(grid)} clips over {len({w.date() for _,_,w in grid})} days "
          f"- {n_o} original, {len(grid)-n_o} repost")

    if not apply:
        print("\nDry run. Re-run with --apply to commit.")
        return
    if past:
        print("\nRefusing to apply with slots in the past. Fix START_DATE first.")
        return

    service = get_youtube_service()
    moved: dict[str, str] = {}
    for clip, _arm, when in grid:
        vid = by_clip[clip]["youtube_video_id"]
        try:
            found = service.videos().list(part="status", id=vid).execute().get("items", [])
            if not found:
                print(f"  !! {vid} not found - skipped")
                continue
            status = dict(found[0].get("status", {}))
            if status.get("privacyStatus") == "public":
                print(f"  !! {vid} already public - skipped")
                continue
            status["publishAt"] = when.isoformat()
            status["privacyStatus"] = "private"
            service.videos().update(part="status", body={"id": vid, "status": status}).execute()
            moved[clip] = when.isoformat()
            print(f"  ok {clip} -> {when.strftime('%a %m-%d %I:%M %p')}")
        except Exception as exc:  # noqa: BLE001
            print(f"  !! {vid} failed: {exc}")

    if not moved:
        print("\nNothing changed on YouTube; uploads_log.csv left alone.")
        return
    for row in rows:
        t = moved.get(row.get("clip_filename", ""))
        if t and row.get("youtube_video_id"):
            row["scheduled_publish_time"] = t
    backup = config.UPLOAD_LOG_FILE.with_suffix(".csv.bak-paired")
    backup.write_text(config.UPLOAD_LOG_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    with open(config.UPLOAD_LOG_FILE, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"\nMoved {len(moved)} clip(s). uploads_log.csv updated (backup: {backup.name}).")


if __name__ == "__main__":
    main()
