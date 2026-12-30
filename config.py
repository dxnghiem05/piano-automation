"""Editable application settings for the YouTube Shorts automation app."""

from __future__ import annotations

from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent

INPUT_DIR = BASE_DIR / "input"
PROCESSING_DIR = BASE_DIR / "processing"
CLIPS_DIR = BASE_DIR / "clips"
UPLOADED_DIR = BASE_DIR / "uploaded"
METADATA_DIR = BASE_DIR / "metadata"
LOGS_DIR = BASE_DIR / "logs"
CREDENTIALS_DIR = BASE_DIR / "credentials"

CREDENTIALS_FILE = CREDENTIALS_DIR / "credentials.json"
TOKEN_FILE = CREDENTIALS_DIR / "token.json"
METADATA_FILE = METADATA_DIR / "metadata.csv"
UPLOAD_LOG_FILE = LOGS_DIR / "uploads_log.csv"
YOUTUBE_STATS_HISTORY_FILE = LOGS_DIR / "youtube_stats_history.csv"
PROJECT_DATASET_CSV_FILE = METADATA_DIR / "data_science_tracker.csv"
PROJECT_DATASET_EXCEL_FILE = METADATA_DIR / "data_science_tracker.xlsx"
FREQUENCY_ARM_A_CSV_FILE = METADATA_DIR / "frequency_test_arm_a.csv"
FREQUENCY_ARM_B_CSV_FILE = METADATA_DIR / "frequency_test_arm_b.csv"
PRIVACY_OVERRIDES_FILE = LOGS_DIR / "privacy_overrides.csv"
REPOST_LOG_FILE = LOGS_DIR / "repost_log.csv"
TIKTOK_SCHEDULE_FILE = LOGS_DIR / "tiktok_schedule.csv"
APP_LOG_FILE = LOGS_DIR / "app.log"
CLIP_COUNTER_FILE = PROCESSING_DIR / "clip_counter.txt"
TITLE_STATE_FILE = PROCESSING_DIR / "title_state.json"

SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".mov"}

OUTPUT_WIDTH = 1080
OUTPUT_HEIGHT = 1920
CLIP_SOURCE_MIN_SECONDS = 60
# 2026-10-29 restart: never use the first 15s or last 10s of a source video
# 2026-11-02: drop the first and last 5-10 seconds of every source video, and
# cut every clip 25-28s long.  The pair of numbers per edge is a RANGE, not two
# separate rules:
#   * SKIP_*_SECONDS      - always removed (the "5" in "5-10 seconds")
#   * SKIP_*_MAX_SECONDS  - how far the trim may stretch when the audio is still
#                           silent there (the "10"), see silence_scan.py
# With silence detection off, or on a source with no audio, the MAX value is
# used at both ends.  MINIMUM_CLIP_LENGTH = CLIP_MIN so a leftover tail shorter
# than 25s is dropped rather than posted as a short clip.
SKIP_INTRO_SECONDS = 5
SKIP_INTRO_MAX_SECONDS = 10
SKIP_OUTRO_SECONDS = 5
SKIP_OUTRO_MAX_SECONDS = 10
CLIP_MIN_SECONDS = 25
CLIP_MAX_SECONDS = 28
MINIMUM_CLIP_LENGTH = 25

# --- Silence detection (pre-clip) ----------------------------------------
# One audio-only ffmpeg pass per source video finds every silent stretch
# before anything is cut (silence_scan.py).  Two things happen with it:
#   1. the 5-10s edge trim above stretches to where the sound actually starts
#      and stops, so a clip never opens or closes on dead air;
#   2. a silence of SILENCE_GAP_MIN_SECONDS or longer *inside* the video splits
#      it - e.g. a 6-minute take with a 1-minute pause in the middle becomes two
#      independently-cut stretches, and that minute is never posted.
# The plan for everything waiting in input/ is shown on the dashboard Overview
# (and `python silence_scan.py` prints it) BEFORE Run Now cuts anything.
# Set SILENCE_DETECTION_ENABLED = False to go back to plain fixed-offset trimming.
SILENCE_DETECTION_ENABLED = True
SILENCE_NOISE_DB = -32.0          # quieter than this counts as silence
SILENCE_MIN_SECONDS = 1.0         # ignore pauses shorter than this
SILENCE_GAP_MIN_SECONDS = 3.0     # only a gap this long splits the video
SILENCE_EDGE_MAX_SECONDS = 120.0  # safety cap on how far an edge trim may stretch

POST_START_HOUR = 9
POST_END_HOUR = 21
POST_INTERVAL_HOURS = 1
SCHEDULE_AFTER_EXISTING_UPLOADS = True
TIMEZONE = "America/Los_Angeles"
# --- Finished 12-week project: HISTORICAL LABELS ONLY --------------------
# The 12-week data-science project ran 2026-06-15 .. 2026-09-06 and is over.
# Its dashboard pages were removed on 2026-11-02.  These two constants stay
# because project_dataset.py uses them to label rows that were collected during
# that project; deleting them would blank the week/experiment columns on ~1,100
# historical clips.  They no longer affect scheduling, clipping or any page.
# New weekly datasets are numbered by calendar week instead (weekly_exports.py).
PROJECT_WEEK_1_START_DATE = "2026-06-15"
PROJECT_TOTAL_WEEKS = 12

# --- Week 7-8 posting-frequency test (CONCLUDED, labels only) ------------
# Ran weeks 7-8 (2026-07-27 .. 2026-08-09). Result: Arm B (evening-loaded,
# dead zone dropped, three doubled evening slots) beat Arm A on both total
# daily views (~6,078 vs ~4,036) and median views per post (386 vs 317).
# Kept ENABLED on purpose: project_dataset.frequency_variant() reads
# scheduler.arm_for_date() to label the historical week 7-8 rows, and turning
# this off would blank those labels in data_science_tracker.csv. The window
# (2026-07-27 .. 2026-08-09) is in the past, and the growth plan below takes
# precedence for every future date, so leaving it on changes no scheduling.
FREQUENCY_TEST_ENABLED = True
FREQUENCY_TEST_WEEKS = (7, 8)
FREQUENCY_TEST_START_ARM = "A"
ARM_A_HOURS = [9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]
ARM_B_HOURS = [9, 10, 11, 12, 13, 17, 18, 19, 20, 21]
ARM_B_DOUBLE_HOURS = [17, 18, 19]
ARM_B_SECOND_POST_MINUTE = 30

# --- Posting schedule ----------------------------------------------------
# 2026-11-02: five posts a day, every day:
#     11:15 AM · 12:00 PM · 5:15 PM · 6:15 PM · 7:15 PM  (PT)
#
# The :15 offsets are deliberate - they are the publish minute, not a collision
# offset, so scheduler.generate_priority_schedule() places new clips on them too.
#
# Evidence this layout rests on (mature posts, measured 2026-08-11, pre-collapse):
#   * 2 PM and 4 PM PT are dead: 132 posts, 98.5% under 20 views, and they never
#     recover.  They stay in DEAD_HOURS and can never be scheduled again.
#   * 97.8% of a post's lifetime views land in its first 24 hours, so daily slot
#     count and slot quality are what matter; library size does not compound.
#   * The evening band (5-7 PM) carried the best medians all project long, and
#     doubling up inside strong hours did not cannibalise.
#
# Earlier layouts, if one ever needs restoring verbatim:
#   14/day: (9,0) (10,0) (11,0) (12,0) (13,0) (17,0) (17,30) (18,0) (18,30)
#           (19,0) (19,30) (20,0) (20,30) (21,0)
#   6/day (2026-10-29): (11,0) (12,0) (17,0) (18,0) (19,0) (20,0)
GROWTH_PLAN_ENABLED = True
GROWTH_PLAN_START_DATE = "2026-08-25"

# Hours that are never scheduled again, under any layout.
DEAD_HOURS = [14, 16]

# (hour, minute) publish slots, applied to every day.
# 2026-12-19: Dustin's call - three posts a day, evening only, no lunch slots.
#   previous (5/day): (11,15) (12,0) (17,15) (18,15) (19,15)
GROWTH_SLOTS = [
    (17, 15),
    (18, 15),
    (19, 15),
]

# Per-date slot overrides. Historical only - generate_schedule never revisits a
# past date, so these are inert and kept so old days reconstruct correctly.
GROWTH_SLOTS_BY_DATE = {
    "2026-10-01": [(17, 0), (18, 0), (19, 0), (20, 0), (21, 0)],
}

# Which content_type each slot prefers, best-first. The clip picker walks this
# list and falls back to the next entry when the preferred pool is exhausted or
# a clip would repeat inside the minimum spacing window. Every slot takes
# anything, so this only orders the pool - it never leaves a slot empty.
GROWTH_SLOT_CONTENT = {
    (17, 15): ["church_performance", "solo_piano", "jazz_ensemble"],
    (18, 15): ["jazz_ensemble", "church_performance", "solo_piano"],
    (19, 15): ["church_performance", "jazz_ensemble", "solo_piano"],
}

# --- One run schedules ONE day ------------------------------------------
# A clip run can easily produce more clips than a day has slots (103 from one
# session is a real number here). Without this, a single Run Now would book the
# channel weeks ahead and every one of those clips would be committed before
# there was any evidence the day's posts worked.
#
# With SCHEDULE_HORIZON_DAYS = 1 a run fills only the next day that still has
# free slots - 5 clips - and leaves the rest in clips/ as pending for the next
# Run Now. Set to 2 to fill two days at a time, or 0 to switch the cap off and
# go back to scheduling everything at once.
SCHEDULE_HORIZON_DAYS = 1

# Minimum days between two airings of the same source clip.
GROWTH_MIN_REPEAT_DAYS = 14

# --- New-content priority rule -------------------------------------------
# Anything freshly generated from input/ jumps the queue and publishes at the
# next upcoming slot hour, even when that slot is already taken. When the slot
# is occupied the new post lands at one of the offset minutes below so the two
# posts share the hour instead of colliding.
# Never hand a brand-new clip a publish slot closer than this many minutes from
# now. Without it the scheduler will happily pick a slot 15 minutes out, and if
# the upload has not finished by then YouTube gets a publishAt in the past -
# which either errors or publishes immediately. Caught 2026-08-24 21:00 PT: a
# run started at 20:57 was about to schedule its first clip for 21:15.
NEW_CONTENT_MIN_LEAD_MINUTES = 45

NEW_CONTENT_PRIORITY = True
NEW_CONTENT_OFFSET_MINUTES = [0, 15, 20, 40, 45, 50]

# Allow a second post inside an hour that is already taken, at one of the
# offsets above. OFF since 2026-11-02: with a fixed five-slot schedule and a
# one-day cap, there is never a reason to double up, and sharing an hour meant
# a clip could land at 11:45 - a time that is not in the plan. With this False
# every post lands on a configured slot exactly, and a run that runs out of
# free slots simply moves to the next day.
NEW_CONTENT_ALLOW_SLOT_SHARING = False

# ---------------------------------------------------------------------------
# UPLOAD KILL SWITCH  (set False 2026-08-25)
#
# The channel's Shorts-feed distribution was cut off on the evening of
# 2026-08-21. Traffic sources show the feed carries 92.6% of all views, and it
# has gone to ~zero: videos published 2026-08-22 onward get ~1 view each, while
# the identical batch published 2026-08-19 did 296 median / 1,044 best. Long-
# form covers, search and channel-page traffic are unaffected.
#
# Every remaining staged clip (863 of 863) is a recycled duplicate. Publishing
# them now earns ~1 view apiece and adds more repetitious uploads to whatever
# tripped this. Uploading is halted until there is genuinely new material and
# feed distribution returns.
#
# Flip back to True to resume. Clip generation from input/ is unaffected.
# ---------------------------------------------------------------------------
UPLOADS_ENABLED = True   # re-enabled 2026-08-24 21:00 PT for the 12 new clips (2076-2087)

# When True, a normal (non clip-only) run uploads ONLY the clips generated from
# input/ during that same run. The 863 staged reposts sitting in clips/ stay put
# and are never queued, however many times Run Now is pressed.
#
# Needed because NEW_CONTENT_PRIORITY only controls the *order* clips are given
# publish slots - it does not limit *which* clips get uploaded. Without this
# flag, flipping UPLOADS_ENABLED back to True would queue the whole duplicate
# backlog alongside the new material on the very next run.
#
# Set False to go back to draining the backlog too.
UPLOAD_ONLY_NEW_CONTENT = True

# --- Phase 2 controlled repost arm ---------------------------------------
# While UPLOAD_ONLY_NEW_CONTENT is on, a run may additionally upload up to
# REPOST_UPLOAD_LIMIT clips, and ONLY clips named in REPOST_ALLOWLIST_FILE.
# Two locks: the limit caps how many, the allowlist caps which. The other ~850
# staged duplicates can never be picked up by accident.
#
# Set to 0 = originals only (Phase 1, current). Set to 2 for the Phase 2 test:
# 2 originals + 2 reposts a day, so reposts can be measured against their own
# prior first-24h numbers while originals run alongside as the live arm.
REPOST_UPLOAD_LIMIT = 5   # TEMP: one 5-clip set per Run Now (original: 0)
REPOST_ALLOWLIST_FILE = METADATA_DIR / "evening_set_2026_10_01.csv"   # today 5 + Oct 1 5


# --- Standalone stats collector (stats_collector.py) ---------------------
# Until 2026-11-02 the only thing sampling YouTube stats was a thread inside the
# dashboard, so stats were only collected while the dashboard was open - which is
# why the history has holes (Aug 13-21, Sep 6-28, Oct 11 onward). The collector
# runs as its own launchd job every 30 minutes and appends to the same CSV in the
# same format. It skips a run when the newest snapshot is younger than
# STATS_COLLECTOR_MIN_AGE_MINUTES, so it never double-samples with the dashboard.
STATS_COLLECTOR_INTERVAL_MINUTES = 30
STATS_COLLECTOR_MIN_AGE_MINUTES = 25
STATS_COLLECTOR_START_HOUR = 8    # local-time window, inclusive
STATS_COLLECTOR_END_HOUR = 23

YOUTUBE_CATEGORY = "10"
YOUTUBE_PRIVACY_STATUS = "private"
YOUTUBE_MADE_FOR_KIDS = False
# YouTube "altered or synthetic content" disclosure. False = answer "No"
# (real piano recordings, not AI-generated). Sent on every upload.
YOUTUBE_CONTAINS_SYNTHETIC_MEDIA = False

# Signature emoji that follows the mood word in every title.
# Lived hardcoded in generate_metadata.py and dashboard.py until 2026-08-26.
TITLE_EMOJI = ""   # 2026-10-29: no emoji - titles read "PRAISE #foryou #shorts ..." (was 🫐)

# Refreshed 2026-08-26. The previous 15 words had been cycled across ~1,100
# posts (roughly 73 uses each), so every title had been seen many times over.
# 24 words lengthens the rotation and resets a vocabulary that had gone stale.
# Retired set, if it ever needs restoring: VIBE FLOW DREAM GENTLE PEACE SERENE
# BLISS MIDNIGHT SOFT FLOAT NOSTALGIA WANDER FREE CALM STILL
# 2026-10-29: theme words in ALL CAPS, praise/worship first, a few calm moods.
# The first 8 are the titles Dustin posted this week; the rest are the same
# flavour. Words rotate in order and never repeat until the whole list is used.
# Multi-word entries (e.g. "LIFT YOUR NAME") are allowed - edit freely.
# 2026-12-10: Christmas rotation (Dustin's call). One word each, ALL CAPS.
# Previous (Oct 29) set, restore if wanted: CALM PRAISE WORSHIP TRUST ART KING
# GRATITUDE GRATEFUL GLORY GRACE MERCY HOLY FAITH HOPE PEACE SURRENDER REVIVAL
# HALLELUJAH PRESENCE SPIRIT JOY BLESSED REJOICE HEAVEN REST STILL
# 2026-12-27: Dustin's call. Previous: the Christmas set (see config.py.bak-20261227-words).
MOOD_WORDS = [
    "LOVE",
    "FAITH",
    "PRAISE",
    "HOPE",
    "JOY",
    "HAPPINESS",
    "KIND",
    "PRAY",
]

# Trimmed 2026-08-26. Dropped #foryou (a TikTok convention that does nothing
# here), #viral (engagement-bait tagging YouTube discourages), #shorts
# (redundant - vertical short-form is auto-detected), #music and #love (too
# broad to rank for). What is left is specific and actually searchable.
# Retired set: #foryou #shorts #viral #music #church #Jesus #God #love
# 2026-10-29 restart: Dustin's call - back to the original-style tags.
# Previous set: #pianocover #piano #worship #church #livemusic
# 2026-12-10: Dustin's call - permanent set. Previous: #foryou #shorts #viral #music #God
# 2026-12-19: Dustin's call. Previous: #foryou #music #God #worship #piano
# 2026-12-25: Dustin's call. Previous: #foryou #shorts #God #music #piano
HASHTAGS = [
    "#foryou",
    "#shorts",
    "#music",
    "#piano",
    "#God",
]

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]
UPLOAD_TIMEOUT_SECONDS = 900
LOG_MAX_BYTES = 5_000_000
LOG_BACKUP_COUNT = 5
