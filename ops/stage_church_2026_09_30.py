"""Stage 5 more old church clips for today's 3 PM start (2026-09-30).

Additive and idempotent. Dry-run by default; --apply writes.
Nothing is published: Dustin presses Run Now in the dashboard.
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import config  # noqa: E402
import generate_metadata as gm  # noqa: E402

SUFFIX = ".bak-20260930"
REASON = "church_3pm_repeat_2026_09_30"
# Source clips in slot order: 3pm, 5pm, 6pm, 8pm, 9pm.
SOURCES = ["clip_000572.mp4", "clip_000637.mp4", "clip_000548.mp4", "clip_000540.mp4", "clip_000397.mp4"]
ALLOWLIST = ROOT / "metadata" / "church_restart_2026_09_30.csv"


def backup(path: Path) -> None:
    dest = path.with_name(path.name + SUFFIX)
    if path.exists() and not dest.exists():
        shutil.copy2(path, dest)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    counter_path = config.PROCESSING_DIR / "clip_counter.txt"
    counter = int(counter_path.read_text().strip())
    existing_meta = gm.read_metadata()
    repost_path = config.REPOST_LOG_FILE
    already = {r["new_clip"]: r for r in csv.DictReader(repost_path.open(newline="", encoding="utf-8"))
               if r.get("reason") == REASON}
    if already:
        print("Already staged:", sorted(already))
        return

    tracker = {r["clip_id"]: r for r in csv.DictReader(open(ROOT / "metadata" / "data_science_tracker.csv", newline="", encoding="utf-8"))}

    plan = []
    for offset, src in enumerate(SOURCES, start=1):
        src_path = config.CLIPS_DIR / src
        assert src_path.exists(), src
        new = f"clip_{counter + offset:06d}.mp4"
        assert not (config.CLIPS_DIR / new).exists() and new not in existing_meta, new
        plan.append((src, new))

    words = gm.normalized_mood_words()
    used = list(gm.read_title_state())
    titles = []
    for _ in plan:
        if len(used) >= len(words):
            used = []
        idx = next(i for i in range(len(words)) if i not in used)
        used.append(idx)
        titles.append(gm.format_title(words[idx]))

    now = datetime.now(ZoneInfo(config.TIMEZONE)).isoformat()
    for (src, new), title in zip(plan, titles):
        print(f"{src} -> {new}  {title}")
    if not args.apply:
        print("dry-run only")
        return

    for p in (config.METADATA_FILE, config.METADATA_DIR / "clip_content_type.csv", repost_path, counter_path,
              config.TITLE_STATE_FILE):
        backup(p)

    with config.METADATA_FILE.open("a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        for (src, new), title in zip(plan, titles):
            w.writerow([new, title, gm.build_description()])
    with (config.METADATA_DIR / "clip_content_type.csv").open("a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        for _, new in plan:
            w.writerow([new, "church_performance"])
    with repost_path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        for (src, new), title in zip(plan, titles):
            t = tracker.get(src, {})
            w.writerow([now, src, new, t.get("project_week", ""), t.get("youtube_video_id", "") or t.get("video_id", ""),
                        t.get("current_views", ""), t.get("views_24h", ""), t.get("caption_word", ""),
                        title.split()[0], "hardlink", REASON])
    for src, new in plan:
        os.link(config.CLIPS_DIR / src, config.CLIPS_DIR / new)
    counter_path.write_text(str(counter + len(plan)))
    gm.write_title_state(used)
    with ALLOWLIST.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["new_clip", "source_clip", "content_type"])
        for src, new in plan:
            w.writerow([new, src, "church_performance"])
    print("applied")


if __name__ == "__main__":
    main()
