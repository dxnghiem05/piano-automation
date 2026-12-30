"""Video discovery and clip generation using ffmpeg and ffprobe."""

from __future__ import annotations

import csv
import json
import logging
import math
import random
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import config
import silence_scan
from media_tools import media_tool_path, require_media_tool

logger = logging.getLogger(__name__)

CLIP_SOURCES_FILE = config.METADATA_DIR / "clip_sources.csv"


@dataclass(frozen=True)
class SourceVideo:
    """A discovered source video and its measured duration."""

    path: Path
    duration_seconds: float


@dataclass(frozen=True)
class GeneratedClip:
    """A generated short clip."""

    source_path: Path
    clip_path: Path
    start_seconds: float
    duration_seconds: float


def ensure_directories() -> None:
    """Create all application folders if they are missing."""
    for directory in [
        config.INPUT_DIR,
        config.PROCESSING_DIR,
        config.CLIPS_DIR,
        config.UPLOADED_DIR,
        config.METADATA_DIR,
        config.LOGS_DIR,
        config.CREDENTIALS_DIR,
    ]:
        directory.mkdir(parents=True, exist_ok=True)


def verify_ffmpeg_tools() -> None:
    """Verify ffmpeg and ffprobe are installed."""
    missing = [tool for tool in ("ffmpeg", "ffprobe") if media_tool_path(tool) is None]
    if missing:
        raise RuntimeError(
            f"Missing required tool(s): {', '.join(missing)}. Install ffmpeg with Homebrew: brew install ffmpeg"
        )


def discover_videos(input_dir: Path = config.INPUT_DIR) -> list[SourceVideo]:
    """Find valid source videos recursively in the input folder."""
    logger.info("Scanning for videos in %s", input_dir)
    videos: list[SourceVideo] = []

    for path in sorted(input_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in config.SUPPORTED_VIDEO_EXTENSIONS:
            continue

        try:
            duration = get_video_duration(path)
        except Exception as exc:
            logger.exception("Skipping invalid or unreadable video %s: %s", path, exc)
            continue

        if duration <= 0:
            logger.error("Skipping video with non-positive duration: %s", path)
            continue

        videos.append(SourceVideo(path=path, duration_seconds=duration))
        logger.info("Discovered video: %s (%.2f seconds)", path, duration)

    return videos


def get_video_duration(path: Path) -> float:
    """Read actual video duration with ffprobe."""
    command = [
        require_media_tool("ffprobe"),
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    payload = json.loads(result.stdout)
    return float(payload["format"]["duration"])


def read_clip_sources() -> dict[str, str]:
    """Read the permanent clip_filename -> source video filename record.

    Written once per clip, at generation time (see _record_clip_source).
    Used by main.diversify_clip_order() so a day's posts aren't all cut from
    the same source video: clips cut from one source get consecutive numbers,
    so picking "the next N clips" by filename alone could post an entire day
    from a single video.
    """
    if not CLIP_SOURCES_FILE.exists():
        return {}
    with CLIP_SOURCES_FILE.open("r", newline="", encoding="utf-8") as file:
        return {
            row["clip_filename"]: row["source_filename"]
            for row in csv.DictReader(file)
            if row.get("clip_filename") and row.get("source_filename")
        }


def _record_clip_source(clip_filename: str, source_filename: str) -> None:
    """Append one clip's source video to the permanent record.

    Append-only (not read-modify-rewrite) so a crash partway through a long
    video never loses the rows already written for clips cut earlier in the
    same video.
    """
    config.METADATA_DIR.mkdir(parents=True, exist_ok=True)
    is_new = not CLIP_SOURCES_FILE.exists()
    with CLIP_SOURCES_FILE.open("a", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        if is_new:
            writer.writerow(["clip_filename", "source_filename"])
        writer.writerow([clip_filename, source_filename])


def generate_clips_for_videos(videos: Iterable[SourceVideo]) -> list[GeneratedClip]:
    """Generate clips for all source videos."""
    generated: list[GeneratedClip] = []
    for video in videos:
        try:
            clips = generate_clips_for_video(video)
            generated.extend(clips)
            if clips:
                move_processed_source(video.path)
            else:
                logger.warning("No clips generated for %s; source left in input folder", video.path)
        except Exception as exc:
            logger.exception("Failed to process source video %s: %s", video.path, exc)
    return generated


def generate_clips_for_video(video: SourceVideo) -> list[GeneratedClip]:
    """Split one source video into Shorts clips, skipping the edges and any silence.

    The cut list comes from silence_scan.plan_for_video(): the 5-10s edge trim
    stretched to where the sound actually starts and stops, minus every internal
    silence of config.SILENCE_GAP_MIN_SECONDS or longer. Each remaining stretch is
    cut independently, so no clip spans a gap and no clip opens on dead air.
    With silence detection off the plan falls back to a plain fixed-offset window,
    which is the behaviour this had before.
    """
    logger.info("Generating clips from %s", video.path)

    plan = silence_scan.plan_for_video(video.path, duration=video.duration_seconds)
    logger.info("Clip plan - %s", silence_scan.describe(plan))
    for gap_start, gap_end in plan.gaps:
        logger.info("  skipping silence %.1fs-%.1fs (%.0fs) in %s",
                    gap_start, gap_end, gap_end - gap_start, video.path.name)
    for dropped in plan.dropped:
        logger.info("  dropping %.0fs stretch at %.1fs: shorter than %ss",
                    dropped.length, dropped.start, config.MINIMUM_CLIP_LENGTH)

    if not plan.ok:
        logger.warning("Skipping %s: %s", video.path, plan.reason)
        return []

    clips: list[GeneratedClip] = []
    for segment in plan.segments:
        clips.extend(_cut_segment(video, segment.start, segment.end))
    return clips


def _cut_segment(video: SourceVideo, window_start: float, window_end: float) -> list[GeneratedClip]:
    """Cut one playable stretch into back-to-back clips of the configured length."""
    clips: list[GeneratedClip] = []
    start = window_start

    while start < window_end:
        remaining = window_end - start
        if remaining < config.MINIMUM_CLIP_LENGTH:
            if remaining > 0.5:
                logger.info(
                    "Discarding %.2f-second remainder from %s because it is shorter than %d seconds",
                    remaining,
                    video.path,
                    config.MINIMUM_CLIP_LENGTH,
                )
            break

        clip_duration = choose_clip_duration(remaining)
        clip_number = next_clip_number()
        output_path = config.CLIPS_DIR / f"clip_{clip_number:06d}.mp4"

        run_ffmpeg_clip(video.path, output_path, start, clip_duration)
        clips.append(
            GeneratedClip(
                source_path=video.path,
                clip_path=output_path,
                start_seconds=start,
                duration_seconds=clip_duration,
            )
        )
        _record_clip_source(output_path.name, video.path.name)
        logger.info("Generated clip %s", output_path)
        start += clip_duration

    return clips


def generate_single_upload_clip(video: SourceVideo) -> list[GeneratedClip]:
    """Create one upload-ready clip from a short source video without chopping it."""
    clip_number = next_clip_number()
    output_path = config.CLIPS_DIR / f"clip_{clip_number:06d}.mp4"
    logger.info(
        "Source video %s is %.2f seconds, under %.2f seconds; keeping it as one clip",
        video.path,
        video.duration_seconds,
        config.CLIP_SOURCE_MIN_SECONDS,
    )
    run_ffmpeg_clip(video.path, output_path, 0, video.duration_seconds)
    _record_clip_source(output_path.name, video.path.name)
    logger.info("Generated single short-video clip %s", output_path)
    return [
        GeneratedClip(
            source_path=video.path,
            clip_path=output_path,
            start_seconds=0,
            duration_seconds=video.duration_seconds,
        )
    ]


def choose_clip_duration(remaining_seconds: float) -> float:
    """Choose a clip duration using the configured 20-30 second range."""
    if config.CLIP_MIN_SECONDS > config.CLIP_MAX_SECONDS:
        raise ValueError("CLIP_MIN_SECONDS cannot be greater than CLIP_MAX_SECONDS")

    if remaining_seconds <= config.CLIP_MAX_SECONDS:
        return remaining_seconds

    return float(random.randint(config.CLIP_MIN_SECONDS, config.CLIP_MAX_SECONDS))


def run_ffmpeg_clip(source: Path, output: Path, start_seconds: float, duration_seconds: float) -> None:
    """Create a vertical YouTube Shorts-compatible MP4 from any source orientation."""
    temp_output = config.PROCESSING_DIR / f"{output.stem}.partial{output.suffix}"
    if temp_output.exists():
        temp_output.unlink()

    command = [
        require_media_tool("ffmpeg"),
        "-hide_banner",
        "-y",
        "-ss",
        _format_seconds(start_seconds),
        "-i",
        str(source),
        "-t",
        _format_seconds(duration_seconds),
        "-filter_complex",
        vertical_shorts_filter(),
        "-map",
        "[v]",
        # First audio track only. iPhone recordings with Spatial Audio carry a
        # second 4-channel "apac" track that ffmpeg has no decoder for, and a
        # bare "0:a?" maps every audio stream - which made the whole command
        # fail with "Decoding requested, but no decoder found for: none"
        # (IMG_6872.mov, 2026-08-25). The stereo AAC track is stream 0 and is
        # the one we actually want.
        "-map",
        "0:a:0?",
        # Drop timed-metadata (mebx) tracks that iPhone clips also carry.
        "-dn",
        "-c:v",
        "libx264",
        "-preset",
        "slow",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        "-avoid_negative_ts",
        "make_zero",
        str(temp_output),
    ]

    try:
        subprocess.run(command, capture_output=True, text=True, check=True, timeout=600)
        temp_output.replace(output)
    except subprocess.CalledProcessError as exc:
        logger.error("ffmpeg failed for %s: %s", source, exc.stderr)
        if temp_output.exists():
            temp_output.unlink()
        raise


def vertical_shorts_filter() -> str:
    """Build an ffmpeg filter that fits vertical and horizontal videos into 9:16."""
    width = int(config.OUTPUT_WIDTH)
    height = int(config.OUTPUT_HEIGHT)
    return (
        f"[0:v]split=2[bg][fg];"
        f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},gblur=sigma=28,eq=brightness=-0.08[bg];"
        f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[v]"
    )


def next_clip_number() -> int:
    """Get and persist the next global clip number."""
    current = 0
    if config.CLIP_COUNTER_FILE.exists():
        try:
            current = int(config.CLIP_COUNTER_FILE.read_text(encoding="utf-8").strip() or "0")
        except ValueError:
            logger.warning("Clip counter was invalid; rebuilding from existing clips")
            current = highest_existing_clip_number()

    next_number = max(current, highest_existing_clip_number()) + 1
    config.CLIP_COUNTER_FILE.write_text(str(next_number), encoding="utf-8")
    return next_number


def highest_existing_clip_number() -> int:
    """Find the highest clip number already present in the clips folder."""
    highest = 0
    for path in config.CLIPS_DIR.glob("clip_*.mp4"):
        try:
            highest = max(highest, int(path.stem.split("_", 1)[1]))
        except (IndexError, ValueError):
            continue
    return highest


def move_processed_source(source: Path) -> Path:
    """Move a fully processed source video to uploaded/, avoiding overwrites."""
    destination = unique_destination(config.UPLOADED_DIR / source.name)
    shutil.move(str(source), str(destination))
    logger.info("Moved processed source %s to %s", source, destination)
    return destination


def unique_destination(path: Path) -> Path:
    """Return a non-colliding destination path."""
    if not path.exists():
        return path

    stem = path.stem
    suffix = path.suffix
    for index in range(1, 10_000):
        candidate = path.with_name(f"{stem}_{index:04d}{suffix}")
        if not candidate.exists():
            return candidate

    raise RuntimeError(f"Could not find a unique destination for {path}")


def _format_seconds(value: float) -> str:
    """Format seconds for ffmpeg arguments."""
    if math.isclose(value, round(value), abs_tol=0.001):
        return str(int(round(value)))
    return f"{value:.3f}"
