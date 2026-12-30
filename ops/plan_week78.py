"""Build the Week 7-8 frequency-test staging plan.

Assigns 182 clips (9 fresh + 173 reuploads) to the 182 publish slots across
2026-07-27 -> 2026-08-09, balanced so Arm A and Arm B receive statistically
equivalent content. Run with --apply to actually stage the files.

Slot assignment relies on the upload pipeline taking pending clips in
clip-number order, so the plan renumbers everything into a contiguous block
starting at START_NUMBER, in chronological slot order.
"""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import scheduler

START_NUMBER = 730
FRESH_CLIPS = [f"clip_{n:06d}.mp4" for n in range(721, 730)]
SOURCE_WEEKS = {"Week 1", "Week 2", "Week 3", "Week 4", "Week 5", "Week 6"}
PLAN_FILE = config.METADATA_DIR / "week78_staging_plan.csv"


def load_tracker() -> list[dict]:
    with config.PROJECT_DATASET_CSV_FILE.open(encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def lineage_map() -> dict[str, str]:
    """Map every reposted clip back to its original source clip."""
    direct: dict[str, str] = {}
    if config.LOGS_DIR.joinpath("repost_log.csv").exists():
        with (config.LOGS_DIR / "repost_log.csv").open(encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if row.get("new_clip") and row.get("source_clip"):
                    direct[row["new_clip"]] = row["source_clip"]

    resolved: dict[str, str] = {}
    for clip in direct:
        seen, cursor = set(), clip
        while cursor in direct and cursor not in seen:
            seen.add(cursor)
            cursor = direct[cursor]
        resolved[clip] = cursor
    return resolved


def build_slots() -> list[dict]:
    """Return the 182 publish slots in chronological order."""
    timezone = ZoneInfo(config.TIMEZONE)
    first_day, last_day = scheduler.frequency_test_window()

    slots: list[dict] = []
    day = first_day
    while day <= last_day:
        arm = scheduler.arm_for_date(day)
        day_slots = scheduler.slots_for_day(day, timezone)
        hour_counts: dict[int, int] = {}
        for slot in day_slots:
            hour_counts[slot.hour] = hour_counts.get(slot.hour, 0) + 1
        seen: dict[int, int] = {}
        for slot in day_slots:
            seen[slot.hour] = seen.get(slot.hour, 0) + 1
            slots.append(
                {
                    "date": day.isoformat(),
                    "day_of_week": day.strftime("%a"),
                    "arm": arm,
                    "variant": "hourly_control" if arm == "A" else "dense_peak",
                    "publish_at": slot.isoformat(),
                    "publish_label": slot.strftime("%-I:%M %p"),
                    "posts_that_hour": hour_counts[slot.hour],
                    "slot_position": seen[slot.hour],
                }
            )
        day += timedelta(days=1)
    return slots


def pick_reupload_sources(tracker: list[dict], needed: int) -> list[dict]:
    """Top performers from weeks 1-6, deduped by lineage so no video repeats."""
    lineage = lineage_map()
    on_disk = {f for f in os.listdir(config.CLIPS_DIR) if f.endswith(".mp4")}

    candidates = []
    for row in tracker:
        clip = row["clip_id"]
        if row["project_week"] not in SOURCE_WEEKS or clip not in on_disk:
            continue
        try:
            views = int(row["views_24h"])
        except (ValueError, KeyError):
            continue
        candidates.append(
            {
                "clip_id": clip,
                "origin": lineage.get(clip, clip),
                "views_24h": views,
                "caption_word": row["caption_word"],
                "project_week": row["project_week"],
            }
        )

    candidates.sort(key=lambda item: -item["views_24h"])
    picked, used_origins = [], set()
    for item in candidates:
        if item["origin"] in used_origins:
            continue
        used_origins.add(item["origin"])
        picked.append(item)
        if len(picked) == needed:
            break
    return picked


def balanced_split(items: list[dict], target_a: int, target_b: int) -> tuple[list[dict], list[dict]]:
    """Snake-draft a performance-sorted list into two equal-strength arms.

    Targets differ slightly because the arms absorb an uneven number of fresh
    clips, so the draft honours each arm's remaining capacity instead of
    splitting straight down the middle.
    """
    if target_a + target_b != len(items):
        raise SystemExit(f"targets {target_a}+{target_b} do not match {len(items)} clips")

    arm_a, arm_b = [], []
    for index, item in enumerate(items):
        # A B B A A B B A ... keeps the running means near-identical
        prefers_a = index % 4 in (0, 3)
        if prefers_a and len(arm_a) < target_a or len(arm_b) >= target_b:
            arm_a.append(item)
        else:
            arm_b.append(item)
    return arm_a, arm_b


def spread(items: list[dict], slots: list[dict]) -> list[tuple[dict, dict]]:
    """Deal ranked clips across an arm's slots, round-robin by day.

    Round-robin by day stops any single day collecting the strongest clips and,
    on Arm B days, spreads strong clips evenly between the :00 and :30 posts.
    The rotation is capacity-aware: days hold differing numbers of free slots
    once fresh clips have claimed theirs, so a naive modulo deal would overflow
    a short day and silently drop clips.
    """
    days: list[str] = []
    for slot in slots:
        if slot["date"] not in days:
            days.append(slot["date"])

    capacity = {day: sum(1 for s in slots if s["date"] == day) for day in days}
    if len(items) > sum(capacity.values()):
        raise SystemExit(f"{len(items)} clips will not fit in {sum(capacity.values())} slots")

    by_day: dict[str, list[dict]] = {day: [] for day in days}
    cursor = 0
    for item in items:
        for _ in range(len(days)):
            day = days[cursor % len(days)]
            cursor += 1
            if len(by_day[day]) < capacity[day]:
                by_day[day].append(item)
                break
        else:
            raise SystemExit("no capacity left while dealing clips")

    pairs: list[tuple[dict, dict]] = []
    position = {day: 0 for day in days}
    for slot in slots:
        bucket = by_day[slot["date"]]
        index = position[slot["date"]]
        if index < len(bucket):
            pairs.append((bucket[index], slot))
            position[slot["date"]] = index + 1
    return pairs


def place_arm(fresh: list[dict], reuploads: list[dict], slots: list[dict]) -> list[tuple[dict, dict]]:
    """Place one arm's clips: fresh spread one-per-day, reuploads filling the rest.

    Fresh footage goes on separate days rather than stacking on day one, so no
    single day in the arm is disproportionately new content.
    """
    days: list[str] = []
    for slot in slots:
        if slot["date"] not in days:
            days.append(slot["date"])

    reserved_keys: set[str] = set()
    reserved_slots: list[dict] = []
    for index, _ in enumerate(fresh):
        day = days[index % len(days)]
        for slot in slots:
            if slot["date"] == day and slot["publish_at"] not in reserved_keys:
                reserved_keys.add(slot["publish_at"])
                reserved_slots.append(slot)
                break

    remaining = [slot for slot in slots if slot["publish_at"] not in reserved_keys]
    return list(zip(fresh, reserved_slots)) + spread(reuploads, remaining)


def build_plan() -> list[dict]:
    tracker = load_tracker()
    slots = build_slots()

    fresh_needed = len(FRESH_CLIPS)
    reupload_needed = len(slots) - fresh_needed
    sources = pick_reupload_sources(tracker, reupload_needed)
    if len(sources) < reupload_needed:
        raise SystemExit(f"Only {len(sources)} reupload sources available, need {reupload_needed}")

    # Fresh clips have no history; alternate them so each arm gets ~half.
    fresh = [{"clip_id": c, "views_24h": None, "fresh": True} for c in FRESH_CLIPS]
    fresh_a = fresh[0::2]
    fresh_b = fresh[1::2]

    slots_a = [s for s in slots if s["arm"] == "A"]
    slots_b = [s for s in slots if s["arm"] == "B"]

    reupload_a, reupload_b = balanced_split(
        sources,
        target_a=len(slots_a) - len(fresh_a),
        target_b=len(slots_b) - len(fresh_b),
    )

    assignments: list[tuple[dict, dict]] = []
    assignments += place_arm(fresh_a, reupload_a, slots_a)
    assignments += place_arm(fresh_b, reupload_b, slots_b)

    assignments.sort(key=lambda pair: pair[1]["publish_at"])

    mood_words = config.MOOD_WORDS
    plan = []
    for index, (clip, slot) in enumerate(assignments):
        number = START_NUMBER + index
        new_clip = f"clip_{number:06d}.mp4"
        is_fresh = clip.get("fresh", False)
        if is_fresh:
            caption = ""  # keep the mood word metadata already generated
        else:
            caption = mood_words[index % len(mood_words)]
        plan.append(
            {
                **slot,
                "new_clip": new_clip,
                "source_clip": clip["clip_id"],
                "method": "rename_fresh" if is_fresh else "hardlink_repost",
                "source_views_24h": "" if is_fresh else clip["views_24h"],
                "source_week": "" if is_fresh else clip["project_week"],
                "original_caption": "" if is_fresh else clip["caption_word"],
                "new_caption": caption,
            }
        )
    return plan


def report(plan: list[dict]) -> None:
    from statistics import mean, median

    print(f"slots planned: {len(plan)}")
    by_arm: dict[str, list[int]] = {"A": [], "B": []}
    fresh_by_arm = {"A": 0, "B": 0}
    for row in plan:
        if row["method"] == "rename_fresh":
            fresh_by_arm[row["arm"]] += 1
        else:
            by_arm[row["arm"]].append(int(row["source_views_24h"]))

    print()
    print("content balance across arms (historical 24h views of the source clips):")
    for arm in ("A", "B"):
        values = by_arm[arm]
        print(
            f"  Arm {arm}: n={len(values):3d} reuploads + {fresh_by_arm[arm]} fresh | "
            f"mean={mean(values):7.1f} | median={median(values):6.1f} | "
            f"min={min(values)} max={max(values)}"
        )
    gap = abs(mean(by_arm["A"]) - mean(by_arm["B"]))
    print(f"  mean gap: {gap:.1f} views ({gap / mean(by_arm['A']) * 100:.2f}% of Arm A mean)")

    print()
    days: dict[str, int] = {}
    for row in plan:
        days[row["date"]] = days.get(row["date"], 0) + 1
    bad = {d: n for d, n in days.items() if n != 13}
    print(f"posts per day all equal 13: {'YES' if not bad else 'NO -> ' + str(bad)}")
    print(f"unique source clips: {len({r['source_clip'] for r in plan})} / {len(plan)}")
    print(f"unique new clip numbers: {len({r['new_clip'] for r in plan})} / {len(plan)}")


def write_plan(plan: list[dict]) -> None:
    config.METADATA_DIR.mkdir(parents=True, exist_ok=True)
    with PLAN_FILE.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(plan[0].keys()))
        writer.writeheader()
        writer.writerows(plan)
    print(f"\nplan written: {PLAN_FILE}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Stage files (default is plan only)")
    args = parser.parse_args()

    plan = build_plan()
    report(plan)
    write_plan(plan)

    if args.apply:
        from stage_week78 import apply_plan

        apply_plan(plan)
    else:
        print("\nDRY RUN — no files created. Re-run with --apply to stage.")


if __name__ == "__main__":
    main()
