"""Pre-clip silence analysis: find the quiet parts of a source video, then plan around them.

What this does, in order:

  1. ``scan(path)`` runs one ffmpeg pass with the ``silencedetect`` filter and returns
     every silent stretch as ``(start, end)`` seconds.  Audio only - the video is not
     decoded - so a 6-minute source scans in a second or two.  Results are cached in
     ``processing/silence_cache.json`` keyed on size+mtime, so re-scanning is free and
     the dashboard can show a plan without re-reading the file.

  2. ``plan_for_video(path)`` turns that into a ``ClipPlan``: the trimmed usable window,
     the internal gaps that will be skipped, the playable segments that remain, and how
     many clips those segments can produce.

  3. ``generate_clips`` cuts only inside the playable segments, so a clip never contains
     a long silence and never starts mid-gap.

The edge rule (config):
    * always drop at least ``SKIP_INTRO_SECONDS`` / ``SKIP_OUTRO_SECONDS`` (the 5-10s rule);
    * if the audio is still silent at that point - or goes silent again before
      ``SKIP_INTRO_MAX_SECONDS`` - keep trimming until the sound actually starts,
      up to ``SILENCE_EDGE_MAX_SECONDS``;
    * mirrored at the tail.

The internal rule:
    * a silence of at least ``SILENCE_GAP_MIN_SECONDS`` inside the usable window splits it;
    * each side is cut independently, and a piece shorter than ``MINIMUM_CLIP_LENGTH``
      is reported as dropped rather than posted short.

Nothing here writes to or moves a source video.  Scanning is read-only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import config
from media_tools import media_tool_path, require_media_tool

logger = logging.getLogger(__name__)

CACHE_VERSION = 1
_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?[0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(-?[0-9.]+)")


def _cfg(name: str, default):
    return getattr(config, name, default)


def noise_db() -> float:
    return float(_cfg("SILENCE_NOISE_DB", -32.0))


def min_silence_seconds() -> float:
    return float(_cfg("SILENCE_MIN_SECONDS", 1.0))


def gap_min_seconds() -> float:
    return float(_cfg("SILENCE_GAP_MIN_SECONDS", 3.0))


def edge_max_seconds() -> float:
    return float(_cfg("SILENCE_EDGE_MAX_SECONDS", 120.0))


def enabled() -> bool:
    return bool(_cfg("SILENCE_DETECTION_ENABLED", True))


# --------------------------------------------------------------------------- types
@dataclass(frozen=True)
class Segment:
    """A continuous playable stretch of a source video."""

    start: float
    end: float

    @property
    def length(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class ClipPlan:
    """What will happen to one source video when Run Now cuts it."""

    path: Path
    duration: float
    ok: bool = True
    reason: str = ""
    audio: bool = True
    scanned: bool = False            # True when silence detection actually ran
    window_start: float = 0.0
    window_end: float = 0.0
    intro_trimmed: float = 0.0
    outro_trimmed: float = 0.0
    silences: list = field(default_factory=list)   # every detected silence (start, end)
    gaps: list = field(default_factory=list)       # silences skipped inside the window
    segments: list = field(default_factory=list)   # playable Segments, in order
    dropped: list = field(default_factory=list)    # Segments too short to use

    @property
    def playable_seconds(self) -> float:
        return sum(s.length for s in self.segments)

    @property
    def skipped_seconds(self) -> float:
        return sum(e - s for s, e in self.gaps)

    @property
    def estimated_clips(self) -> int:
        lo = float(_cfg("CLIP_MIN_SECONDS", 25))
        hi = float(_cfg("CLIP_MAX_SECONDS", 28))
        typical = max(1.0, (lo + hi) / 2.0)
        return sum(int(s.length // typical) for s in self.segments)

    def as_dict(self) -> dict:
        return {
            "file": self.path.name,
            "duration": round(self.duration, 2),
            "ok": self.ok,
            "reason": self.reason,
            "audio": self.audio,
            "scanned": self.scanned,
            "window_start": round(self.window_start, 2),
            "window_end": round(self.window_end, 2),
            "intro_trimmed": round(self.intro_trimmed, 2),
            "outro_trimmed": round(self.outro_trimmed, 2),
            "silences": [[round(s, 2), round(e, 2)] for s, e in self.silences],
            "gaps": [[round(s, 2), round(e, 2)] for s, e in self.gaps],
            "segments": [[round(s.start, 2), round(s.end, 2)] for s in self.segments],
            "dropped": [[round(s.start, 2), round(s.end, 2)] for s in self.dropped],
            "playable_seconds": round(self.playable_seconds, 2),
            "skipped_seconds": round(self.skipped_seconds, 2),
            "estimated_clips": self.estimated_clips,
            "summary": describe(self),
        }


# --------------------------------------------------------------------------- cache
def _cache_path() -> Path:
    return Path(config.PROCESSING_DIR) / "silence_cache.json"


def _file_key(path: Path) -> Optional[str]:
    try:
        st = path.stat()
    except OSError:
        return None
    return f"{st.st_size}:{st.st_mtime_ns}:{CACHE_VERSION}:{noise_db()}:{min_silence_seconds()}"


def _load_cache() -> dict:
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cache: dict) -> None:
    # Keep the file small: only the most recent 400 sources.
    if len(cache) > 400:
        cache = dict(sorted(cache.items(), key=lambda kv: kv[1].get("at", 0), reverse=True)[:400])
    path = _cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("Could not write the silence cache: %s", exc)


# --------------------------------------------------------------------------- scanning
def has_audio(path: Path) -> bool:
    """True when the source has at least one audio stream."""
    probe = media_tool_path("ffprobe")
    if probe is None:
        return True
    try:
        out = subprocess.run(
            [probe, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, check=True, timeout=120,
        ).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("Could not probe audio streams of %s: %s", path, exc)
        return True
    return bool(out.strip())


def scan(path: Path, duration: Optional[float] = None, use_cache: bool = True) -> dict:
    """Return {'silences': [(start, end)], 'audio': bool, 'scanned': bool} for one source.

    One audio-only ffmpeg pass.  Never raises: on any failure it reports
    ``scanned: False`` and an empty silence list, which makes every caller fall back
    to plain fixed-offset trimming.
    """
    key = _file_key(path)
    cache = _load_cache() if use_cache else {}
    if use_cache and key and cache.get(path.name, {}).get("key") == key:
        hit = cache[path.name]
        return {"silences": [tuple(x) for x in hit.get("silences", [])],
                "audio": bool(hit.get("audio", True)), "scanned": bool(hit.get("scanned", True))}

    result = {"silences": [], "audio": True, "scanned": False}
    if not enabled():
        return result
    if media_tool_path("ffmpeg") is None:
        logger.warning("ffmpeg not found; skipping silence detection for %s", path.name)
        return result
    if not has_audio(path):
        result["audio"] = False
        result["scanned"] = True
        logger.info("%s has no audio track; silence detection skipped", path.name)
    else:
        command = [
            require_media_tool("ffmpeg"), "-hide_banner", "-nostats", "-i", str(path),
            # First audio stream only. A bare "0:a" would also pull in the 4-channel
            # Apple Spatial Audio ("apac") track that iPhone clips carry and that
            # ffmpeg cannot decode - the same trap that broke clip generation in
            # August 2026. "-vn -dn -sn" keeps this an audio-only pass.
            "-map", "0:a:0", "-vn", "-dn", "-sn",
            "-af", f"silencedetect=noise={noise_db()}dB:d={min_silence_seconds()}",
            "-f", "null", "-",
        ]
        try:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=1800)
        except (subprocess.SubprocessError, OSError) as exc:
            logger.warning("Silence detection failed for %s: %s", path.name, exc)
            return result
        if proc.returncode != 0:
            logger.warning("Silence detection exited %s for %s: %s",
                           proc.returncode, path.name, (proc.stderr or "")[-400:])
            return result
        result["silences"] = _parse_silences(proc.stderr or "", duration)
        result["scanned"] = True

    if use_cache and key:
        cache[path.name] = {"key": key, "silences": [list(x) for x in result["silences"]],
                            "audio": result["audio"], "scanned": result["scanned"],
                            "at": int(time.time())}
        _save_cache(cache)
    return result


def _parse_silences(stderr: str, duration: Optional[float]) -> list:
    """Pull (start, end) pairs out of ffmpeg's silencedetect output."""
    silences: list = []
    pending: Optional[float] = None
    for line in stderr.splitlines():
        if "silencedetect" not in line:
            continue
        m_start = _SILENCE_START_RE.search(line)
        if m_start:
            pending = max(0.0, float(m_start.group(1)))
            continue
        m_end = _SILENCE_END_RE.search(line)
        if m_end and pending is not None:
            end = float(m_end.group(1))
            if end > pending:
                silences.append((pending, end))
            pending = None
    if pending is not None:
        # Trailing silence runs to the end of the file; ffmpeg prints no silence_end.
        end = float(duration) if duration else pending + min_silence_seconds()
        if end > pending:
            silences.append((pending, end))
    silences.sort()
    return _merge(silences)


def _merge(intervals: list, slack: float = 0.05) -> list:
    out: list = []
    for start, end in intervals:
        if out and start - out[-1][1] <= slack:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


# --------------------------------------------------------------------------- planning
def plan(path: Path, duration: float, silences: list, audio: bool = True,
         scanned: bool = True) -> ClipPlan:
    """Build the clip plan for a source from its duration and detected silences."""
    intro_min = float(_cfg("SKIP_INTRO_SECONDS", 5))
    outro_min = float(_cfg("SKIP_OUTRO_SECONDS", 5))
    intro_max = float(_cfg("SKIP_INTRO_MAX_SECONDS", intro_min))
    outro_max = float(_cfg("SKIP_OUTRO_MAX_SECONDS", outro_min))
    min_clip = float(_cfg("MINIMUM_CLIP_LENGTH", 25))
    edge_cap = edge_max_seconds()

    p = ClipPlan(path=path, duration=duration, audio=audio, scanned=scanned,
                 silences=list(silences))

    if scanned and audio:
        # The audio was measured, so trim the minimum and extend only where it is
        # actually silent. Nothing playable is thrown away for the sake of a round
        # number: a take that starts on the first note keeps everything after 5s.
        start = min(intro_min, duration)
        end = max(0.0, duration - outro_min)
        # Head: extend past any silence that reaches into the first intro_max seconds.
        limit = min(duration, max(intro_min, intro_max))
        for s, e in silences:
            if s <= limit + 0.01 and e > start:
                start = min(e, intro_min + edge_cap)
                limit = max(limit, start)
        # Tail: mirror.
        tail_limit = max(0.0, duration - max(outro_min, outro_max))
        for s, e in reversed(silences):
            if e >= tail_limit - 0.01 and s < end:
                end = max(s, duration - outro_min - edge_cap)
                tail_limit = min(tail_limit, end)
    else:
        # No silence information (scan unavailable, or no audio track to measure):
        # take the top of the configured range at both ends, the most conservative
        # reading of "remove the first/last 5-10s".
        start = min(max(intro_min, intro_max), duration)
        end = max(0.0, duration - max(outro_min, outro_max))

    p.window_start, p.window_end = start, max(start, end)
    p.intro_trimmed = p.window_start
    p.outro_trimmed = max(0.0, duration - p.window_end)

    if p.window_end - p.window_start < min_clip:
        p.ok = False
        p.reason = (f"only {max(p.window_end - p.window_start, 0.0):.0f}s left after trimming "
                    f"(need {min_clip:.0f}s)")
        return p

    # Internal gaps split the window into independently-cut segments.
    gap_min = gap_min_seconds()
    cursor = p.window_start
    pieces: list = []
    for s, e in silences:
        s_in, e_in = max(s, p.window_start), min(e, p.window_end)
        if e_in - s_in < gap_min:
            continue
        p.gaps.append((s_in, e_in))
        if s_in - cursor > 0:
            pieces.append(Segment(cursor, s_in))
        cursor = e_in
    if p.window_end - cursor > 0:
        pieces.append(Segment(cursor, p.window_end))

    for piece in pieces:
        (p.segments if piece.length >= min_clip else p.dropped).append(piece)

    if not p.segments:
        p.ok = False
        longest = max((piece.length for piece in pieces), default=0.0)
        p.reason = (f"every playable stretch is under {min_clip:.0f}s "
                    f"(longest {longest:.0f}s) once silence is removed")
    return p


def plan_for_video(path: Path, duration: Optional[float] = None, use_cache: bool = True) -> ClipPlan:
    """Scan one source video and return its clip plan."""
    from generate_clips import get_video_duration  # local import: avoids a cycle

    if duration is None:
        try:
            duration = get_video_duration(path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not read the duration of %s: %s", path, exc)
            return ClipPlan(path=path, duration=0.0, ok=False, reason="unreadable video", scanned=False)
    info = scan(path, duration=duration, use_cache=use_cache)
    return plan(path, float(duration), info["silences"], audio=info["audio"], scanned=info["scanned"])


def plan_input_dir(input_dir: Optional[Path] = None, use_cache: bool = True) -> list:
    """Plan every source video waiting in input/ (cheap when the cache is warm)."""
    directory = Path(input_dir or config.INPUT_DIR)
    plans: list = []
    if not directory.exists():
        return plans
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix.lower() in config.SUPPORTED_VIDEO_EXTENSIONS:
            plans.append(plan_for_video(path, use_cache=use_cache))
    return plans


def describe(p: ClipPlan) -> str:
    """One-line human summary, used in logs and on the dashboard."""
    if not p.ok:
        return f"{p.path.name}: not usable - {p.reason}"
    bits = [f"{p.duration / 60:.1f} min",
            f"trim {p.intro_trimmed:.0f}s/{p.outro_trimmed:.0f}s"]
    if p.gaps:
        bits.append(f"{len(p.gaps)} silent gap(s) = {p.skipped_seconds:.0f}s skipped")
    elif not p.audio:
        bits.append("no audio track")
    elif p.scanned:
        bits.append("no silent gaps")
    else:
        bits.append("silence scan unavailable")
    if p.dropped:
        bits.append(f"{len(p.dropped)} short piece(s) dropped")
    bits.append(f"~{p.estimated_clips} clips from {p.playable_seconds / 60:.1f} min playable")
    return f"{p.path.name}: " + " · ".join(bits)


def fmt_clock(value: float) -> str:
    value = max(0.0, value)
    return f"{int(value // 60)}:{int(value % 60):02d}"


def threshold_sweep(path: Path, thresholds=(-25, -30, -35, -40, -45)) -> list:
    """How many gaps each silence threshold would find - for tuning SILENCE_NOISE_DB.

    Room tone differs between recordings: in a quiet room a pause reads as -50 dB, in
    a live hall it may only drop to -35 dB. Run this on a source with a pause you know
    about, then set SILENCE_NOISE_DB just above the level that finds it.
    """
    rows = []
    original = _cfg("SILENCE_NOISE_DB", -32.0)
    try:
        for db in thresholds:
            config.SILENCE_NOISE_DB = float(db)
            info = scan(path, use_cache=False)
            gaps = [(s, e) for s, e in info["silences"] if e - s >= gap_min_seconds()]
            rows.append({"db": float(db), "silences": len(info["silences"]), "gaps": len(gaps),
                         "skipped_seconds": round(sum(e - s for s, e in gaps), 1)})
    finally:
        config.SILENCE_NOISE_DB = original
    return rows


def measure_levels(path: Path) -> dict:
    """Mean/peak audio level of a source, via ffmpeg volumedetect."""
    out = {"mean_db": None, "max_db": None}
    if media_tool_path("ffmpeg") is None:
        return out
    try:
        proc = subprocess.run(
            [require_media_tool("ffmpeg"), "-hide_banner", "-nostats", "-i", str(path),
             "-map", "0:a:0", "-vn", "-dn", "-sn", "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, timeout=1800,
        )
    except (subprocess.SubprocessError, OSError):
        return out
    for key, label in (("mean_db", "mean_volume"), ("max_db", "max_volume")):
        match = re.search(label + r":\s*(-?[0-9.]+) dB", proc.stderr or "")
        if match:
            out[key] = float(match.group(1))
    return out


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = [a for a in sys.argv[1:]]
    sweep = "--thresholds" in args
    args = [a for a in args if not a.startswith("--")]
    targets = [Path(a) for a in args] or None

    if sweep:
        for target in (targets or [p.path for p in plan_input_dir()]):
            levels = measure_levels(Path(target))
            print(f"{Path(target).name}: mean {levels['mean_db']} dB, peak {levels['max_db']} dB")
            for row in threshold_sweep(Path(target)):
                print(f"    noise={row['db']:>5} dB -> {row['gaps']} gap(s), "
                      f"{row['skipped_seconds']}s would be skipped")
        raise SystemExit(0)

    plans = ([plan_for_video(t) for t in targets] if targets else plan_input_dir())
    if not plans:
        print(f"No source videos found in {config.INPUT_DIR}")
    for p in plans:
        print(describe(p))
        for s, e in p.gaps:
            print(f"    skip silence {fmt_clock(s)}-{fmt_clock(e)}  ({e - s:.0f}s)")
        for seg in p.segments:
            print(f"    cut {fmt_clock(seg.start)}-{fmt_clock(seg.end)}  ({seg.length:.0f}s)")
        for seg in p.dropped:
            print(f"    drop {fmt_clock(seg.start)}-{fmt_clock(seg.end)}  ({seg.length:.0f}s, too short)")
