"""Content-type labels captured from the dashboard's upload dropdown.

When a video is uploaded through the dashboard, the person can pick a content
type (solo piano / church performance / jazz ensemble) from a dropdown. That
choice is remembered here, keyed by the source video's filename, and then
stamped onto every clip generated from that source the next time the clip
pipeline runs. This lets clips arrive pre-labeled instead of needing a manual
dhash-based labeling pass later (see Week 9-10 content labeling).

Two files live in metadata/:
  - content_type_hints.json   source_filename -> content_type (set at upload)
  - clip_content_type.csv     clip_filename -> content_type (set once, at clip
                               generation time, and never overwritten after)
"""

from __future__ import annotations

import csv
import json
import logging
from typing import Iterable

import config

logger = logging.getLogger(__name__)

CONTENT_TYPE_HINTS_FILE = config.METADATA_DIR / "content_type_hints.json"
CLIP_CONTENT_TYPE_FILE = config.METADATA_DIR / "clip_content_type.csv"

# (stored value, dropdown label) -- keep values in sync with the content_type
# vocabulary already used in project_dataset.py's label guide.
CONTENT_TYPE_CHOICES: list[tuple[str, str]] = [
    ("", "Not sure — auto-label later"),
    ("solo_piano", "Solo piano"),
    ("church_performance", "Church performance"),
    ("jazz_ensemble", "Jazz ensemble"),
    ("at_home_nord", "At home (Nord)"),
]
VALID_CONTENT_TYPES = {value for value, _label in CONTENT_TYPE_CHOICES if value}


def record_source_content_type_hint(source_filename: str, content_type: str) -> None:
    """Remember the dropdown selection for a just-uploaded source video."""
    if content_type not in VALID_CONTENT_TYPES or not source_filename:
        return
    hints = read_source_content_type_hints()
    hints[source_filename] = content_type
    config.METADATA_DIR.mkdir(parents=True, exist_ok=True)
    CONTENT_TYPE_HINTS_FILE.write_text(json.dumps(hints, indent=2, sort_keys=True), encoding="utf-8")
    logger.info("Recorded content-type hint for %s: %s", source_filename, content_type)


def read_source_content_type_hints() -> dict[str, str]:
    """Read source-video content-type hints saved from the upload dropdown."""
    if not CONTENT_TYPE_HINTS_FILE.exists():
        return {}
    try:
        payload = json.loads(CONTENT_TYPE_HINTS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read content-type hints; ignoring: %s", exc)
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(key): str(value) for key, value in payload.items() if value in VALID_CONTENT_TYPES}


def read_clip_content_types() -> dict[str, str]:
    """Read the permanent clip_filename -> content_type record."""
    if not CLIP_CONTENT_TYPE_FILE.exists():
        return {}
    with CLIP_CONTENT_TYPE_FILE.open("r", newline="", encoding="utf-8") as file:
        return {
            row["clip_filename"]: row["content_type"]
            for row in csv.DictReader(file)
            if row.get("clip_filename") and row.get("content_type") in VALID_CONTENT_TYPES
        }


def apply_content_type_hints_to_clips(generated_clips: Iterable) -> int:
    """Stamp content-type labels onto newly generated clips whose source had a hint.

    Existing entries in clip_content_type.csv are never overwritten, so a
    manual correction made later (via the data-science labeling workflow)
    always wins over the upload-time hint.
    """
    generated_clips = list(generated_clips)
    hints = read_source_content_type_hints()
    if not hints or not generated_clips:
        return 0

    labels = read_clip_content_types()
    added = 0
    for clip in generated_clips:
        clip_filename = clip.clip_path.name
        if clip_filename in labels:
            continue
        content_type = hints.get(clip.source_path.name)
        if not content_type:
            continue
        labels[clip_filename] = content_type
        added += 1

    if added:
        write_clip_content_types(labels)
        logger.info("Applied content-type hints to %d new clip(s)", added)
    return added


def write_clip_content_types(mapping: dict[str, str]) -> None:
    """Persist the clip_filename -> content_type record."""
    config.METADATA_DIR.mkdir(parents=True, exist_ok=True)
    with CLIP_CONTENT_TYPE_FILE.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=["clip_filename", "content_type"])
        writer.writeheader()
        for clip_filename in sorted(mapping):
            writer.writerow({"clip_filename": clip_filename, "content_type": mapping[clip_filename]})
