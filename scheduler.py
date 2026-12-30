"""Timezone-aware scheduling for YouTube publish times."""

from __future__ import annotations

import csv
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import config

MAX_SCHEDULE_DAYS = 3650


def generate_schedule(
    count: int,
    start_from: datetime | None = None,
    existing_times: set[datetime] | None = None,
) -> list[datetime]:
    """Generate future schedule timestamps without double-booking existing upload slots.

    Walks forward one day at a time and takes that day's slot list, which lets the
    week 7-8 frequency test place two posts inside a single hour. Outside the test
    window the slot list is the legacy hourly pattern, so behaviour is unchanged.
    """
    if count <= 0:
        return []

    timezone = ZoneInfo(config.TIMEZONE)
    now = start_from.astimezone(timezone) if start_from else datetime.now(timezone)
    occupied = normalize_existing_times(existing_times or read_existing_schedule_times(), timezone)
    latest_future = max((timestamp for timestamp in occupied if timestamp > now), default=None)

    if latest_future and config.SCHEDULE_AFTER_EXISTING_UPLOADS:
        floor = latest_future
    else:
        floor = now

    banned = dead_hours() if getattr(config, "GROWTH_PLAN_ENABLED", False) else set()
    timestamps: list[datetime] = []
    day = floor.date()
    days_walked = 0
    while len(timestamps) < count and days_walked < MAX_SCHEDULE_DAYS:
        for slot in slots_for_day(day, timezone):
            if len(timestamps) >= count:
                break
            if slot.hour in banned:
                continue
            if slot > floor and slot > now and slot not in occupied:
                timestamps.append(slot)
                occupied.add(slot)
        day += timedelta(days=1)
        days_walked += 1

    return timestamps


# ---------------------------------------------------------------------------
# Daily slot layout
#
# Two layouts exist. Dates before config.GROWTH_PLAN_START_DATE keep whatever
# they had (the legacy hourly pattern, or the week 7-8 A/B arms if that test is
# re-enabled) so historical reconstruction stays honest. Dates on or after it
# use the growth-plan layout in config.GROWTH_SLOTS.
# ---------------------------------------------------------------------------
def frequency_test_window() -> tuple[date, date]:
    """Return the inclusive first/last date of the frequency-test block."""
    start = datetime.fromisoformat(config.PROJECT_WEEK_1_START_DATE).date()
    first_week, last_week = config.FREQUENCY_TEST_WEEKS
    return (
        start + timedelta(weeks=first_week - 1),
        start + timedelta(weeks=last_week) - timedelta(days=1),
    )


def arm_for_date(day: date) -> str | None:
    """Return 'A', 'B', or None when the date is outside the frequency test."""
    if not getattr(config, "FREQUENCY_TEST_ENABLED", False):
        return None

    first_day, last_day = frequency_test_window()
    if not first_day <= day <= last_day:
        return None

    first_arm = str(config.FREQUENCY_TEST_START_ARM).upper()
    other_arm = "B" if first_arm == "A" else "A"
    return first_arm if (day - first_day).days % 2 == 0 else other_arm


def growth_plan_start() -> date | None:
    """Return the first date the growth-plan layout applies to, if enabled."""
    if not getattr(config, "GROWTH_PLAN_ENABLED", False):
        return None
    return datetime.fromisoformat(config.GROWTH_PLAN_START_DATE).date()


def growth_plan_active(day: date) -> bool:
    """Return True when a date should use the growth-plan slot layout."""
    start = growth_plan_start()
    return start is not None and day >= start


def dead_hours() -> set[int]:
    """Hours that must never be scheduled again (2/3/4 PM: ~6 views per post)."""
    return set(getattr(config, "DEAD_HOURS", []))


def legacy_hours() -> list[int]:
    """Return the standard hourly posting pattern."""
    return list(range(config.POST_START_HOUR, config.POST_END_HOUR + 1, config.POST_INTERVAL_HOURS))


def growth_slots() -> list[tuple[int, int]]:
    """Return the growth-plan (hour, minute) slots, dead hours stripped."""
    dead = dead_hours()
    return [(hour, minute) for hour, minute in config.GROWTH_SLOTS if hour not in dead]


def day_layout(day: date) -> tuple[list[int], set[int]]:
    """Return (hours, doubled_hours) for a legacy-layout date."""
    arm = arm_for_date(day)
    if arm == "B":
        return list(config.ARM_B_HOURS), set(config.ARM_B_DOUBLE_HOURS)
    if arm == "A":
        return list(config.ARM_A_HOURS), set()
    return legacy_hours(), set()


def slot_times_for_day(day: date) -> list[tuple[int, int]]:
    """Return every (hour, minute) publish slot for a date, chronologically."""
    if growth_plan_active(day):
        override = getattr(config, "GROWTH_SLOTS_BY_DATE", {}).get(day.isoformat())
        if override is not None:
            dead = dead_hours()
            return sorted((h, m) for h, m in override if h not in dead)
        return sorted(growth_slots())

    hours, doubled = day_layout(day)
    slots: list[tuple[int, int]] = []
    for hour in hours:
        slots.append((hour, 0))
        if hour in doubled:
            slots.append((hour, config.ARM_B_SECOND_POST_MINUTE))
    return sorted(slots)


def slots_for_day(day: date, timezone: ZoneInfo | None = None) -> list[datetime]:
    """Return every publish slot for a date, in chronological order."""
    timezone = timezone or ZoneInfo(config.TIMEZONE)
    return [
        datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone)
        for hour, minute in slot_times_for_day(day)
    ]


def content_preference(day: date, slot: datetime) -> list[str]:
    """Return the preferred content_type order for a slot, best first."""
    if not growth_plan_active(day):
        return []
    preferences = getattr(config, "GROWTH_SLOT_CONTENT", {})
    return list(preferences.get((slot.hour, slot.minute), []))


def posts_per_day(day: date) -> int:
    """Return how many posts a date's layout produces."""
    return len(slots_for_day(day))


# ---------------------------------------------------------------------------
# New-content priority scheduling
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Daily capacity
#
# A clip run can produce far more clips than a day has slots (103 clips is a
# real number here). Scheduling all of them would book the channel three weeks
# out, so a run only ever fills ONE day: the next day that still has free slots.
# The rest stay in clips/ as pending and go out on the next Run Now.
# ---------------------------------------------------------------------------
def free_slots_in_horizon(days: int = 1, start_from: datetime | None = None,
                          existing_times: set[datetime] | None = None,
                          lead_minutes: int | None = None) -> list[datetime]:
    """Return the free publish slots on the next `days` day(s) that have any.

    "Free" means: a configured slot for that date, not a dead hour, far enough
    ahead that an upload can finish first, and not already taken in
    uploads_log.csv. Doubling-up offsets are deliberately NOT counted - a day
    that is already full should report zero, not invent extra slots.
    """
    if days <= 0:
        return []

    timezone = ZoneInfo(config.TIMEZONE)
    now = start_from.astimezone(timezone) if start_from else datetime.now(timezone)
    if lead_minutes is None:
        lead_minutes = int(getattr(config, "NEW_CONTENT_MIN_LEAD_MINUTES", 0))
    now = now + timedelta(minutes=lead_minutes)

    occupied = normalize_existing_times(
        existing_times if existing_times is not None else read_existing_schedule_times(), timezone
    )
    banned = dead_hours() if getattr(config, "GROWTH_PLAN_ENABLED", False) else set()

    free: list[datetime] = []
    first_day: date | None = None
    day = now.date()
    for _ in range(MAX_SCHEDULE_DAYS):
        if first_day is not None and (day - first_day).days >= days:
            break
        day_free = [
            slot for slot in slots_for_day(day, timezone)
            if slot.hour not in banned and slot > now and slot not in occupied
        ]
        if day_free:
            if first_day is None:
                first_day = day
            free.extend(day_free)
        day += timedelta(days=1)
    return free


def daily_slot_capacity(start_from: datetime | None = None,
                        existing_times: set[datetime] | None = None) -> int | None:
    """How many clips one run may schedule, or None when the cap is switched off."""
    days = int(getattr(config, "SCHEDULE_HORIZON_DAYS", 0) or 0)
    if days <= 0:
        return None
    return len(free_slots_in_horizon(days, start_from=start_from, existing_times=existing_times))


def generate_priority_schedule(
    count: int,
    start_from: datetime | None = None,
    existing_times: set[datetime] | None = None,
) -> list[datetime]:
    """Schedule brand-new clips at the next upcoming slots, doubling if needed.

    Fresh clips generated from input/ should not wait behind a backlog of
    reposts. Each one takes the next eligible slot from now - at the slot's own
    publish minute, which matters because the schedule runs on :15 - and when a
    slot is already taken it doubles up inside the same hour on one of
    config.NEW_CONTENT_OFFSET_MINUTES rather than being pushed to a later day.
    """
    if count <= 0:
        return []

    timezone = ZoneInfo(config.TIMEZONE)
    now = start_from.astimezone(timezone) if start_from else datetime.now(timezone)
    # A slot must be far enough out that the upload can finish before it fires;
    # a publishAt in the past either errors or publishes instantly.
    now = now + timedelta(minutes=int(getattr(config, "NEW_CONTENT_MIN_LEAD_MINUTES", 0)))
    occupied = normalize_existing_times(existing_times or read_existing_schedule_times(), timezone)
    banned = dead_hours() if getattr(config, "GROWTH_PLAN_ENABLED", False) else set()
    offsets = list(getattr(config, "NEW_CONTENT_OFFSET_MINUTES", [0]))

    timestamps: list[datetime] = []
    day = now.date()
    days_walked = 0
    while len(timestamps) < count and days_walked < MAX_SCHEDULE_DAYS:
        for hour, minute in slot_times_for_day(day):
            if len(timestamps) >= count:
                break
            if hour in banned:
                continue
            # The slot's own minute first. Sharing an hour (a second post at one
            # of NEW_CONTENT_OFFSET_MINUTES) is off by default: it is what used
            # to put a clip at 11:45, which is not a slot in the schedule.
            candidates = [minute]
            if getattr(config, "NEW_CONTENT_ALLOW_SLOT_SHARING", False):
                candidates += [off for off in offsets if off != minute]
            for candidate_minute in candidates:
                candidate = datetime(day.year, day.month, day.day, hour, candidate_minute, tzinfo=timezone)
                if candidate <= now or candidate in occupied:
                    continue
                timestamps.append(candidate)
                occupied.add(candidate)
                break
        day += timedelta(days=1)
        days_walked += 1

    return timestamps


def to_youtube_publish_at(timestamp: datetime) -> str:
    """Format a timestamp as RFC3339 for YouTube."""
    return timestamp.isoformat()


def read_existing_schedule_times() -> set[datetime]:
    """Read real YouTube scheduled/uploaded slots from uploads_log.csv."""
    if not config.UPLOAD_LOG_FILE.exists():
        return set()

    timestamps: set[datetime] = set()
    with config.UPLOAD_LOG_FILE.open("r", newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        for row in reader:
            status = row.get("status", "")
            scheduled = row.get("scheduled_publish_time", "")
            if status != "uploaded" or not scheduled:
                continue
            try:
                timestamps.add(datetime.fromisoformat(scheduled))
            except ValueError:
                continue
    return timestamps


def normalize_existing_times(timestamps: set[datetime], timezone: ZoneInfo) -> set[datetime]:
    """Normalize existing timestamps to comparable local slots.

    Minutes are preserved: the frequency test puts a second post at :30, so
    collapsing to the top of the hour would make 5:00 and 5:30 collide.
    """
    normalized = set()
    for timestamp in timestamps:
        local = timestamp.astimezone(timezone) if timestamp.tzinfo else timestamp.replace(tzinfo=timezone)
        normalized.add(local.replace(second=0, microsecond=0))
    return normalized


def next_candidate_after(timestamp: datetime) -> datetime:
    """Return the next top-of-hour candidate after a timestamp."""
    cursor = timestamp.replace(minute=0, second=0, microsecond=0)
    if cursor <= timestamp:
        cursor += timedelta(hours=1)
    return cursor


def normalize_candidate(timestamp: datetime, timezone: ZoneInfo) -> datetime:
    """Move a candidate timestamp into the configured posting window."""
    cursor = timestamp.astimezone(timezone)
    cursor = cursor.replace(minute=0, second=0, microsecond=0)

    if cursor.hour < config.POST_START_HOUR:
        return cursor.replace(hour=config.POST_START_HOUR)

    if cursor.hour > config.POST_END_HOUR:
        next_day = cursor.date() + timedelta(days=1)
        return datetime(
            next_day.year,
            next_day.month,
            next_day.day,
            config.POST_START_HOUR,
            tzinfo=timezone,
        )

    return cursor


def is_posting_hour(timestamp: datetime) -> bool:
    """Return True when a timestamp is inside the configured posting window."""
    return config.POST_START_HOUR <= timestamp.hour <= config.POST_END_HOUR
