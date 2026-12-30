"""Application entry point."""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

import config
import content_labels
from generate_clips import (
    discover_videos,
    ensure_directories,
    generate_clips_for_videos,
    read_clip_sources,
    verify_ffmpeg_tools,
)
from generate_metadata import ClipMetadata, generate_metadata_for_clips
from logging_setup import configure_logging
import scheduler
from scheduler import generate_priority_schedule, generate_schedule, read_existing_schedule_times
from tracker import update_tracker
from youtube_upload import (
    is_youtube_quota_error,
    read_repost_clip_filenames,
    read_stale_deferred_filenames,
    read_upload_attempted_filenames,
    upload_clips,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunSummary:
    """End-of-run summary."""

    videos_found: int
    clips_generated: int
    clips_considered_for_upload: int
    uploads_completed: int
    uploads_skipped: int
    upload_failures: int


def main() -> None:
    """Run the full Shorts automation workflow."""
    args = parse_args()
    load_dotenv()
    ensure_directories()
    configure_logging()

    logger.info("Starting YouTube Shorts automation%s", " in clip-only mode" if args.clip_only else "")

    try:
        verify_ffmpeg_tools()
    except RuntimeError as exc:
        logger.exception("Startup check failed: %s", exc)
        print(f"Startup check failed: {exc}")
        return

    videos = discover_videos()
    generated_clips = generate_clips_for_videos(videos)
    content_labels.apply_content_type_hints_to_clips(generated_clips)

    clip_paths_to_consider = sorted({clip.clip_path for clip in generated_clips} | set(config.CLIPS_DIR.glob("clip_*.mp4")))
    pending_clip_paths = filter_not_attempted(clip_paths_to_consider)
    fresh_filenames = {clip.clip_path.name for clip in generated_clips}
    not_attempted = [] if args.clip_only else pending_clip_paths
    if not_attempted and getattr(config, "UPLOAD_ONLY_NEW_CONTENT", False):
        # "New" means original material, not merely "generated during this run".
        # Clips cut from a source video in an earlier run are still original and
        # must stay eligible; only recycled clips (logged in repost_log.csv) are
        # held back.
        reposts = read_repost_clip_filenames()
        held_back = len(not_attempted)
        allowed_reposts = read_repost_allowlist()
        limit = int(getattr(config, "REPOST_UPLOAD_LIMIT", 0))
        kept: list[Path] = []
        used = 0
        for path in not_attempted:
            if path.name in fresh_filenames or path.name not in reposts:
                kept.append(path)
            elif used < limit and path.name in allowed_reposts:
                kept.append(path)
                used += 1
        if used:
            logger.info("Included %d allow-listed repost(s) for the Phase 2 control arm.", used)
        not_attempted = kept
        logger.info(
            "UPLOAD_ONLY_NEW_CONTENT is on: queueing %d original clip(s), "
            "holding back %d recycled clip(s).",
            len(not_attempted), held_back - len(not_attempted),
        )
    # One run fills one day. A clip session can produce far more clips than a day
    # has slots; scheduling all of them would book the channel weeks ahead, so the
    # rest stay in clips/ as pending and go out on the next Run Now.
    not_attempted, held_for_later = apply_daily_cap(not_attempted)

    metadata_targets = sorted({clip.clip_path for clip in generated_clips}) if args.clip_only else pending_clip_paths
    metadata = generate_metadata_for_clips(metadata_targets)
    metadata_by_filename: dict[str, ClipMetadata] = {record.filename: record for record in metadata}
    schedule_times = build_schedule(not_attempted, fresh_filenames)

    uploads_enabled = getattr(config, "UPLOADS_ENABLED", True)
    if not_attempted and not uploads_enabled:
        logger.warning(
            "UPLOADS_ENABLED is False - skipping %d clip(s) that were otherwise eligible. "
            "Set UPLOADS_ENABLED = True in config.py to resume uploading.",
            len(not_attempted),
        )
        print("")
        print("UPLOADS ARE DISABLED")
        print("--------------------")
        print(f"{len(not_attempted)} clip(s) were ready but nothing was uploaded.")
        print("Reason: Shorts-feed distribution cut off 2026-08-21; see config.py.")
        print("Set UPLOADS_ENABLED = True in config.py to resume.")
        upload_results = []
    else:
        upload_results = upload_clips(not_attempted, metadata_by_filename, schedule_times) if not_attempted else []
    if not args.clip_only:
        update_tracker(videos, generated_clips)

    summary = RunSummary(
        videos_found=len(videos),
        clips_generated=len(generated_clips),
        clips_considered_for_upload=len(not_attempted),
        uploads_completed=sum(1 for result in upload_results if result.uploaded),
        uploads_skipped=sum(1 for result in upload_results if result.skipped),
        upload_failures=sum(1 for result in upload_results if result.error),
    )

    logger.info("Finished run: %s", summary)
    if any(result.error and is_youtube_quota_error(Exception(result.error)) for result in upload_results):
        logger.error("YouTube daily upload limit hit; stop uploading for today and try again tomorrow")
        print("")
        print("YOUTUBE DAILY UPLOAD LIMIT HIT")
        print("--------------------------------")
        print("YouTube rejected more uploads for today.")
        print("Stop uploading for the day, then press Run Now tomorrow to continue with the waiting clips.")
    print_summary(summary)


def read_repost_allowlist() -> set[str]:
    """Clip filenames explicitly cleared for the Phase 2 controlled repost arm.

    Only clips named here can ever be uploaded while UPLOAD_ONLY_NEW_CONTENT is
    on, and only up to config.REPOST_UPLOAD_LIMIT of them per run.
    """
    path = getattr(config, "REPOST_ALLOWLIST_FILE", None)
    if path is None or not path.exists() or int(getattr(config, "REPOST_UPLOAD_LIMIT", 0)) <= 0:
        return set()
    names: set[str] = set()
    try:
        import csv as _csv
        with path.open(newline="", encoding="utf-8") as handle:
            for row in _csv.DictReader(handle):
                name = (row.get("new_clip") or "").strip()
                if name:
                    names.add(name)
    except OSError:
        logger.exception("Could not read the repost allowlist at %s", path)
    return names


def diversify_clip_order(clip_paths: list[Path]) -> list[Path]:
    """Reorder clips so the earliest picks span different source videos.

    Clips cut from one source video get consecutive clip numbers (see
    generate_clips.py), so taking "the first N clips" in filename order could
    post an entire day from a single video. This round-robins across source
    videos - recorded in metadata/clip_sources.csv at generation time - while
    keeping each video's own clips in their original relative order. A clip
    with no recorded source (generated before this existed) is treated as its
    own single-clip group, so older backlog is unaffected.
    """
    sources = read_clip_sources()
    groups: dict[str, list[Path]] = {}
    order: list[str] = []
    for path in clip_paths:
        key = sources.get(path.name) or f"__unknown__:{path.name}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(path)

    diversified: list[Path] = []
    while len(diversified) < len(clip_paths):
        for key in order:
            bucket = groups[key]
            if bucket:
                diversified.append(bucket.pop(0))
    return diversified


def apply_daily_cap(clip_paths: list[Path]) -> tuple[list[Path], list[Path]]:
    """Trim the upload queue to one day's free slots. Returns (queued, held_back).

    The queued clips are chosen to spread across source videos (see
    diversify_clip_order) rather than just taking the first N by filename, so
    one day's posts aren't all cut from the same source. Held-back clips keep
    their original filename order, unaffected, so later runs are unchanged.
    """
    capacity = scheduler.daily_slot_capacity()
    if capacity is None or len(clip_paths) <= capacity:
        return clip_paths, []

    queued = diversify_clip_order(clip_paths)[:capacity]
    queued_names = {path.name for path in queued}
    held = [path for path in clip_paths if path.name not in queued_names]

    source_count = len({read_clip_sources().get(path.name, path.name) for path in queued})
    logger.info(
        "Daily cap: scheduling %d clip(s) from %d source video(s) for the next day with "
        "free slots, holding back %d for the next run (SCHEDULE_HORIZON_DAYS = %s).",
        len(queued), source_count, len(held), getattr(config, "SCHEDULE_HORIZON_DAYS", 1),
    )
    print("")
    print(f"ONE DAY AT A TIME: {len(queued)} clip(s) queued from {source_count} source video(s), {len(held)} waiting")
    print("------------------------------------------------------")
    print("The rest stay in clips/ and go out on the next Run Now.")
    return queued, held


def build_schedule(clip_paths: list[Path], fresh_filenames: set[str]) -> list[datetime]:
    """Assign a publish time to every clip, newest source material first.

    Clips generated from input/ during this run are brand-new content and jump
    the queue: each takes the next upcoming slot hour, doubling up inside an
    hour that is already spoken for rather than waiting behind the repost
    backlog. Everything else keeps the normal behaviour of continuing after the
    last scheduled slot. Returned times line up index-for-index with
    ``clip_paths`` because upload_clips() pairs them positionally.
    """
    if not clip_paths:
        return []

    priority_enabled = getattr(config, "NEW_CONTENT_PRIORITY", False)
    # Original material gets the next upcoming slots. "Original" is the same
    # test the upload filter uses: cut from a source video and never logged as a
    # repost. Keying off fresh_filenames alone was wrong - clips cut in an
    # earlier run fell through to generate_schedule(), which continues after the
    # last existing slot and pushed 12 new clips a week into the future
    # (2026-08-24: uploaded for Sep 1-4 instead of Aug 25-28).
    reposts = read_repost_clip_filenames() if priority_enabled else set()
    fresh_indexes = (
        [
            index for index, path in enumerate(clip_paths)
            if path.name in fresh_filenames or path.name not in reposts
        ]
        if priority_enabled
        else []
    )
    backlog_indexes = [index for index in range(len(clip_paths)) if index not in set(fresh_indexes)]

    fresh_times = generate_priority_schedule(len(fresh_indexes))
    reserved = set(fresh_times) | read_existing_schedule_times()
    backlog_times = generate_schedule(len(backlog_indexes), existing_times=reserved)

    if len(fresh_times) < len(fresh_indexes) or len(backlog_times) < len(backlog_indexes):
        logger.warning(
            "Scheduler produced fewer slots than clips (fresh %d/%d, backlog %d/%d)",
            len(fresh_times), len(fresh_indexes), len(backlog_times), len(backlog_indexes),
        )

    schedule_times: list[datetime | None] = [None] * len(clip_paths)
    for index, timestamp in zip(fresh_indexes, fresh_times):
        schedule_times[index] = timestamp
    for index, timestamp in zip(backlog_indexes, backlog_times):
        schedule_times[index] = timestamp

    if fresh_indexes:
        logger.info(
            "Priority-scheduled %d new clip(s) into the next upcoming slots: %s",
            len(fresh_times),
            ", ".join(timestamp.isoformat() for timestamp in fresh_times[:5]),
        )

    return [timestamp for timestamp in schedule_times if timestamp is not None]


def parse_args() -> argparse.Namespace:
    """Parse command-line options."""
    parser = argparse.ArgumentParser(description="Run the Shorts automation workflow.")
    parser.add_argument(
        "--clip-only",
        action="store_true",
        help="Only move input videos into generated clips; do not upload anything to YouTube.",
    )
    return parser.parse_args()


def filter_not_attempted(clip_paths: list[Path]) -> list[Path]:
    """Return clips still eligible for upload.

    Excludes clips already uploaded or hard-failed, and also excludes stale
    deferred_quota clips whose scheduled slot is already in the past. Skipping
    stale deferred clips keeps a run continuing from the current prepared
    backlog (e.g. clip_000515) instead of re-queuing old June clips whose slots
    have passed. Future deferred clips and brand-new clips remain eligible.
    """
    skip = read_upload_attempted_filenames() | read_stale_deferred_filenames()
    return [clip_path for clip_path in clip_paths if clip_path.name not in skip]


def print_summary(summary: RunSummary) -> None:
    """Print a concise final summary."""
    print("")
    print("YouTube Shorts automation complete")
    print("----------------------------------")
    print(f"Videos found:              {summary.videos_found}")
    print(f"Clips generated:           {summary.clips_generated}")
    print(f"Clips queued for upload:   {summary.clips_considered_for_upload}")
    print(f"Uploads completed:         {summary.uploads_completed}")
    print(f"Uploads skipped:           {summary.uploads_skipped}")
    print(f"Upload failures:           {summary.upload_failures}")
    print(f"Log file:                  {config.APP_LOG_FILE}")


if __name__ == "__main__":
    main()
