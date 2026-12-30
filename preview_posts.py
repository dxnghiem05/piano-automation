"""Preview the next posts exactly as they will be created - without creating anything.

Read-only. It does not touch the title rotation, does not write metadata, does not
contact YouTube. Run it before a Run Now to check the layout:

    python preview_posts.py            the next run's posts
    python preview_posts.py -n 10      pretend there are 10 clips ready

What it shows per post, in the order the pipeline builds them:
  * the publish time it would get (config.GROWTH_SLOTS, with the daily cap applied)
  * the exact title string YouTube receives
  * the description string YouTube receives
  * the clip length, when the clip file exists
  * privacy / made-for-kids / synthetic-media flags as they are sent

If clips are already waiting in clips/ it previews those - with their real stored
titles where metadata.csv already has one. Otherwise it previews hypothetical clips
using the words the rotation would hand out next.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402
import scheduler  # noqa: E402
from generate_clips import read_clip_sources  # noqa: E402
from generate_metadata import (  # noqa: E402
    build_description,
    format_title,
    normalized_mood_words,
    read_metadata,
    read_title_state,
)
from main import diversify_clip_order  # noqa: E402
from media_tools import media_tool_path  # noqa: E402


def upcoming_titles(count: int) -> list:
    """The next `count` titles the rotation would produce - without consuming them."""
    words = normalized_mood_words()
    used = list(read_title_state())
    titles = []
    for _ in range(count):
        if len(used) >= len(words):
            used = []
        for index, word in enumerate(words):
            if index not in used:
                used.append(index)
                titles.append(format_title(word))
                break
    return titles


def pending_clips() -> list:
    """Clips waiting in clips/ that have not been uploaded or attempted yet."""
    try:
        from youtube_upload import read_repost_clip_filenames, read_upload_attempted_filenames

        attempted = read_upload_attempted_filenames()
        reposts = read_repost_clip_filenames() if getattr(config, "UPLOAD_ONLY_NEW_CONTENT", False) else set()
    except Exception:  # noqa: BLE001 - preview must work without the Google libraries
        attempted, reposts = set(), set()
    out = []
    for path in sorted(Path(config.CLIPS_DIR).glob("clip_*.mp4")):
        if path.name in attempted or path.name in reposts:
            continue
        out.append(path)
    # Same reordering apply_daily_cap() uses for real - spreads the day's
    # picks across source videos instead of taking them in filename order.
    return diversify_clip_order(out)


def clip_seconds(path: Path):
    probe = media_tool_path("ffprobe")
    if probe is None or not path.exists():
        return None
    try:
        out = subprocess.run(
            [probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        return float(out) if out else None
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Preview the next posts without creating anything.")
    parser.add_argument("-n", "--count", type=int, default=None,
                        help="preview this many posts instead of what is actually pending")
    args = parser.parse_args()

    waiting = pending_clips()
    capacity = scheduler.daily_slot_capacity()
    horizon = int(getattr(config, "SCHEDULE_HORIZON_DAYS", 0) or 0)

    if args.count is not None:
        count, source = args.count, "hypothetical"
    elif waiting:
        count, source = len(waiting), "pending"
    else:
        count, source = (capacity or 5), "hypothetical"

    queued = count if capacity is None else min(count, capacity)
    held = count - queued
    slots = scheduler.free_slots_in_horizon(max(horizon, 1))
    times = slots[:queued] if slots else []
    if len(times) < queued:  # cap off, or more clips than one day holds
        times = scheduler.generate_priority_schedule(queued)

    stored = read_metadata()
    titles, fresh_titles = [], upcoming_titles(queued)
    fresh_index = 0
    clips = waiting[:queued] if source == "pending" else []
    for index in range(queued):
        name = clips[index].name if index < len(clips) else ""
        record = stored.get(name)
        if record and record.title:
            titles.append((record.title, record.description, "already in metadata.csv"))
        else:
            titles.append((fresh_titles[fresh_index], build_description(), "next in the rotation"))
            fresh_index += 1

    schedule_label = " · ".join(
        f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"
        for h, m in scheduler.slot_times_for_day(scheduler.date.today())
    )
    print("")
    print("POST PREVIEW - nothing below has been created")
    print("=" * 74)
    print(f"Schedule          {schedule_label}  ({len(config.GROWTH_SLOTS)}/day)")
    print(f"Clip length       {config.CLIP_MIN_SECONDS}-{config.CLIP_MAX_SECONDS}s")
    print(f"Trim              first {config.SKIP_INTRO_SECONDS}-{config.SKIP_INTRO_MAX_SECONDS}s, "
          f"last {config.SKIP_OUTRO_SECONDS}-{config.SKIP_OUTRO_MAX_SECONDS}s")
    print(f"Title format      ONE WORD" + (f" + {config.TITLE_EMOJI}" if config.TITLE_EMOJI else " (no emoji)")
          + " + " + " ".join(config.HASHTAGS))
    print(f"Rotation          {len(normalized_mood_words())} words, "
          f"{len(read_title_state())} used so far this cycle")
    print(f"Privacy           {config.YOUTUBE_PRIVACY_STATUS} until its publish time "
          f"| made for kids: {config.YOUTUBE_MADE_FOR_KIDS} "
          f"| AI-generated: {config.YOUTUBE_CONTAINS_SYNTHETIC_MEDIA}")
    if capacity is not None:
        print(f"Daily cap         {capacity} slot(s) free on the next open day "
              f"(SCHEDULE_HORIZON_DAYS = {horizon})")
    print(f"Clips waiting     {len(waiting)} pending in clips/")
    clip_sources = read_clip_sources()
    videos_today = {clip_sources.get(clip.name, clip.name) for clip in clips}
    if source == "pending":
        print(f"Diversified       {len(videos_today)} different source video(s) in today's picks")
    print("=" * 74)

    for index in range(queued):
        title, description, origin = titles[index]
        when = times[index].strftime("%a %b %d, %-I:%M %p %Z") if index < len(times) else "no slot"
        name = clips[index].name if index < len(clips) else f"(clip #{index + 1}, not cut yet)"
        seconds = clip_seconds(clips[index]) if index < len(clips) else None
        from_video = clip_sources.get(name, "") if index < len(clips) else ""
        print("")
        print(f"  {index + 1}. {when}")
        print(f"     file         {name}" + (f"   {seconds:.1f}s" if seconds else ""))
        if from_video:
            print(f"     from         {from_video}")
        print(f"     title        {title}")
        print(f"     on the card  {title[:40]}{'…' if len(title) > 40 else ''}   ({len(title)} chars, ~40 visible)")
        print(f"     description  {description}")
        print(f"     source       {origin}")

    print("")
    if held > 0:
        print(f"  + {held} more clip(s) stay in clips/ and go out on the next Run Now.")
    print("=" * 74)
    print("")


if __name__ == "__main__":
    main()
