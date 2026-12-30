"""Local web dashboard for the Shorts automation app."""

from __future__ import annotations

import base64
import cgi
import csv
import gzip
import hmac
import html
import json
import logging
import math
import mimetypes
import os
import random
import re
import signal
import subprocess
import threading
import time
from collections import OrderedDict
from copy import deepcopy as _deepcopy
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse
from zoneinfo import ZoneInfo

import config
import content_labels
import tiktok_publish as tiktok
from generate_clips import ensure_directories
from logging_setup import configure_logging
from project_dataset import read_project_dataset, refresh_project_dataset
from stats_tracker import (
    best_posting_days,
    best_posting_hours,
    latest_video_stats,
    read_stats_history,
    refresh_youtube_stats_history,
)
from tracker import update_tracker
from youtube_upload import (
    get_youtube_service,
    noninteractive_auth,
    read_repost_clip_filenames,
    read_stale_deferred_filenames,
    read_upload_attempted_filenames,
    read_upload_records,
)
import scheduler
from scheduler import generate_schedule
from generate_metadata import read_metadata
from history_store import SnapshotIndex, get_store as _history_store, _EPOCH as _HISTORY_EPOCH
from googleapiclient.errors import HttpError

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # noqa: BLE001 - dotenv is optional; env vars still work without it
    pass

# --- Owner authentication -----------------------------------------------------
# The public can VIEW every page (read-only). Only the owner, who logs in with a
# password, can trigger actions (run, upload, refresh, privacy, tiktok queue).
# Auth turns on automatically when DASHBOARD_PASSWORD is set (in .env); with no
# password it stays off so local-only use is unaffected.
DASHBOARD_USER = (os.getenv("DASHBOARD_USER", "admin") or "admin").strip()
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
AUTH_REQUIRED = bool(DASHBOARD_PASSWORD)

# Shared <head> markup. The UI uses the Apple system font stack (SF Pro on
# macOS/iOS — the same face apple.com renders with), so no webfont is loaded.
FONT_HEAD = (
    '<link rel="icon" href="/favicon.ico" type="image/svg+xml">'
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?family=Figtree:ital,wght@0,300..900;1,300..700&display=swap" rel="stylesheet" media="print" onload="this.media=\'all\'">'
    '<noscript><link href="https://fonts.googleapis.com/css2?family=Figtree:ital,wght@0,300..900;1,300..700&display=swap" rel="stylesheet"></noscript>'
)

# Injected for non-owner visitors: hides every action form (read-only view) and
# shows an "Owner login" button. Server-side auth on POST is the real guard; this
# is just the matching UI so visitors don't see controls that wouldn't work.
VIEWER_MODE_SNIPPET = """
<style id="viewer-mode">
  form[action="/run"], form[action="/clip-only"], form[action="/upload"],
  form[action="/stop"], form[action="/refresh-stats"], form[action="/queue/privacy"],
  form[action="/tiktok-schedule"], form[action="/tiktok/post"], [data-owner-only] { display: none !important; }
  .owner-login-badge {
    position: fixed; right: 16px; bottom: 16px; z-index: 99999;
    background: #37e28b; color: #05140b;
    font: 700 13px/1 -apple-system, BlinkMacSystemFont, sans-serif;
    padding: 11px 16px; border-radius: 999px; text-decoration: none;
    box-shadow: 0 8px 20px rgba(0,0,0,.45);
  }
</style>
<a href="/login" class="owner-login-badge">Owner login</a>
"""


def viewer_mode_html(page_html: str, is_owner: bool) -> str:
    """For non-owners, inject the read-only viewer overlay so the site can't be edited."""
    if is_owner:
        return page_html
    if "</body>" in page_html:
        return page_html.replace("</body>", VIEWER_MODE_SNIPPET + "</body>", 1)
    return page_html + VIEWER_MODE_SNIPPET

logger = logging.getLogger(__name__)

# --- Stats-history read cache -------------------------------------------------
# The YouTube stats history CSV is large (tens of thousands of rows) and several
# functions read it multiple times per page render. Cache the parsed rows keyed
# by the file's modification time so repeated reads in one request are instant,
# while any refresh (which rewrites the file) transparently invalidates it.
import stats_tracker as _stats_tracker

_STATS_HISTORY_CACHE: dict[str, object] = {}


def _cached_read_stats_history() -> list[dict[str, str]]:
    path = config.YOUTUBE_STATS_HISTORY_FILE
    key = path.stat().st_mtime_ns if path.exists() else 0
    # Key and rows live in ONE tuple so a concurrent reader can never observe a
    # half-written cache (the old two-slot layout raced with the background
    # snapshot thread on startup: key set, rows not yet parsed -> KeyError).
    entry = _STATS_HISTORY_CACHE.get("entry")
    if entry is None or entry[0] != key:
        entry = (key, _stats_tracker._uncached_read_stats_history())
        _STATS_HISTORY_CACHE["entry"] = entry
    return entry[1]  # type: ignore[return-value]


if not hasattr(_stats_tracker, "_uncached_read_stats_history"):
    _stats_tracker._uncached_read_stats_history = _stats_tracker.read_stats_history
    _stats_tracker.read_stats_history = _cached_read_stats_history
# Point this module's imported name at the cached version too.
read_stats_history = _cached_read_stats_history


def _hist_version() -> int:
    """Cache key for anything derived from the stats-history index (see HistoryStore.version)."""
    try:
        return _history_store().version()
    except Exception:  # noqa: BLE001 - index unavailable: the real call will raise visibly
        return -1


def _hist_mtime_key() -> tuple:
    def _m(path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0
    return (_hist_version(), _m(config.UPLOAD_LOG_FILE))


def _memoize_by_history(func):
    """Cache a pure history-derived function's result until the stats files change."""
    store: dict = {}

    def wrapper(*args):
        key = _hist_mtime_key()
        entry = store.get(args)
        if entry is None or entry[0] != key:
            value = func(*args)
            store[args] = (key, value)
            return value
        return entry[1]

    wrapper.__name__ = getattr(func, "__name__", "wrapped")
    return wrapper


# Memoize the heavy per-request aggregations so repeat page loads are instant.
latest_video_stats = _memoize_by_history(latest_video_stats)
best_posting_hours = _memoize_by_history(best_posting_hours)
best_posting_days = _memoize_by_history(best_posting_days)

HOST = "127.0.0.1"
# DASHBOARD_PORT lets a second copy run beside the live one (default 8000).
# DASHBOARD_TEST_INSTANCE=1 makes that copy strictly look-but-don't-touch: no
# background YouTube polling or auto-refresh, and every state-changing POST
# (Run Now, upload, privacy, TikTok...) is refused, so it can never double-poll
# YouTube, double-write the stats CSV or double-publish while you compare.
PORT = int(os.getenv("DASHBOARD_PORT", "8000") or "8000")
TEST_INSTANCE = os.getenv("DASHBOARD_TEST_INSTANCE", "") == "1"
MAX_UPLOAD_BYTES = 32 * 1024 * 1024 * 1024
HOME_PREVIEW_CLIP_LIMIT = 3
QUEUE_PAGE_SIZE = 20
STATS_TABLE_PAGE_SIZE = 25
# How stale saved stats must be before the /stats page triggers a full, heavy
# rebuild (tracker CSV + project Excel) on load. Kept high because the cheap
# background snapshotter already keeps the view history fresh every 30 min, so
# the expensive rebuild only needs to run occasionally (or on manual Refresh).
AUTO_STATS_REFRESH_MINUTES = 45
# Apple-website font stack: renders SF Pro on Apple devices, falls back cleanly.
APP_FONT_STACK = (
    '-apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", '
    '"Helvetica Neue", Helvetica, Arial, sans-serif'
)
RUN_STATE = {
    "running": False,          # the clip + upload pipeline is actually running
    "stats_running": False,    # a stats-only refresh is running (not the pipeline)
    "started_at": "",
    "finished_at": "",
    "last_output": "",
    "last_error": "",
    # Live run progress (extended for the /api/status live updates):
    "phase": "",               # "" | "starting" | "clipping" | "uploading" | "finishing"
    "done": 0,                 # uploads attempted so far in this run
    "total": 0,                # uploads expected this run (0 = unknown / clip-only)
    "clips_made": 0,           # clips generated so far in this run
    "fails": 0,                # failed uploads so far in this run
    "stopping": False,         # a Stop was requested and is being honored
    "stopped": False,          # the last run ended because the owner pressed Stop
    "quota_hit": False,        # the last/current run hit the YouTube daily limit
    "run_seq": 0,              # increments when a run/refresh finishes (client change detection)
}
# Handle to the live pipeline subprocess so /stop can terminate it gracefully.
PIPELINE_PROCESS: subprocess.Popen | None = None
PIPELINE_PROCESS_LOCK = threading.Lock()
# Wall-clock time the uploading phase started (for the ~time-left estimate).
UPLOAD_PHASE_STARTED_AT: float = 0.0
# YouTube's practical daily upload cap for this channel (surface only; override
# with YOUTUBE_DAILY_UPLOAD_CAP in .env if your channel's cap differs).
YOUTUBE_DAILY_UPLOAD_CAP = max(1, int(os.getenv("YOUTUBE_DAILY_UPLOAD_CAP", "20") or "20"))
STATS_REFRESH_LOCK = threading.Lock()
# Separate lock for the lightweight background snapshotter so it never holds the
# STATS_REFRESH_LOCK that the clip/upload pipeline checks — otherwise a 30-min
# background snapshot could silently swallow a "Clip + Upload" click.
SNAPSHOT_LOCK = threading.Lock()
LAST_AUTO_STATS_REFRESH_ATTEMPT: datetime | None = None

# TikTok OAuth CSRF state + PKCE verifier + last post result (shown on the page).
TIKTOK_OAUTH_STATE = ""
TIKTOK_CODE_VERIFIER = ""
TIKTOK_RESULT = {"message": "", "error": ""}


def is_safe_dashboard_path(value: str) -> bool:
    """Return True for local dashboard paths that are safe redirect targets."""
    if not value.startswith("/"):
        return False
    parsed = urlparse(value)
    if parsed.netloc or parsed.scheme:
        return False
    return parsed.path in {"/", "/overview", "/stats", "/tracker", "/tiktok-candidates", "/tiktok-stats", "/data-science"}


class _DashboardServer(ThreadingHTTPServer):
    """Threaded server with a realistic accept backlog (the stdlib default of 5
    drops connections when a browser opens several at once)."""

    request_queue_size = 128
    daemon_threads = True


class DashboardHandler(BaseHTTPRequestHandler):
    """HTTP handler for the local dashboard."""

    # HTTP/1.1 lets the browser reuse one connection for a page and its polls
    # instead of a fresh TCP connect per request. POSTs always close (see
    # do_POST) because several of them don't read their whole body.
    protocol_version = "HTTP/1.1"
    timeout = 300                      # reap idle keep-alive sockets; uploads keep streaming
    disable_nagle_algorithm = True     # header + body are separate writes; avoid 40 ms stalls

    def handle(self) -> None:
        """Serve the connection; a browser that navigates away mid-response is not an error."""
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def finish(self) -> None:
        try:
            super().finish()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def end_headers(self) -> None:
        """Say so explicitly when we are going to close the connection."""
        if self.close_connection and not any(
            line.lower().startswith(b"connection:") for line in getattr(self, "_headers_buffer", [])
        ):
            self.send_header("Connection", "close")
        super().end_headers()

    def _compress(self, encoded: bytes) -> tuple[bytes, bool]:
        """gzip text responses for browsers that accept it (pages are ~200 KB, ~5x smaller)."""
        if len(encoded) < 1024 or "gzip" not in self.headers.get("Accept-Encoding", "").lower():
            return encoded, False
        return gzip.compress(encoded, compresslevel=4, mtime=0), True

    def _is_owner(self) -> bool:
        """Return True if the request has valid owner credentials (or auth is disabled)."""
        if not AUTH_REQUIRED:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
        except Exception:  # noqa: BLE001
            return False
        user, _, password = decoded.partition(":")
        user_ok = hmac.compare_digest(user, DASHBOARD_USER)
        password_ok = hmac.compare_digest(password, DASHBOARD_PASSWORD)
        return user_ok and password_ok

    def _send_unauthorized(self) -> None:
        """Send a 401 that prompts the browser for owner credentials."""
        self.send_response(HTTPStatus.UNAUTHORIZED)
        body = b"Owner login required to perform this action."
        self.send_header("WWW-Authenticate", 'Basic realm="Piano Dashboard (owner)"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _require_owner(self) -> bool:
        """Guard for state-changing requests: returns False (and 401s) if not the owner."""
        if self._is_owner():
            return True
        time.sleep(0.5)  # gentle brute-force slowdown
        self._send_unauthorized()
        return False

    def do_GET(self) -> None:
        """Handle dashboard GET routes."""
        parsed = urlparse(self.path)
        path = parsed.path
        owner = self._is_owner()

        if path == "/login":
            # Owners trigger the browser Basic-Auth prompt here, then land on home.
            if owner:
                self.redirect("/")
            else:
                self._send_unauthorized()
            return

        if path in ("/favicon.ico", "/favicon.svg"):
            self.send_favicon()
            return

        if path == "/":
            self.send_html(viewer_mode_html(render_dashboard(), owner))
            return

        if path == "/forecast":
            # Midnight Lofi: the projection tab. `scope` filters the clip-level
            # sections (Clips / Segments); the channel projection and the
            # backtest always run on the full history — see render_forecast_l.
            scope = (parse_qs(parsed.query).get("scope", ["all"])[0] or "all")
            self.send_html(viewer_mode_html(render_forecast_l(scope), owner))
            return

        if path == "/api/status":
            self.send_json(build_status(include_private=owner))
            return

        if path == "/api/clip-plan":
            self.send_json(clip_plan_payload())
            return

        if path == "/api/logs":
            if not owner:
                self.send_json({"lines": [], "text": "Live activity is visible to the owner only."})
                return
            self.send_json({"lines": live_dashboard_log_lines(), "text": live_dashboard_log_text()})
            return

        if path == "/overview":
            self.send_html(viewer_mode_html(render_overview(), owner))
            return

        if path == "/tracker":
            self.send_html(viewer_mode_html(render_tracker_page(), owner))
            return

        if path == "/queue":
            # Queue is folded into the Stats page now; keep the old link working.
            self.redirect("/stats")
            return

        if path == "/tiktok-candidates":
            query = parse_qs(parsed.query)
            selected_date = query.get("date", [""])[0]
            self.send_html(viewer_mode_html(render_tiktok_candidates_page(selected_date), owner))
            return

        if path == "/tiktok-stats":
            self.send_html(viewer_mode_html(render_tiktok_stats_page(), owner))
            return

        if path == "/stats":
            query = parse_qs(parsed.query)
            selected_range = query.get("range", ["1d"])[0]
            auto_refresh_youtube_stats_if_stale()
            self.send_html(viewer_mode_html(render_stats_page(selected_range), owner))
            return

        if path == "/data-science":
            query = parse_qs(parsed.query)
            self.send_html(
                viewer_mode_html(
                    render_data_science_page(
                        query.get("project_week", [""])[0],
                        query.get("project_sort", ["recent"])[0],
                        parse_page(query.get("stats_page", ["1"])[0]),
                        query.get("range", ["1d"])[0],
                    ),
                    owner,
                )
            )
            return

        if path == "/tiktok/connect":
            if not owner:
                self._send_unauthorized()
                return
            global TIKTOK_OAUTH_STATE, TIKTOK_CODE_VERIFIER
            if not tiktok.is_configured():
                TIKTOK_RESULT.update({"error": "TikTok is not configured. Set TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET in .env.", "message": ""})
                self.redirect("/tiktok-candidates")
                return
            TIKTOK_OAUTH_STATE = base64.urlsafe_b64encode(os.urandom(18)).decode("ascii").rstrip("=")
            TIKTOK_CODE_VERIFIER = tiktok.make_code_verifier()
            self.redirect(tiktok.authorize_url(TIKTOK_OAUTH_STATE, TIKTOK_CODE_VERIFIER))
            return

        if path == "/tiktok/callback":
            query = parse_qs(parsed.query)
            code = query.get("code", [""])[0]
            state = query.get("state", [""])[0]
            err = query.get("error", [""])[0]
            if err:
                TIKTOK_RESULT.update({"error": f"TikTok authorization was declined ({err}).", "message": ""})
            elif not code or state != TIKTOK_OAUTH_STATE or not TIKTOK_OAUTH_STATE:
                TIKTOK_RESULT.update({"error": "TikTok login could not be verified (state mismatch). Please try again.", "message": ""})
            else:
                try:
                    tiktok.exchange_code(code, TIKTOK_CODE_VERIFIER)
                    TIKTOK_RESULT.update({"message": "TikTok account connected.", "error": ""})
                except Exception as exc:  # noqa: BLE001
                    logger.exception("TikTok token exchange failed: %s", exc)
                    TIKTOK_RESULT.update({"error": f"Could not complete TikTok login: {exc}", "message": ""})
            self.redirect("/tiktok-candidates")
            return

        if path == "/tiktok/disconnect":
            if not owner:
                self._send_unauthorized()
                return
            tiktok.clear_token()
            TIKTOK_RESULT.update({"message": "TikTok account disconnected.", "error": ""})
            self.redirect("/tiktok-candidates")
            return

        # Generated CSV exports (public — they only expose already-visible showcase data).
        if path == "/queue.csv":
            self.send_download_text("upload_queue.csv", queue_csv())
            return

        if path == "/tiktok-candidates.csv":
            self.send_download_text("tiktok_candidates_all_weeks.csv", tiktok_all_weeks_csv())
            return

        # Data-file downloads are owner-only (they are raw exports, not part of the showcase).
        if path in {"/tracker.csv", "/tracker.xlsx", "/project-data.csv", "/project-data.xlsx"}:
            if not owner:
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            if path == "/tracker.csv":
                self.send_file(config.METADATA_DIR / "video_tracker.csv", download=True)
            elif path == "/tracker.xlsx":
                self.send_file(config.METADATA_DIR / "video_tracker.xlsx", download=True)
            elif path == "/project-data.csv":
                refresh_project_dataset()
                self.send_file(config.PROJECT_DATASET_CSV_FILE, download=True)
            else:
                refresh_project_dataset()
                self.send_file(config.PROJECT_DATASET_EXCEL_FILE, download=True)
            return

        if path.startswith("/clips/"):
            filename = Path(unquote(path.removeprefix("/clips/"))).name
            self.send_file(config.CLIPS_DIR / filename)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        """Handle dashboard POST routes."""
        self.close_connection = True  # never reuse a connection after a POST
        parsed = urlparse(self.path)

        if TEST_INSTANCE:
            body = b"This is a read-only test instance. Use the main dashboard to run, upload or change anything."
            self.send_response(HTTPStatus.FORBIDDEN)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # Every state-changing action requires the owner login. Public visitors
        # (no/invalid credentials) get a 401 and cannot modify anything.
        if not self._require_owner():
            return

        if parsed.path == "/upload":
            self.handle_upload()
            return

        if parsed.path == "/run":
            start_run()
            if self.is_ajax_request():
                self.send_json({"ok": True, "message": "Started clipping and YouTube scheduling."})
                return
            self.redirect(self.form_redirect_target(default="/overview"))
            return

        if parsed.path == "/clip-only":
            start_clip_only()
            if self.is_ajax_request():
                self.send_json({"ok": True, "message": "Started clipping input videos."})
                return
            self.redirect(self.redirect_back_path(default="/"))
            return

        if parsed.path == "/stop":
            stopped = stop_pipeline()
            if self.is_ajax_request():
                self.send_json({"ok": True, "stopping": stopped})
                return
            self.redirect(self.form_redirect_target(default="/overview"))
            return

        if parsed.path == "/refresh-stats":
            redirect_target = self.form_redirect_target(default=self.redirect_back_path(default="/stats"))
            start_stats_refresh()
            if self.is_ajax_request():
                self.send_json({"ok": True, "message": "Stats refresh started."})
                return
            self.redirect(redirect_target)
            return

        if parsed.path == "/tiktok/post":
            self.handle_tiktok_post()
            return

        if parsed.path == "/queue/privacy":
            self.handle_privacy_update()
            return

        if parsed.path == "/tiktok-schedule":
            self.handle_tiktok_schedule()
            return

        if parsed.path == "/tiktok-stats/refresh":
            self.handle_tiktok_stats_refresh()
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def handle_tiktok_stats_refresh(self) -> None:
        """Fetch the connected account's TikTok video stats and cache them."""
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length:
            self.rfile.read(content_length)  # drain body
        if not tiktok.is_connected():
            TIKTOK_RESULT.update({"error": "Connect a TikTok account first.", "message": ""})
            self.redirect("/tiktok-stats")
            return
        try:
            videos = tiktok.list_videos(max_count=20)
            save_tiktok_video_stats(videos)
            TIKTOK_RESULT.update({
                "message": f"Refreshed TikTok stats — {len(videos)} video(s) found.",
                "error": "",
            })
        except Exception as exc:  # noqa: BLE001
            logger.exception("TikTok stats refresh failed: %s", exc)
            msg = str(exc)
            if "scope_not_authorized" in msg or "video.list" in msg:
                msg = ("TikTok stats need the 'video.list' permission. Disconnect and Connect "
                       "TikTok again to grant it, then refresh.")
            TIKTOK_RESULT.update({"error": f"Could not refresh TikTok stats: {msg}", "message": ""})
        self.redirect("/tiktok-stats")

    def handle_upload(self) -> None:
        """Save uploaded videos into input/."""
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length > MAX_UPLOAD_BYTES:
            self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Upload is too large")
            return

        form = cgi.FieldStorage(
            fp=self.rfile,
            headers=self.headers,
            environ={
                "REQUEST_METHOD": "POST",
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(content_length),
            },
        )
        upload_action = form.getfirst("upload_action", "input_only")
        content_type = (form.getfirst("content_type", "") or "").strip()

        files = form["videos"] if "videos" in form else []
        if not isinstance(files, list):
            files = [files]

        saved = 0
        for item in files:
            if not item.filename:
                continue
            filename = Path(item.filename).name
            suffix = Path(filename).suffix.lower()
            if suffix not in config.SUPPORTED_VIDEO_EXTENSIONS:
                continue
            destination = unique_input_destination(config.INPUT_DIR / filename)
            with destination.open("wb") as output:
                while True:
                    chunk = item.file.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
            saved += 1
            if content_type:
                content_labels.record_source_content_type_hint(destination.name, content_type)
            logger.info("Uploaded video through dashboard: %s", destination)

        logger.info("Dashboard upload complete; saved %d file(s)", saved)
        if saved and upload_action == "upload_and_clip":
            start_clip_only()
        if self.is_ajax_request():
            self.send_json(
                {
                    "ok": True,
                    "saved": saved,
                    "input_count": len(list_input_videos()),
                    "message": upload_message(saved, upload_action),
                }
            )
            return
        self.redirect("/")

    def handle_privacy_update(self) -> None:
        """Update privacy for one uploaded YouTube video."""
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length).decode("utf-8")
        form = parse_qs(raw_body)
        video_id = (form.get("youtube_video_id", [""])[0] or "").strip()
        privacy_status = (form.get("privacy_status", [""])[0] or "").strip()
        row_anchor = (form.get("row_anchor", [""])[0] or "").strip()

        if privacy_status not in {"public", "unlisted", "private"}:
            if self.is_ajax_request():
                self.send_json({"ok": False, "error": "Invalid privacy status"}, status=HTTPStatus.BAD_REQUEST)
                return
            self.send_error(HTTPStatus.BAD_REQUEST, "Invalid privacy status")
            return
        if not video_id:
            if self.is_ajax_request():
                self.send_json({"ok": False, "error": "Missing YouTube video ID"}, status=HTTPStatus.BAD_REQUEST)
                return
            self.send_error(HTTPStatus.BAD_REQUEST, "Missing YouTube video ID")
            return

        try:
            update_youtube_privacy(video_id, privacy_status)
        except Exception as exc:
            logger.exception("Could not update YouTube privacy: %s", exc)
            RUN_STATE["last_error"] = f"Privacy update failed for {video_id}: {exc}"
            if self.is_ajax_request():
                self.send_json(
                    {
                        "ok": False,
                        "error": str(exc),
                        "video_id": video_id,
                        "privacy_status": privacy_status,
                    },
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
        else:
            append_privacy_override(video_id, privacy_status)
            RUN_STATE["last_output"] = f"Updated {video_id} to {privacy_status}."
            RUN_STATE["last_error"] = ""
            if self.is_ajax_request():
                self.send_json(
                    {
                        "ok": True,
                        "video_id": video_id,
                        "privacy_status": privacy_status,
                        "message": RUN_STATE["last_output"],
                    }
                )
                return

        self.redirect(f"/queue#{row_anchor}" if row_anchor.startswith("queue-") else "/queue")

    def handle_tiktok_schedule(self) -> None:
        """Create local TikTok schedule rows for one stats day."""
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length).decode("utf-8")
        form = parse_qs(raw_body)
        stats_date = (form.get("stats_date", [""])[0] or "").strip()

        if stats_date not in stats_history_dates():
            self.send_error(HTTPStatus.BAD_REQUEST, "Unknown stats date")
            return

        created = create_tiktok_schedule_for_date(stats_date)
        if created:
            RUN_STATE["last_output"] = f"Queued {created} TikTok candidate(s) from {stats_date}."
            RUN_STATE["last_error"] = ""
        else:
            RUN_STATE["last_output"] = f"TikTok candidates from {stats_date} were already queued."
            RUN_STATE["last_error"] = ""

        self.redirect(f"/tiktok-candidates#day-{stats_date}")

    def handle_tiktok_post(self) -> None:
        """Direct-post one clip to the connected TikTok account."""
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length).decode("utf-8")
        form = parse_qs(raw_body)
        clip_filename = Path((form.get("clip_filename", [""])[0] or "").strip()).name
        caption = (form.get("caption", [""])[0] or "").strip() or "Piano clip"

        if not tiktok.is_connected():
            TIKTOK_RESULT.update({"error": "Connect a TikTok account first.", "message": ""})
            self.redirect("/tiktok-candidates")
            return

        clip_path = config.CLIPS_DIR / clip_filename
        if not clip_filename or not clip_path.exists():
            TIKTOK_RESULT.update({"error": f"Clip not found: {clip_filename}", "message": ""})
            self.redirect("/tiktok-candidates")
            return

        try:
            _ = caption  # caption is set by the creator in the TikTok app for drafts
            tiktok.upload_video_draft(clip_path)
            TIKTOK_RESULT.update({
                "message": f"Sent {clip_filename} to your TikTok inbox as a draft. "
                           "Open the TikTok app, tap the notification, add your caption and post it when ready.",
                "error": "",
            })
        except Exception as exc:  # noqa: BLE001
            logger.exception("TikTok upload failed: %s", exc)
            TIKTOK_RESULT.update({"error": f"TikTok upload failed: {exc}", "message": ""})

        self.redirect("/tiktok-candidates")

    def is_ajax_request(self) -> bool:
        """Return whether the request expects a JSON response."""
        return self.headers.get("X-Requested-With", "") == "fetch"

    def send_html(self, body: str) -> None:
        """Send an HTML response."""
        encoded, gzipped = self._compress(body.encode("utf-8"))
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(encoded)

    def send_json(self, body: dict[str, object], status: HTTPStatus = HTTPStatus.OK) -> None:
        """Send a JSON response."""
        encoded, gzipped = self._compress(json.dumps(body).encode("utf-8"))
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def send_file(self, path: Path, download: bool = False) -> None:
        """Send a local file if it exists."""
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(path.stat().st_size))
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        with path.open("rb") as file:
            while True:
                chunk = file.read(1024 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def send_favicon(self) -> None:
        """Serve a small green piano tab icon (SVG) so browsers don't 404 on /favicon.ico."""
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            '<rect width="32" height="32" rx="8" fill="#37e28b"/>'
            '<path d="M13 21.5V11l8-1.4v9.4" fill="none" stroke="#04140a" stroke-width="2.2" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
            '<circle cx="11" cy="21.5" r="2.4" fill="#04140a"/>'
            '<circle cx="19" cy="20.1" r="2.4" fill="#04140a"/></svg>'
        )
        encoded = svg.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/svg+xml")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(encoded)

    def send_download_text(self, filename: str, text: str) -> None:
        """Send generated text (CSV) as a file download."""
        encoded = text.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(encoded)

    def redirect(self, location: str) -> None:
        """Redirect to another dashboard page."""
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def redirect_back_path(self, default: str = "/") -> str:
        """Return a safe local path from the request referrer."""
        referer = self.headers.get("Referer", "")
        if not referer:
            return default

        parsed = urlparse(referer)
        if parsed.netloc and parsed.netloc not in {f"{HOST}:{PORT}", f"localhost:{PORT}"}:
            return default

        path = parsed.path or default
        if path not in {"/", "/overview", "/stats", "/tracker", "/tiktok-candidates", "/tiktok-stats", "/data-science"}:
            return default

        return path + (f"?{parsed.query}" if parsed.query else "")

    def form_redirect_target(self, default: str = "/") -> str:
        """Read a safe redirect_to value from a small urlencoded form."""
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length <= 0:
            return default

        raw_body = self.rfile.read(content_length).decode("utf-8")
        form = parse_qs(raw_body)
        target = (form.get("redirect_to", [""])[0] or "").strip()
        return target if is_safe_dashboard_path(target) else default

    def log_message(self, format: str, *args: object) -> None:
        """Route default HTTP logs into app logging."""
        message = format % args
        if any(path in message for path in ('GET /api/status ', 'GET /api/logs ', 'GET /api/v1/courses')):
            return
        logger.info("dashboard: " + format, *args)


def parse_page(value: str) -> int:
    """Parse a positive page number from a query value."""
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def parse_queue_sort(value: str) -> str:
    """Return a supported queue sort mode."""
    normalized = str(value or "").strip().lower()
    if normalized in {"recent", "latest", "oldest"}:
        return normalized
    return "oldest"


def queue_page_numbers(page: int, total_pages: int) -> list[int]:
    """Return compact page numbers around the current queue page."""
    if total_pages <= 7:
        return list(range(1, total_pages + 1))

    candidates = {1, total_pages, page - 1, page, page + 1}
    if page <= 3:
        candidates.update({2, 3, 4})
    if page >= total_pages - 2:
        candidates.update({total_pages - 3, total_pages - 2, total_pages - 1})

    return [number for number in sorted(candidates) if 1 <= number <= total_pages]


def sort_queue_rows(rows: list[dict[str, str]], sort_order: str) -> list[dict[str, str]]:
    """Sort queue rows for the selected view."""
    if sort_order == "recent":
        return sorted(rows, key=queue_clip_number, reverse=True)
    if sort_order == "latest":
        return sorted(rows, key=queue_latest_key, reverse=True)
    return sorted(rows, key=lambda row: row["sort_key"])


def queue_clip_number(row: dict[str, str]) -> int:
    """Return numeric clip id for newest-created sorting."""
    filename = row.get("clip_filename", "")
    digits = "".join(char for char in filename if char.isdigit())
    return int(digits) if digits else -1


def queue_latest_key(row: dict[str, str]) -> tuple[int, str, int]:
    """Return latest scheduled/upload key while keeping unscheduled clips after dated clips."""
    dated_value = row.get("scheduled_publish_time") or row.get("upload_time") or ""
    if dated_value:
        return (1, dated_value, queue_clip_number(row))
    return (0, "", queue_clip_number(row))


def append_privacy_override(video_id: str, privacy_status: str) -> None:
    """Persist the newest known privacy status for immediate queue display."""
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    file_exists = config.PRIVACY_OVERRIDES_FILE.exists()
    with config.PRIVACY_OVERRIDES_FILE.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=["youtube_video_id", "privacy_status", "updated_at"])
        if not file_exists:
            writer.writeheader()
        writer.writerow(
            {
                "youtube_video_id": video_id,
                "privacy_status": privacy_status,
                "updated_at": datetime.now().astimezone().isoformat(),
            }
        )


def read_privacy_overrides() -> dict[str, str]:
    """Read newest local privacy overrides by YouTube video ID."""
    if not config.PRIVACY_OVERRIDES_FILE.exists():
        return {}

    overrides: dict[str, str] = {}
    with config.PRIVACY_OVERRIDES_FILE.open("r", newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            video_id = row.get("youtube_video_id", "")
            privacy_status = row.get("privacy_status", "")
            if video_id and privacy_status:
                overrides[video_id] = privacy_status
    return overrides


def _build_queue_rows_uncached() -> list[dict[str, str]]:
    """Build queue rows from upload records and pending clips."""
    latest_by_id = {row.get("youtube_video_id", ""): row for row in latest_video_stats()}
    privacy_overrides = read_privacy_overrides()
    metadata_by_filename = read_metadata()
    latest_records_by_clip: dict[str, object] = {}
    for record in read_upload_records():
        latest_records_by_clip[record.clip_filename] = record
    records = list(latest_records_by_clip.values())
    rows: list[dict[str, str]] = []
    seen_clips = set()

    for record in records:
        seen_clips.add(record.clip_filename)
        stats = latest_by_id.get(record.youtube_video_id, {})
        privacy = privacy_overrides.get(record.youtube_video_id) or stats.get("privacy_status") or "unknown"
        rows.append(
            {
                "clip_filename": record.clip_filename,
                "youtube_video_id": record.youtube_video_id,
                "title": record.title,
                "upload_time": record.upload_time,
                "scheduled_publish_time": record.scheduled_publish_time,
                "display_time": format_queue_time(record.scheduled_publish_time),
                "status": queue_status(record.status, record.scheduled_publish_time),
                "privacy_status": privacy,
                "sort_key": record.scheduled_publish_time or record.upload_time or "9999",
            }
        )

    for clip_path in list_clip_files():
        if clip_path.name in seen_clips:
            continue
        metadata = metadata_by_filename.get(clip_path.name)
        rows.append(
            {
                "clip_filename": clip_path.name,
                "youtube_video_id": "",
                "title": metadata.title if metadata else "",
                "upload_time": "",
                "scheduled_publish_time": "",
                "display_time": "Not scheduled",
                "status": "waiting",
                "privacy_status": "not uploaded",
                "sort_key": "9999-" + clip_path.name,
            }
        )

    return sorted(rows, key=lambda row: row["sort_key"])


_QUEUE_ROWS_CACHE: dict[str, object] = {}


def build_queue_rows() -> list[dict[str, str]]:
    """Cached build_queue_rows keyed by the files it depends on (invalidates on change)."""
    def _mtime(path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0
    key = (
        _mtime(config.UPLOAD_LOG_FILE), _mtime(config.PRIVACY_OVERRIDES_FILE),
        _mtime(config.METADATA_FILE), _hist_version(),
    )
    # Single-entry tuple for the same thread-safety reason as the stats cache.
    entry = _QUEUE_ROWS_CACHE.get("entry")
    if entry is None or entry[0] != key:
        entry = (key, _build_queue_rows_uncached())
        _QUEUE_ROWS_CACHE["entry"] = entry
    return entry[1]  # type: ignore[return-value]


def queue_row_anchor(row: dict[str, str]) -> str:
    """Return a stable HTML anchor id for a queue row."""
    raw_value = row.get("youtube_video_id") or row.get("clip_filename") or "item"
    safe = "".join(char if char.isalnum() else "-" for char in raw_value).strip("-")
    return f"queue-{safe or 'item'}"


def queue_status(status: str, scheduled_time: str) -> str:
    """Return user-facing queue status."""
    if status == "deferred_quota":
        return "deferred"
    if status == "failed":
        return "failed"
    if status != "uploaded":
        return status or "waiting"

    parsed = parse_iso_datetime(scheduled_time)
    if parsed and parsed > datetime.now(parsed.tzinfo).astimezone(parsed.tzinfo):
        return "scheduled"
    return "uploaded"


def format_queue_time(value: str) -> str:
    """Format scheduled time for the queue."""
    parsed = parse_iso_datetime(value)
    if not parsed:
        return value or "Not scheduled"
    return parsed.strftime("%b %-d, %Y %-I:%M %p")


def read_tracker_rows() -> list[dict[str, str]]:
    """Read tracker CSV rows for browser preview."""
    tracker_path = config.METADATA_DIR / "video_tracker.csv"
    if not tracker_path.exists():
        return []
    with tracker_path.open("r", newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def stats_history_dates() -> list[str]:
    """Return available YouTube posting dates for TikTok candidate rows."""
    return sorted({date for row in latest_tiktok_stats_rows() if (date := posted_date_for_stats_row(row))})


@_memoize_by_history
def latest_tiktok_stats_rows() -> list[dict[str, str]]:
    """Return the newest stats row for each tracked YouTube video.

    Memoised on the stats-file mtimes. This function folds the entire history
    (hundreds of thousands of rows) down to one row per video, and the TikTok
    candidates page calls it once per candidate day — ~47 times per render,
    which was costing several seconds of identical work on every single load.
    The result is a pure function of the history files, so it is recomputed the
    instant either file changes and served from memory otherwise.
    """
    return list(_history_store().latest_rows())


def posted_date_for_stats_row(row: dict[str, str]) -> str:
    """Return local posting date when the video should already be published."""
    scheduled = parse_iso_datetime(row.get("scheduled_publish_time", ""))
    if not scheduled:
        return ""
    now = datetime.now(scheduled.tzinfo) if scheduled.tzinfo else datetime.now()
    if scheduled > now:
        return ""
    return scheduled.date().isoformat()


def tiktok_candidate_days() -> list[dict[str, object]]:
    """Return TikTok candidate rows for every stats day."""
    days = []
    for date in reversed(stats_history_dates()):
        candidates = tiktok_candidates_for_date(date)
        if candidates:
            days.append({"date": date, "candidates": candidates})
    return days


def tiktok_candidates_for_date(selected_date: str) -> list[dict[str, str | int | float]]:
    """Return top TikTok candidates from videos posted on one YouTube date."""
    candidates = []
    for row in latest_tiktok_stats_rows():
        if posted_date_for_stats_row(row) != selected_date:
            continue

        views = parse_stat_int(row.get("view_count", ""))
        likes = parse_stat_int(row.get("like_count", ""))
        comments = parse_stat_int(row.get("comment_count", ""))
        score = views + likes * 25 + comments * 50
        like_rate = (likes / views * 100) if views else 0
        candidates.append(
            {
                "clip_filename": row.get("clip_filename", ""),
                "youtube_video_id": row.get("youtube_video_id", ""),
                "title": row.get("title", ""),
                "views": views,
                "likes": likes,
                "comments": comments,
                "score": score,
                "like_rate": like_rate,
            }
        )

    return sorted(candidates, key=lambda item: (int(item["score"]), int(item["views"])), reverse=True)[:5]


def read_tiktok_schedule() -> list[dict[str, str]]:
    """Read locally queued TikTok candidate schedule rows."""
    if not config.TIKTOK_SCHEDULE_FILE.exists():
        return []
    with config.TIKTOK_SCHEDULE_FILE.open("r", newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def read_tiktok_schedule_by_date() -> dict[str, list[dict[str, str]]]:
    """Group locally queued TikTok schedule rows by source stats date."""
    grouped: dict[str, list[dict[str, str]]] = {}
    for row in read_tiktok_schedule():
        grouped.setdefault(row.get("stats_date", ""), []).append(row)
    for rows in grouped.values():
        rows.sort(key=lambda row: row.get("scheduled_time", ""))
    return grouped


def create_tiktok_schedule_for_date(stats_date: str) -> int:
    """Queue top candidates from a stats date for TikTok posting."""
    existing = read_tiktok_schedule_by_date()
    if existing.get(stats_date):
        return 0

    candidates = tiktok_candidates_for_date(stats_date)
    if not candidates:
        return 0

    schedule_date = next_tiktok_schedule_date(stats_date)
    created_at = datetime.now().astimezone().isoformat()
    rows = []
    for index, candidate in enumerate(candidates[:5]):
        scheduled_time = datetime.combine(schedule_date, datetime.min.time()).replace(hour=10 + index).isoformat()
        rows.append(
            {
                "stats_date": stats_date,
                "rank": str(index + 1),
                "clip_filename": str(candidate["clip_filename"]),
                "youtube_video_id": str(candidate["youtube_video_id"]),
                "title": str(candidate["title"]),
                "score": str(candidate["score"]),
                "views": str(candidate["views"]),
                "likes": str(candidate["likes"]),
                "scheduled_time": scheduled_time,
                "status": "queued",
                "created_at": created_at,
            }
        )

    append_tiktok_schedule_rows(rows)
    return len(rows)


def append_tiktok_schedule_rows(rows: list[dict[str, str]]) -> None:
    """Append rows to the local TikTok schedule file."""
    if not rows:
        return
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    file_exists = config.TIKTOK_SCHEDULE_FILE.exists()
    fieldnames = [
        "stats_date",
        "rank",
        "clip_filename",
        "youtube_video_id",
        "title",
        "score",
        "views",
        "likes",
        "scheduled_time",
        "status",
        "created_at",
    ]
    with config.TIKTOK_SCHEDULE_FILE.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


def next_tiktok_schedule_date(stats_date: str) -> datetime.date:
    """Return the planned TikTok posting date for a completed stats day."""
    try:
        return datetime.fromisoformat(stats_date).date() + timedelta(days=1)
    except ValueError:
        return datetime.now().date() + timedelta(days=1)


def tiktok_schedule_labels(schedule_date: datetime.date, count: int) -> list[str]:
    """Return human labels for TikTok schedule slots."""
    return [
        datetime.combine(schedule_date, datetime.min.time()).replace(hour=10 + index).strftime("%b %-d, %-I %p")
        for index in range(count)
    ]


def format_tiktok_schedule_time(value: str) -> str:
    """Format a queued TikTok schedule timestamp."""
    try:
        return datetime.fromisoformat(value).strftime("%b %-d, %-I %p")
    except ValueError:
        return value


def format_stats_date(value: str) -> str:
    """Format a stats date for display."""
    try:
        return datetime.fromisoformat(value).strftime("%B %-d, %Y")
    except ValueError:
        return value


STATS_RANGES = {
    "1d": ("1D", timedelta(days=1)),
    "1w": ("1W", timedelta(days=7)),
    "1m": ("1M", timedelta(days=30)),
    "3m": ("3M", timedelta(days=90)),
    "ytd": ("YTD", None),
    "all": ("ALL", None),
}


def normalize_stats_range(value: str) -> str:
    """Normalize the selected stats range."""
    value = value.lower().strip()
    return value if value in STATS_RANGES else "1d"


def stats_range_label(value: str) -> str:
    """Return user-facing label for chart range."""
    return STATS_RANGES.get(value, STATS_RANGES["1d"])[0]


def chart_view_gains(selected_range: str) -> list[dict[str, int | str]]:
    """Return period view gains for the selected chart range."""
    # Snapshot-level index (history_store): when each snapshot happened and the
    # carried-forward channel total after it. "Channel total at time T" is a
    # binary search here instead of a scan of every saved row.
    parsed_rows = _history_store().snapshot_index()
    if not len(parsed_rows):
        return []

    newest = parsed_rows.newest()
    selected_range = normalize_stats_range(selected_range)

    if selected_range == "1d":
        return hourly_view_gains(parsed_rows, newest)

    return daily_view_gains(parsed_rows, newest, selected_range)


chart_view_gains = _memoize_by_history(chart_view_gains)


def hourly_view_gains(
    parsed_rows: list[tuple[datetime, str, dict[str, str]]],
    newest: datetime,
) -> list[dict[str, int | str]]:
    """Return channel views gained within each posting hour of the newest local day.

    Each bucket H (e.g. 10 AM) holds the views gained between H:00:00 and
    H:59:59 on the most recent day that has snapshots, computed from the saved
    stats history. Hours still in the future (or with no snapshot yet) show 0.
    Granularity depends on how often snapshots were saved during the day.
    """
    local_zone = ZoneInfo(config.TIMEZONE)
    newest_local = newest.astimezone(local_zone) if newest.tzinfo else newest.replace(tzinfo=local_zone)
    day = newest_local.date()
    midnight = datetime.combine(day, datetime.min.time(), tzinfo=local_zone)

    # First snapshot of this day: used as a floor so the first observed hour shows
    # only in-hour growth, not overnight views lumped in from the day's first check.
    day_snapshot_times = [
        (checked_at.astimezone(local_zone) if checked_at.tzinfo else checked_at.replace(tzinfo=local_zone))
        for checked_at in _snapshot_times(parsed_rows)
    ]
    day_snapshot_times = [t for t in day_snapshot_times if t.date() == day]
    first_snapshot = min(day_snapshot_times) if day_snapshot_times else newest_local

    # Overnight bucket: views gained between the previous day's last snapshot
    # (everything at or before this midnight) and today's first snapshot.
    overnight_views = max(
        0,
        channel_total_at(parsed_rows, first_snapshot) - channel_total_at(parsed_rows, midnight),
    )
    rows: list[dict[str, int | str]] = [
        {
            "label": "Night",
            "tooltip": f"Overnight ({day.strftime('%b %-d')})",
            "views": overnight_views,
            "fill": "#6a5cff",
        }
    ]

    start_hour = config.POST_START_HOUR
    end_hour = config.POST_END_HOUR
    for hour in range(start_hour, end_hour + 1):
        hour_start = midnight.replace(hour=hour)
        hour_end = hour_start + timedelta(hours=1)
        # Baseline no earlier than the first snapshot; never look past the newest one.
        lower = min(max(hour_start, first_snapshot), newest_local)
        upper = min(hour_end, newest_local)
        gained = (
            max(0, channel_total_at(parsed_rows, upper) - channel_total_at(parsed_rows, lower))
            if upper > lower
            else 0
        )
        rows.append(
            {
                "label": hour_start.strftime("%-I%p"),
                "tooltip": f"{hour_start.strftime('%-I %p')}–{hour_end.strftime('%-I %p')}",
                "views": gained,
            }
        )
    return rows


def snapshot_view_gains(
    parsed_rows: list[tuple[datetime, str, dict[str, str]]],
    newest: datetime,
) -> list[dict[str, int | str]]:
    """Return view gains between saved snapshots for the newest local day."""
    local_zone = ZoneInfo(config.TIMEZONE)
    newest_local = newest.astimezone(local_zone) if newest.tzinfo else newest.replace(tzinfo=local_zone)
    day_start = newest_local.replace(hour=0, minute=0, second=0, microsecond=0)
    snapshot_times = sorted(
        {
            (checked_at.astimezone(local_zone) if checked_at.tzinfo else checked_at.replace(tzinfo=local_zone))
            for checked_at in _snapshot_times(parsed_rows)
            if (checked_at.astimezone(local_zone) if checked_at.tzinfo else checked_at.replace(tzinfo=local_zone)).date()
            == newest_local.date()
            and (checked_at.astimezone(local_zone) if checked_at.tzinfo else checked_at.replace(tzinfo=local_zone))
            <= newest_local
        }
    )

    rows = []
    previous_total = channel_total_at(parsed_rows, day_start)
    previous_time = day_start
    for checked_local in snapshot_times:
        total = channel_total_at(parsed_rows, checked_local)
        views = max(0, total - previous_total)
        rows.append(
            {
                "label": checked_local.strftime("%-I %p" if checked_local.minute == 0 else "%-I:%M %p"),
                "tooltip": (
                    f"{checked_local.strftime('%m-%d %-I:%M %p')} "
                    f"since {previous_time.strftime('%-I:%M %p')}"
                ),
                "views": views,
            }
        )
        previous_total = total
        previous_time = checked_local

    return rows


def daily_view_gains(
    parsed_rows: list[tuple[datetime, str, dict[str, str]]],
    newest: datetime,
    selected_range: str,
) -> list[dict[str, int | str]]:
    """Return view gains per day for weekly and longer chart ranges."""
    local_zone = ZoneInfo(config.TIMEZONE)
    newest_local = newest.astimezone(local_zone) if newest.tzinfo else newest.replace(tzinfo=local_zone)
    newest_day = newest_local.date()
    selected_range = normalize_stats_range(selected_range)

    if selected_range == "all":
        oldest = min(_snapshot_times(parsed_rows))
        oldest_local = oldest.astimezone(local_zone) if oldest.tzinfo else oldest.replace(tzinfo=local_zone)
        start_day = oldest_local.date()
    elif selected_range == "ytd":
        start_day = newest_day.replace(month=1, day=1)
    else:
        days = max(1, int((STATS_RANGES[selected_range][1] or timedelta(days=1)).days))
        start_day = newest_day - timedelta(days=days - 1)

    rows = []
    previous_boundary = datetime.combine(start_day, datetime.min.time(), tzinfo=local_zone)
    previous_total = channel_total_at(parsed_rows, previous_boundary)
    current_day = start_day
    while current_day <= newest_day:
        day_end = datetime.combine(current_day, datetime.max.time(), tzinfo=local_zone)
        if current_day == newest_day:
            day_end = newest_local
        total = channel_total_at(parsed_rows, day_end)
        views = max(0, total - previous_total)
        rows.append(
            {
                "label": current_day.strftime("%m-%d"),
                "tooltip": current_day.strftime("%b %-d"),
                "views": views,
            }
        )
        previous_total = total
        current_day += timedelta(days=1)

    return rows


def _snapshot_times(parsed_rows) -> list[datetime]:
    """Distinct snapshot datetimes from either a SnapshotIndex or legacy parsed rows."""
    if isinstance(parsed_rows, SnapshotIndex):
        return parsed_rows.times()
    return [checked_at for checked_at, _video_id, _row in parsed_rows]


def channel_total_at(
    parsed_rows: list[tuple[datetime, str, dict[str, str]]],
    cutoff: datetime,
) -> int:
    """Return total channel views using the latest snapshot per video at a cutoff."""
    if isinstance(parsed_rows, SnapshotIndex):
        return parsed_rows.total_at(cutoff)
    latest_by_video: dict[str, tuple[datetime, int]] = {}
    for checked_at, video_id, row in parsed_rows:
        comparable_checked_at = checked_at
        comparable_cutoff = cutoff
        if comparable_checked_at.tzinfo is None and comparable_cutoff.tzinfo:
            comparable_checked_at = comparable_checked_at.replace(tzinfo=comparable_cutoff.tzinfo)
        if comparable_checked_at.tzinfo and comparable_cutoff.tzinfo is None:
            comparable_cutoff = comparable_cutoff.replace(tzinfo=comparable_checked_at.tzinfo)
        if comparable_checked_at.tzinfo and comparable_cutoff.tzinfo:
            comparable_checked_at = comparable_checked_at.astimezone(comparable_cutoff.tzinfo)
        if comparable_checked_at > comparable_cutoff:
            continue
        previous = latest_by_video.get(video_id)
        if previous is None or comparable_checked_at > previous[0]:
            latest_by_video[video_id] = (comparable_checked_at, parse_stat_int(row.get("view_count", "")))
    return sum(views for _checked_at, views in latest_by_video.values())


def parse_iso_datetime(value: str) -> datetime | None:
    """Parse an ISO datetime safely."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_stat_int(value: str) -> int:
    """Parse integer stat strings defensively."""
    try:
        return int(str(value).replace(",", "").strip() or "0")
    except ValueError:
        return 0


def parse_float(value: str) -> float:
    """Parse decimal strings defensively."""
    try:
        return float(str(value).strip() or "0")
    except ValueError:
        return 0.0


def summarize_project_dataset(rows: list[dict[str, str]]) -> dict[str, int | str]:
    """Summarize project dataset rows for the stats page."""
    week_zero = sum(1 for row in rows if row.get("project_week") == "Week 0")
    official = sum(1 for row in rows if row.get("project_phase") == "official")
    completed_24h = sum(1 for row in rows if row.get("views_24h", "").strip())
    youtube_rows = sum(1 for row in rows if row.get("platform") == "YouTube Shorts")
    return {
        "week_zero": week_zero,
        "official": official,
        "completed_24h": completed_24h,
        "youtube_rows": youtube_rows,
        "week_1_start": config.PROJECT_WEEK_1_START_DATE,
    }


def normalize_project_week(rows: list[dict[str, str]], selected_week: str) -> str:
    """Return a valid selected project week."""
    weeks = project_weeks(rows)
    if not weeks:
        return ""
    if selected_week in weeks:
        return selected_week
    current_week = current_project_week_label()
    return current_week if current_week in weeks else weeks[-1]


def normalize_project_sort(value: str) -> str:
    """Return a supported project dataset sort mode."""
    normalized = str(value or "").strip().lower()
    if normalized in {"recent", "highest_views", "lowest_views", "like_rate", "high_performer"}:
        return normalized
    return "recent"


def project_sort_label(value: str) -> str:
    """Return a readable project sort label."""
    labels = {
        "recent": "Most Recent",
        "highest_views": "Highest Views",
        "lowest_views": "Lowest Views",
        "like_rate": "Best Like Rate",
        "high_performer": "High Performers",
    }
    return labels.get(normalize_project_sort(value), "Most Recent")


def sort_project_rows(rows: list[dict[str, str]], sort_order: str) -> list[dict[str, str]]:
    """Sort project rows for the selected analytical view."""
    sort_order = normalize_project_sort(sort_order)
    if sort_order == "highest_views":
        return sorted(rows, key=lambda row: parse_stat_int(row.get("views_24h", "")), reverse=True)
    if sort_order == "lowest_views":
        return sorted(rows, key=lambda row: parse_stat_int(row.get("views_24h", "")))
    if sort_order == "like_rate":
        return sorted(rows, key=lambda row: parse_float(row.get("like_rate_24h", "")), reverse=True)
    if sort_order == "high_performer":
        return sorted(
            rows,
            key=lambda row: (
                row.get("high_performing", "") == "1",
                parse_stat_int(row.get("views_24h", "")),
            ),
            reverse=True,
        )
    return sorted(rows, key=lambda row: row.get("scheduled_time", ""), reverse=True)


def project_weeks(rows: list[dict[str, str]]) -> list[str]:
    """Return planned project weeks plus any extra saved dataset weeks."""
    weeks = set(planned_project_weeks())
    weeks.update(row.get("project_week", "") for row in rows if row.get("project_week", ""))
    return sorted(weeks, key=project_week_sort_key)


def project_week_sort_key(value: str) -> int:
    """Sort Week labels by number."""
    if value.startswith("After Week"):
        return config.PROJECT_TOTAL_WEEKS + 1
    digits = "".join(char for char in value if char.isdigit())
    return int(digits) if digits else 9999


def planned_project_weeks() -> list[str]:
    """Return the fixed Week 0 through Week 12 project timeline."""
    return ["Week 0"] + [f"Week {week}" for week in range(1, config.PROJECT_TOTAL_WEEKS + 1)]


def current_project_week_label() -> str:
    """Return the current planned project week for the default filter."""
    start = datetime.fromisoformat(config.PROJECT_WEEK_1_START_DATE).date()
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    if today < start:
        return "Week 0"
    week_number = ((today - start).days // 7) + 1
    if week_number > config.PROJECT_TOTAL_WEEKS:
        return f"Week {config.PROJECT_TOTAL_WEEKS}"
    return f"Week {week_number}"


def build_status(include_private: bool = False) -> dict[str, object]:
    """Build dashboard status counts (plus live-run detail for /api/status).

    include_private adds owner-only extras (log lines, last-run summary).
    """
    run = RUN_STATE.copy()
    run["eta_seconds"] = estimate_run_eta_seconds()
    payload: dict[str, object] = {
        "input_count": len(list_input_videos()),
        "clip_count": len(list_clip_files()),
        "uploaded_sources": len(list_uploaded_sources()),
        "upload_records": count_upload_records(),
        "run": run,
        "pending_uploads": len(count_pending_clips()),
        "staged_clips": len(count_staged_clips()),
        "upload_mode": upload_run_mode(),
        "uploaded_today": _uploaded_today_count(),
        "total_views": sum(parse_stat_int(r.get("view_count", "")) for r in latest_video_stats()),
        "today_views": _today_views_delta(),
        "next_post": next_scheduled_post_display(),
        "quota": quota_status(),
    }
    if include_private:
        payload["log"] = live_dashboard_log_lines(140)
        payload["last_run"] = last_run_summary()
    return payload


def count_staged_clips() -> list[str]:
    """Clip filenames sitting in clips/ that have never been uploaded."""
    try:
        skip = read_upload_attempted_filenames() | read_stale_deferred_filenames()
    except Exception:  # noqa: BLE001 - a malformed log line must not break status
        skip = set()
    return sorted(p.name for p in config.CLIPS_DIR.glob("clip_*.mp4") if p.name not in skip)


def upload_run_mode() -> str:
    """What a Run Now would actually do with uploads: disabled/new-only/all."""
    if not getattr(config, "UPLOADS_ENABLED", True):
        return "disabled"
    if getattr(config, "UPLOAD_ONLY_NEW_CONTENT", False):
        return "new-only"
    return "all"


def count_pending_clips() -> list[str]:
    """Clip filenames a full run would upload (same exclusions as main.py).

    Honours the config gates so the confirm dialog cannot promise uploads that
    will not happen: nothing at all when UPLOADS_ENABLED is off, and none of the
    staged backlog when UPLOAD_ONLY_NEW_CONTENT is on (in that mode only clips
    generated from input/ during the run are uploaded, and how many that will be
    is not knowable until ffprobe has seen the source).
    """
    mode = upload_run_mode()
    if mode == "disabled":
        return []
    staged = count_staged_clips()
    if mode == "new-only":
        try:
            reposts = read_repost_clip_filenames()
        except Exception:  # noqa: BLE001 - a malformed log line must not break status
            reposts = set()
        # Mirror main.py exactly: originals, plus up to REPOST_UPLOAD_LIMIT
        # reposts that are named in the allowlist file. Nothing else uploads.
        limit = int(getattr(config, "REPOST_UPLOAD_LIMIT", 0))
        allowed = _read_repost_allowlist_names() if limit > 0 else set()
        picked: list[str] = []
        extra = 0
        for name in staged:
            if name not in reposts:
                picked.append(name)
            elif extra < limit and name in allowed:
                picked.append(name)
                extra += 1
        return picked
    return staged


def _read_repost_allowlist_names() -> set[str]:
    """Clip filenames in config.REPOST_ALLOWLIST_FILE (same file main.py reads)."""
    path = getattr(config, "REPOST_ALLOWLIST_FILE", None)
    names: set[str] = set()
    if path is None or not path.exists():
        return names
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                name = (row.get("new_clip") or "").strip()
                if name:
                    names.add(name)
    except OSError:
        pass
    return names


def next_scheduled_post_display() -> str:
    """Display string for the next future scheduled publish slot."""
    now = datetime.now(ZoneInfo(config.TIMEZONE))
    future = [
        p for r in build_queue_rows()
        if (p := parse_iso_datetime(r.get("scheduled_publish_time", ""))) and p > now
    ]
    return format_queue_time(min(future).isoformat()) if future else "None scheduled"


def estimate_run_eta_seconds() -> int:
    """Rough seconds remaining for the uploading phase (0 = unknown)."""
    if not RUN_STATE["running"] or RUN_STATE["phase"] != "uploading":
        return 0
    done = int(RUN_STATE["done"])
    total = int(RUN_STATE["total"])
    if done <= 0 or total <= done or not UPLOAD_PHASE_STARTED_AT:
        return 0
    per_clip = (time.time() - UPLOAD_PHASE_STARTED_AT) / done
    return int(per_clip * (total - done))


def quota_status() -> dict[str, object]:
    """Today's YouTube upload usage vs the known daily cap."""
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date().isoformat()
    used = 0
    deferred_today = False
    if config.UPLOAD_LOG_FILE.exists():
        with config.UPLOAD_LOG_FILE.open("r", newline="", encoding="utf-8") as file:
            for row in csv.DictReader(file):
                parsed = parse_iso_datetime(row.get("upload_time", ""))
                if not parsed:
                    continue
                if parsed.astimezone(ZoneInfo(config.TIMEZONE)).date().isoformat() != today:
                    continue
                status = row.get("status", "")
                if status == "uploaded":
                    used += 1
                elif status == "deferred_quota":
                    deferred_today = True
    cap = YOUTUBE_DAILY_UPLOAD_CAP
    exhausted = deferred_today or bool(RUN_STATE.get("quota_hit")) or used >= cap
    return {
        "used": used,
        "cap": cap,
        "remaining": max(0, cap - used),
        "exhausted": exhausted,
    }


_RUN_SUMMARY_RE = re.compile(
    r"RunSummary\(videos_found=(\d+), clips_generated=(\d+), clips_considered_for_upload=(\d+), "
    r"uploads_completed=(\d+), uploads_skipped=(\d+), upload_failures=(\d+)\)"
)


def last_run_summary() -> dict[str, object]:
    """Parse the newest 'Finished run: RunSummary(...)' from the app log."""
    if not config.APP_LOG_FILE.exists():
        return {}
    try:
        with config.APP_LOG_FILE.open("r", encoding="utf-8", errors="replace") as file:
            lines = file.readlines()[-2500:]
    except OSError:
        return {}
    for line in reversed(lines):
        if "Finished run:" not in line:
            continue
        match = _RUN_SUMMARY_RE.search(line)
        if not match:
            continue
        videos, clips, considered, uploads, skipped, fails = (int(g) for g in match.groups())
        stamp = line[:19] if len(line) >= 19 else ""
        return {
            "when": stamp,
            "videos_found": videos,
            "clips_generated": clips,
            "clips_considered": considered,
            "uploads_completed": uploads,
            "uploads_skipped": skipped,
            "upload_failures": fails,
        }
    return {}


def live_dashboard_log_lines(limit: int = 90) -> list[str]:
    """Return recent useful app log lines for the live dashboard feed."""
    if not config.APP_LOG_FILE.exists():
        return []

    with config.APP_LOG_FILE.open("r", encoding="utf-8", errors="replace") as file:
        lines = file.readlines()[-600:]

    useful_lines = []
    # Drop HTTP-server chatter (page loads, asset fetches, 404 pings, google
    # cache notices) so the feed surfaces real pipeline events like
    # "Generated clip …", "Finished run …", uploads, and errors.
    skipped_patterns = (
        'dashboard: "GET ',
        'dashboard: code ',
        'file_cache is only supported',
        'googleapiclient.discovery_cache',
    )
    for line in lines:
        clean = line.rstrip()
        if not clean:
            continue
        if any(pattern in clean for pattern in skipped_patterns):
            continue
        useful_lines.append(_format_log_line(clean))

    return useful_lines[-limit:]


def _format_log_line(raw: str) -> str:
    """Turn a raw app.log line into 'HH:MM:SS  message' with short paths."""
    parts = raw.split(" | ")
    if len(parts) >= 4 and len(parts[0]) >= 19:
        stamp = parts[0][11:19]  # HH:MM:SS
        message = parts[-1]
    else:
        stamp = raw[11:19] if len(raw) >= 19 else ""
        message = raw
    # Collapse absolute paths to just the file/relative name.
    message = message.replace(str(config.BASE_DIR) + "/", "")
    message = message.replace("dashboard: ", "")
    return f"{stamp}  {message}".strip()


# --- Log prettifying (Vision live-activity feed) ---------------------------
# Turns raw pipeline log messages into the condensed feed style:
#   "Uploaded clip_000612.mp4 as YouTube video k2Xw9abc" -> "✔ Uploaded clip_000612 → k2Xw9…"
# The same rules exist client-side in LIVE_SCRIPT; these run for the initial
# server render so no-JS views (and first paint) match.
_LOG_UPLOADED_RE = re.compile(r"^Uploaded (\S+?)\.mp4 as YouTube video (\S+)\s*$")
_LOG_FAILED_RE = re.compile(r"^Upload failed for (\S+?)\.mp4[:\s]*(.*)$")
_LOG_GENERATED_RE = re.compile(r"^Generated clip .*?(clip_\d+\.mp4)\s*$")
_LOG_MOVED_RE = re.compile(r"^Moved processed source .*?([^/]+) to .*$")


def _pretty_log_message(message: str) -> str:
    """Condense one raw log message for the live feed (display only)."""
    match = _LOG_UPLOADED_RE.match(message)
    if match:
        return f"✔ Uploaded {match.group(1)} → {match.group(2)[:5]}…"
    match = _LOG_FAILED_RE.match(message)
    if match:
        tail = match.group(2).strip()
        return f"✘ Upload failed {match.group(1)}" + (f" — {tail[:60]}" if tail else "")
    match = _LOG_GENERATED_RE.match(message)
    if match:
        return f"Generated {match.group(1)}"
    match = _LOG_MOVED_RE.match(message)
    if match:
        return f"Moved {match.group(1)} → uploaded/"
    return message


def _log_line_class(message: str) -> str:
    """Feed color class for one raw log message (matches LIVE_SCRIPT's rules)."""
    lower = message.lower()
    if any(t in lower for t in ("upload failed", "error", "traceback", "quota", "upload limit", "failed:")):
        return "err"
    if any(t in lower for t in ("as youtube video", "automation complete", "stats refreshed",
                                "stats auto-refreshed", "finished run")) or lower.startswith("saved "):
        return "ok"
    if any(t in lower for t in ("generated clip", "generating clips", "discovered video",
                                "moved processed", "scanning for videos")):
        return "clip"
    return "dim"


def live_dashboard_log_text(limit: int = 90) -> str:
    """Return recent useful app log lines as one text block."""
    lines = live_dashboard_log_lines(limit)
    return "\n".join(lines) if lines else "No dashboard activity yet."


def list_input_videos() -> list[Path]:
    """List videos currently in input/."""
    return sorted(
        path
        for path in config.INPUT_DIR.rglob("*")
        if path.is_file() and path.suffix.lower() in config.SUPPORTED_VIDEO_EXTENSIONS
    )


def list_clip_files() -> list[Path]:
    """List generated clips newest first."""
    return sorted(config.CLIPS_DIR.glob("clip_*.mp4"), key=lambda path: path.stat().st_mtime, reverse=True)


def list_uploaded_sources() -> list[Path]:
    """List processed source videos."""
    return sorted(
        path
        for path in config.UPLOADED_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in config.SUPPORTED_VIDEO_EXTENSIONS
    )


def count_upload_records() -> int:
    """Count upload log records without importing upload code."""
    if not config.UPLOAD_LOG_FILE.exists():
        return 0
    with config.UPLOAD_LOG_FILE.open("r", encoding="utf-8") as file:
        return max(0, sum(1 for _ in file) - 1)


def content_type_select_html(select_style: str) -> str:
    """Build the upload form's content-type dropdown from content_labels' choices."""
    options = "".join(
        f'<option value="{html.escape(value)}">{html.escape(label)}</option>'
        for value, label in content_labels.CONTENT_TYPE_CHOICES
    )
    return (
        '<label for="upcontenttype" style="display:block;font-size:12px;color:var(--muted);margin-bottom:6px">'
        "What kind of playing is this?</label>"
        f'<select id="upcontenttype" name="content_type" style="{select_style}">{options}</select><br>'
    )


def start_run() -> None:
    """Run main.py in a background thread unless already running or refreshing stats."""
    if RUN_STATE["running"] or STATS_REFRESH_LOCK.locked():
        return

    thread = threading.Thread(target=run_main_process, daemon=True)
    thread.start()


def start_clip_only() -> None:
    """Run clipping only in a background thread unless already running or refreshing stats."""
    if RUN_STATE["running"] or STATS_REFRESH_LOCK.locked():
        return

    thread = threading.Thread(target=run_main_process, kwargs={"clip_only": True}, daemon=True)
    thread.start()


def start_stats_refresh() -> None:
    """Refresh tracker stats in a background thread."""
    if RUN_STATE["running"]:
        return
    if STATS_REFRESH_LOCK.locked():
        return

    # Flip the flag synchronously so the page that redirects right after this
    # renders in the "Refreshing…" state and starts auto-reloading. The worker
    # clears it in its finally block when the fresh stats are written.
    RUN_STATE["stats_running"] = True
    thread = threading.Thread(target=refresh_stats_process, daemon=True)
    thread.start()


def refresh_stats_files() -> None:
    """Refresh YouTube stats and all local tracker outputs."""
    refresh_youtube_stats_history()
    update_tracker([], [])
    refresh_project_dataset()


def auto_refresh_youtube_stats_if_stale() -> bool:
    """Start a background stats refresh when saved stats are stale."""
    global LAST_AUTO_STATS_REFRESH_ATTEMPT
    if TEST_INSTANCE:
        return False

    if RUN_STATE["running"]:
        return False
    if not youtube_stats_are_stale():
        return False
    if LAST_AUTO_STATS_REFRESH_ATTEMPT:
        now = datetime.now(LAST_AUTO_STATS_REFRESH_ATTEMPT.tzinfo)
        if now - LAST_AUTO_STATS_REFRESH_ATTEMPT < timedelta(minutes=AUTO_STATS_REFRESH_MINUTES):
            return False
    if not STATS_REFRESH_LOCK.acquire(blocking=False):
        return False

    LAST_AUTO_STATS_REFRESH_ATTEMPT = datetime.now().astimezone()
    RUN_STATE.update(
        {
            "stats_running": True,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "last_output": "Auto-refreshing YouTube stats for the Stats page...",
            "last_error": "",
        }
    )
    thread = threading.Thread(target=auto_refresh_stats_process, daemon=True)
    thread.start()
    return True


def auto_refresh_stats_process() -> None:
    """Refresh stats without blocking the page request that triggered it."""
    try:
        refresh_stats_files()
        RUN_STATE["last_output"] = "YouTube stats auto-refreshed for the Stats page."
    except Exception as exc:
        logger.exception("Automatic stats refresh failed: %s", exc)
        RUN_STATE["last_error"] = f"Automatic YouTube stats refresh failed: {exc}"
    finally:
        RUN_STATE["stats_running"] = False
        RUN_STATE["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        RUN_STATE["run_seq"] = int(RUN_STATE["run_seq"]) + 1
        STATS_REFRESH_LOCK.release()


def youtube_stats_are_stale() -> bool:
    """Return True when local YouTube stats are missing or older than the freshness window."""
    latest = latest_stats_checked_at()
    if latest is None:
        return True
    now = datetime.now(latest.tzinfo) if latest.tzinfo else datetime.now()
    return now - latest >= timedelta(minutes=AUTO_STATS_REFRESH_MINUTES)


def latest_stats_checked_at() -> datetime | None:
    """Return the newest saved YouTube stats timestamp."""
    return _history_store().latest_checked_at()


def refresh_stats_process() -> None:
    """Refresh YouTube stats without clipping/uploading."""
    if not STATS_REFRESH_LOCK.acquire(blocking=False):
        RUN_STATE["stats_running"] = False
        return

    RUN_STATE.update(
        {
            "stats_running": True,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "last_output": "",
            "last_error": "",
        }
    )
    try:
        refresh_stats_files()
        RUN_STATE["last_output"] = "YouTube stats refreshed into tracker and project dataset files."
    except Exception as exc:
        logger.exception("Stats refresh failed: %s", exc)
        RUN_STATE["last_error"] = str(exc)
    finally:
        STATS_REFRESH_LOCK.release()
        RUN_STATE["stats_running"] = False
        RUN_STATE["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        RUN_STATE["run_seq"] = int(RUN_STATE["run_seq"]) + 1


# Sample YouTube stats on a timer during posting hours so the hourly "today's
# gains" chart fills in even when nobody has the dashboard open. Without this,
# a bucket only shows a bar for the hours the page happened to be loaded, which
# makes it look like views only arrived at one or two moments in the day.
SNAPSHOT_INTERVAL_MINUTES = 30


def snapshot_youtube_stats_quietly() -> None:
    """Append ONE stats snapshot only — no tracker/project rebuild, no UI busy
    state. This is what the hourly chart needs, and keeping it lightweight means
    the background sampler doesn't steal CPU from page rendering or trigger the
    auto-reload the way a full manual refresh does. The heavy tracker/project
    rebuilds stay on the manual Refresh button and the pipeline run."""
    if RUN_STATE["running"] or RUN_STATE["stats_running"]:
        return
    # Skip if a heavy refresh holds the main lock (avoid two writers appending to
    # the history CSV at once) but do NOT take that lock ourselves — the pipeline
    # must stay free to start.
    if STATS_REFRESH_LOCK.locked():
        return
    if not SNAPSHOT_LOCK.acquire(blocking=False):
        return
    try:
        # Background thread: no browser sign-in and no token deletion. The manual
        # Refresh stats button still goes through the interactive path.
        with noninteractive_auth():
            refresh_youtube_stats_history()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Background stats snapshot failed: %s", exc)
    finally:
        SNAPSHOT_LOCK.release()


def _snapshot_scheduler_loop() -> None:
    local_zone = ZoneInfo(config.TIMEZONE)
    # Sample when the last snapshot is older than the interval (minus a little
    # slack so timer jitter doesn't push us to every-other-cycle). Decoupled
    # from AUTO_STATS_REFRESH_MINUTES so the two behaviours can't fight.
    threshold = timedelta(minutes=max(5, SNAPSHOT_INTERVAL_MINUTES - 5))
    while True:
        try:
            now = datetime.now(local_zone)
            if config.POST_START_HOUR <= now.hour <= config.POST_END_HOUR:
                latest = latest_stats_checked_at()
                if latest is None:
                    due = True
                else:
                    ref_now = datetime.now(latest.tzinfo) if latest.tzinfo else datetime.now()
                    due = ref_now - latest >= threshold
                if due:
                    snapshot_youtube_stats_quietly()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Background snapshot scheduler error: %s", exc)
        time.sleep(SNAPSHOT_INTERVAL_MINUTES * 60)


def start_snapshot_scheduler() -> None:
    """Launch the background stats-sampling loop (daemon so it dies with the server)."""
    thread = threading.Thread(target=_snapshot_scheduler_loop, daemon=True)
    thread.start()
    logger.info("Hourly stats snapshotter started (every %d min, %d:00–%d:00).",
                SNAPSHOT_INTERVAL_MINUTES, config.POST_START_HOUR, config.POST_END_HOUR)


def update_youtube_privacy(video_id: str, privacy_status: str) -> None:
    """Update a YouTube video's privacy status."""
    service = get_youtube_service()
    try:
        update_youtube_privacy_with_service(service, video_id, privacy_status)
    except HttpError as exc:
        if "insufficientPermissions" in str(exc):
            if config.TOKEN_FILE.exists():
                config.TOKEN_FILE.unlink()
            raise RuntimeError(
                "Google needs a fresh login with YouTube privacy-edit permission. Click Save again and approve access."
            ) from exc
        raise


def update_youtube_privacy_with_service(service, video_id: str, privacy_status: str) -> None:
    """Update privacy using an authenticated YouTube service."""
    response = service.videos().list(part="status", id=video_id).execute()
    items = response.get("items", [])
    if not items:
        raise ValueError(f"YouTube video not found: {video_id}")

    status = dict(items[0].get("status", {}))
    status["privacyStatus"] = privacy_status
    service.videos().update(
        part="status",
        body={
            "id": video_id,
            "status": status,
        },
    ).execute()


def _track_run_progress(line: str) -> None:
    """Update RUN_STATE progress counters from one line of pipeline output."""
    global UPLOAD_PHASE_STARTED_AT
    if "Generating clips from" in line or "Discovered video:" in line:
        RUN_STATE["phase"] = "clipping"
    elif "Generated clip" in line:
        RUN_STATE["phase"] = "clipping"
        RUN_STATE["clips_made"] = int(RUN_STATE["clips_made"]) + 1
    elif " as YouTube video " in line and "Uploaded" in line:
        if RUN_STATE["phase"] != "uploading":
            RUN_STATE["phase"] = "uploading"
            UPLOAD_PHASE_STARTED_AT = time.time()
        RUN_STATE["done"] = int(RUN_STATE["done"]) + 1
    elif "Upload failed for" in line:
        if RUN_STATE["phase"] != "uploading":
            RUN_STATE["phase"] = "uploading"
            UPLOAD_PHASE_STARTED_AT = time.time()
        RUN_STATE["done"] = int(RUN_STATE["done"]) + 1
        RUN_STATE["fails"] = int(RUN_STATE["fails"]) + 1
    elif "DAILY UPLOAD LIMIT" in line or "daily upload limit hit" in line:
        RUN_STATE["quota_hit"] = True
    elif "Finished run:" in line:
        RUN_STATE["phase"] = "finishing"


def stop_pipeline() -> bool:
    """Gracefully terminate the running pipeline subprocess (owner Stop button).

    Sends SIGTERM to the whole process group (main.py + any live ffmpeg), then
    escalates to SIGKILL a few seconds later if it is still alive. Returns True
    when a stop was actually initiated.
    """
    with PIPELINE_PROCESS_LOCK:
        process = PIPELINE_PROCESS
        if process is None or process.poll() is not None:
            return False
        RUN_STATE["stopping"] = True
        logger.info("Stop requested by owner; terminating pipeline run")
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            process.terminate()

        def _escalate(proc: subprocess.Popen) -> None:
            time.sleep(8)
            if proc.poll() is None:
                logger.warning("Pipeline did not exit after SIGTERM; killing it")
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    proc.kill()

        threading.Thread(target=_escalate, args=(process,), daemon=True).start()
        return True


def run_main_process(clip_only: bool = False) -> None:
    """Execute the automation in a subprocess."""
    global PIPELINE_PROCESS, UPLOAD_PHASE_STARTED_AT
    UPLOAD_PHASE_STARTED_AT = 0.0
    RUN_STATE.update(
        {
            "running": True,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "last_output": "",
            "last_error": "",
            "phase": "starting",
            "done": 0,
            "total": 0 if clip_only else len(count_pending_clips()),
            "clips_made": 0,
            "fails": 0,
            "stopping": False,
            "stopped": False,
            "quota_hit": False,
        }
    )
    output_lines: list[str] = []
    try:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        process = subprocess.Popen(
            [
                str(Path(__file__).resolve().parent / ".venv" / "bin" / "python"),
                "main.py",
                *(["--clip-only"] if clip_only else []),
            ],
            cwd=config.BASE_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,  # own process group so Stop can signal the whole tree
        )
        with PIPELINE_PROCESS_LOCK:
            PIPELINE_PROCESS = process
        assert process.stdout is not None
        deadline = time.monotonic() + (60 * 60 * 4)
        for line in process.stdout:
            clean = line.rstrip()
            output_lines.append(clean)
            _track_run_progress(clean)
            RUN_STATE["last_output"] = "\n".join(output_lines[-80:]).strip()
            if time.monotonic() > deadline:
                process.kill()
                raise TimeoutError("Dashboard run timed out after 4 hours")

        return_code = process.wait()
        refresh_project_dataset()
        RUN_STATE["last_output"] = "\n".join(output_lines[-120:]).strip()
        if RUN_STATE["stopping"]:
            RUN_STATE["stopped"] = True
            logger.info("Pipeline run stopped by owner (after %s upload(s))", RUN_STATE["done"])
        elif return_code != 0:
            RUN_STATE["last_error"] = RUN_STATE["last_output"]
    except Exception as exc:
        logger.exception("Dashboard run failed: %s", exc)
        output_lines.append(str(exc))
        RUN_STATE["last_output"] = "\n".join(output_lines[-120:]).strip()
        RUN_STATE["last_error"] = str(exc)
    finally:
        with PIPELINE_PROCESS_LOCK:
            PIPELINE_PROCESS = None
        RUN_STATE["running"] = False
        RUN_STATE["stopping"] = False
        RUN_STATE["phase"] = ""
        RUN_STATE["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        RUN_STATE["run_seq"] = int(RUN_STATE["run_seq"]) + 1


def unique_input_destination(path: Path) -> Path:
    """Avoid overwriting files uploaded through the dashboard."""
    if not path.exists():
        return path
    for index in range(1, 10_000):
        candidate = path.with_name(f"{path.stem}_{index:04d}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Could not find a unique destination for {path}")


def upload_message(saved: int, upload_action: str) -> str:
    """Return a clear user-facing upload result."""
    if saved <= 0:
        return "No .mp4 or .mov files were saved."
    noun = "file" if saved == 1 else "files"
    if upload_action == "upload_and_clip":
        return f"Saved {saved} {noun} to input and started clipping."
    return f"Saved {saved} {noun} to input."


# ============================================================================
# v6 "Vision" theme — visionOS-style floating glass panels layered over the
# original piano/aurora stage. Same class names as v5 so every render function
# keeps working unchanged; only the presentation layer moves. Fonts are the
# Apple system stack (SF Pro on Apple hardware) everywhere, including charts.
# ============================================================================
STYLE_V6 = r"""<style>
  :root{
    /* new midnight-blue palette (Apple + Spotify hybrid) */
    --ink:#05091a;--ink-2:#0a1330;--ink-3:#111e44;
    --green:#37e28b;--green-soft:rgba(55,226,139,.16);
    --blue:#4d84ff;--blue-hot:#79a5ff;--electric:#4d84ff;
    --cyan:#2fe6d6;--teal:#2fe6d6;--violet:#a273ff;--pink:#ff5c9d;--rose:#ff5c9d;--amber:#ffc24b;
    --text:#eef3ff;--muted:rgba(159,176,214,.92);--faint:rgba(159,176,214,.62);
    --panel:rgba(110,140,255,.06);--panel2:rgba(110,140,255,.11);--line:rgba(160,185,255,.16);
    --font:-apple-system,BlinkMacSystemFont,"SF Pro Text","Figtree","Helvetica Neue",Helvetica,Arial,sans-serif;
    --f-display:"Figtree",-apple-system,BlinkMacSystemFont,"SF Pro Display",sans-serif;
  }
  *{box-sizing:border-box}
  html,body{margin:0;min-height:100%}
  a{color:inherit;text-decoration:none}
  body{font-family:var(--font);color:var(--text);background:#05091a;-webkit-font-smoothing:antialiased;letter-spacing:-.012em;min-height:100vh;position:relative;overflow-x:hidden}
  ::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-thumb{background:rgba(255,255,255,.14);border-radius:8px}

  /* ---- the piano stage (kept from the original dashboard) ---- */
  /* Fixed background promoted to its own GPU layer so it is rasterized once and
     just composited (not repainted) on every scroll frame — the main scroll-lag
     fix, especially on the Retina panel. pointer-events:none keeps hit-testing
     off it entirely. */
  .stage{position:fixed;inset:0;z-index:0;overflow:hidden;pointer-events:none;
    transform:translateZ(0);will-change:transform;backface-visibility:hidden;contain:paint}
  .wash{position:absolute;inset:-12%;
    background:
      radial-gradient(48% 40% at 20% 16%, rgba(162,115,255,.5), transparent 60%),
      radial-gradient(46% 42% at 84% 24%, rgba(77,132,255,.42), transparent 60%),
      radial-gradient(65% 55% at 50% 104%, rgba(47,230,214,.32), transparent 60%),
      radial-gradient(40% 40% at 92% 88%, rgba(255,92,157,.2), transparent 60%),
      linear-gradient(180deg,#0a1330,#05091a 60%,#03060f)}
  .blob{position:absolute;border-radius:50%;filter:blur(80px);opacity:.42;transform:translateZ(0)}
  .blob.g{width:640px;height:640px;background:radial-gradient(circle,#37e28b,transparent 68%);top:-190px;left:6%;opacity:.3}
  .blob.v{width:560px;height:560px;background:radial-gradient(circle,#a273ff,transparent 68%);top:-130px;right:5%}
  .blob.b{width:520px;height:520px;background:radial-gradient(circle,#4d84ff,transparent 68%);bottom:-170px;left:42%}
  .grain{position:absolute;inset:0;opacity:.045;background-image:radial-gradient(#fff 1px,transparent 1px);background-size:4px 4px}
  /* flowing waveform background — same concept as the cover page, kept faint behind data */
  #wave{position:absolute;inset:0;width:100%;height:100%;z-index:0;pointer-events:none;opacity:.9}
  .waveglow{position:absolute;inset:0;z-index:0;pointer-events:none;background:radial-gradient(34vw 72vh at 50% 40%,rgba(77,132,255,.13),transparent 70%)}
  body.perf #wave{opacity:.66}
  body.calm #wave{opacity:.5}
  .keys{position:absolute;left:50%;bottom:-46px;transform:translateX(-50%) perspective(1150px) rotateX(51deg);
    transform-origin:bottom center;display:flex;gap:4px;opacity:.4;transition:opacity .6s}
  body.tab .keys{opacity:.14}
  .key{width:50px;height:278px;border-radius:0 0 8px 8px;background:linear-gradient(180deg,#e9edf6,#aab3c6);position:relative;box-shadow:inset 0 -12px 20px rgba(0,0,0,.25)}
  .key.g{background:linear-gradient(180deg,#c9fff0,#37e28b);box-shadow:0 0 30px rgba(55,226,139,.8)}
  .key.v{background:linear-gradient(180deg,#e5dcff,#a273ff);box-shadow:0 0 30px rgba(162,115,255,.8)}
  .key.b{background:linear-gradient(180deg,#d5e7ff,#4d84ff);box-shadow:0 0 30px rgba(77,132,255,.8)}
  .bk{position:absolute;top:0;right:-14px;width:28px;height:176px;border-radius:0 0 5px 5px;background:linear-gradient(180deg,#181c26,#05070c);z-index:3;box-shadow:0 6px 8px rgba(0,0,0,.5)}
  .key.nb .bk{display:none}
  .note{position:absolute;bottom:3%;color:rgba(255,255,255,.4);text-shadow:0 0 6px rgba(55,226,139,.35);will-change:transform,opacity;pointer-events:none}
  @keyframes rise{0%{transform:translateY(20px) rotate(0);opacity:0}12%{opacity:.9}85%{opacity:.6}100%{transform:translateY(-48vh) rotate(16deg);opacity:0}}

  /* ---- home splash ---- */
  .home{position:relative;z-index:2;min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:40px 20px}
  .shell{position:relative;z-index:2;width:min(1160px,94vw);margin:0 auto}
  .mark{width:64px;height:64px;border-radius:50%;background:linear-gradient(135deg,#37e28b,#1f9d63);display:grid;place-items:center;margin:0 auto 12px;color:#03170c;
    box-shadow:0 0 0 10px rgba(55,226,139,.12),0 0 60px rgba(55,226,139,.5);animation:hoverfloat 5s ease-in-out infinite}
  @keyframes hoverfloat{50%{transform:translateY(-8px)}}
  .mark svg{width:29px;height:29px}
  h1.big{font-size:clamp(40px,6.4vw,72px);font-weight:800;margin:6px 0 0;letter-spacing:-.045em;background:linear-gradient(180deg,#fff,#a9c8e8);-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
  .kicker{margin:14px 0 4px;letter-spacing:.42em;font-size:12px;font-weight:700;color:rgba(235,240,255,.7);text-transform:uppercase}
  .stat-line{color:var(--muted);font-size:13.5px;margin-bottom:26px;font-weight:600}.stat-line b{color:var(--green)}
  .glass{position:relative;margin:0 auto;padding:32px 26px 28px;border-radius:28px;width:min(1180px,95vw);
    background:rgba(255,255,255,.09);border:1px solid rgba(255,255,255,.22);
    backdrop-filter:blur(28px) saturate(150%);-webkit-backdrop-filter:blur(28px) saturate(150%);
    box-shadow:0 40px 120px rgba(0,0,0,.5),inset 0 1px 0 rgba(255,255,255,.25);transition:transform .2s cubic-bezier(.2,.7,.2,1)}
  .glass::before{content:"";position:absolute;top:0;left:38px;right:38px;height:1px;background:linear-gradient(90deg,transparent,rgba(255,255,255,.55),transparent)}
  .grid5{display:grid;grid-template-columns:repeat(3,1fr);gap:13px}
  .tile{position:relative;overflow:hidden;padding:25px 16px 22px;border-radius:22px;cursor:pointer;text-align:center;
    background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.14);
    transition:transform .3s cubic-bezier(.2,.8,.2,1),background .3s,border-color .3s,box-shadow .3s;display:block}
  .tile::after{content:"";position:absolute;width:180px;height:180px;border-radius:50%;filter:blur(46px);top:-100px;right:-60px;opacity:0;transition:opacity .35s;background:var(--ac,var(--green))}
  .tile:hover{transform:translateY(-8px) scale(1.03);background:rgba(255,255,255,.12);border-color:color-mix(in srgb,var(--ac,var(--green)) 55%,transparent);box-shadow:0 26px 60px rgba(0,0,0,.5)}
  .tile:hover::after{opacity:.5}
  .tile .ic{width:56px;height:56px;margin:0 auto 15px;display:grid;place-items:center;border-radius:16px;color:#eef2f8;background:rgba(255,255,255,.07);transition:transform .35s cubic-bezier(.2,.8,.2,1),color .3s,background .3s}
  .tile:hover .ic{color:var(--ac);background:color-mix(in srgb,var(--ac) 18%,transparent);transform:translateY(-2px) scale(1.08)}
  .tile .ic svg{width:30px;height:30px;transition:filter .3s}
  .tile:hover .ic svg{filter:drop-shadow(0 0 10px color-mix(in srgb,var(--ac) 90%,transparent))}
  .tile b{display:block;font-size:15px;font-weight:700;color:var(--text)}
  .tile small{display:block;color:var(--muted);font-size:11.5px;margin-top:3px;opacity:.6;transition:.3s}
  .tile:hover small{opacity:1;color:#dbe4f2}
  .tile .go{position:absolute;top:13px;right:14px;color:var(--ac);opacity:0;transform:translateX(-4px);transition:.3s;font-weight:800}
  .tile:hover .go{opacity:1;transform:none}
  .t1{--ac:#37e28b}.t2{--ac:#4d84ff}.t3{--ac:#ff5c9d}.t4{--ac:#ffc24b}.t5{--ac:#a273ff}
  .eq rect{transform-origin:bottom;animation:bar 1.1s ease-in-out infinite;animation-play-state:paused}
  .tile:hover .eq rect{animation-play-state:running}
  .eq rect:nth-child(2){animation-delay:.18s}.eq rect:nth-child(3){animation-delay:.36s}.eq rect:nth-child(4){animation-delay:.1s}
  @keyframes bar{0%,100%{transform:scaleY(.4)}50%{transform:scaleY(1)}}
  .social{margin-top:32px;display:flex;justify-content:center;gap:22px}
  .social a{width:44px;height:44px;display:grid;place-items:center;border-radius:50%;color:#cdd4de;border:1px solid rgba(255,255,255,.2);background:rgba(255,255,255,.06);backdrop-filter:blur(10px);transition:transform .25s cubic-bezier(.2,.8,.2,1),color .25s,box-shadow .25s,background .25s}
  .social a:hover{transform:translateY(-4px) scale(1.12);color:#fff;background:var(--green-soft);box-shadow:0 10px 26px rgba(55,226,139,.4);border-color:transparent}
  .social a svg{width:19px;height:19px}

  /* ---- floating pill nav (Vision) ---- */
  .bar{position:sticky;top:14px;z-index:6;display:flex;align-items:center;gap:14px;
    width:min(1160px,94vw);margin:14px auto 0;padding:9px 14px;border-radius:999px;
    background:rgba(14,16,28,.92);border:1px solid rgba(255,255,255,.2);
    box-shadow:0 20px 60px rgba(0,0,0,.45),inset 0 1px 0 rgba(255,255,255,.2)}
  .backhome{display:inline-flex;align-items:center;gap:9px;font-weight:700;font-size:14px;cursor:pointer;padding:7px 12px;border-radius:999px;transition:.2s}
  .backhome:hover{background:rgba(255,255,255,.08)}
  .backhome .dot{width:24px;height:24px;border-radius:50%;background:linear-gradient(135deg,#37e28b,#1f9d63);display:grid;place-items:center;box-shadow:0 0 18px rgba(55,226,139,.45)}
  .backhome .dot svg{width:13px;height:13px}
  .pills{display:flex;gap:4px;flex-wrap:wrap;margin-left:auto}
  .pills a{font-size:12.5px;font-weight:600;color:var(--muted);padding:8px 15px;border-radius:999px;transition:.2s}
  .pills a:hover{background:rgba(255,255,255,.09);color:var(--text)}
  .pills a.on{background:rgba(255,255,255,.92);color:#10122b;box-shadow:0 6px 18px rgba(0,0,0,.35)}
  .page{padding:30px clamp(16px,4vw,40px) 90px}
  .eyebrow{font-size:11px;letter-spacing:.2em;text-transform:uppercase;color:var(--blue);font-weight:700;margin:0 0 6px}
  .h2{font-size:clamp(26px,3.4vw,38px);font-weight:800;letter-spacing:-.035em;margin:0}
  .sub{color:var(--muted);font-size:14px;margin-top:5px}
  .topline{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;margin-bottom:8px}
  .top-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}

  /* ---- glass panels ---- */
  .panel{position:relative;overflow:hidden;background:var(--panel);border:1px solid var(--line);border-radius:24px;padding:22px;
    backdrop-filter:blur(24px) saturate(150%);-webkit-backdrop-filter:blur(24px) saturate(150%);
    box-shadow:0 24px 70px rgba(0,0,0,.35),inset 0 1px 0 rgba(255,255,255,.22);
    transition:transform .3s cubic-bezier(.2,.8,.2,1),background .3s}
  .panel::before{content:"";position:absolute;top:0;left:28px;right:28px;height:1px;background:linear-gradient(90deg,transparent,rgba(255,255,255,.5),transparent)}
  .panel:hover{transform:translateY(-3px);background:var(--panel2)}
  .panel h3{margin:0 0 14px;font-size:14.5px;font-weight:700}
  .row{display:grid;gap:16px}
  .r-4{grid-template-columns:repeat(4,1fr)}.r-3{grid-template-columns:repeat(3,1fr)}.r-2{grid-template-columns:1.5fr 1fr}
  @media(max-width:960px){.r-4,.r-3,.r-2,.grid5{grid-template-columns:1fr 1fr}}
  @media(max-width:560px){.r-4,.r-3,.r-2,.grid5{grid-template-columns:1fr}}
  .mt{margin-top:16px}

  .pill{display:inline-flex;align-items:center;gap:8px;padding:8px 15px;border-radius:999px;font-size:12px;font-weight:700}
  .pill.ready{background:rgba(55,226,139,.15);color:var(--green);border:1px solid rgba(55,226,139,.3)}
  .pill.ready .d{width:7px;height:7px;border-radius:50%;background:var(--green);box-shadow:0 0 10px var(--green);animation:pulse 2s infinite}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
  .btn{display:inline-flex;align-items:center;gap:8px;padding:10px 17px;border-radius:999px;font:600 13px var(--font);cursor:pointer;
    border:1px solid var(--line);background:rgba(255,255,255,.08);color:var(--text);backdrop-filter:blur(10px);transition:.2s}
  .btn:hover{background:rgba(255,255,255,.16);transform:translateY(-1px)}
  .btn.primary{background:rgba(55,226,139,.92);color:#03170c;border-color:transparent;box-shadow:0 10px 30px rgba(55,226,139,.3)}
  .btn.primary:hover{transform:translateY(-2px);box-shadow:0 14px 36px rgba(55,226,139,.45);background:var(--green)}
  .btn svg{width:15px;height:15px}
  form.inline{display:inline-flex;margin:0}

  .kpi{position:relative;overflow:hidden;background:var(--panel);border:1px solid var(--line);border-radius:22px;padding:19px;
    backdrop-filter:blur(20px) saturate(150%);-webkit-backdrop-filter:blur(20px) saturate(150%);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.2);transition:.3s cubic-bezier(.2,.8,.2,1)}
  .kpi:hover{transform:translateY(-4px);background:var(--panel2);border-color:color-mix(in srgb,var(--kc,var(--green)) 55%,rgba(255,255,255,.2));box-shadow:0 18px 44px rgba(0,0,0,.4)}
  .kpi::after{content:"";position:absolute;width:150px;height:150px;border-radius:50%;filter:blur(50px);top:-80px;right:-50px;opacity:.3;background:var(--kc,var(--green))}
  .kpi .lab{color:var(--muted);font-size:11.5px;font-weight:700;text-transform:uppercase;letter-spacing:.1em}
  .kpi .val{font-size:30px;font-weight:800;letter-spacing:-.04em;margin-top:8px;text-shadow:0 2px 20px rgba(77,132,255,.25)}
  .kpi .d{font-size:12px;font-weight:600;color:var(--kc,var(--green));margin-top:3px}
  .kc-g{--kc:#37e28b}.kc-b{--kc:#4d84ff}.kc-t{--kc:#2fe6d6}.kc-a{--kc:#ffc24b}
  .hero-num{font-size:clamp(46px,7vw,84px);font-weight:800;letter-spacing:-.045em;line-height:1;background:linear-gradient(180deg,#fff,#a9c8e8);-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
  .chartbox{position:relative;height:240px;margin-top:14px;width:100%}

  /* piano-key hour chart */
  .pk-wrap{display:flex;align-items:flex-end;gap:10px;height:220px;padding-top:10px}
  .pk{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%}
  .pk .col{width:100%;max-width:52px;border-radius:9px 9px 6px 6px;background:linear-gradient(180deg,rgba(255,255,255,.55),rgba(255,255,255,.16));transition:transform .3s,box-shadow .3s;box-shadow:inset 0 1px 0 rgba(255,255,255,.5)}
  .pk.best .col{background:linear-gradient(180deg,#c9fff0,#37e28b);box-shadow:0 0 26px rgba(55,226,139,.65)}
  .pk:hover .col{transform:translateY(-5px);box-shadow:0 0 26px rgba(77,132,255,.55)}
  .pk .v{font-size:12px;font-weight:700;margin-bottom:6px;color:#eef2f8}
  .pk .h{font-size:11px;color:var(--muted);margin-top:8px;font-weight:600}

  .lead{display:grid;grid-template-columns:34px 1fr auto;gap:14px;align-items:center;padding:12px 0;border-bottom:1px solid rgba(255,255,255,.1)}
  .lead:last-child{border-bottom:0}
  .lead .rk{font-weight:800;font-size:16px;text-align:center;background:linear-gradient(180deg,#fff,#a9d8f5);-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
  .lead .nm b{display:block;font-size:14px;font-weight:600}.lead .nm small{color:var(--faint);font-size:11.5px;font-family:ui-monospace,Menlo,monospace}
  .lead .nu{text-align:right}.lead .nu b{display:block;font-weight:700}.lead .nu small{color:var(--green);font-size:11.5px}

  .set{display:flex;align-items:center;gap:14px;padding:13px 14px;border-radius:16px;border:1px solid rgba(255,255,255,.12);background:rgba(255,255,255,.05);margin-bottom:9px;transition:.2s}
  .set:hover{transform:translateX(4px);border-color:rgba(55,226,139,.45);background:rgba(55,226,139,.07)}
  .set .np{width:34px;height:34px;border-radius:50%;display:grid;place-items:center;background:rgba(77,132,255,.14);color:var(--blue);flex:none}
  .set .np svg{width:16px;height:16px}
  .set .mid{flex:1}.set .mid b{font-size:14px;font-weight:600}.set .mid small{display:block;color:var(--faint);font-size:11.5px;font-family:ui-monospace,Menlo,monospace}
  .set .time{color:var(--muted);font-size:12.5px;font-weight:600}
  .badge{font-size:10.5px;font-weight:700;padding:4px 11px;border-radius:999px;margin-left:12px}
  .badge.up{background:rgba(55,226,139,.15);color:var(--green)}.badge.sch{background:rgba(77,132,255,.15);color:var(--blue)}

  /* TikTok podium */
  .podium{display:grid;grid-template-columns:1fr 1.15fr 1fr;gap:16px;align-items:end;margin-bottom:8px}
  @media(max-width:880px){.podium{grid-template-columns:1fr}}
  .pod{position:relative;overflow:hidden;border-radius:22px;padding:22px 16px;text-align:center;border:1px solid var(--line);background:var(--panel);
    backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);box-shadow:inset 0 1px 0 rgba(255,255,255,.2);transition:.3s cubic-bezier(.2,.8,.2,1)}
  .pod::after{content:"";position:absolute;inset:0;opacity:.1;background:var(--pc);pointer-events:none}
  .pod .medal{font-size:26px}.pod .w{font-size:18px;font-weight:800;margin:8px 0 2px;position:relative}
  .pod .c{font-size:11px;color:var(--faint);font-family:ui-monospace,Menlo,monospace;position:relative}
  .pod .met{margin-top:10px;font-size:13px;position:relative}.pod .met b{color:#fff}
  .pod.gold{--pc:#ffc24b;transform:translateY(-10px);border-color:rgba(255,194,75,.45)}
  .pod.silver{--pc:#c8ccd2}.pod.bronze{--pc:#e08a4b}
  .pod:hover{transform:translateY(-14px);background:var(--panel2);box-shadow:0 24px 54px rgba(0,0,0,.45)}
  .pod.gold:hover{transform:translateY(-20px)}
  .day-block{margin-top:24px}.day-block h4{margin:0 0 12px;font-size:11.5px;color:var(--muted);font-weight:700;text-transform:uppercase;letter-spacing:.16em}
  .day-block h4 b{color:var(--blue)}

  /* tracker library */
  .lib{display:grid;grid-template-columns:repeat(7,1fr);gap:13px}
  @media(max-width:1100px){.lib{grid-template-columns:repeat(4,1fr)}}
  @media(max-width:640px){.lib{grid-template-columns:repeat(2,1fr)}}
  .alb{border-radius:18px;overflow:hidden;border:1px solid var(--line);background:var(--panel);backdrop-filter:blur(14px);transition:.3s cubic-bezier(.2,.8,.2,1);cursor:pointer;display:block}
  .alb:hover{transform:translateY(-6px) scale(1.02);box-shadow:0 20px 46px rgba(0,0,0,.5);border-color:rgba(77,132,255,.5)}
  .alb .cover{height:104px;background:#0a1330 center/cover no-repeat;position:relative}
  .alb .play{position:absolute;top:8px;right:8px;width:22px;height:22px;border-radius:50%;background:rgba(0,0,0,.45);display:grid;place-items:center;opacity:0;transition:.25s}
  .alb:hover .play{opacity:1}.alb .play svg{width:11px;height:11px;color:#fff}
  .alb .meta{padding:10px 12px}.alb .meta b{font-size:12.5px;display:block;font-weight:600}.alb .meta small{color:var(--faint);font-size:10.5px;font-family:ui-monospace,Menlo,monospace}
  .dlbtn{display:inline-flex;align-items:center;gap:8px;padding:10px 17px;border-radius:999px;font-weight:700;font-size:13px;cursor:pointer;color:#03170c;background:rgba(55,226,139,.92);box-shadow:0 10px 26px rgba(55,226,139,.3);transition:.2s}
  .dlbtn:hover{transform:translateY(-2px);box-shadow:0 14px 34px rgba(55,226,139,.45)}.dlbtn svg{width:15px;height:15px}

  /* experiment octave */
  .octave{display:flex;gap:5px;justify-content:center;margin:10px 0 22px;flex-wrap:wrap}
  .wkey{width:58px;height:150px;border-radius:0 0 12px 12px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.14);position:relative;display:flex;align-items:flex-end;justify-content:center;padding-bottom:12px;transition:.3s;backdrop-filter:blur(8px)}
  .wkey .n{font-size:12px;font-weight:700;color:var(--faint)}
  .wkey.done{background:rgba(55,226,139,.14);border-color:rgba(55,226,139,.3)}.wkey.done .n{color:#8ef0ab}
  .wkey.live{background:linear-gradient(180deg,#c9fff0,#37e28b);box-shadow:0 0 30px rgba(55,226,139,.6);animation:hoverfloat 4s infinite}.wkey.live .n{color:#03170c}
  .wkey:hover{transform:translateY(-6px)}
  .phase{border:1px solid var(--line);border-radius:18px;background:var(--panel);backdrop-filter:blur(18px);margin-bottom:10px;overflow:hidden;box-shadow:inset 0 1px 0 rgba(255,255,255,.18)}
  .phase summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:14px;padding:16px}
  .phase summary::-webkit-details-marker{display:none}
  .phase .wk{font-size:11px;font-weight:700;color:var(--green);width:64px;flex:none}
  .phase .pt b{display:block;font-size:15px;font-weight:700}.phase .pt small{color:var(--muted);font-size:12.5px}
  .phase .st{margin-left:auto;font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;padding:4px 11px;border-radius:999px}
  .st.live{background:rgba(55,226,139,.16);color:var(--green)}.st.done{background:rgba(255,255,255,.08);color:var(--faint)}.st.next{background:rgba(77,132,255,.14);color:var(--blue)}
  .phase .body{padding:0 16px 18px 78px;color:var(--muted);font-size:13px;line-height:1.6}
  .phase .body .l{color:var(--faint);text-transform:uppercase;font-size:10px;letter-spacing:.12em;font-weight:700;display:block;margin:10px 0 3px}
  .tag{display:inline-block;font-size:11px;font-weight:600;color:var(--green);background:var(--green-soft);padding:4px 11px;border-radius:999px;margin:6px 6px 0 0}
  .prog{height:8px;border-radius:999px;background:rgba(255,255,255,.1);overflow:hidden;margin:6px 0 4px}
  .prog i{display:block;height:100%;background:linear-gradient(90deg,#37e28b,#4d84ff);border-radius:999px;box-shadow:0 0 14px rgba(55,226,139,.45)}

  .chip{position:relative;overflow:hidden;background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:15px 17px;backdrop-filter:blur(16px);box-shadow:inset 0 1px 0 rgba(255,255,255,.18);transition:.25s}
  .chip:hover{transform:translateY(-3px);background:var(--panel2)}
  .chip .l{color:var(--muted);font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.1em}.chip .v{font-size:23px;font-weight:800;margin-top:7px;letter-spacing:-.03em}
  .log{background:rgba(0,0,0,.32);border:1px solid rgba(255,255,255,.1);border-radius:14px;padding:14px 16px;font:500 12px ui-monospace,Menlo,monospace;color:rgba(220,230,225,.6);margin-top:0;max-height:210px;overflow:auto}
  .log div{padding:2px 0}.log .t{color:rgba(255,255,255,.3)}
  .upzone{border:1.5px dashed rgba(255,255,255,.25);border-radius:16px;padding:18px;text-align:center;background:linear-gradient(180deg,rgba(55,226,139,.06),transparent)}
  .now-card{border:1px solid rgba(55,226,139,.35);background:linear-gradient(180deg,rgba(55,226,139,.1),transparent);border-radius:18px;padding:18px;margin-bottom:16px;display:flex;align-items:center;gap:16px;box-shadow:inset 0 1px 0 rgba(255,255,255,.15)}
  .now-card .big-np{width:52px;height:52px;border-radius:50%;background:linear-gradient(135deg,#37e28b,#1f9d63);color:#03170c;display:grid;place-items:center;flex:none;box-shadow:0 0 26px rgba(55,226,139,.45);animation:hoverfloat 4.5s infinite}
  .now-card .big-np svg{width:24px;height:24px}
  .chipset{display:flex;flex-wrap:nowrap;gap:8px;margin-bottom:16px;overflow-x:auto;padding-bottom:6px;-webkit-overflow-scrolling:touch}
  .chipset::-webkit-scrollbar{height:6px}.chipset::-webkit-scrollbar-thumb{background:rgba(255,255,255,.15);border-radius:8px}
  .fchip{flex:none;white-space:nowrap;font-size:12px;font-weight:600;color:var(--muted);background:rgba(255,255,255,.07);border:1px solid var(--line);padding:7px 14px;border-radius:999px}
  .fchip.active{background:rgba(255,255,255,.92);color:#10122b;border-color:transparent}

  /* data-science split */
  .ds-scroll{max-height:calc(100vh - 430px);min-height:240px;overflow:auto;border:1px solid rgba(255,255,255,.14);border-radius:16px;
    transform:translateZ(0);contain:paint;-webkit-overflow-scrolling:touch}
  /* Isolate each card's paint so scrolling one region can't invalidate the rest.
     All of these already clip with overflow:hidden, so containment is free. */
  .panel,.kpi,.chip,.pod,.alb,.tile{contain:layout paint}
  .ds-split{display:grid;grid-template-columns:346px 1fr;gap:18px}
  @media(max-width:900px){.ds-split{grid-template-columns:1fr}}
  .ds-list{max-height:calc(100vh - 430px);min-height:240px;overflow:auto;padding-right:6px}
  .ds-list::-webkit-scrollbar{width:8px}.ds-list::-webkit-scrollbar-thumb{background:rgba(255,255,255,.15);border-radius:8px}
  .arow{display:flex;align-items:center;gap:13px;padding:9px 10px;border-radius:14px;cursor:pointer;transition:.16s}
  .arow:hover{background:rgba(255,255,255,.08)}
  .arow.sel{background:rgba(255,255,255,.1)}
  .arow .acov{width:52px;height:52px;border-radius:10px;flex:none;background:#0a1330 center/cover no-repeat;box-shadow:0 4px 12px rgba(0,0,0,.4)}
  .arow .acov.all{background:linear-gradient(135deg,#37e28b,#0d6e5a);display:grid;place-items:center}
  .arow .acov.all svg{width:24px;height:24px}
  .arow .acov.empty{background:rgba(255,255,255,.06)}
  .arow .atx{min-width:0;flex:1}
  .arow .att{font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;align-items:center;gap:6px}
  .arow.sel .att{color:var(--green)}
  .arow .ast{font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
  .arow.future{opacity:.5}.arow.future .ast{color:var(--faint)}
  .apin{width:12px;height:12px;color:var(--green);flex:none;opacity:0}
  .arow.sel .apin{opacity:1}
  .acount{margin-left:auto;font-size:11px;font-weight:700;color:var(--muted);background:rgba(255,255,255,.08);padding:3px 9px;border-radius:999px;flex:none}
  .arow.sel .acount{background:var(--green-soft);color:var(--green)}
  .ds-scroll table{margin:0;width:100%;border-collapse:collapse;font-size:13px}
  .ds-scroll th{position:sticky;top:0;z-index:2;background:#0c1633;text-align:left;color:var(--faint);font-size:10px;text-transform:uppercase;letter-spacing:.1em;font-weight:700;padding:12px;border-bottom:1px solid rgba(255,255,255,.14)}
  .ds-scroll td{padding:11px 12px;border-top:1px solid rgba(255,255,255,.08);white-space:nowrap}
  .ds-scroll tbody tr:hover{background:rgba(255,255,255,.05)}
  .ds-scroll .clip{color:var(--muted);font-family:ui-monospace,Menlo,monospace;font-size:12px}.ds-scroll .word{font-weight:600}
  .placeholder{display:grid;place-items:center;min-height:220px;text-align:center;color:var(--muted)}
  .cbadge{position:fixed;left:14px;bottom:12px;z-index:9;color:rgba(255,255,255,.35);font-size:11px;font-weight:600}

  /* calm mode: soften the glass + still the stage */
  body.calm .panel,body.calm .kpi,body.calm .chip,body.calm .glass,body.calm .pod,body.calm .alb,body.calm .phase{backdrop-filter:none;-webkit-backdrop-filter:none}
  body.calm .mark,body.calm .now-card .big-np,body.calm .wkey.live{animation:none}

  /* ---- perf mode (auto on Retina / high-DPI) --------------------------------
     On the built-in MacBook display devicePixelRatio is 2, so every
     backdrop-filter panel costs ~4x the GPU work of a 1x external monitor, and
     any element moving *behind* the glass (the floating notes) forces the whole
     blur pass to re-run each frame. That's the lag. `perf` mode (added by JS
     when devicePixelRatio>=2 or prefers-reduced-motion) trims the blur radius
     so scrolling stays cheap; the JS also stops spawning notes behind the
     glass. The look stays glassy — it's just far lighter to composite. */
  /* Drop backdrop-filter ENTIRELY in perf mode: a blurred panel must re-sample
     everything behind it as you scroll, which is the Retina scroll-lag. We keep
     the glassy look with a slightly more opaque panel fill + lighter shadows, so
     scrolling composites cheaply. Low-DPI external monitors keep the full glass. */
  body.perf .panel,body.perf .kpi,body.perf .chip,body.perf .glass,body.perf .pod,
  body.perf .alb,body.perf .phase,body.perf .wkey,body.perf .btn,body.perf .social a,
  body.perf .octave .wkey{backdrop-filter:none;-webkit-backdrop-filter:none}
  body.perf .panel,body.perf .kpi,body.perf .chip,body.perf .pod,body.perf .alb,body.perf .phase{
    background:rgba(15,26,56,.68);box-shadow:0 12px 30px rgba(0,0,0,.3),inset 0 1px 0 rgba(255,255,255,.13)}
  body.perf .glass{background:rgba(15,26,56,.74);box-shadow:0 20px 50px rgba(0,0,0,.4),inset 0 1px 0 rgba(255,255,255,.16)}
  body.perf .blob{filter:blur(56px);opacity:.28}
  body.perf .panel:hover,body.perf .kpi:hover,body.perf .chip:hover,body.perf .pod:hover,body.perf .alb:hover{transform:none}

  @media (prefers-reduced-motion: reduce){
    .mark,.now-card .big-np,.wkey.live,.pill.ready .d,.eq rect{animation:none!important}
    .note{display:none}
    *{scroll-behavior:auto!important}
  }

  /* ===================== SMOOTH-SCROLL OVERRIDES ============================
     Applied to ALL displays (kept last so they win). Three things made scroll
     jank at ~1s/frame on Retina, and none of them are removed by Calm mode:
       1. backdrop-filter: every glass card re-blurs what's behind it each frame
          while you scroll — the single biggest cost. Removed everywhere.
       2. Huge soft box-shadows (blur radius 70–120px) that re-rasterize as cards
          scroll into view. Reduced to a small, cheap shadow.
       3. An always-on 50px blur glow on every KPI (.kpi::after) — swapped for a
          cheap radial-gradient that needs no filter pass.
     Cards still read as glass via translucency + a thin top highlight + border,
     so the Vision look is preserved; it just composites at 60fps now. */
  .panel,.kpi,.chip,.glass,.pod,.alb,.phase,.wkey,.octave .wkey,
  .btn,.social a,.now-card,.upzone,.fchip,.set,.arow{
    backdrop-filter:none!important;-webkit-backdrop-filter:none!important}
  .panel,.kpi,.chip,.pod,.alb,.phase{background:rgba(14,24,52,.74)!important}
  .glass{background:rgba(14,24,52,.82)!important}
  .panel,.kpi,.chip,.pod,.alb,.glass,.tile,.now-card,.set{
    box-shadow:0 6px 18px rgba(0,0,0,.26),inset 0 1px 0 rgba(255,255,255,.1)!important}
  .panel:hover,.kpi:hover,.chip:hover,.pod:hover,.alb:hover,.tile:hover{
    box-shadow:0 10px 26px rgba(0,0,0,.34),inset 0 1px 0 rgba(255,255,255,.12)!important}
  /* replace the filter-blur corner glows with a no-cost radial gradient */
  .kpi::after,.tile::after{filter:none!important;
    background:radial-gradient(circle at 75% 12%,var(--kc,var(--ac,#37e28b)),transparent 70%)}
  .blob{filter:blur(60px)!important}

  /* ---- Retina / perf HARD-CUT (built-in display + FPS-flagged slow monitors) --
     backdrop-filter is already gone everywhere, yet the 2x built-in panel still
     stalled because of effects whose cost scales with pixel count (4x at 2x DPI):
       1. the aurora blobs' filter:blur(60px) — a giant blurred raster buffer;
       2. the tiled grain overlay;
       3. TRANSLUCENT cards — a semi-transparent panel can't composite as a flat
          tile, so the GPU re-blends it against the background on every scroll
          frame. Making the scrolling cards opaque removes that per-frame blend,
          which is the biggest remaining Retina scroll cost;
       4. always-on filter/text-shadow glows + idle animations that keep the
          compositor busy (and delay input) even when nothing is happening.
     All scoped to body.perf, so low-DPI external monitors keep the full glass. */
  body.perf .blob{filter:none!important;opacity:.2}
  body.perf .grain{display:none!important}
  body.perf .panel,body.perf .kpi,body.perf .chip,body.perf .pod,body.perf .alb,
  body.perf .phase,body.perf .now-card,body.perf .set,body.perf .arow,body.perf .pill{
    background:#0c1633!important;box-shadow:0 4px 14px rgba(0,0,0,.28)!important}
  body.perf .glass{background:#0a1330!important;box-shadow:0 8px 22px rgba(0,0,0,.32)!important}
  body.perf .kpi::after,body.perf .tile::after{display:none!important}
  body.perf .mark,body.perf .now-card .big-np,body.perf .wkey.live,body.perf .pill.ready .d,
  body.perf .eq rect,body.perf .chiplet.live,body.perf .runprog .fill.indet{animation:none!important}
  body.perf .note{display:none!important}
  body.perf *{text-shadow:none!important}

  /* ===================== NEW DESIGN LANGUAGE (cohesion layer) ================
     Applied last so it wins. Brings the tabs in line with the new-design mockup:
     Figtree on all display text + numbers, cyan eyebrows, a finer film-grain,
     and blue-tinted glass. Everything else (layout, perf, live JS) is untouched. */
  h1.big,.h2,.hero-num,.big,.mcard h3,.panel h3,.pod .w,.stat .n,.mood-card .word{
    font-family:var(--f-display);letter-spacing:-.03em}
  .kpi .val,.chip .v,.hero-num,.stat .n,.pod .met b,.lead .nu b,.acount,
  .quota .qv,.mood-card .bignum,.mood-card .avg{font-family:var(--f-display);font-variant-numeric:tabular-nums}
  .eyebrow{color:var(--cyan)}
  .grain{opacity:.05;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.9' numOctaves='2'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E");background-size:auto}
  ::selection{background:rgba(77,132,255,.4);color:#fff}
</style>"""

BG_MARKUP = """<div class="stage">
  <div class="wash"></div>
  <div class="blob g"></div><div class="blob v"></div><div class="blob b"></div>
  <div class="keys" id="keys"></div>
  <div class="grain"></div>
</div>"""

BG_SCRIPT = r"""<script>
(function(){
  // Perf mode (auto): on the built-in Retina panel devicePixelRatio is 2, so the
  // backdrop-filter glass costs ~4x an external 1x monitor and any element moving
  // behind it re-runs the blur every frame. Detecting hi-DPI / reduced-motion lets
  // us trim the blur AND skip the floating-note spawner (the main cause of the
  // MacBook-screen lag) while low-DPI monitors keep the full effect.
  var reduceMotion=false;
  try{reduceMotion=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;}catch(e){}
  // Perf mode auto-enables on hi-DPI/Retina and reduced-motion. It is ALSO
  // remembered in localStorage: once a machine is known to be slow (see the FPS
  // watchdog below) every reload paints straight into the fast path with no
  // first-scroll jank -- so reloads keep getting cheaper, not slower.
  var perfStored=false;try{perfStored=localStorage.getItem('ps-perf')==='1';}catch(e){}
  var perfOn=perfStored||(window.devicePixelRatio||1)>=2||reduceMotion;
  function setPerf(){if(document.body.classList.contains('perf'))return;perfOn=true;document.body.classList.add('perf');try{localStorage.setItem('ps-perf','1');}catch(e){}}
  if(perfOn)document.body.classList.add('perf');
  // FPS watchdog: on a low-DPI (1x) external monitor perf stays off, but the
  // backdrop-filter glass can still stutter on scroll. Sample ~1s of frames
  // after load; if the effective frame rate is poor, switch to perf mode and
  // remember it. Only runs when perf isn't already on, and a hidden tab simply
  // never completes the sample (no false positives).
  if(!perfOn){try{var _frames=0,_start=0;var _tick=function(now){if(!_start)_start=now;_frames++;if(now-_start<1000){requestAnimationFrame(_tick);return;}if(_frames*1000/(now-_start)<45)setPerf();};requestAnimationFrame(_tick);}catch(e){}}

  // Calm mode: persisted in localStorage, applied ASAP so animations never start.
  var calmOn=false;try{calmOn=localStorage.getItem('ps-calm')==='1';}catch(e){}
  if(calmOn)document.body.classList.add('calm');
  var cb=document.getElementById('calmBtn');
  if(cb){
    if(calmOn)cb.classList.add('on');
    cb.addEventListener('click',function(){
      calmOn=!calmOn;
      document.body.classList.toggle('calm',calmOn);
      cb.classList.toggle('on',calmOn);
      try{localStorage.setItem('ps-calm',calmOn?'1':'0');}catch(e){}
    });
  }
  var keys=document.getElementById('keys');if(keys){var NK=30,cols=['g','v','b'],lit={},n=4+Math.floor(Math.random()*3);
    while(Object.keys(lit).length<n){lit[Math.floor(Math.random()*NK)]=cols[Math.floor(Math.random()*3)];}
    for(var i=0;i<NK;i++){var nb=(i%7===2||i%7===6);var k=document.createElement('div');k.className='key'+(nb?' nb':'')+(lit[i]?(' '+lit[i]):'');if(!nb){var b=document.createElement('div');b.className='bk';k.appendChild(b);}keys.appendChild(k);}}
  var stage=document.querySelector('.stage');var gl=['♪','♫','♩','♬'];var live=0;
  // Skip the floating-note animation entirely in perf/calm mode: a note moving
  // behind the glass forces every backdrop-filter panel to re-blur each frame,
  // which is what makes the Retina MacBook screen lag. Low-DPI monitors keep it.
  if(!perfOn)
  setInterval(function(){if(document.hidden||live>6||!stage||document.body.classList.contains('calm')||document.body.classList.contains('perf'))return;var e=document.createElement('div');e.className='note';e.textContent=gl[Math.random()*4|0];
    e.style.left=(5+Math.random()*88)+'%';e.style.fontSize=(16+Math.random()*16)+'px';e.style.animation='rise '+(8+Math.random()*5).toFixed(1)+'s linear forwards';
    stage.appendChild(e);live++;e.addEventListener('animationend',function(){e.remove();live--;});},1500);
  var glass=document.getElementById('glass');
  if(glass&&!perfOn){window.addEventListener('mousemove',function(ev){if(document.body.classList.contains('calm')||document.body.classList.contains('perf'))return;var x=ev.clientX/innerWidth-.5,y=ev.clientY/innerHeight-.5;
    glass.style.transform='rotateX('+(-y*4).toFixed(2)+'deg) rotateY('+(x*5).toFixed(2)+'deg)';});}
})();
</script>"""

# Additive style layer for the live-update UI (progress, logs, modal, toast,
# quota meter, calm mode, sparklines, skeletons, mobile). Kept separate from
# STYLE_V6 so the base theme stays untouched.
STYLE_LIVE = r"""<style>
  /* run progress */
  .runprog{display:none;margin:0 0 14px}
  .runprog.on{display:block}
  .runprog .track{height:10px;border-radius:999px;background:rgba(255,255,255,.08);overflow:hidden}
  .runprog .fill{height:100%;width:0%;border-radius:999px;background:linear-gradient(90deg,#37e28b,#4d84ff);box-shadow:0 0 16px rgba(55,226,139,.5);transition:width .6s cubic-bezier(.2,.7,.2,1)}
  .runprog .fill.indet{width:38%;transition:none;animation:indet 1.5s ease-in-out infinite}
  @keyframes indet{0%{margin-left:-38%}100%{margin-left:100%}}
  .runprog .lbl{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:8px;font-size:12.5px;color:var(--muted);font-weight:600;min-height:22px}
  .btn.stop{background:rgba(255,93,120,.12);color:#ff9dae;border-color:rgba(255,93,120,.35);padding:6px 13px}
  .btn.stop:hover{background:rgba(255,93,120,.22)}

  /* quota meter */
  .quota{margin-top:14px}
  .quota .qrow{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:6px}
  .quota .ql{color:var(--text);font-size:13px;font-weight:700;opacity:.85}
  .quota .qv{font-size:12.5px;font-weight:800;color:var(--green)}
  .quota .qv.warn{color:#ffc24b}
  .quota .qv.hot{color:#ff5c9d}
  .quota .track{height:7px;border-radius:999px;background:rgba(255,255,255,.08);overflow:hidden}
  .quota .fill{height:100%;width:0%;border-radius:999px;background:linear-gradient(90deg,#37e28b,#ffc24b);transition:width .5s}
  .quota .fill.hot{background:#ff5c9d}

  /* log feed */
  .logwrap{margin-top:14px}
  .logbar{display:flex;align-items:center;gap:10px;margin-bottom:6px}
  .logbar .ll{color:var(--muted);font-size:12px;font-weight:700}
  .lastrun{margin-left:auto;color:var(--faint);font-size:11px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .logbar button{flex:none;background:none;border:1px solid var(--line);color:var(--muted);border-radius:8px;font:700 12px var(--font);padding:3px 9px;cursor:pointer}
  .logbar button:hover{color:var(--text);background:rgba(255,255,255,.06)}
  .log .ln{padding:2px 0;color:#96a09b;white-space:pre-wrap;word-break:break-word}
  .log .ln .t{color:var(--faint);margin-right:8px}
  .log .ln.ok{color:#7ef0a4}
  .log .ln.err{color:#ff8a9c}
  .log .ln.clip{color:#8fc2ff}
  .log details.rg{margin:4px 0;border-left:2px solid rgba(255,255,255,.1);padding-left:8px}
  .log details.rg[open]{border-left-color:rgba(30,215,96,.45)}
  .log details.rg summary{cursor:pointer;list-style:none;color:#cfd6e0;font-weight:700;padding:2px 0}
  .log details.rg summary::-webkit-details-marker{display:none}
  .log details.rg summary::before{content:"▸ ";color:var(--faint)}
  .log details.rg[open] summary::before{content:"▾ "}
  .chiplet{display:inline-block;margin-left:8px;font-size:10.5px;font-weight:800;padding:1px 8px;border-radius:999px;background:rgba(55,226,139,.15);color:#8ef0ab}
  .chiplet.live{background:rgba(77,132,255,.16);color:#a8ddff;animation:pulse 2s infinite}
  .log.full{position:fixed;inset:20px;z-index:990;max-height:none;background:rgba(5,8,7,.97);font-size:13px;padding:20px 22px;box-shadow:0 30px 90px rgba(0,0,0,.7)}

  /* toast */
  .toast{position:fixed;right:18px;bottom:18px;z-index:1000;max-width:min(420px,86vw);background:rgba(12,24,17,.88);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border:1px solid rgba(55,226,139,.5);color:var(--text);padding:13px 17px;border-radius:16px;box-shadow:0 18px 50px rgba(0,0,0,.55),inset 0 1px 0 rgba(255,255,255,.2);font-size:13.5px;font-weight:600;opacity:0;transform:translateY(10px);transition:.35s;pointer-events:none}
  .toast.on{opacity:1;transform:none}
  .toast.err{border-color:rgba(255,92,157,.6);background:rgba(26,12,16,.88)}

  /* confirm modal */
  .modal-back{position:fixed;inset:0;z-index:995;background:rgba(3,5,8,.68);backdrop-filter:blur(5px);-webkit-backdrop-filter:blur(5px);display:none;place-items:center;padding:20px}
  .modal-back.on{display:grid}
  .modal{width:min(460px,94vw);border-radius:22px;background:rgba(20,22,38,.92);backdrop-filter:blur(28px) saturate(150%);-webkit-backdrop-filter:blur(28px) saturate(150%);border:1px solid rgba(255,255,255,.22);padding:24px;box-shadow:0 30px 90px rgba(0,0,0,.65),inset 0 1px 0 rgba(255,255,255,.25)}
  .modal h3{margin:0 0 10px;font-size:17px;font-weight:800}
  .modal .sub{font-size:13.5px;line-height:1.55}
  .modal .sub b{color:var(--green)}
  .modal-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:20px}

  /* calm mode */
  .calmbtn{display:inline-flex;align-items:center;gap:7px;flex:none;background:none;border:1px solid var(--line);color:var(--muted);border-radius:999px;font:700 12px var(--font);padding:7px 13px;cursor:pointer;transition:.18s}
  .calmbtn:hover{color:var(--text);background:rgba(255,255,255,.06)}
  .calmbtn.on{background:rgba(139,108,255,.16);color:#b8a5ff;border-color:transparent}
  .calmbtn svg{width:13px;height:13px}
  body.calm .note{display:none}
  body.calm .blob{opacity:.16}
  body.calm .mark,body.calm .now-card .big-np,body.calm .wkey.live,body.calm .pill.ready .d,body.calm .chiplet.live{animation:none}
  body.calm .eq rect{animation:none!important}
  body.calm .glass{transform:none!important}
  body.calm .grain{opacity:.02}

  /* skeleton shimmer */
  .skel{position:relative;overflow:hidden;background:rgba(255,255,255,.05);border-radius:6px;height:11px;margin:7px 0}
  .skel::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(255,255,255,.08),transparent);animation:shim 1.2s infinite}
  @keyframes shim{0%{transform:translateX(-100%)}100%{transform:translateX(100%)}}
  body.calm .skel::after{animation:none}
  .alb .cover{background-color:#0a1330;background-image:linear-gradient(110deg,#0a1330 30%,#161a24 50%,#0a1330 70%)}

  /* sparklines */
  .spark{display:block;margin-top:9px;opacity:.95}

  /* mobile */
  @media(max-width:640px){
    .bar{flex-wrap:wrap;gap:8px;padding:10px 12px;border-radius:24px}
    .pills{margin-left:0;flex:1;flex-wrap:nowrap;overflow-x:auto;padding-bottom:2px;-webkit-overflow-scrolling:touch}
    .pills::-webkit-scrollbar{display:none}
    .page{padding:18px 12px 70px}
    .topline{flex-direction:column;align-items:flex-start}
    .top-actions{width:100%;flex-wrap:wrap}
    .hero-num{font-size:clamp(38px,11vw,56px)}
    .kpi .val{font-size:24px}
    .podium{grid-template-columns:1fr}
    .pod.gold{transform:none}
    .pod:hover,.pod.gold:hover{transform:none}
    .log.full{inset:8px}
    .toast{left:12px;right:12px;max-width:none}
  }
</style>"""

# Client-side live updater: polls GET /api/status and patches the DOM in place
# (KPI numbers, run pill, progress bar + Stop, quota meter, colored log feed,
# finish toast + browser notification, Clip+Upload confirm modal). This replaces
# the old full-page 5s auto-reload; _busy_autoreload() remains as the no-JS
# fallback only.
LIVE_SCRIPT = r"""<script>
(function(){
  'use strict';
  var calm=function(){return document.body.classList.contains('calm');};
  var $=function(id){return document.getElementById(id);};
  var fmtInt=function(v){return (v==null?0:v).toLocaleString('en-US');};
  function esc(s){var d=document.createElement('div');d.textContent=s==null?'':String(s);return d.innerHTML;}

  /* ---- count-up ---- */
  function animateNum(el,from,to,ms){
    if(calm()||from===to){el.textContent=fmtInt(to);return;}
    var t0=null;
    function step(ts){if(!t0)t0=ts;var p=Math.min(1,(ts-t0)/ms);p=1-Math.pow(1-p,3);
      el.textContent=fmtInt(Math.round(from+(to-from)*p));
      if(p<1)requestAnimationFrame(step);}
    requestAnimationFrame(step);
  }
  function firstCountUp(){
    if(calm())return;
    document.querySelectorAll('.hero-num,.kpi .val,.chip .v').forEach(function(el){
      var raw=(el.textContent||'').trim();
      if(!/^[\d,]+$/.test(raw))return;
      var v=parseInt(raw.replace(/,/g,''),10);
      if(!isFinite(v)||v<=0)return;
      el._v=v;el._init=true;animateNum(el,Math.floor(v*0.35),v,700);
    });
  }

  /* ---- toast + notification ---- */
  var toastEl=null,toastTimer=null;
  function toast(msg,isErr){
    if(!toastEl){toastEl=document.createElement('div');toastEl.className='toast';document.body.appendChild(toastEl);}
    toastEl.textContent=msg;toastEl.classList.toggle('err',!!isErr);
    requestAnimationFrame(function(){toastEl.classList.add('on');});
    clearTimeout(toastTimer);toastTimer=setTimeout(function(){toastEl.classList.remove('on');},6500);
  }
  function notify(msg){
    try{if('Notification' in window&&Notification.permission==='granted'){new Notification('Piano Shorts',{body:msg});}}catch(e){}
  }

  /* ---- colored, grouped log feed ---- */
  var logEl=$('liveLog');
  function lineClass(m){
    if(/upload failed|error|traceback|quota|upload limit|failed:/i.test(m))return 'err';
    if(/uploaded .* as youtube video|automation complete|stats refreshed|stats auto-refreshed|saved \d|finished run/i.test(m))return 'ok';
    if(/generated clip|generating clips|discovered video|moved processed|scanning for videos/i.test(m))return 'clip';
    return 'dim';
  }
  function pretty(m){
    m=m.replace(/^Uploaded (\S+?)\.mp4 as YouTube video (\S+)\s*$/,function(_,c,id){return '✔ Uploaded '+c+' → '+id.slice(0,5)+'…';});
    m=m.replace(/^Upload failed for (\S+?)\.mp4[:\s]*(.*)$/,function(_,c,rest){rest=rest.trim();return '✘ Upload failed '+c+(rest?' — '+rest.slice(0,60):'');});
    m=m.replace(/^Generated clip .*?(clip_\d+\.mp4)\s*$/,'Generated $1');
    m=m.replace(/^Moved processed source .*?([^\/]+) to .*$/,'Moved $1 → uploaded/');
    return m;
  }
  function lineHtml(l){
    var m=l.slice(8).replace(/^\s+/,'');
    var cls=lineClass(m);  // classify on the raw message, then condense it
    return '<div class="ln '+cls+'"><span class="t">'+esc(l.slice(0,5))+'</span>'+esc(pretty(m))+'</div>';
  }
  function summaryChip(l){
    var m=l.match(/clips_generated=(\d+)[\s\S]*uploads_completed=(\d+)[\s\S]*upload_failures=(\d+)/);
    if(!m)return '';
    return '<span class="chiplet">'+m[1]+' clips · '+m[2]+' uploads · '+m[3]+' fail'+(m[3]==='1'?'':'s')+'</span>';
  }
  function renderLog(lines){
    if(!logEl||!lines)return;
    var html='',groups=[],cur=null,pre=[];
    lines.forEach(function(l){
      if(l.indexOf('Starting YouTube Shorts automation')>-1){cur={lines:[l],done:null};groups.push(cur);return;}
      if(cur){cur.lines.push(l);if(l.indexOf('Finished run:')>-1){cur.done=l;cur=null;}}
      else pre.push(l);
    });
    pre.forEach(function(l){html+=lineHtml(l);});
    groups.forEach(function(g,i){
      var open=(i===groups.length-1)?' open':'';
      var head=g.lines[0]||'';
      var chip=g.done?summaryChip(g.done):'<span class="chiplet live">running</span>';
      html+='<details class="rg"'+open+'><summary><span class="t">'+esc(head.slice(0,8))+'</span>Run'+chip+'</summary>'
        +g.lines.map(lineHtml).join('')+'</details>';
    });
    var nearBottom=!logEl._painted||(logEl.scrollHeight-logEl.scrollTop-logEl.clientHeight<48);
    logEl.innerHTML=html||'<div class="ln dim">No dashboard activity yet.</div>';
    logEl._painted=true;
    if(nearBottom)logEl.scrollTop=logEl.scrollHeight;
  }
  var fullBtn=$('logFullBtn');
  if(fullBtn&&logEl){fullBtn.addEventListener('click',function(){
    var on=logEl.classList.toggle('full');
    fullBtn.textContent=on?'✕ Close':'⛶ Expand';
    logEl.scrollTop=logEl.scrollHeight;});}

  /* ---- live DOM patching ---- */
  function setNum(el,v){
    v=Math.round(Number(v)||0);
    var from=(typeof el._v==='number')?el._v:v;
    if(from===v&&el._init)return;
    el._v=v;el._init=true;
    animateNum(el,from,v,600);
  }
  function patchValues(s){
    document.querySelectorAll('[data-live]').forEach(function(el){
      var k=el.getAttribute('data-live');
      if(k in s)setNum(el,s[k]);
    });
    document.querySelectorAll('[data-live-text]').forEach(function(el){
      var k=el.getAttribute('data-live-text');
      if(k in s&&el.textContent!==String(s[k]))el.textContent=s[k];
    });
  }
  function etaTxt(sec){
    if(sec>=90)return '~'+Math.round(sec/60)+' min left';
    return '~'+Math.max(5,Math.round(sec/5)*5)+' sec left';
  }
  function runLabel(r){
    if(r.stopping)return 'Stopping run…';
    var p=r.phase;
    if(p==='clipping')return 'Clipping… '+(r.clips_made||0)+' clip'+((r.clips_made||0)===1?'':'s')+' generated';
    if(p==='uploading'){
      var total=r.total>0?r.total:'?';
      var cur=Math.min((r.done||0)+1,r.total||((r.done||0)+1));
      var txt='Uploading clip '+cur+' of '+total;
      if(r.eta_seconds>0)txt+=' · '+etaTxt(r.eta_seconds);
      if(r.fails>0)txt+=' · '+r.fails+' failed';
      return txt;
    }
    if(p==='finishing')return 'Finishing up…';
    return 'Starting run…';
  }
  function patchRun(s){
    var r=s.run||{};
    var pill=$('livePill');
    if(pill)pill.textContent=r.running?'Running':(r.stats_running?'Refreshing stats…':'Ready');
    var state=$('liveState');
    if(state)state.textContent=r.running?'Pipeline running…':(r.stats_running?'Refreshing YouTube stats…':'Pipeline idle · ready');
    var prog=$('runProg'),fill=$('runFill'),lbl=$('runLabel'),stopF=$('stopForm');
    if(prog){
      var busy=!!(r.running||r.stats_running);
      prog.classList.toggle('on',busy);
      if(fill){
        if(r.running&&r.total>0&&r.phase==='uploading'){
          fill.classList.remove('indet');
          fill.style.width=Math.min(100,Math.round((r.done||0)/r.total*100))+'%';
        }else{fill.classList.add('indet');}
      }
      if(lbl)lbl.textContent=r.running?runLabel(r):(r.stats_running?'Refreshing YouTube stats…':'');
      if(stopF)stopF.style.display=r.running?'':'none';
    }
    var q=s.quota,qf=$('quotaFill'),qt=$('quotaTxt');
    if(q&&qf){qf.style.width=Math.min(100,Math.round(q.used/q.cap*100))+'%';qf.classList.toggle('hot',!!q.exhausted);}
    if(q&&qt){
      qt.textContent=q.exhausted?(q.used+' of '+q.cap+' · daily limit hit'):(q.used+' of '+q.cap+' · '+q.remaining+' left');
      qt.classList.toggle('hot',!!q.exhausted);
      qt.classList.toggle('warn',!q.exhausted&&q.remaining<=Math.max(1,Math.floor(q.cap/10)));
    }
    var lr=s.last_run,le=$('lastRun');
    if(le&&lr&&lr.when){
      le.textContent='Last run '+lr.when.slice(11,16)+' · '+lr.clips_generated+' clips · '
        +lr.uploads_completed+' uploads · '+lr.upload_failures+' fail'+(lr.upload_failures===1?'':'s');
    }
  }

  /* ---- run/refresh finish detection ---- */
  var prevSeq=null,prevRunning=false,prevStats=false;
  function checkFinish(s){
    var r=s.run||{};
    if(prevSeq===null){prevSeq=r.run_seq;prevRunning=!!r.running;prevStats=!!r.stats_running;return;}
    if(r.run_seq!==prevSeq){
      var wasRun=prevRunning,wasStats=prevStats;
      prevSeq=r.run_seq;
      if(!r.running&&!r.stats_running){
        if(wasRun){
          var msg;
          if(r.stopped)msg='Run stopped — '+(r.done||0)+' upload'+((r.done||0)===1?'':'s')+' completed first';
          else if(r.quota_hit)msg='Run paused — YouTube daily upload limit hit';
          else if(r.last_error)msg='Run finished with errors — check the log';
          else msg='Run finished — '+(r.done||0)+' upload'+((r.done||0)===1?'':'s')
            +((r.fails||0)>0?(' · '+r.fails+' failed'):'')
            +((r.clips_made||0)>0?(' · '+r.clips_made+' new clips'):'');
          toast(msg,!!(r.last_error||r.quota_hit));notify(msg);
          setTimeout(function(){location.reload();},2400);
        }else if(wasStats){
          toast('YouTube stats refreshed');
          setTimeout(function(){location.reload();},1500);
        }
      }
    }
    prevRunning=!!r.running;prevStats=!!r.stats_running;
  }

  /* ---- polling ---- */
  var FAST=2000,SLOW=4500,timer=null,busyNow=false;
  function poll(){
    fetch('/api/status',{cache:'no-store'}).then(function(r){return r.json();}).then(function(s){
      busyNow=!!(s.run&&(s.run.running||s.run.stats_running));
      patchValues(s);patchRun(s);checkFinish(s);
      if(s.log)renderLog(s.log);
      var rf=$('runForm');
      if(rf&&typeof s.pending_uploads==='number')rf.setAttribute('data-pending',s.pending_uploads);
      if(rf&&typeof s.staged_clips==='number')rf.setAttribute('data-staged',s.staged_clips);
      if(rf&&typeof s.upload_mode==='string')rf.setAttribute('data-upload-mode',s.upload_mode);
    }).catch(function(){}).then(schedule);
  }
  function schedule(){
    clearTimeout(timer);
    timer=setTimeout(function(){
      if(document.hidden){schedule();return;}
      poll();
    },busyNow?FAST:SLOW);
  }
  document.addEventListener('visibilitychange',function(){if(!document.hidden){clearTimeout(timer);poll();}});

  /* ---- async owner actions (no page reloads) ---- */
  function asyncPost(url,params){
    return fetch(url,{method:'POST',headers:{'X-Requested-With':'fetch','Content-Type':'application/x-www-form-urlencoded'},body:params||''});
  }
  var stopF=$('stopForm');
  if(stopF)stopF.addEventListener('submit',function(e){
    e.preventDefault();
    asyncPost('/stop','redirect_to=/overview').then(function(){toast('Stopping run…');poll();});
  });
  document.querySelectorAll('form[action="/refresh-stats"]').forEach(function(f){
    f.addEventListener('submit',function(e){
      e.preventDefault();
      asyncPost('/refresh-stats','redirect_to=/overview').then(function(){toast('Refreshing YouTube stats…');busyNow=true;poll();});
    });
  });
  var runForm=$('runForm'),modal=$('runModal');
  if(runForm&&modal){
    var txt=$('runModalText'),okBtn=$('runConfirm'),noBtn=$('runCancel');
    runForm.addEventListener('submit',function(e){
      e.preventDefault();
      var n=parseInt(runForm.getAttribute('data-pending')||'0',10);
      var slot=runForm.getAttribute('data-first-slot')||'';
      var mode=runForm.getAttribute('data-upload-mode')||'all';
      var staged=parseInt(runForm.getAttribute('data-staged')||'0',10);
      var capRaw=runForm.getAttribute('data-cap');
      var cap=(capRaw===null||capRaw==='')?null:parseInt(capRaw,10);
      // One run fills one day. When more clips are waiting than the day has
      // slots, the capped number is the one to lead with - 103 pending must
      // never read as 103 uploads.
      var capped=(cap!==null&&n>cap);
      var shown=capped?cap:n;
      var held=capped
        ? (' The other <b>'+(n-cap)+'</b> stay in clips/ and go out on the next run.')
        : '';
      if(txt){
        if(mode==='disabled'){
          txt.innerHTML='Uploads are switched <b>off</b> — <code>UPLOADS_ENABLED = False</code> in config.py. '
            +'This run will clip any new input videos and upload <b>nothing</b> to YouTube.'+held+' Continue?';
        }else if(mode==='new-only'){
          txt.innerHTML=n>0
            ?('This will upload <b>'+shown+'</b>'+(capped?(' of the '+n):'')+' queued clip'+(shown===1?'':'s')
              +' as private scheduled videos'+(slot?', publishing from <b>'+esc(slot)+'</b>':'')
              +(capped?' — one day of slots.':', plus any clips cut from new input videos.')+held+' Continue?')
            :'Nothing is queued — this run will only clip new input videos and upload whatever they produce. Continue?';
        }else{
          txt.innerHTML=n>0
            ?('This will clip any new input videos, then upload <b>'+shown+'</b>'+(capped?(' of the '+n):'')
              +' pending clip'+(shown===1?'':'s')+' to YouTube as private, scheduled videos'
              +(slot?', publishing from <b>'+esc(slot)+'</b>':'')+(capped?' — one day of slots.':'.')+held+' Continue?')
            :'No clips are waiting right now — this run will clip any new input videos and upload whatever they produce. Continue?';
        }
      }
      modal.classList.add('on');
    });
    if(noBtn)noBtn.addEventListener('click',function(){modal.classList.remove('on');});
    modal.addEventListener('click',function(e){if(e.target===modal)modal.classList.remove('on');});
    document.addEventListener('keydown',function(e){if(e.key==='Escape')modal.classList.remove('on');});
    if(okBtn)okBtn.addEventListener('click',function(){
      try{if('Notification' in window&&Notification.permission==='default')Notification.requestPermission();}catch(e){}
      modal.classList.remove('on');
      asyncPost('/run','redirect_to=/overview').then(function(){toast('Run started');busyNow=true;poll();});
    });
  }

  function init(){firstCountUp();poll();}
  if(document.readyState==='loading'){document.addEventListener('DOMContentLoaded',init);}else{init();}
})();
</script>"""

PILLS = [
    ("overview", "/overview", "Overview"),
    ("stats", "/stats", "Stats"),
    ("forecast", "/forecast", "Forecast"),
    ("tiktok", "/tiktok-candidates", "TikTok"),
    ("tiktokstats", "/tiktok-stats", "TikTok Stats"),
    ("tracker", "/tracker", "Tracker"),
]

BRAND_SVG = '<svg viewBox="0 0 24 24" fill="#04140a"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>'
SOCIAL_HTML = (
    '<div class="social">'
    '<a href="https://www.instagram.com/dustinspiano/" target="_blank" rel="noopener" aria-label="Instagram"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="3" width="18" height="18" rx="5"/><circle cx="12" cy="12" r="4"/><circle cx="17.5" cy="6.5" r="1" fill="currentColor" stroke="none"/></svg></a>'
    '<a href="https://www.youtube.com/@dustin.nghiem" target="_blank" rel="noopener" aria-label="YouTube"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M23 12s0-3.6-.46-5.3a2.8 2.8 0 0 0-2-2C18.8 4.2 12 4.2 12 4.2s-6.8 0-8.54.5a2.8 2.8 0 0 0-2 2C1 8.4 1 12 1 12s0 3.6.46 5.3a2.8 2.8 0 0 0 2 2c1.74.5 8.54.5 8.54.5s6.8 0 8.54-.5a2.8 2.8 0 0 0 2-2C23 15.6 23 12 23 12zM9.8 15.3V8.7l5.7 3.3z"/></svg></a>'
    '</div>'
)


def _clean_title(raw: str, fallback: str = "") -> str:
    return (raw or "").split("#", 1)[0].strip() or fallback


def _uploaded_today_count() -> int:
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date().isoformat()
    count = 0
    for row in build_queue_rows():
        parsed = parse_iso_datetime(row.get("upload_time", ""))
        if parsed and parsed.astimezone(ZoneInfo(config.TIMEZONE)).date().isoformat() == today:
            count += 1
    return count


def _today_views_delta() -> int:
    return sum(int(r.get("views", 0)) for r in chart_view_gains("1d"))


def _cap(raw: str, fallback: str = "") -> str:
    """Clean caption (strip hashtags) and HTML-escape; keeps the leaf glyph if present."""
    return html.escape(_clean_title(raw, fallback))


def svg_bar_chart(labels: list, data: list, colors: list, height: int = 260) -> str:
    """Server-rendered inline SVG bar chart — always renders, no JS/CDN needed.

    Vision styling: bars use a vertical fade gradient; text inherits the page's
    Apple system font stack (no font-family on the svg, so it cascades in).
    """
    W, pad_l, pad_r, pad_t, pad_b = 720, 46, 14, 14, 32
    plot_w = W - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    n = len(data) or 1
    maxv = max(data) if data and max(data) > 0 else 1
    slot = plot_w / n
    barw = min(42, slot * 0.62)
    base = pad_t + plot_h

    # One <linearGradient> per distinct bar color (deterministic ids so repeated
    # charts on a page never collide with each other).
    distinct = []
    for c in colors or ["#37e28b"]:
        if c not in distinct:
            distinct.append(c)
    if not distinct:
        distinct = ["#37e28b"]

    def grad_id(color: str) -> str:
        return "vg" + "".join(ch for ch in color if ch.isalnum())

    defs = "".join(
        f'<linearGradient id="{grad_id(c)}" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0" stop-color="{c}"/><stop offset="1" stop-color="{c}" stop-opacity=".25"/>'
        f'</linearGradient>'
        for c in distinct
    )
    parts = [f"<defs>{defs}</defs>"]

    for frac in (0.0, 0.5, 1.0):
        y = pad_t + plot_h * (1 - frac)
        val = int(maxv * frac)
        lab = f"{val // 1000}k" if val >= 1000 else str(val)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{W - pad_r}" y2="{y:.1f}" stroke="rgba(255,255,255,.07)"/>')
        parts.append(f'<text x="{pad_l - 7}" y="{y + 3:.1f}" text-anchor="end" font-size="10" fill="rgba(235,240,255,.45)">{lab}</text>')

    for i, v in enumerate(data):
        c = colors[i] if i < len(colors) else "#37e28b"
        lb = str(labels[i]) if i < len(labels) else ""
        h = (v / maxv) * plot_h if maxv else 0
        x = pad_l + slot * i + (slot - barw) / 2
        y = base - h
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{barw:.1f}" height="{max(0, h):.1f}" rx="7" fill="url(#{grad_id(c)})">'
            f'<title>{html.escape(lb)}: {v:,} views</title></rect>'
        )
        parts.append(
            f'<text x="{x + barw / 2:.1f}" y="{height - pad_b + 14}" text-anchor="middle" font-size="9.5" fill="rgba(235,240,255,.5)">{html.escape(lb)}</text>'
        )
    return (
        f'<svg viewBox="0 0 {W} {height}" '
        f'style="width:100%;height:auto;display:block;margin-top:14px;font-family:{APP_FONT_STACK}" '
        f'preserveAspectRatio="xMidYMid meet">{"".join(parts)}</svg>'
    )


def svg_sparkline(values: list, color: str = "#37e28b", width: int = 132, height: int = 32) -> str:
    """Tiny server-rendered 7-day trend line for KPI tiles."""
    values = [max(0, int(v)) for v in values]
    if len(values) < 2 or max(values) <= 0:
        return ""
    maxv = max(values)
    n = len(values)
    pts = []
    for i, v in enumerate(values):
        x = 2 + (i / (n - 1)) * (width - 4)
        y = height - 3 - (v / maxv) * (height - 8)
        pts.append(f"{x:.1f},{y:.1f}")
    poly = " ".join(pts)
    area = f"2,{height - 2} " + poly + f" {width - 2},{height - 2}"
    return (
        f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}" height="{height}" aria-hidden="true">'
        f'<polygon points="{area}" fill="{color}" opacity=".12"/>'
        f'<polyline points="{poly}" fill="none" stroke="{color}" stroke-width="1.8" '
        f'stroke-linejoin="round" stroke-linecap="round"/></svg>'
    )


def _uploads_last_7_days() -> list[int]:
    """Uploads completed per day for the last 7 local days (oldest first)."""
    tz = ZoneInfo(config.TIMEZONE)
    today = datetime.now(tz).date()
    counts = {(today - timedelta(days=i)).isoformat(): 0 for i in range(6, -1, -1)}
    for record in read_upload_records():
        if record.status != "uploaded":
            continue
        parsed = parse_iso_datetime(record.upload_time)
        if not parsed:
            continue
        key = parsed.astimezone(tz).date().isoformat()
        if key in counts:
            counts[key] += 1
    return list(counts.values())


def _topbar(active: str) -> str:
    pills = "".join(
        f'<a class="{"on" if (key == active or (active == "dsci" and key == "stats")) else ""}" href="{href}">{html.escape(label)}</a>'
        for key, href, label in PILLS
    )
    calm_btn = (
        '<button class="calmbtn" id="calmBtn" type="button" '
        'title="Calm mode — stills animations and softens the glow" aria-label="Toggle calm mode">'
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
        '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>Calm</button>'
    )
    return (
        '<header class="bar">'
        f'<a class="backhome" href="/"><span class="dot">{BRAND_SVG}</span>Piano Shorts</a>'
        f'<nav class="pills">{pills}</nav>'
        + calm_btn +
        '</header>'
    )


def render_page(active: str, eyebrow: str, title: str, sub: str, body: str,
                head_extra: str = "", top_actions: str = "") -> str:
    """Full-page shell for a tab (aurora bg + top bar + page content)."""
    topline = (
        '<div class="topline"><div>'
        f'<p class="eyebrow">{html.escape(eyebrow)}</p>'
        f'<h2 class="h2">{html.escape(title)}</h2>'
        + (f'<div class="sub">{sub}</div>' if sub else '')
        + '</div>'
        + (f'<div class="top-actions">{top_actions}</div>' if top_actions else '')
        + '</div>'
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>Piano Shorts — {html.escape(title)}</title>'
        + FONT_HEAD + STYLE_V6 + STYLE_LIVE + head_extra
        + '</head><body class="tab">' + BG_MARKUP + _topbar(active)
        + '<main class="page shell">' + topline + body + '</main>'
        + '<div class="cbadge">Piano Shorts · Creator Analytics</div>'
        + _busy_autoreload() + BG_SCRIPT + LIVE_SCRIPT + '</body></html>'
    )


def _busy_autoreload() -> str:
    """No-JS fallback only: browsers without JavaScript still see fresh numbers
    via a meta refresh while a run/refresh is busy. JS clients get live partial
    updates from /api/status (LIVE_SCRIPT) instead of full page reloads."""
    if RUN_STATE.get("running") or RUN_STATE.get("stats_running"):
        return '<noscript><meta http-equiv="refresh" content="7"></noscript>'
    return ""


def _mood_of(title: str) -> str:
    """First word of a clip title (the mood word), upper-cased."""
    clean = _clean_title(title)
    if not clean:
        return ""
    first = clean.split()[0].strip().upper()
    # strip any stray emoji/punctuation
    return "".join(ch for ch in first if ch.isalpha())


# ---------------------------------------------------------------------------
#  CLIP PLAN  -  what Run Now will cut out of the videos waiting in input/
#
#  silence_scan does one audio-only ffmpeg pass per source video and reports the
#  trim, the silent gaps it will skip and the stretches it will cut. That pass
#  takes a second or two, which is too long to hold a page render, so the scan
#  runs on a worker thread and the panel/API report "scanning" until it lands.
#  Results are keyed on the exact set of files in input/ (name + size + mtime),
#  so adding or replacing a video invalidates them immediately.
# ---------------------------------------------------------------------------
_CLIP_PLAN: dict = {"key": None, "rows": [], "scanning": False, "error": "", "at": 0.0}
_CLIP_PLAN_LOCK = threading.Lock()


def _input_fingerprint() -> tuple:
    """(name, size, mtime) for every source video in input/, in a stable order."""
    items = []
    try:
        for path in sorted(Path(config.INPUT_DIR).rglob("*")):
            if path.is_file() and path.suffix.lower() in config.SUPPORTED_VIDEO_EXTENSIONS:
                st = path.stat()
                items.append((path.name, st.st_size, st.st_mtime_ns))
    except OSError:
        pass
    return tuple(items)


def _clip_plan_worker(key: tuple) -> None:
    rows, error = [], ""
    try:
        import silence_scan

        rows = [plan.as_dict() for plan in silence_scan.plan_input_dir()]
    except Exception as exc:  # noqa: BLE001 - a failed scan must not break the page
        error = str(exc)
        logger.exception("Clip-plan scan failed: %s", exc)
    with _CLIP_PLAN_LOCK:
        if _CLIP_PLAN["key"] == key or _CLIP_PLAN["key"] is None:
            _CLIP_PLAN.update(key=key, rows=rows, error=error, scanning=False, at=time.time())
        else:
            _CLIP_PLAN["scanning"] = False


def clip_plan_payload() -> dict:
    """Current clip plan for input/. Starts a scan when the folder has changed."""
    key = _input_fingerprint()
    with _CLIP_PLAN_LOCK:
        fresh = _CLIP_PLAN["key"] == key
        scanning = bool(_CLIP_PLAN["scanning"])
        rows = list(_CLIP_PLAN["rows"]) if fresh else []
        error = _CLIP_PLAN["error"] if fresh else ""
        if not fresh and not scanning:
            _CLIP_PLAN.update(scanning=True, error="")
            scanning = True
            threading.Thread(target=_clip_plan_worker, args=(key,),
                             name="clip-plan-scan", daemon=True).start()
    if not key:
        scanning = False
    return {
        "files": len(key),
        "scanning": scanning and bool(key),
        "error": error,
        "rows": rows,
        "rules": {
            "intro": [int(getattr(config, "SKIP_INTRO_SECONDS", 5)),
                      int(getattr(config, "SKIP_INTRO_MAX_SECONDS", 10))],
            "outro": [int(getattr(config, "SKIP_OUTRO_SECONDS", 5)),
                      int(getattr(config, "SKIP_OUTRO_MAX_SECONDS", 10))],
            "clip": [int(getattr(config, "CLIP_MIN_SECONDS", 25)),
                     int(getattr(config, "CLIP_MAX_SECONDS", 28))],
            "gap": float(getattr(config, "SILENCE_GAP_MIN_SECONDS", 3)),
            "noise_db": float(getattr(config, "SILENCE_NOISE_DB", -32)),
            "enabled": bool(getattr(config, "SILENCE_DETECTION_ENABLED", True)),
        },
    }


def _slot_label(hour: int, minute: int) -> str:
    """'17:15' -> '5:15 PM', '12:00' -> '12 PM' (for the landing + clip-plan copy)."""
    suffix = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return f"{hour12}:{minute:02d} {suffix}" if minute else f"{hour12} {suffix}"


def landing_page_data() -> dict:
    """Everything the scrollable landing page needs, computed live from the same
    tracker/stats files the tabs use. No new data files, no restructuring."""
    rows = latest_video_stats()
    public = [r for r in rows if (r.get("privacy_status") or "").lower() == "public"]
    base = public or rows

    views = [parse_stat_int(r.get("view_count", "")) for r in base]
    total_views = sum(views)
    total_likes = sum(parse_stat_int(r.get("like_count", "")) for r in base)
    total_comments = sum(parse_stat_int(r.get("comment_count", "")) for r in base)
    clip_count = len(base)
    avg_views = round(total_views / clip_count) if clip_count else 0
    median_views = 0
    if views:
        sv = sorted(views)
        mid = len(sv) // 2
        median_views = sv[mid] if len(sv) % 2 else round((sv[mid - 1] + sv[mid]) / 2)

    # ---- mood-word rankings (all 15 config words) ----
    mood_agg: dict[str, list[int]] = {m: [] for m in config.MOOD_WORDS}
    for r in base:
        m = _mood_of(r.get("title", ""))
        if m in mood_agg:
            mood_agg[m].append(parse_stat_int(r.get("view_count", "")))
    moods = []
    for m, vlist in mood_agg.items():
        n = len(vlist)
        tot = sum(vlist)
        moods.append({"mood": m, "n": n, "avg": round(tot / n) if n else 0, "total": tot})
    moods.sort(key=lambda d: d["avg"], reverse=True)

    # ---- top clips by views ----
    ranked = sorted(base, key=lambda r: parse_stat_int(r.get("view_count", "")), reverse=True)
    top_clips = []
    for i, r in enumerate(ranked[:6]):
        cid = Path(r.get("clip_filename", "")).stem or f"clip_{i+1}"
        top_clips.append({
            "id": cid,
            "mood": _mood_of(r.get("title", "")) or "CLIP",
            "views": parse_stat_int(r.get("view_count", "")),
            "likes": parse_stat_int(r.get("like_count", "")),
            "rank": f"#{i+1} all-time",
        })

    # ---- weekly views (last 12 calendar weeks, Monday-based) ----------------
    # Was grouped by "project week" while the 12-week project ran. That project
    # finished, so this now rolls forward on the calendar and never runs out.
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    this_monday = today - timedelta(days=today.weekday())
    week_starts = [this_monday - timedelta(weeks=n) for n in range(11, -1, -1)]
    totals = {start: 0 for start in week_starts}
    for r in base:
        dt = parse_iso_datetime(r.get("scheduled_publish_time", "")) or parse_iso_datetime(r.get("checked_at", ""))
        if not dt:
            continue
        monday = dt.date() - timedelta(days=dt.date().weekday())
        if monday in totals:
            totals[monday] += parse_stat_int(r.get("view_count", ""))
    weekly_views = [
        {"week": start.strftime("%b %-d"), "views": totals[start], "current": start == this_monday}
        for start in week_starts
    ]

    # ---- best time to post (avg views by scheduled hour) ----
    hour_agg: dict[int, list[int]] = {}
    for r in base:
        hr_raw = r.get("scheduled_hour", "")
        try:
            hr = int(hr_raw)
        except (TypeError, ValueError):
            dt = parse_iso_datetime(r.get("scheduled_publish_time", ""))
            if not dt:
                continue
            hr = dt.hour
        hour_agg.setdefault(hr, []).append(parse_stat_int(r.get("view_count", "")))

    def _hour_label(h: int) -> str:
        ampm = "AM" if h < 12 else "PM"
        h12 = h % 12 or 12
        return f"{h12}{ampm}"

    best_hours = [
        {"hour": h, "label": _hour_label(h), "avg": round(sum(v) / len(v)) if v else 0, "n": len(v)}
        for h, v in sorted(hour_agg.items())
    ]

    # ---- TikTok snapshot (separate from YouTube) ----
    tt_videos = list(read_tiktok_video_stats().get("videos", []) or [])
    tiktok = {
        "posts": len(tt_videos),
        "views": sum(_tt_int(v.get("view_count")) for v in tt_videos),
        "likes": sum(_tt_int(v.get("like_count")) for v in tt_videos),
        "shares": sum(_tt_int(v.get("share_count")) for v in tt_videos),
    }

    slots = scheduler.slot_times_for_day(today)
    return {
        "posts_per_day": len(slots),
        "schedule_label": " · ".join(_slot_label(h, m) for h, m in slots) or "no slots configured",
        "total_views": total_views,
        "total_likes": total_likes,
        "total_comments": total_comments,
        "clip_count": clip_count,
        "avg_views": avg_views,
        "median_views": median_views,
        "moods": moods,
        "top_clips": top_clips,
        "weekly_views": weekly_views,
        "best_hours": best_hours,
        "hashtags": list(config.HASHTAGS),
        "title_emoji": getattr(config, "TITLE_EMOJI", "🍃"),
        "tiktok": tiktok,
        "connected_tiktok": tiktok_is_connected_safe(),
    }


def tiktok_is_connected_safe() -> bool:
    try:
        return bool(tiktok.is_connected())
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# HOME  (/)
# ---------------------------------------------------------------------------
_LANDING_TEMPLATE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>PianoClip — Piano, Measured in Data</title>
<meta name="description" content="PianoClip turns lamp-lit piano performances into a growing audience — a 12-week plan, live analytics, and one-click cross-posting.">
__FONTHEAD__
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
:root{
  --ink:#05091a;--ink-2:#0a1330;--ink-3:#111e44;
  --ivory:#eef3ff;--ivory-dim:#9fb0d6;
  --blue:#4d84ff;--blue-hot:#79a5ff;--cyan:#2fe6d6;--violet:#a273ff;--pink:#ff5c9d;--green:#37e28b;--amber:#ffc24b;
  --line:rgba(160,185,255,.12);--glass:rgba(110,140,255,.055);
  --shadow:0 34px 90px -30px rgba(0,0,0,.85);--maxw:1180px;
  --f-ui:-apple-system,BlinkMacSystemFont,"SF Pro Text","Figtree","Inter",sans-serif;
  --f-display:"Figtree",-apple-system,BlinkMacSystemFont,"SF Pro Display",sans-serif;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{background:var(--ink);color:var(--ivory);font-family:var(--f-ui);line-height:1.6;overflow-x:hidden;-webkit-font-smoothing:antialiased;letter-spacing:-.01em}
body::before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;
  background:radial-gradient(60vw 60vw at 82% -12%,rgba(77,132,255,.28),transparent 60%),radial-gradient(52vw 52vw at -8% 28%,rgba(162,115,255,.22),transparent 60%),radial-gradient(46vw 46vw at 95% 108%,rgba(47,230,214,.16),transparent 62%),radial-gradient(40vw 40vw at 25% 92%,rgba(255,92,157,.12),transparent 62%)}
body::after{content:"";position:fixed;inset:0;z-index:1;pointer-events:none;opacity:.045;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.9' numOctaves='2'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E")}
.wrap{max-width:var(--maxw);margin:0 auto;padding:0 26px;position:relative;z-index:3}
#progress{position:fixed;top:0;left:0;height:3px;width:0;z-index:50;background:linear-gradient(90deg,var(--cyan),var(--blue),var(--violet),var(--pink));box-shadow:0 0 20px rgba(77,132,255,.7)}
nav{position:fixed;top:0;left:0;right:0;z-index:40;display:flex;align-items:center;justify-content:space-between;padding:16px clamp(18px,4vw,44px);transition:background .4s,backdrop-filter .4s,padding .4s}
nav.solid{background:rgba(5,9,26,.72);backdrop-filter:blur(18px);border-bottom:1px solid var(--line);padding-top:12px;padding-bottom:12px}
.brand{display:flex;align-items:center;gap:11px;font-family:var(--f-display);font-weight:800;font-size:20px;letter-spacing:-.02em;color:var(--ivory);text-decoration:none}
.brand .dot{width:12px;height:22px;border-radius:3px;background:linear-gradient(180deg,#fff,#c8d4f5);box-shadow:0 0 22px rgba(77,132,255,.7);position:relative}
.brand .dot::after{content:"";position:absolute;right:-6px;top:0;width:6px;height:14px;background:linear-gradient(180deg,#16203f,#03060f);border-radius:2px}
.navlinks{display:flex;gap:4px;background:var(--glass);border:1px solid var(--line);padding:5px;border-radius:100px;backdrop-filter:blur(8px)}
.navlinks a{color:var(--ivory-dim);text-decoration:none;font-size:14px;padding:8px 15px;border-radius:100px;transition:.25s;white-space:nowrap;font-weight:600}
.navlinks a:hover{color:var(--ivory)}
.navlinks a.active{background:linear-gradient(120deg,rgba(77,132,255,.32),rgba(162,115,255,.32));color:#fff;box-shadow:inset 0 0 0 1px rgba(121,165,255,.5)}
.nav-cta{font-family:var(--f-display);font-size:13.5px;font-weight:700;padding:9px 17px;border-radius:100px;border:1px solid rgba(121,165,255,.5);color:var(--blue-hot);text-decoration:none;transition:.25s;white-space:nowrap}
.nav-cta:hover{background:rgba(77,132,255,.16);box-shadow:0 0 26px rgba(77,132,255,.4)}
@media(max-width:980px){.navlinks{display:none}}
.hero{min-height:100vh;display:flex;flex-direction:column;justify-content:center;position:relative;padding-top:96px;padding-bottom:40px}
.eyebrow{display:inline-flex;align-items:center;gap:9px;font-size:13px;font-weight:700;letter-spacing:.04em;color:var(--cyan);margin-bottom:26px;font-family:var(--f-display)}
.eyebrow .pulse{width:8px;height:8px;border-radius:50%;background:var(--green);box-shadow:0 0 0 0 rgba(55,226,139,.7);animation:pulse 2.4s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(55,226,139,.6)}70%{box-shadow:0 0 0 12px rgba(55,226,139,0)}100%{box-shadow:0 0 0 0 rgba(55,226,139,0)}}
h1.hero-title{font-family:var(--f-display);font-weight:800;font-size:clamp(46px,8.8vw,120px);line-height:.95;letter-spacing:-.045em;margin-bottom:32px}
h1.hero-title em{font-style:normal;background:linear-gradient(115deg,var(--cyan),var(--blue) 45%,var(--violet) 82%);-webkit-background-clip:text;background-clip:text;color:transparent}
.hero-title .line{display:block;overflow:hidden}
.hero-title .line span{display:inline-block;transform:translateY(115%);animation:rise .9s cubic-bezier(.19,1,.22,1) forwards}
.hero-title .line:nth-child(2) span{animation-delay:.12s}
@keyframes rise{to{transform:translateY(0)}}
.hero-sub{max-width:660px;font-size:clamp(16px,2vw,20px);color:var(--ivory-dim);margin-bottom:40px;line-height:1.75;opacity:0;animation:fade 1s ease .5s forwards}
@keyframes fade{to{opacity:1}}
.hero-actions{display:flex;gap:14px;flex-wrap:wrap;opacity:0;animation:fade 1s ease .7s forwards}
.btn{font-family:var(--f-display);font-size:15px;font-weight:700;padding:15px 28px;border-radius:100px;cursor:pointer;text-decoration:none;transition:.3s;border:none;display:inline-flex;align-items:center;gap:9px}
.btn-primary{background:linear-gradient(120deg,var(--blue),var(--violet));color:#fff;box-shadow:0 14px 44px -12px rgba(77,132,255,.8)}
.btn-primary:hover{transform:translateY(-3px);box-shadow:0 24px 56px -12px rgba(77,132,255,.95)}
.btn-ghost{background:transparent;color:var(--ivory);border:1px solid var(--line)}
.btn-ghost:hover{border-color:rgba(121,165,255,.6);background:rgba(77,132,255,.08)}
.note{position:absolute;color:rgba(121,165,255,.55);font-size:24px;animation:float 9s ease-in-out infinite;z-index:2;pointer-events:none;user-select:none}
@keyframes float{0%,100%{transform:translateY(0) rotate(-6deg);opacity:.22}50%{transform:translateY(-38px) rotate(8deg);opacity:.7}}
.keyboard-shell{margin-top:54px;opacity:0;animation:fade 1.2s ease .9s forwards}
.keyboard-label{display:flex;justify-content:space-between;align-items:center;color:var(--ivory-dim);font-size:12.5px;font-weight:600;letter-spacing:.02em;margin-bottom:12px}
.keyboard-label #notename{font-family:var(--f-display);color:var(--cyan);font-weight:700}
.keyboard{position:relative;height:clamp(120px,17vw,160px);border-radius:0 0 16px 16px;overflow:hidden;box-shadow:var(--shadow),0 0 70px -22px rgba(77,132,255,.6);border:1px solid var(--line);border-top:3px solid rgba(121,165,255,.7);background:#0a1330}
.wkey{position:absolute;top:0;bottom:0;background:linear-gradient(180deg,#f4f7ff,#d3dbf0);border-right:1px solid #aeb8d6;cursor:pointer;transition:background .08s,box-shadow .08s;z-index:1}
.wkey:hover,.wkey.on{background:linear-gradient(180deg,#fff,var(--blue-hot));box-shadow:0 0 42px rgba(77,132,255,.7)}
.bkey{position:absolute;top:0;height:62%;background:linear-gradient(180deg,#16203f,#03060f);z-index:5;border-radius:0 0 6px 6px;cursor:pointer;box-shadow:0 7px 14px rgba(0,0,0,.6);transition:background .08s,box-shadow .08s}
.bkey:hover,.bkey.on{background:linear-gradient(180deg,#22407e,var(--blue));box-shadow:0 0 34px rgba(77,132,255,.85)}
section{padding:clamp(96px,15vh,180px) 0;position:relative;z-index:3}
.sec-tag{font-size:13px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--cyan);margin-bottom:16px;display:flex;align-items:center;gap:10px;font-family:var(--f-display)}
.sec-tag::before{content:"";width:34px;height:2px;background:var(--cyan);opacity:.7;border-radius:2px}
h2.sec-title{font-family:var(--f-display);font-weight:800;font-size:clamp(32px,5vw,60px);line-height:1.02;letter-spacing:-.04em;margin-bottom:26px}
h2.sec-title em{font-style:normal;background:linear-gradient(115deg,var(--cyan),var(--blue) 55%,var(--violet));-webkit-background-clip:text;background-clip:text;color:transparent}
.lede{max-width:640px;color:var(--ivory-dim);font-size:clamp(15px,1.8vw,18.5px);margin-bottom:8px;line-height:1.7}
.reveal{opacity:0;transform:translateY(38px);transition:opacity .9s cubic-bezier(.19,1,.22,1),transform .9s cubic-bezier(.19,1,.22,1)}
.reveal.in{opacity:1;transform:none}
.reveal.d1{transition-delay:.08s}.reveal.d2{transition-delay:.16s}.reveal.d3{transition-delay:.24s}.reveal.d4{transition-delay:.32s}
.mission-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:20px;margin-top:64px}
@media(max-width:820px){.mission-grid{grid-template-columns:1fr}}
.mcard{background:var(--glass);border:1px solid var(--line);border-radius:22px;padding:38px 34px;backdrop-filter:blur(10px);position:relative;overflow:hidden;transition:.4s}
.mcard:hover{transform:translateY(-6px);border-color:rgba(121,165,255,.5);box-shadow:var(--shadow)}
.mcard .num{font-family:var(--f-display);font-size:13px;font-weight:700;color:var(--cyan);letter-spacing:.08em}
.mcard h3{font-family:var(--f-display);font-weight:700;font-size:23px;margin:18px 0 14px;letter-spacing:-.02em}
.mcard p{color:var(--ivory-dim);font-size:15px}
.mcard .glyph{position:absolute;right:-8px;bottom:-24px;font-size:120px;opacity:.06;font-family:var(--f-display)}
.statstrip{display:grid;grid-template-columns:repeat(4,1fr);gap:18px;margin-top:72px}
@media(max-width:820px){.statstrip{grid-template-columns:repeat(2,1fr)}}
.stat{padding:26px 22px;border-radius:20px;background:linear-gradient(160deg,rgba(120,150,255,.09),rgba(120,150,255,.015));border:1px solid var(--line)}
.stat .n{font-family:var(--f-display);font-weight:800;font-size:clamp(30px,4vw,48px);line-height:1;font-variant-numeric:tabular-nums;background:linear-gradient(120deg,#fff,var(--blue-hot));-webkit-background-clip:text;background-clip:text;color:transparent}
.stat .l{color:var(--ivory-dim);font-size:13px;margin-top:10px;font-weight:600}
.stat .d{font-size:12.5px;margin-top:6px;font-weight:700}
.up{color:var(--green)}.down{color:var(--pink)}.neu{color:var(--ivory-dim)}
.timeline{margin-top:56px;overflow-x:auto;padding-bottom:20px;scrollbar-width:thin}
.track{display:flex;gap:14px;min-width:1000px;position:relative}
.track::before{content:"";position:absolute;left:0;right:0;top:26px;height:2px;background:var(--line)}
.wkcard{flex:1;min-width:140px;position:relative;background:var(--glass);border:1px solid var(--line);border-radius:18px;padding:20px 16px;transition:.35s}
.wkcard:hover{transform:translateY(-5px);border-color:rgba(121,165,255,.5)}
.wkcard .bead{width:14px;height:14px;border-radius:50%;background:var(--ink-3);border:2px solid var(--ivory-dim);margin:0 auto 18px;position:relative;z-index:2}
.wkcard.done .bead{background:var(--green);border-color:var(--green);box-shadow:0 0 16px var(--green)}
.wkcard.now .bead{background:var(--blue);border-color:var(--blue-hot);box-shadow:0 0 20px var(--blue);animation:pulse 2s infinite}
.wkcard .wk{font-family:var(--f-display);font-size:12px;font-weight:700;color:var(--cyan);letter-spacing:.05em}
.wkcard h4{font-size:15px;font-family:var(--f-display);font-weight:700;margin:6px 0 8px;letter-spacing:-.01em}
.wkcard p{font-size:12.5px;color:var(--ivory-dim);line-height:1.45}
.wkcard.now{border-color:rgba(121,165,255,.6);box-shadow:0 0 44px -14px rgba(77,132,255,.7)}
.phase-legend{display:flex;gap:22px;flex-wrap:wrap;margin-top:40px;font-size:13px;color:var(--ivory-dim);font-weight:600}
.phase-legend span{display:flex;align-items:center;gap:8px}
.dotc{width:11px;height:11px;border-radius:50%}
.chart-grid{display:grid;grid-template-columns:1.4fr 1fr;gap:22px;margin-top:56px}
@media(max-width:900px){.chart-grid{grid-template-columns:1fr!important}}
.panel{background:var(--glass);border:1px solid var(--line);border-radius:22px;padding:28px;backdrop-filter:blur(10px)}
.panel h3{font-family:var(--f-display);font-weight:700;font-size:20px;margin-bottom:4px;letter-spacing:-.02em}
.panel .sub{color:var(--ivory-dim);font-size:13px;margin-bottom:20px}
.chart-box{position:relative;height:300px}
.chart-box.sm{height:236px}
.datanote{margin-top:20px;font-size:12.5px;color:var(--ivory-dim);display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.datanote .live{width:8px;height:8px;border-radius:50%;background:var(--green);box-shadow:0 0 10px var(--green);animation:pulse 2.4s infinite}
.taplink{color:var(--blue-hot);text-decoration:none;font-weight:700;font-family:var(--f-display);white-space:nowrap}
.taplink:hover{text-decoration:underline}
.queue-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:20px;margin-top:52px}
@media(max-width:900px){.queue-grid{grid-template-columns:1fr}}
.clip{background:linear-gradient(165deg,rgba(120,150,255,.09),rgba(120,150,255,.02));border:1px solid var(--line);border-radius:22px;overflow:hidden;transition:.4s}
.clip:hover{transform:translateY(-6px);border-color:rgba(162,115,255,.55);box-shadow:var(--shadow)}
.clip .thumb{height:168px;position:relative;display:flex;align-items:center;justify-content:center;overflow:hidden;background:radial-gradient(120% 120% at 50% 18%,rgba(77,132,255,.2),transparent 62%)}
.clip .thumb .keys{position:absolute;left:0;right:0;bottom:0;display:flex;gap:4px;align-items:flex-end;height:42px;padding:0 18px;opacity:.38}
.clip .thumb .keys i{flex:1;background:linear-gradient(180deg,var(--cyan),var(--violet));border-radius:2px 2px 0 0;animation:eq 1.4s ease-in-out infinite}
@keyframes eq{0%,100%{height:22%}50%{height:100%}}
.clip .mood{position:relative;z-index:2;font-family:var(--f-display);font-weight:800;font-size:40px;letter-spacing:-.03em;color:rgba(238,243,255,.96);text-shadow:0 4px 40px rgba(5,9,26,.9),0 2px 30px rgba(77,132,255,.5);margin-bottom:8px}
.clip .badge{position:absolute;top:12px;left:12px;font-family:var(--f-display);font-weight:600;font-size:11px;background:rgba(5,9,26,.72);padding:5px 10px;border-radius:100px;border:1px solid var(--line);backdrop-filter:blur(6px)}
.clip .rank{position:absolute;top:12px;right:12px;font-family:var(--f-display);font-weight:700;font-size:11px;color:var(--green)}
.clip .body{padding:20px}
.clip .title{font-family:var(--f-display);font-size:18px;font-weight:700;line-height:1.25;margin-bottom:10px;letter-spacing:-.01em}
.clip .cap{font-size:12.5px;color:var(--ivory-dim);background:rgba(0,0,0,.28);border:1px solid var(--line);border-radius:12px;padding:12px;line-height:1.5;margin-bottom:14px;word-break:break-word}
.clip .metrics{display:flex;gap:16px;font-size:12.5px;color:var(--ivory-dim);margin-bottom:16px}
.clip .metrics b{color:var(--ivory);font-family:var(--f-display);font-weight:700;font-variant-numeric:tabular-nums}
.clip-actions{display:flex;gap:10px;align-items:stretch}
.clip-actions form{flex:1;margin:0;display:flex}
.pill{flex:1;width:100%;text-align:center;font-family:var(--f-display);font-size:12.5px;font-weight:700;padding:11px;border-radius:100px;cursor:pointer;transition:.25s;border:1px solid var(--line);background:transparent;color:var(--ivory)}
.pill:hover{border-color:rgba(121,165,255,.6);background:rgba(77,132,255,.1)}
.pill.tt{background:linear-gradient(120deg,var(--pink),var(--violet));color:#fff;border:none}
.pill.tt:hover{box-shadow:0 10px 26px -8px rgba(255,92,157,.6);transform:translateY(-1px)}
.pill.copied{background:var(--green);color:#032a1a;border:none}
.tt-grid{display:grid;grid-template-columns:1fr 1.3fr;gap:22px;margin-top:56px;align-items:start}
@media(max-width:900px){.tt-grid{grid-template-columns:1fr}}
.tt-stats{display:grid;grid-template-columns:repeat(2,1fr);gap:14px}
.tt-stat{background:var(--glass);border:1px solid var(--line);border-radius:18px;padding:22px}
.tt-stat .n{font-family:var(--f-display);font-weight:800;font-size:30px;font-variant-numeric:tabular-nums;background:linear-gradient(120deg,var(--pink),var(--violet));-webkit-background-clip:text;background-clip:text;color:transparent}
.tt-stat .l{color:var(--ivory-dim);font-size:12.5px;margin-top:6px;font-weight:600}
.tt-badge{grid-column:1/-1;display:flex;align-items:center;gap:10px;font-size:13px;color:var(--amber);background:rgba(255,194,75,.08);border:1px solid rgba(255,194,75,.3);border-radius:14px;padding:14px 16px;font-weight:600}
.tt-badge.ok{color:var(--green);background:rgba(55,226,139,.08);border-color:rgba(55,226,139,.3)}
.flow{list-style:none}
.flow li{display:flex;gap:16px;padding:16px 0;border-bottom:1px solid var(--line)}
.flow li:last-child{border-bottom:none}
.flow .step{width:34px;height:34px;flex-shrink:0;border-radius:50%;display:flex;align-items:center;justify-content:center;font-family:var(--f-display);font-weight:800;font-size:14px;background:linear-gradient(120deg,var(--pink),var(--violet));color:#fff}
.flow h4{font-family:var(--f-display);font-size:15.5px;margin-bottom:3px;font-weight:700;letter-spacing:-.01em}
.flow p{font-size:13.5px;color:var(--ivory-dim)}
.cta{text-align:center;padding:clamp(90px,14vh,160px) 0}
.cta h2{font-family:var(--f-display);font-weight:800;font-size:clamp(34px,6vw,74px);line-height:1.0;margin-bottom:24px;letter-spacing:-.045em}
.cta h2 em{font-style:normal;background:linear-gradient(115deg,var(--cyan),var(--violet));-webkit-background-clip:text;background-clip:text;color:transparent}
footer{border-top:1px solid var(--line);padding:56px 0 64px;position:relative;z-index:3}
.foot-top{display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:34px;margin-bottom:40px}
.foot-blurb{max-width:340px;color:var(--ivory-dim);font-size:14px;margin-top:14px}
.foot-tabs{display:flex;flex-wrap:wrap;gap:10px 18px;margin-top:18px}
.foot-tabs a{color:var(--ivory-dim);text-decoration:none;font-size:13.5px;font-weight:600;transition:.2s}
.foot-tabs a:hover{color:var(--cyan)}
.socials{display:flex;gap:14px}
.socials a{width:52px;height:52px;border-radius:16px;display:flex;align-items:center;justify-content:center;border:1px solid var(--line);background:var(--glass);color:var(--ivory);transition:.3s;text-decoration:none}
.socials a:hover{transform:translateY(-4px)}
.socials a.yt:hover{border-color:#ff4d4d;background:rgba(255,77,77,.14);box-shadow:0 12px 30px -10px rgba(255,77,77,.6)}
.socials a.tt:hover{border-color:var(--cyan);background:rgba(47,230,214,.14);box-shadow:0 12px 30px -10px rgba(47,230,214,.6)}
.socials a.ig:hover{border-color:var(--pink);background:rgba(255,92,157,.14);box-shadow:0 12px 30px -10px rgba(255,92,157,.6)}
.socials a svg{width:24px;height:24px;fill:currentColor}
.social-label{text-align:right}
.social-label .h{font-family:var(--f-display);font-weight:700;font-size:15px}
.social-label .s{font-size:13px;color:var(--ivory-dim);margin-top:2px}
.foot-bottom{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:16px;padding-top:26px;border-top:1px solid var(--line);color:var(--ivory-dim);font-size:13px}
.foot-bottom a{color:var(--ivory-dim);text-decoration:none;margin-left:20px;transition:.2s;font-weight:600}
.foot-bottom a:hover{color:var(--cyan)}
.toast{position:fixed;bottom:28px;left:50%;transform:translateX(-50%) translateY(140%);z-index:60;background:var(--ink-3);border:1px solid rgba(55,226,139,.5);color:var(--ivory);padding:14px 22px;border-radius:100px;font-size:14px;font-weight:600;box-shadow:var(--shadow);transition:transform .4s cubic-bezier(.19,1,.22,1)}
.toast.show{transform:translateX(-50%) translateY(0)}
::selection{background:rgba(77,132,255,.4);color:#fff}
.statement{padding:clamp(120px,22vh,240px) 0;text-align:center}
.statement p{font-family:var(--f-display);font-weight:800;font-size:clamp(30px,6vw,76px);line-height:1.05;letter-spacing:-.04em;max-width:16ch;margin:0 auto}
.statement .w{display:inline-block;opacity:.14;transition:opacity .1s linear}
.statement em{font-style:normal;background:linear-gradient(115deg,var(--cyan),var(--blue) 50%,var(--violet));-webkit-background-clip:text;background-clip:text;color:transparent}
/* preloader */
#preload{position:fixed;inset:0;z-index:200;background:radial-gradient(120% 90% at 50% 20%,#0c1738,#05091a 70%);display:flex;flex-direction:column;align-items:center;justify-content:center;transition:opacity .9s ease,visibility .9s}
#preload.done{opacity:0;visibility:hidden}
.pl-brand{font-family:var(--f-display);font-weight:800;font-size:clamp(30px,5vw,52px);letter-spacing:-.04em;margin-bottom:6px;background:linear-gradient(115deg,#fff,var(--cyan) 45%,var(--violet));-webkit-background-clip:text;background-clip:text;color:transparent}
.pl-tag{color:var(--ivory-dim);font-size:13.5px;font-weight:600;letter-spacing:.14em;text-transform:uppercase;margin-bottom:40px}
.pl-keys{display:flex;gap:5px;height:120px;align-items:flex-end}
.pl-keys .pk{position:relative;width:clamp(20px,4vw,34px);height:100%;background:linear-gradient(180deg,#1a2547,#0c1430);border:1px solid rgba(160,185,255,.15);border-radius:0 0 7px 7px;transition:transform .12s,background .12s,box-shadow .12s;transform-origin:top}
.pl-keys .pk.lit{background:linear-gradient(180deg,#fff,var(--blue-hot));box-shadow:0 0 34px rgba(77,132,255,.8);transform:scaleY(.94)}
.pl-keys .pk.blk{width:clamp(12px,2.4vw,20px);height:62%;background:linear-gradient(180deg,#0a1024,#02040c);z-index:2;margin:0 -12px 0 -12px;align-self:flex-start}
.pl-keys .pk.blk.lit{background:linear-gradient(180deg,#2a4a8f,var(--blue));box-shadow:0 0 26px rgba(77,132,255,.9)}
.pl-meta{margin-top:36px;display:flex;flex-direction:column;align-items:center;gap:10px}
.pl-bar{width:min(320px,60vw);height:3px;background:rgba(160,185,255,.14);border-radius:100px;overflow:hidden}
.pl-fill{height:100%;width:0;background:linear-gradient(90deg,var(--cyan),var(--blue),var(--violet));box-shadow:0 0 14px rgba(77,132,255,.7)}
.pl-pct{font-family:var(--f-display);font-weight:700;font-size:13px;color:var(--ivory-dim);letter-spacing:.1em}
body.loading{overflow:hidden;height:100vh}
/* ===== FIX (b): moods = self-contained horizontal slider, NOT scroll-pinned ===== */
#moods .moods-wrap{margin-top:48px;position:relative}
.mood-slider{display:flex;gap:22px;overflow-x:auto;scroll-snap-type:x proximity;padding:6px 2px 24px;scrollbar-width:none;cursor:grab;-webkit-overflow-scrolling:touch}
.mood-slider::-webkit-scrollbar{display:none}
.mood-slider.dragging{cursor:grabbing;scroll-snap-type:none;scroll-behavior:auto}
.mood-card{flex:0 0 clamp(230px,26vw,300px);scroll-snap-align:start;border-radius:24px;padding:30px 28px;background:linear-gradient(165deg,rgba(120,150,255,.1),rgba(120,150,255,.02));border:1px solid var(--line);position:relative;overflow:hidden;min-height:340px;display:flex;flex-direction:column;justify-content:space-between;user-select:none}
.mood-card .rank{font-family:var(--f-display);font-weight:700;font-size:12.5px;color:var(--ivory-dim);letter-spacing:.06em}
.mood-card .word{font-family:var(--f-display);font-weight:800;font-size:clamp(34px,4vw,52px);letter-spacing:-.04em;line-height:1;margin:10px 0 4px}
.mood-card .bignum{font-family:var(--f-display);font-weight:800;font-size:44px;font-variant-numeric:tabular-nums;line-height:1}
.mood-card .lbl{font-size:12.5px;color:var(--ivory-dim);font-weight:600}
.mood-card .spark{display:flex;gap:3px;align-items:flex-end;height:44px;margin-top:16px}
.mood-card .spark i{flex:1;border-radius:2px;background:linear-gradient(180deg,var(--cyan),var(--violet));opacity:.85}
.mood-card.lead{border-color:rgba(121,165,255,.55);box-shadow:0 0 50px -18px rgba(77,132,255,.7)}
.mood-nav{display:flex;gap:10px;margin-top:6px}
.mood-nav button{width:46px;height:46px;border-radius:50%;border:1px solid var(--line);background:var(--glass);color:var(--ivory);font-size:18px;cursor:pointer;transition:.25s;display:flex;align-items:center;justify-content:center}
.mood-nav button:hover{border-color:rgba(121,165,255,.6);background:rgba(77,132,255,.12)}
.mood-nav button:disabled{opacity:.3;cursor:default}
.mood-hint{color:var(--ivory-dim);font-size:12px;font-weight:600;letter-spacing:.02em;margin-top:14px}
/* ===== FIX (a): flowing waveform — slow, calm, fades behind content ===== */
#wave{position:fixed;inset:0;width:100vw;height:100vh;z-index:1;pointer-events:none;transition:opacity .4s ease}
#waveGlow{position:fixed;inset:0;z-index:0;pointer-events:none;background:radial-gradient(36vw 78vh at 50% 44%,rgba(77,132,255,.20),transparent 70%)}
/* reduced motion: strip the showpiece motion, keep it readable & instant */
@media (prefers-reduced-motion: reduce){
  html{scroll-behavior:auto}
  *{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important}
  .reveal{opacity:1!important;transform:none!important}
  .hero-title .line span,.hero-sub,.hero-actions,.keyboard-shell{opacity:1!important;transform:none!important;animation:none!important}
  .note{display:none!important}
  #preload{display:none!important}
  body.loading{overflow:auto!important;height:auto!important}
  /* the waveform stays VISIBLE under reduced motion — it just doesn't flow (drawn once, static) */
}
</style>
</head>
<body class="loading">
<div id="preload">
  <div class="pl-brand">PianoClip</div>
  <div class="pl-tag">Warming up the keys</div>
  <div class="pl-keys" id="plKeys"></div>
  <div class="pl-meta"><div class="pl-bar"><div class="pl-fill" id="plFill"></div></div><div class="pl-pct" id="plPct">0%</div></div>
</div>
<div id="progress"></div>
<canvas id="wave"></canvas>
<div id="waveGlow"></div>

<nav id="nav">
  <a href="#home" class="brand"><span class="dot"></span>PianoClip</a>
  <div class="navlinks" id="navlinks">
    <a href="#mission">Mission</a>
    <a href="#plan">12-Week Plan</a>
    <a href="#moods">Moods</a>
    <a href="#stats">Stats</a>
    <a href="#queue">Queue</a>
    <a href="#tiktok">TikTok</a>
  </div>
  <a href="/overview" class="nav-cta">◆ Open Dashboard →</a>
</nav>

<header class="hero wrap" id="home">
  <span class="note" style="left:12%;top:22%">♪</span>
  <span class="note" style="left:78%;top:18%;animation-delay:1.4s">♫</span>
  <span class="note" style="left:64%;top:40%;animation-delay:2.6s">♩</span>
  <span class="note" style="left:30%;top:52%;animation-delay:.8s">♬</span>
  <span class="note" style="left:88%;top:56%;animation-delay:3.4s">♪</span>
  <div class="eyebrow"><span class="pulse"></span><span id="heroEyebrow">Loading…</span></div>
  <h1 class="hero-title">
    <span class="line"><span>Quiet piano.</span></span>
    <span class="line"><span><em>Loud growth.</em></span></span>
  </h1>
  <p class="hero-sub">PianoClip is a solo creator studio that turns lamp-lit piano performances into a growing audience — a disciplined 12-week plan, live analytics on every clip, and one reviewed click from render to social.</p>
  <div class="hero-actions">
    <a href="#mission" class="btn btn-primary">See how it works ↓</a>
    <a href="/overview" class="btn btn-ghost">Open the dashboard →</a>
  </div>
  <div class="keyboard-shell">
    <div class="keyboard-label"><span>◂ Play me — hover or click the keys</span><span id="notename">— · —</span></div>
    <div class="keyboard" id="keyboard"></div>
  </div>
</header>

<section class="wrap" id="mission">
  <div class="sec-tag reveal">What we do</div>
  <h2 class="sec-title reveal d1">A studio that treats every clip like <em>an experiment.</em></h2>
  <p class="lede reveal d2">Most creators post and hope. PianoClip runs a loop: record, publish, measure what actually moves views, then let the data pick the next mood-word title, the next post time, the next clip to amplify. The music stays human — the growth gets engineered.</p>
  <div class="mission-grid">
    <div class="mcard reveal d1"><div class="num">01 / CAPTURE</div><h3>Every performance, catalogued</h3><p id="mCapture">Each piano clip is rendered, given a single mood-word title, and scored the moment it goes live.</p><div class="glyph">♪</div></div>
    <div class="mcard reveal d2"><div class="num">02 / LEARN</div><h3>The data picks the winners</h3><p id="mLearn">Which mood word lands? Which post hour travels? The dashboard surfaces top clips and best times.</p><div class="glyph">↗</div></div>
    <div class="mcard reveal d3"><div class="num">03 / AMPLIFY</div><h3>One clip, every platform</h3><p>Top clips flow into a cross-post queue with captions and hashtags pre-written — reviewed, then pushed to TikTok in a single click the moment the audit clears.</p><div class="glyph">▶</div></div>
  </div>
  <div class="statstrip">
    <div class="stat reveal d1"><div class="n" id="statViews" data-count="0">0</div><div class="l">Total YouTube views</div><div class="d up" id="statViewsD">▲ across public clips</div></div>
    <div class="stat reveal d2"><div class="n" id="statClips" data-count="0">0</div><div class="l">Clips published</div><div class="d up">▲ ~90 / week</div></div>
    <div class="stat reveal d3"><div class="n" id="statLikes" data-count="0">0</div><div class="l">Total likes</div><div class="d up" id="statLikesD">▲ comments too</div></div>
    <div class="stat reveal d4"><div class="n" id="statAvg" data-count="0">0</div><div class="l">Avg. views / clip</div><div class="d neu" id="statAvgD">median —</div></div>
  </div>
</section>

<section class="statement wrap"><p id="stmt" data-text="Every clip is a small experiment in what makes people |stay|."></p></section>

<section class="wrap" id="plan">
  <div class="sec-tag reveal">The commitment</div>
  <h2 class="sec-title reveal d1">The <em>12-week plan.</em></h2>
  <p class="lede reveal d2" id="planLede">Twelve weeks of deliberate posting — building the habit, learning the algorithm, and gathering the data that shapes everything after. Here's the whole arc, out in the open.</p>
  <div class="timeline reveal d2" id="timeline"><div class="track" id="track"></div></div>
  <div class="phase-legend reveal d3">
    <span><i class="dotc" style="background:var(--green)"></i>Completed</span>
    <span><i class="dotc" style="background:var(--blue)"></i>Current week</span>
    <span><i class="dotc" style="background:var(--ink-3);border:2px solid var(--ivory-dim)"></i>Upcoming</span>
  </div>
</section>

<section class="wrap" id="moods">
  <div class="sec-tag reveal">The vocabulary</div>
  <h2 class="sec-title reveal d1">Fifteen <em>moods.</em> One keyboard.</h2>
  <p class="lede reveal d2">Every title is a single mood word — and the data says which ones travel. Slide through them, ranked by average views per clip.</p>
  <div class="moods-wrap reveal d2">
    <div class="mood-slider" id="moodTrack"></div>
    <div class="mood-nav"><button id="moodPrev" aria-label="Previous moods">←</button><button id="moodNext" aria-label="Next moods">→</button></div>
    <div class="mood-hint">Drag, swipe, or use the arrows — the page keeps scrolling normally.</div>
  </div>
</section>

<section class="wrap" id="stats">
  <div class="sec-tag reveal">Statistics</div>
  <h2 class="sec-title reveal d1">Live <em>performance</em> across the channel.</h2>
  <p class="lede reveal d2">The same numbers that drive our decisions — nothing hidden. Pulled straight from the dashboard.</p>
  <div class="chart-grid">
    <div class="panel reveal d1">
      <h3>Views by week</h3><div class="sub">Real weekly YouTube views by project week, then a gentle projection</div>
      <div class="chart-box"><canvas id="viewsChart"></canvas></div>
      <div class="datanote"><span class="live"></span><span id="dataStamp">Live · pulled from PianoDashboard</span> · <a class="taplink" href="/stats">Open full stats →</a></div>
    </div>
    <div class="panel reveal d2">
      <h3>Best mood words</h3><div class="sub">Avg. views per clip, by title word</div>
      <div class="chart-box sm"><canvas id="moodChart"></canvas></div>
    </div>
  </div>
  <div class="chart-grid" style="grid-template-columns:1fr 1.4fr;margin-top:22px">
    <div class="panel reveal d1">
      <h3>Best time to post</h3><div class="sub">Avg. views by scheduled hour</div>
      <div class="chart-box sm"><canvas id="hourChart"></canvas></div>
      <div class="datanote"><a class="taplink" href="/data-science">Explore the data-science tab →</a></div>
    </div>
    <div class="panel reveal d2">
      <h3>Top clips of the 12 weeks</h3><div class="sub">Ranked by views · mood-word titles</div>
      <div class="chart-box"><canvas id="topClipsChart"></canvas></div>
    </div>
  </div>
</section>

<section class="wrap" id="queue">
  <div class="sec-tag reveal">The queue</div>
  <h2 class="sec-title reveal d1">Next up, ready to <em>fly.</em></h2>
  <p class="lede reveal d2">The real top-performing clips, staged with a caption and hashtags already written. Copy a caption, or send it to the TikTok drafts inbox.</p>
  <div class="queue-grid" id="queueGrid"></div>
  <div class="reveal d3" style="margin-top:34px">
    <a href="/tiktok-candidates" class="btn btn-primary">◆ Open the Daily Top 3 →</a>
    <p class="lede" style="margin-top:14px;font-size:15px">The dashboard's daily podium: the top clips from every day — ready to send to TikTok.</p>
  </div>
</section>

<section class="wrap" id="tiktok">
  <div class="sec-tag reveal">Cross-platform</div>
  <h2 class="sec-title reveal d1">From render to <em>TikTok</em>, in one review.</h2>
  <p class="lede reveal d2">A dedicated TikTok surface — separate from the YouTube data — tracking every post and the exact loop that gets a clip live.</p>
  <div class="tt-grid">
    <div class="tt-stats reveal d1">
      <div class="tt-stat"><div class="n" id="ttPosts" data-count="0">0</div><div class="l">Posts published</div></div>
      <div class="tt-stat"><div class="n" id="ttViews" data-count="0">0</div><div class="l">Total views</div></div>
      <div class="tt-stat"><div class="n" id="ttLikes" data-count="0">0</div><div class="l">Likes</div></div>
      <div class="tt-stat"><div class="n" id="ttShares" data-count="0">0</div><div class="l">Shares</div></div>
      <div class="tt-badge" id="ttBadge">⏳ Connect TikTok and refresh on the TikTok Stats tab — captions auto-fill and stats populate here.</div>
    </div>
    <div class="panel reveal d2">
      <h3>The posting loop</h3><div class="sub">Reviewed by a human, every time</div>
      <ul class="flow">
        <li><span class="step">1</span><div><h4>Surface the top clip</h4><p>The dashboard ranks clips by views and stages the strongest one.</p></div></li>
        <li><span class="step">2</span><div><h4>Auto-write the caption</h4><p>Mood-word title + the channel hashtag set — editable in one line.</p></div></li>
        <li><span class="step">3</span><div><h4>Send to drafts</h4><p>One click drops the clip into the TikTok inbox as a draft to review.</p></div></li>
        <li><span class="step">4</span><div><h4>Post &amp; track</h4><p>Publish, then the Stats tab pulls live views, likes, comments &amp; shares.</p></div></li>
      </ul>
      <div class="datanote" style="margin-top:18px"><a class="taplink" href="/tiktok-stats">Open TikTok Stats →</a> · <a class="taplink" href="/tiktok-candidates">TikTok Candidates →</a></div>
    </div>
  </div>
</section>

<section class="wrap cta">
  <div class="reveal">
    <h2 id="ctaWeek">The <em>song</em> keeps building.</h2>
    <p class="lede" style="margin:0 auto 34px">Follow along as the plan plays out — every clip, every number, out in the open.</p>
    <div class="hero-actions" style="justify-content:center;animation:none;opacity:1">
      <a href="https://www.youtube.com/@dustin.nghiem" target="_blank" rel="noopener" class="btn btn-primary">Watch on YouTube</a>
      <a href="#home" class="btn btn-ghost">Back to top ↑</a>
    </div>
  </div>
</section>

<footer class="wrap">
  <div class="foot-top">
    <div>
      <a href="#home" class="brand" style="font-size:22px"><span class="dot"></span>PianoClip</a>
      <p class="foot-blurb">A solo piano studio by Dustin Nghiem — lamp-lit performances, measured in data, published daily across YouTube and TikTok.</p>
      <div class="foot-tabs">
        <a href="/overview">Overview</a><a href="/stats">Stats</a><a href="/tracker">Tracker</a>
        <a href="/tiktok-candidates">TikTok Candidates</a><a href="/tiktok-stats">TikTok Stats</a>
        <a href="/experiment">Experiment</a><a href="/data-science">Data Science</a>
      </div>
    </div>
    <div>
      <div class="social-label" style="margin-bottom:14px"><div class="h">Follow the journey</div><div class="s" id="footWeek">New clips daily</div></div>
      <div class="socials">
        <a class="yt" href="https://www.youtube.com/@dustin.nghiem" target="_blank" rel="noopener" aria-label="YouTube"><svg viewBox="0 0 24 24"><path d="M23.5 6.2a3 3 0 0 0-2.1-2.1C19.5 3.5 12 3.5 12 3.5s-7.5 0-9.4.6A3 3 0 0 0 .5 6.2 31 31 0 0 0 0 12a31 31 0 0 0 .5 5.8 3 3 0 0 0 2.1 2.1c1.9.6 9.4.6 9.4.6s7.5 0 9.4-.6a3 3 0 0 0 2.1-2.1A31 31 0 0 0 24 12a31 31 0 0 0-.5-5.8zM9.5 15.5v-7l6.3 3.5-6.3 3.5z"/></svg></a>
        <a class="tt" href="https://www.tiktok.com/@dustinspiano" target="_blank" rel="noopener" aria-label="TikTok"><svg viewBox="0 0 24 24"><path d="M16.6 5.8a5 5 0 0 1-3-2.8h-3v11.9a2.9 2.9 0 1 1-2.9-2.9c.3 0 .6 0 .9.1V6.9a6 6 0 1 0 5 5.9V9a8 8 0 0 0 4.7 1.5V7.4a5 5 0 0 1-1.7-1.6z"/></svg></a>
        <a class="ig" href="https://www.instagram.com/dustinspiano" target="_blank" rel="noopener" aria-label="Instagram"><svg viewBox="0 0 24 24"><path d="M12 2.2c3.2 0 3.6 0 4.9.1 1.2.1 1.8.3 2.2.4.6.2 1 .5 1.4.9.4.4.7.8.9 1.4.1.4.3 1 .4 2.2.1 1.3.1 1.7.1 4.9s0 3.6-.1 4.9c-.1 1.2-.3 1.8-.4 2.2-.2.6-.5 1-.9 1.4-.4.4-.8.7-1.4.9-.4.1-1 .3-2.2.4-1.3.1-1.7.1-4.9.1s-3.6 0-4.9-.1c-1.2-.1-1.8-.3-2.2-.4-.6-.2-1-.5-1.4-.9-.4-.4-.7-.8-.9-1.4-.1-.4-.3-1-.4-2.2C2.2 15.6 2.2 15.2 2.2 12s0-3.6.1-4.9c.1-1.2.3-1.8.4-2.2.2-.6.5-1 .9-1.4.4-.4.8-.7 1.4-.9.4-.1 1-.3 2.2-.4C8.4 2.2 8.8 2.2 12 2.2zm0 1.9c-3.1 0-3.5 0-4.7.1-1.1.1-1.7.2-2.1.4-.5.2-.9.4-1.3.8-.4.4-.6.8-.8 1.3-.2.4-.3 1-.4 2.1-.1 1.2-.1 1.6-.1 4.7s0 3.5.1 4.7c.1 1.1.2 1.7.4 2.1.2.5.4.9.8 1.3.4.4.8.6 1.3.8.4.2 1 .3 2.1.4 1.2.1 1.6.1 4.7.1s3.5 0 4.7-.1c1.1-.1 1.7-.2 2.1-.4.5-.2.9-.4 1.3-.8.4-.4.6-.8.8-1.3.2-.4.3-1 .4-2.1.1-1.2.1-1.6.1-4.7s0-3.5-.1-4.7c-.1-1.1-.2-1.7-.4-2.1-.2-.5-.4-.9-.8-1.3-.4-.4-.8-.6-1.3-.8-.4-.2-1-.3-2.1-.4-1.2-.1-1.6-.1-4.7-.1zm0 3.2a4.7 4.7 0 1 1 0 9.4 4.7 4.7 0 0 1 0-9.4zm0 7.7a3 3 0 1 0 0-6 3 3 0 0 0 0 6zm6-7.9a1.1 1.1 0 1 1-2.2 0 1.1 1.1 0 0 1 2.2 0z"/></svg></a>
      </div>
    </div>
  </div>
  <div class="foot-bottom">
    <div>© 2026 PianoClip · Dustin Nghiem</div>
    <div>YouTube @dustin.nghiem · TikTok @dustinspiano · Instagram @dustinspiano</div>
  </div>
</footer>

<div class="toast" id="toast">Caption copied ✓</div>

<script>
const D = /*__DATA__*/{};
const RM = (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches) || false;
function fmt(n){return (n||0).toLocaleString();}
function fmtK(n){n=n||0;return n>=1000?(Math.round(n/100)/10)+'K':(''+n);}
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}

/* progress + nav solidify */
const prog=document.getElementById('progress'),nav=document.getElementById('nav');
addEventListener('scroll',()=>{const h=document.documentElement,sc=h.scrollTop/(h.scrollHeight-h.clientHeight||1);prog.style.width=(sc*100)+'%';nav.classList.toggle('solid',h.scrollTop>60);},{passive:true});

/* active nav */
const navA=[...document.querySelectorAll('#navlinks a')];
const secObs=new IntersectionObserver(es=>{es.forEach(e=>{if(e.isIntersecting){navA.forEach(a=>a.classList.toggle('active',a.getAttribute('href')==='#'+e.target.id));}});},{rootMargin:'-45% 0px -50% 0px'});
['mission','plan','moods','stats','queue','tiktok'].forEach(id=>{const el=document.getElementById(id);if(el)secObs.observe(el)});

/* reveal */
const rObs=new IntersectionObserver(es=>{es.forEach(e=>{if(e.isIntersecting){e.target.classList.add('in');rObs.unobserve(e.target)}})},{threshold:.15});
document.querySelectorAll('.reveal').forEach(el=>rObs.observe(el));

/* parallax notes */
if(!RM)addEventListener('scroll',()=>{const y=scrollY;document.querySelectorAll('.note').forEach((n,i)=>{n.style.transform=`translateY(${y*(.06+i*.02)}px)`;});},{passive:true});

/* counters */
function animateCount(el){const target=+el.dataset.count;if(RM){el.textContent=target.toLocaleString();return;}let t0=performance.now();const dur=1500;
  function tick(t){const p=Math.min((t-t0)/dur,1),e=1-Math.pow(1-p,3);el.textContent=Math.round(target*e).toLocaleString();if(p<1)requestAnimationFrame(tick);else el.textContent=target.toLocaleString();}
  requestAnimationFrame(tick);}
const cObs=new IntersectionObserver(es=>{es.forEach(e=>{if(e.isIntersecting){animateCount(e.target);cObs.unobserve(e.target)}})},{threshold:.6});
function wireCounters(){document.querySelectorAll('[data-count]').forEach(el=>cObs.observe(el));}

/* ---------- inject live data ---------- */
(function(){
  document.getElementById('heroEyebrow').textContent='Week '+(D.week||0)+' of '+(D.total_weeks||12)+' · '+fmt(D.clip_count)+' clips live · '+fmtK(D.total_views)+' views';
  const set=(id,v)=>{const el=document.getElementById(id);if(el)el.dataset.count=v;};
  set('statViews',D.total_views);set('statClips',D.clip_count);set('statLikes',D.total_likes);set('statAvg',D.avg_views);
  document.getElementById('statViewsD').textContent='▲ across '+fmt(D.clip_count)+' public clips';
  document.getElementById('statLikesD').textContent='▲ '+fmt(D.total_comments)+' comments';
  document.getElementById('statAvgD').textContent='median '+fmt(D.median_views);
  set('ttPosts',D.tiktok.posts);set('ttViews',D.tiktok.views);set('ttLikes',D.tiktok.likes);set('ttShares',D.tiktok.shares);
  const topMoods=D.moods.slice(0,3).map(m=>m.mood);
  const bestHour=(D.best_hours.slice().sort((a,b)=>b.avg-a.avg)[0]||{}).label||'—';
  document.getElementById('mLearn').textContent='Which mood word lands? Which post hour travels? The dashboard surfaces top clips and best times — right now '+topMoods.join(', ')+' lead, and '+bestHour+' outperforms.';
  const ord=['zero','One','Two','Three','Four','Five','Six','Seven','Eight','Nine','Ten','Eleven','Twelve'];
  const w=(D.week||0);
  document.getElementById('planLede').textContent="Twelve weeks of deliberate posting — building the habit, learning the algorithm, and gathering the data that shapes everything after. We're in Week "+w+" of "+(D.total_weeks||12)+", and the timeline below tracks it live.";
  document.getElementById('ctaWeek').innerHTML=(ord[w]||w)+' week'+(w===1?'':'s')+' in.<br>The <em>song</em> keeps building.';
  document.getElementById('footWeek').textContent='New clips daily · Week '+w+' of '+(D.total_weeks||12);
  if(D.tiktok.posts>0){const b=document.getElementById('ttBadge');b.className='tt-badge ok';b.textContent='✓ '+fmt(D.tiktok.posts)+' posts tracked · '+fmt(D.tiktok.views)+' views · '+fmt(D.tiktok.likes)+' likes.';}
  const stamp=document.getElementById('dataStamp');if(stamp)stamp.textContent='Live · pulled from PianoDashboard, week '+w;
})();

/* ---------- 12 week plan timeline ---------- */
(function(){
  const CURRENT=(D.week||0),phaseColor={'Foundation':'var(--violet)','Rhythm':'var(--blue)','Scale':'var(--cyan)','Harvest':'var(--green)'};
  const track=document.getElementById('track');
  D.weeks.forEach((wk,i)=>{const n=i+1,c=document.createElement('div');
    c.className='wkcard'+(n<CURRENT?' done':'')+(n===CURRENT?' now':'');
    c.innerHTML='<div class="bead"></div><div class="wk">WEEK '+String(n).padStart(2,'0')+'</div><h4 style="color:'+phaseColor[wk[0]]+'">'+wk[0]+'</h4><p>'+wk[1]+'</p>';
    track.appendChild(c);});
  requestAnimationFrame(()=>{const tl=document.getElementById('timeline'),now=track.querySelector('.now');if(now)tl.scrollLeft=now.offsetLeft-tl.clientWidth/2+now.clientWidth/2;});
})();

/* ---------- queue (real top clips, real TikTok post form) ---------- */
(function(){
  const HASH=D.hashtags.join(' '), EMO=(D.title_emoji==null?'🍃':D.title_emoji);
  const qg=document.getElementById('queueGrid');
  D.top_clips.slice(0,3).forEach((c,i)=>{
    const cap=[c.mood,EMO,HASH].filter(Boolean).join(' '), capEsc=esc(cap), file=c.id+'.mp4';
    const bars=Array.from({length:9},()=>'<i style="animation-delay:'+(Math.random()*1.4).toFixed(2)+'s"></i>').join('');
    const el=document.createElement('div');el.className='clip reveal d'+(i+1);
    el.innerHTML='<div class="thumb"><div class="keys">'+bars+'</div><span class="mood">'+esc(c.mood)+'</span><span class="badge">'+esc(c.id)+'.mp4</span><span class="rank">'+esc(c.rank)+'</span></div>'
      +'<div class="body"><div class="title">'+esc(c.mood)+(EMO?' '+EMO:'')+'</div>'
      +'<div class="cap">'+capEsc+'</div>'
      +'<div class="metrics"><span>Views <b>'+fmt(c.views)+'</b></span><span>Likes <b>'+fmt(c.likes)+'</b></span></div>'
      +'<div class="clip-actions">'
      +'<button class="pill copy" data-cap="'+capEsc+'">Copy caption</button>'
      +'<form method="post" action="/tiktok/post" data-owner-only>'
      +'<input type="hidden" name="clip_filename" value="'+esc(file)+'">'
      +'<input type="hidden" name="caption" value="'+capEsc+'">'
      +'<button type="submit" class="pill tt">Send to TikTok ▶</button>'
      +'</form></div></div>';
    qg.appendChild(el);rObs.observe(el);});
  const toast=document.getElementById('toast');
  function showToast(m){toast.textContent=m;toast.classList.add('show');clearTimeout(toast._t);toast._t=setTimeout(()=>toast.classList.remove('show'),2200);}
  qg.addEventListener('click',e=>{const cp=e.target.closest('.copy');
    if(cp){const t=cp.dataset.cap;if(navigator.clipboard)navigator.clipboard.writeText(t);cp.textContent='Copied ✓';cp.classList.add('copied');showToast('Caption copied ✓');setTimeout(()=>{cp.textContent='Copy caption';cp.classList.remove('copied')},1800);}});
})();

/* ---------- charts ---------- */
(function(){
  if(typeof Chart==='undefined')return;
  const CIVORY='#9fb0d6',grid={color:'rgba(160,185,255,.08)'};
  Chart.defaults.color=CIVORY;Chart.defaults.font.family="'Figtree',-apple-system,sans-serif";
  const anim=RM?false:undefined;
  function grad(ctx,c1,c2){const g=ctx.createLinearGradient(0,0,0,300);g.addColorStop(0,c1);g.addColorStop(1,c2);return g;}

  const wv=D.weekly_views;
  let li=-1;wv.forEach((w,i)=>{if(w.actual)li=i;});
  const actual=wv.map(w=>w.actual?w.views:null);
  const baseV=li>=0?(actual[li]||actual[li-1]||actual[li-2]||0):0;
  const proj=wv.map((w,i)=>i<li?null:Math.round(baseV*(1+0.07*(i-li))));
  const labels=wv.map(w=>'W'+w.week);
  const vc=document.getElementById('viewsChart').getContext('2d');
  new Chart(vc,{type:'line',data:{labels:labels,datasets:[
    {label:'Actual views',data:actual,borderColor:'#4d84ff',backgroundColor:grad(vc,'rgba(77,132,255,.4)','rgba(77,132,255,0)'),fill:true,tension:.4,borderWidth:3,pointRadius:3,pointBackgroundColor:'#79a5ff',spanGaps:false},
    {label:'Projected',data:proj,borderColor:'rgba(162,115,255,.6)',borderDash:[6,6],fill:false,tension:.4,borderWidth:2,pointRadius:0}
  ]},options:{animation:anim,responsive:true,maintainAspectRatio:false,plugins:{legend:{labels:{usePointStyle:true,boxWidth:8}}},scales:{x:{grid:grid},y:{grid:grid,ticks:{callback:v=>v>=1000?(v/1000)+'k':v}}}}});

  const topMoods=D.moods.slice(0,7);
  const mc=document.getElementById('moodChart').getContext('2d');
  new Chart(mc,{type:'bar',data:{labels:topMoods.map(m=>m.mood),datasets:[{data:topMoods.map(m=>m.avg),borderRadius:8,backgroundColor:grad(mc,'#2fe6d6','#a273ff')}]},
    options:{animation:anim,responsive:true,maintainAspectRatio:false,plugins:{legend:{display:false}},scales:{x:{grid:{display:false}},y:{grid:grid}}}});

  const hrs=D.best_hours;const hmax=Math.max.apply(null,hrs.map(h=>h.avg).concat([1]));
  const hc=document.getElementById('hourChart').getContext('2d');
  new Chart(hc,{type:'bar',data:{labels:hrs.map(h=>h.label),datasets:[{data:hrs.map(h=>h.avg),borderRadius:8,
    backgroundColor:hrs.map(h=>h.avg>=hmax*0.98?'#37e28b':(h.avg>=hmax*0.85?'#2fe6d6':'#4d84ff'))}]},
    options:{animation:anim,responsive:true,maintainAspectRatio:false,plugins:{legend:{display:false}},scales:{x:{grid:{display:false}},y:{grid:grid}}}});

  const tops=D.top_clips.slice(0,6);
  const tcc=document.getElementById('topClipsChart').getContext('2d');
  new Chart(tcc,{type:'bar',data:{labels:tops.map(c=>c.mood+' · '+c.id.replace('clip_','').replace(/^0+/,'')),datasets:[{data:tops.map(c=>c.views),borderRadius:8,backgroundColor:grad(tcc,'#4d84ff','#a273ff')}]},
    options:{animation:anim,indexAxis:'y',responsive:true,maintainAspectRatio:false,plugins:{legend:{display:false}},scales:{x:{grid:grid},y:{grid:{display:false}}}}});
})();

/* ---------- moods slider (FIX b: self-contained, no scroll hijack) ---------- */
(function(){
  const track=document.getElementById('moodTrack');if(!track)return;
  track.innerHTML=D.moods.map((m,i)=>{
    const spark=Array.from({length:12},()=>'<i style="height:'+Math.round(20+Math.random()*80)+'%"></i>').join('');
    return '<div class="mood-card'+(i===0?' lead':'')+'">'
      +'<div><div class="rank">#'+(i+1)+' · ranked by avg views</div><div class="word">'+esc(m.mood)+'</div></div>'
      +'<div><div class="bignum">'+fmt(m.avg)+'</div><div class="lbl">avg views · '+m.n+' clips · '+fmt(m.total)+' total</div>'
      +'<div class="spark">'+spark+'</div></div></div>';
  }).join('');
  const prev=document.getElementById('moodPrev'),next=document.getElementById('moodNext');
  function step(){const card=track.querySelector('.mood-card');return card?card.getBoundingClientRect().width+22:280;}
  function updateBtns(){const max=track.scrollWidth-track.clientWidth-2;prev.disabled=track.scrollLeft<=2;next.disabled=track.scrollLeft>=max;}
  prev.addEventListener('click',()=>track.scrollBy({left:-step()*1.2,behavior:'smooth'}));
  next.addEventListener('click',()=>track.scrollBy({left:step()*1.2,behavior:'smooth'}));
  track.addEventListener('scroll',updateBtns,{passive:true});updateBtns();addEventListener('resize',updateBtns);
  /* pointer drag-to-scroll (mouse) — never touches vertical page scroll */
  let down=false,sx=0,sl=0,moved=0;
  track.addEventListener('pointerdown',e=>{if(e.pointerType==='touch')return;down=true;moved=0;sx=e.clientX;sl=track.scrollLeft;track.classList.add('dragging');track.setPointerCapture(e.pointerId);});
  track.addEventListener('pointermove',e=>{if(!down)return;const dx=e.clientX-sx;moved=Math.max(moved,Math.abs(dx));track.scrollLeft=sl-dx;});
  function end(){if(!down)return;down=false;track.classList.remove('dragging');updateBtns();}
  track.addEventListener('pointerup',end);track.addEventListener('pointercancel',end);track.addEventListener('pointerleave',end);
  track.addEventListener('click',e=>{if(moved>6){e.preventDefault();e.stopPropagation();}},true);
})();

/* ---------- hero piano ---------- */
(function(){
  let actx;
  function tone(freq){try{actx=actx||new (window.AudioContext||window.webkitAudioContext)();
    const o=actx.createOscillator(),g=actx.createGain();o.type='triangle';o.frequency.value=freq;o.connect(g);g.connect(actx.destination);
    const n=actx.currentTime;g.gain.setValueAtTime(.0001,n);g.gain.exponentialRampToValueAtTime(.10,n+.012);g.gain.exponentialRampToValueAtTime(.0001,n+1.5);
    o.start(n);o.stop(n+1.6);}catch(e){}}
  const kb=document.getElementById('keyboard'),nn=document.getElementById('notename');
  const whites=[['C',261.63],['D',293.66],['E',329.63],['F',349.23],['G',392.00],['A',440.00],['B',493.88],['C',523.25],['D',587.33],['E',659.25],['F',698.46],['G',783.99],['A',880.00],['B',987.77],['C',1046.50]];
  const blackAfter={0:['C#',277.18],1:['D#',311.13],3:['F#',369.99],4:['G#',415.30],5:['A#',466.16],7:['C#',554.37],8:['D#',622.25],10:['F#',739.99],11:['G#',830.61],12:['A#',932.33]};
  const NW=whites.length;
  function pressK(el,label,freq){tone(freq);nn.textContent=label+' · '+freq.toFixed(0)+'Hz';el.classList.add('on');setTimeout(()=>el.classList.remove('on'),150);}
  whites.forEach((w,i)=>{const k=document.createElement('div');k.className='wkey';k.dataset.i=i;
    k.addEventListener('mouseenter',()=>pressK(k,w[0],w[1]));k.addEventListener('click',()=>pressK(k,w[0],w[1]));kb.appendChild(k);});
  const bkeys=[];
  Object.entries(blackAfter).forEach(([idx,val])=>{const b=document.createElement('div');b.className='bkey';b.dataset.idx=idx;
    b.addEventListener('mouseenter',()=>pressK(b,val[0],val[1]));b.addEventListener('click',()=>pressK(b,val[0],val[1]));kb.appendChild(b);bkeys.push({el:b,idx:+idx});});
  function layoutKeys(){const W=kb.clientWidth/NW;
    kb.querySelectorAll('.wkey').forEach((k,i)=>{k.style.left=(i*W)+'px';k.style.width=W+'px';});
    const bw=W*0.62;bkeys.forEach(b=>{b.el.style.width=bw+'px';b.el.style.left=((b.idx+1)*W-bw/2)+'px';});}
  layoutKeys();new ResizeObserver(layoutKeys).observe(kb);addEventListener('resize',layoutKeys);
})();

/* ---------- statement scroll reveal ---------- */
(function(){
  const el=document.getElementById('stmt');if(!el)return;
  el.innerHTML=el.dataset.text.split(' ').map(w=>w.startsWith('|')?'<span class="w"><em>'+w.replace(/\|/g,'')+'</em></span>':'<span class="w">'+w+'</span>').join(' ');
  const spans=[...el.querySelectorAll('.w')];
  if(RM){spans.forEach(s=>s.style.opacity=1);return;}
  function upd(){const r=el.getBoundingClientRect(),vh=innerHeight;const p=Math.max(0,Math.min(1,(vh-r.top)/(vh+r.height*.6)));const active=p*spans.length*1.5;spans.forEach((s,i)=>s.style.opacity=i<active?1:.14);}
  addEventListener('scroll',upd,{passive:true});addEventListener('resize',upd);upd();
})();

/* ---------- preloader ---------- */
(function(){
  const wrap=document.getElementById('preload'),keys=document.getElementById('plKeys');
  function finish(){if(wrap)wrap.classList.add('done');document.body.classList.remove('loading');wireCounters();}
  if(RM||!wrap||!keys){finish();return;}
  const pat=['w','b','w','b','w','w','b','w','b','w','b','w','w','b','w','b','w','w','b','w','b','w'];
  const els=[];pat.forEach(t=>{const k=document.createElement('div');k.className='pk'+(t==='b'?' blk':'');keys.appendChild(k);els.push(k);});
  const ws=els.filter(e=>!e.classList.contains('blk'));
  const fill=document.getElementById('plFill'),pct=document.getElementById('plPct');
  let i=0;const total=ws.length;
  (function stp(){
    if(i<total){const k=ws[i];k.classList.add('lit');const idx=els.indexOf(k);if(els[idx+1]&&els[idx+1].classList.contains('blk'))els[idx+1].classList.add('lit');i++;
      const p=Math.round(i/total*100);if(fill)fill.style.width=p+'%';if(pct)pct.textContent=p+'%';setTimeout(stp,120);}
    else{if(fill)fill.style.width='100%';if(pct)pct.textContent='100%';setTimeout(finish,360);}
  })();
  setTimeout(finish,6000);
})();

/* ---------- FIX (a): flowing waveform — slow ocean drift, fades behind content ---------- */
(function(){
  const cv=document.getElementById('wave');if(!cv)return;const ctx=cv.getContext('2d');
  let W,H,DPR;
  function resize(){DPR=Math.min(window.devicePixelRatio||1,2);W=cv.clientWidth;H=cv.clientHeight;cv.width=W*DPR;cv.height=H*DPR;ctx.setTransform(DPR,0,0,DPR,0,0);}
  resize();addEventListener('resize',resize);
  const LINES=26;
  let t=0,energy=0,lastY=window.scrollY;
  function frame(){
    t+=0.004+energy*0.010;      /* FIX (a): slow, calm ocean drift (was 0.022) */
    energy*=0.92;
    ctx.clearRect(0,0,W,H);
    ctx.globalCompositeOperation='lighter';
    const cx=W*0.5,band=Math.min(W*0.24,260);   /* wider ribbon so it's clearly visible behind the hero */
    for(let i=0;i<LINES;i++){
      const p=i/(LINES-1);ctx.beginPath();
      const amp=band*(0.30+0.70*p);
      const phase=t*(1+p*0.6)+p*6.283;
      for(let y=0;y<=H;y+=6){
        const n=y/H,env=Math.pow(Math.sin(n*Math.PI),0.72);
        const x=cx+env*amp*Math.sin(n*6.0*Math.PI+phase)+env*amp*0.5*Math.sin(n*3.0*Math.PI-phase*0.7);
        y===0?ctx.moveTo(x,y):ctx.lineTo(x,y);
      }
      const g=ctx.createLinearGradient(0,0,0,H);
      g.addColorStop(0,'rgba(47,230,214,0.30)');g.addColorStop(0.5,'rgba(77,132,255,0.34)');g.addColorStop(1,'rgba(162,115,255,0.30)');
      ctx.strokeStyle=g;ctx.lineWidth=1.4;ctx.stroke();
    }
    ctx.globalCompositeOperation='source-over';
    requestAnimationFrame(frame);
  }
  frame();
  /* fade the wave to a faint glow once past the hero so it never competes with data */
  function fade(){const vh=innerHeight;const o=Math.max(0.16,1-(window.scrollY/(vh*1.1))*0.85);cv.style.opacity=o.toFixed(3);}
  fade();
  addEventListener('scroll',()=>{const dy=Math.abs(window.scrollY-lastY);lastY=window.scrollY;energy=Math.min(1.0,energy+dy*0.003);fade();},{passive:true});
})();
</script>
</body>
</html>'''


LANDING_WEEK_PLAN = [
    ["Foundation", "Set the daily schedule and the single mood-word title formula."],
    ["Foundation", "Batch-record clips; build the render + auto-upload pipeline."],
    ["Foundation", "Establish the baseline stats dashboard and tracking."],
    ["Rhythm", "Daily posting in full swing — 90+ clips a week."],
    ["Rhythm", "Double down on winning mood words, cut the weak titles."],
    ["Rhythm", "Reupload plan — refresh underperformers, open the TikTok loop."],
    ["Scale", "Push top clips to TikTok daily once the Direct Post audit clears."],
    ["Scale", "A/B the mood word and post-time framing on new uploads."],
    ["Scale", "Lean into the best-performing clip styles (DREAM, MIDNIGHT, SERENE)."],
    ["Harvest", "Compile the 12-week analysis: what worked, what did not."],
    ["Harvest", "Lock the playbook from twelve weeks of real data."],
    ["Harvest", "Hand the learnings to what comes next — the felt-piano channel."],
]


def render_dashboard() -> str:
    """The scrollable showpiece landing page (new design), wired to live data."""
    data = landing_page_data()
    data["weeks"] = LANDING_WEEK_PLAN
    data_json = json.dumps(data)
    return (
        _LANDING_TEMPLATE
        .replace("__FONTHEAD__", FONT_HEAD)
        .replace("/*__DATA__*/{}", "/*__DATA__*/" + data_json)
    )


# ---------------------------------------------------------------------------
# OVERVIEW  (/overview)
# ---------------------------------------------------------------------------
# Uploads the chosen videos via XHR so we can show a live % progress bar and,
# on completion, confirm the files actually landed in the input folder (reading
# the saved count the server reports back) before clipping kicks off.
UPLOAD_PROGRESS_SCRIPT = r"""<script>
(function(){
  var f=document.getElementById('upform'); if(!f) return;
  var file=document.getElementById('upfile'), prog=document.getElementById('upprog'),
      bar=document.getElementById('upbar'), msg=document.getElementById('upmsg');
  f.addEventListener('submit', function(e){
    e.preventDefault();
    if(!file || !file.files || !file.files.length){
      // No new file picked in the uploader — the videos are already sitting in the
      // input folder (dropped in via Finder), so start clipping them instead of
      // doing a stray page navigation back to the landing page.
      prog.style.display='block'; bar.style.width='100%';
      bar.style.background='linear-gradient(90deg,#37e28b,#4d84ff)';
      msg.style.color=''; msg.textContent='Clipping the videos already in your input folder…';
      var cx=new XMLHttpRequest();
      cx.open('POST','/clip-only');
      cx.setRequestHeader('X-Requested-With','fetch');
      cx.setRequestHeader('Content-Type','application/x-www-form-urlencoded');
      cx.onload=function(){
        var cr={}; try{ cr=JSON.parse(cx.responseText); }catch(err){}
        if(cr.ok){ msg.style.color='var(--green)'; msg.textContent='✓ '+(cr.message||'Clipping started for your input videos.'); }
        else { bar.style.background='#ff5c9d'; msg.style.color='#ff5c9d'; msg.textContent='Could not start clipping. Please try again.'; }
      };
      cx.onerror=function(){ bar.style.background='#ff5c9d'; msg.style.color='#ff5c9d'; msg.textContent='Could not start clipping — check the connection and try again.'; };
      cx.send('redirect_to=/overview');
      return;
    }
    var xhr=new XMLHttpRequest();
    xhr.open('POST','/upload');
    xhr.setRequestHeader('X-Requested-With','fetch');
    prog.style.display='block'; bar.style.width='0%';
    bar.style.background='linear-gradient(90deg,#37e28b,#4d84ff)';
    msg.style.color=''; msg.textContent='Uploading… 0%';
    xhr.upload.onprogress=function(ev){
      if(ev.lengthComputable){
        var p=Math.round(ev.loaded/ev.total*100);
        bar.style.width=p+'%';
        msg.textContent = p<100 ? ('Uploading… '+p+'%') : 'Saving to input folder…';
      }
    };
    xhr.onload=function(){
      var r={}; try{ r=JSON.parse(xhr.responseText); }catch(err){}
      bar.style.width='100%';
      if(r.ok && r.saved>0){
        msg.style.color='var(--green)';
        msg.textContent='✓ '+r.saved+' file'+(r.saved>1?'s':'')+' in input folder ('+r.input_count+' total) · clipping started';
        var ic=document.getElementById('inputCount'); if(ic) ic.textContent=r.input_count;
        file.value='';
        // No page reload: the live status poller picks up the clipping run,
        // shows progress, and patches the counts in place.
      } else {
        bar.style.background='#ff5c9d';
        msg.style.color='#ff5c9d';
        msg.textContent = (xhr.status===413) ? 'File is over the upload limit. Move it into the input folder in Finder, then press the button with no file chosen.' : ((r && r.message) ? r.message : 'No valid .mp4/.mov files were saved.');
      }
    };
    xhr.onerror=function(){
      bar.style.background='#ff5c9d'; msg.style.color='#ff5c9d';
      msg.textContent='Upload failed — check the connection and try again.';
    };
    xhr.send(new FormData(f));
  });
})();
</script>"""


def render_overview() -> str:
    status = build_status()
    latest_rows = latest_video_stats()
    total_views = sum(parse_stat_int(r.get("view_count", "")) for r in latest_rows)
    hours = best_posting_hours()
    best_hour = str(hours[0]["hour"]) if hours else "—"
    delta = _today_views_delta()
    running = bool(status["run"]["running"])
    stats_running = bool(status["run"].get("stats_running"))
    input_count = int(status["input_count"])
    clip_count = int(status["clip_count"])
    uploaded_today = _uploaded_today_count()

    now = datetime.now(ZoneInfo(config.TIMEZONE))
    future = sorted(
        [r for r in build_queue_rows() if (p := parse_iso_datetime(r.get("scheduled_publish_time", ""))) and p > now],
        key=lambda r: parse_iso_datetime(r.get("scheduled_publish_time", "")),
    )
    next_post = html.escape(future[0]["display_time"]) if future else "None scheduled"

    rows1d = chart_view_gains("1d")
    labels = [str(r.get("label", "")) for r in rows1d]
    data = [int(r.get("views", 0)) for r in rows1d]
    colors = ["#a273ff" if r.get("fill") else "#37e28b" for r in rows1d]
    chart_svg = svg_bar_chart(labels, data, colors)

    log_lines = live_dashboard_log_lines(40)
    log_html = "".join(
        f'<div class="ln {_log_line_class(l[8:].lstrip())}"><span class="t">{html.escape(l[:5])}</span>'
        f'{html.escape(_pretty_log_message(l[8:180].lstrip()))}</div>'
        for l in log_lines
    ) or '<div class="skel" style="width:82%"></div><div class="skel" style="width:64%"></div><div class="skel" style="width:73%"></div>'

    # Confirm-modal facts: how many clips a full run would upload, and the first
    # publish slot the scheduler would give them.
    pending = count_pending_clips()
    staged = count_staged_clips()
    run_mode = upload_run_mode()
    # How many of the pending clips this run can actually take: one day's free
    # slots (config.SCHEDULE_HORIZON_DAYS). None when the cap is switched off.
    try:
        daily_cap = scheduler.daily_slot_capacity()
    except Exception:  # noqa: BLE001 - the button must render even if this fails
        daily_cap = None
    try:
        first_slot = format_queue_time(generate_schedule(1)[0].isoformat()) if pending else ""
    except Exception:  # noqa: BLE001 - a scheduling hiccup must not break the page
        first_slot = ""
    quota = quota_status()
    quota_pct = min(100, round(int(quota["used"]) / int(quota["cap"]) * 100))
    if quota["exhausted"]:
        quota_txt = f'{quota["used"]} of {quota["cap"]} · daily limit hit'
        quota_cls = " hot"
    elif int(quota["remaining"]) <= max(1, int(quota["cap"]) // 10):
        quota_txt = f'{quota["used"]} of {quota["cap"]} · {quota["remaining"]} left'
        quota_cls = " warn"
    else:
        quota_txt = f'{quota["used"]} of {quota["cap"]} · {quota["remaining"]} left'
        quota_cls = ""
    busy = running or stats_running

    run_progress = (
        f'<div class="runprog{" on" if busy else ""}" id="runProg">'
        '<div class="track"><div class="fill indet" id="runFill"></div></div>'
        '<div class="lbl"><span id="runLabel">'
        + ("Run in progress…" if running else ("Refreshing YouTube stats…" if stats_running else ""))
        + '</span>'
        '<form class="inline" action="/stop" method="post" data-owner-only id="stopForm"'
        + ('' if running else ' style="display:none"') +
        '><input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn stop" type="submit">■ Stop</button></form>'
        '</div></div>'
    )
    quota_meter = (
        '<div class="quota" data-owner-only>'
        '<div class="qrow"><span class="ql">YouTube uploads today</span>'
        f'<span class="qv{quota_cls}" id="quotaTxt">{quota_txt}</span></div>'
        f'<div class="track"><div class="fill{" hot" if quota["exhausted"] else ""}" id="quotaFill" style="width:{quota_pct}%"></div></div>'
        '</div>'
    )
    log_feed = (
        '<div class="logwrap" data-owner-only>'
        '<div class="logbar"><span class="ll">Live activity log</span>'
        '<span class="lastrun" id="lastRun"></span>'
        '<button type="button" id="logFullBtn">⛶ Expand</button></div>'
        f'<div class="log" id="liveLog">{log_html}</div></div>'
    )
    confirm_modal = (
        '<div class="modal-back" id="runModal" data-owner-only>'
        '<div class="modal"><h3>Start Clip + Upload?</h3>'
        '<p class="sub" id="runModalText"></p>'
        '<div class="modal-actions">'
        '<button class="btn" type="button" id="runCancel">Cancel</button>'
        '<button class="btn primary" type="button" id="runConfirm">Yes, start the run</button>'
        '</div></div></div>'
    )

    body = (
        '<div class="row r-2 mt">'
        '<div class="panel"><p class="eyebrow" style="color:var(--muted)">Total channel views</p>'
        f'<div class="hero-num" data-live="total_views">{total_views:,}</div>'
        f'<div class="sub" style="margin-top:8px">+<b style="color:var(--green)" data-live="today_views">{delta:,}</b> overnight · best hour <b style="color:var(--green)">{html.escape(best_hour)}</b> · today’s gains below</div>'
        f'{chart_svg}</div>'
        '<div class="panel"><h3>Live activity</h3>'
        + run_progress + quota_meter +
        '<div class="now-card" style="margin-top:14px"><div class="big-np"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg></div>'
        f'<div><b style="font-size:15px" id="liveState">{"Pipeline running…" if running else ("Refreshing YouTube stats…" if stats_running else "Pipeline idle · ready")}</b><div class="sub" style="margin-top:2px">Drop videos in input, then Clip + Upload</div></div></div>'
        '<form id="upform" class="upzone" action="/upload" method="post" enctype="multipart/form-data" data-owner-only>'
        '<input type="hidden" name="upload_action" value="upload_and_clip">'
        '<input id="upfile" type="file" name="videos" accept=".mp4,.mov" multiple style="color:var(--muted);font-size:12px;margin-bottom:10px"><br>'
        + content_type_select_html(
            "background:rgba(255,255,255,.06);color:var(--text);border:1px solid rgba(255,255,255,.16);"
            "border-radius:8px;padding:7px 10px;font-size:12px;margin-bottom:12px;max-width:260px"
        ) +
        '<button class="btn primary" type="submit">Upload &amp; clip</button>'
        '<div id="upprog" style="display:none;margin-top:12px">'
        '<div style="height:9px;border-radius:6px;background:rgba(255,255,255,.09);overflow:hidden">'
        '<div id="upbar" style="height:100%;width:0%;background:linear-gradient(90deg,#37e28b,#4d84ff);transition:width .15s"></div></div>'
        '<div id="upmsg" class="sub" style="margin-top:7px;font-size:12px">Uploading… 0%</div></div>'
        '</form>'
        + log_feed + '</div>'
        '</div>'
        '<div class="row r-4 mt">'
        f'<div class="chip"><div class="l">Input videos</div><div class="v" id="inputCount" data-live="input_count">{input_count}</div></div>'
        f'<div class="chip"><div class="l">Clips ready</div><div class="v" data-live="clip_count">{clip_count:,}</div></div>'
        f'<div class="chip"><div class="l">Next post</div><div class="v" style="font-size:15px" data-live-text="next_post">{next_post}</div></div>'
        f'<div class="chip"><div class="l">Uploaded today</div><div class="v" data-live="uploaded_today">{uploaded_today}</div></div>'
        '</div>'
        + confirm_modal + UPLOAD_PROGRESS_SCRIPT
    )
    pill_label = "Running" if running else ("Refreshing stats…" if stats_running else "Ready")
    ready = '<span class="pill ready"><span class="d"></span><span id="livePill">' + pill_label + '</span></span>'
    top_actions = ready + (
        f'<form class="inline" action="/run" method="post" data-owner-only id="runForm" '
        f'data-pending="{len(pending)}" data-first-slot="{html.escape(first_slot)}" '
        f'data-cap="{daily_cap if daily_cap is not None else ""}" '
        f'data-upload-mode="{run_mode}" data-staged="{len(staged)}">'
        '<input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn primary" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 5v14M5 12h14"/></svg>Clip + Upload</button></form>'
        '<form class="inline" action="/refresh-stats" method="post" data-owner-only><input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-3-6.7M21 4v5h-5"/></svg>Refresh</button></form>'
    )
    return render_page(
        "overview", "Mission Control", "Overview",
        "Your whole Shorts studio at a glance.", body,
        top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
# YOUTUBE STATS  (/stats)
# ---------------------------------------------------------------------------
def render_stats_page(selected_range: str = "1d", *_ignore, **_kw) -> str:
    latest_rows = latest_video_stats()
    total_views = sum(parse_stat_int(r.get("view_count", "")) for r in latest_rows)
    total_likes = sum(parse_stat_int(r.get("like_count", "")) for r in latest_rows)
    total_comments = sum(parse_stat_int(r.get("comment_count", "")) for r in latest_rows)
    engagement = ((total_likes + total_comments) / total_views * 100) if total_views else 0.0
    tracked = len(latest_rows)
    delta = _today_views_delta()
    uploads = count_upload_records()
    clips_ready = int(build_status()["clip_count"])
    uploaded_today = _uploaded_today_count()

    rows1w = chart_view_gains("1w")
    labels = [str(r.get("label", "")) for r in rows1w]
    data = [int(r.get("views", 0)) for r in rows1w]
    colors = ["#37e28b"] * len(data)
    chart_svg = svg_bar_chart(labels, data, colors)

    def kpi(cls, lab, val, delta_txt, dcolor="", live="", spark=""):
        style = f' style="color:{dcolor}"' if dcolor else ""
        live_attr = f' data-live="{live}"' if live else ""
        return (
            f'<div class="kpi {cls}"><div class="lab">{lab}</div><div class="val"{live_attr}>{val}</div>'
            f'<div class="d"{style}>{delta_txt}</div>{spark}</div>'
        )

    views_7d = [int(r.get("views", 0)) for r in rows1w]
    kpis = (
        '<div class="row r-4 mt">'
        + kpi("kc-g", "Total Views", f"{total_views:,}", f'▲ <span data-live="today_views">{delta:,}</span> today',
              live="total_views", spark=svg_sparkline(views_7d, "#37e28b"))
        + kpi("kc-b", "Tracked Clips", f"{tracked:,}", f'<span data-live="clip_count">{clips_ready:,}</span> clips ready')
        + kpi("kc-t", "Upload Records", f"{uploads:,}", f'▲ <span data-live="uploaded_today">{uploaded_today}</span> today',
              live="upload_records", spark=svg_sparkline(_uploads_last_7_days(), "#2fe6d6"))
        + kpi("kc-a", "Engagement", f"{engagement:.2f}%", f"{total_likes:,} likes · {total_comments:,} comments", "var(--faint)")
        + '</div>'
    )

    # top performers
    ranked = sorted(latest_rows, key=lambda r: parse_stat_int(r.get("view_count", "")), reverse=True)[:6]
    top_rows = []
    for i, r in enumerate(ranked, 1):
        cap = _cap(r.get("title", ""), r.get("clip_filename", ""))
        top_rows.append(
            f'<div class="lead"><div class="rk">{i}</div><div class="nm"><b>{cap}</b><small>{html.escape(r.get("clip_filename", ""))}</small></div>'
            f'<div class="nu"><b>{parse_stat_int(r.get("view_count", "")):,}</b><small>{parse_stat_int(r.get("like_count", "")):,} likes</small></div></div>'
        )
    top_html = "".join(top_rows) or '<p class="sub">No ranked videos yet.</p>'

    # piano-key hours
    hours = best_posting_hours()[:8]
    maxv = max((float(h["average_views"]) for h in hours), default=1) or 1
    pk = "".join(
        f'<div class="pk {"best" if i == 0 else ""}"><div class="v">{float(h["average_views"]):,.0f}</div>'
        f'<div class="col" style="height:{max(6, round(float(h["average_views"]) / maxv * 100))}%"></div><div class="h">{html.escape(str(h["hour"]))}</div></div>'
        for i, h in enumerate(hours)
    )

    # upcoming queue log
    from collections import Counter
    qrows = build_queue_rows()
    counts = Counter(queue_status(r.get("status", ""), r.get("scheduled_publish_time", "")) for r in qrows)
    now = datetime.now(ZoneInfo(config.TIMEZONE))
    upcoming = sorted(
        [r for r in qrows if (p := parse_iso_datetime(r.get("scheduled_publish_time", ""))) and p > now],
        key=lambda r: parse_iso_datetime(r.get("scheduled_publish_time", "")),
    )[:8]
    play = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>'
    qlog_rows = []
    for i, r in enumerate(upcoming):
        np = play if i == 0 else f'<b style="font-size:13px">{i + 1}</b>'
        cap = _cap(r.get("title", ""), r.get("clip_filename", ""))
        qlog_rows.append(
            f'<div class="set"><div class="np">{np}</div>'
            f'<div class="mid"><b>{cap}</b><small>{html.escape(r.get("clip_filename", ""))}</small></div>'
            f'<div class="time">{html.escape(r.get("display_time", ""))}</div><span class="badge sch">Scheduled</span></div>'
        )
    qlog = "".join(qlog_rows) or '<p class="sub">Nothing scheduled ahead.</p>'

    ds_btn = '<a class="btn" href="/data-science"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h16M4 18h10"/></svg>Data-Science Tracker</a>'

    body = (
        kpis
        + '<div class="row r-2 mt">'
        f'<div class="panel"><h3>Views gained · last 7 days</h3>{chart_svg}</div>'
        f'<div class="panel"><h3>Top performers</h3>{top_html}</div>'
        '</div>'
        f'<div class="panel mt"><h3>Best posting hours <span style="color:var(--faint);font-weight:600;font-size:12px">· taller key = more avg views</span></h3><div class="pk-wrap">{pk}</div></div>'
        '<div class="panel mt"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:12px">'
        '<h3 style="margin:0">Upcoming queue <span style="color:var(--faint);font-weight:600;font-size:12px">· next tracks cued to post</span></h3>'
        f'<span style="color:var(--muted);font-size:12.5px;font-weight:700"><span style="color:var(--green)">{counts.get("uploaded", 0)}</span> uploaded · <span style="color:var(--blue)">{counts.get("scheduled", 0)}</span> scheduled</span></div>'
        f'{qlog}</div>'
    )
    top_actions = ds_btn + (
        '<form class="inline" action="/refresh-stats" method="post" data-owner-only><input type="hidden" name="redirect_to" value="/stats">'
        '<button class="btn primary" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-3-6.7M21 4v5h-5"/></svg>Refresh Stats</button></form>'
    )
    return render_page(
        "stats", "Performance Center", "YouTube Stats",
        "Where and when your clips actually land.", body,
        top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
# TIKTOK CANDIDATES  (/tiktok-candidates)
# ---------------------------------------------------------------------------
TIKTOK_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 18V5l3-1v10"/><circle cx="6" cy="18" r="3"/><path d="M14 7c1.5 2 4 2.5 6 2.5"/></svg>'
DOWNLOAD_CLIP_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>'

# Hashtags appended to every TikTok caption. Edit this line to change them.
TIKTOK_HASHTAGS = "#piano #pianocover #relaxingmusic #pianomusic #fyp"


def tiktok_caption(title: str, clip_filename: str = "") -> str:
    """Build a TikTok caption from the clip's (best) YouTube title + hashtags.

    Used as the Direct Post `title` once the audit is approved, and shown with a
    Copy button on each candidate card so it can be pasted when finishing drafts
    manually today.
    """
    base = _clean_title(title, clip_filename).strip()
    return f"{base}\n\n{TIKTOK_HASHTAGS}" if base else TIKTOK_HASHTAGS


def render_tiktok_candidates_page(selected_date: str = "") -> str:
    _ = selected_date
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    medal = ["\U0001f947", "\U0001f948", "\U0001f949"]
    cls = ["gold", "silver", "bronze"]

    def download_btn(clip_filename: str) -> str:
        if not clip_filename:
            return ''
        exists = (config.CLIPS_DIR / clip_filename).exists()
        if not exists:
            return '<div class="sub" style="margin-top:12px;font-size:11.5px">clip file not on disk</div>'
        href = "/clips/" + quote(clip_filename)
        return (
            f'<a class="btn primary" href="{html.escape(href)}" download '
            'style="width:100%;justify-content:center;margin-top:12px">'
            + DOWNLOAD_CLIP_ICON + 'Download clip</a>'
        )

    tiktok_connected = tiktok.is_connected()

    def post_btn(clip_filename: str, caption: str, compact: bool = False) -> str:
        # Owner-only per-clip action, shown under every clip. When an account is
        # connected it uploads the clip to the creator's TikTok inbox as a DRAFT
        # via /tiktok/post (that form is hidden from public viewers by CSS); the
        # creator finishes and posts from the TikTok app. When not connected it
        # routes the owner through Connect first. `compact` renders a small inline
        # button for the archive rows. All variants carry data-owner-only.
        if not clip_filename or not (config.CLIPS_DIR / clip_filename).exists():
            return ''
        label = 'Send' if compact else 'Send to TikTok'
        icon = '' if compact else TIKTOK_ICON
        if compact:
            btn_style = 'padding:4px 10px;font-size:12px'
            wrap_style = 'display:inline'
        else:
            btn_style = 'width:100%;justify-content:center'
            wrap_style = 'margin-top:8px;width:100%'
        if not tiktok_connected:
            a_style = btn_style if compact else 'width:100%;justify-content:center;margin-top:8px'
            return (
                f'<a class="btn" data-owner-only href="/tiktok/connect" style="{a_style}" '
                f'title="Connect your TikTok account first">{icon}{label}</a>'
            )
        return (
            f'<form class="inline" action="/tiktok/post" method="post" data-owner-only '
            "onsubmit=\"return confirm('Send this clip to your TikTok inbox as a draft? "
            "You will finish the caption and post it from the TikTok app.');\" "
            f'style="{wrap_style}">'
            f'<input type="hidden" name="clip_filename" value="{html.escape(clip_filename)}">'
            f'<input type="hidden" name="caption" value="{html.escape(caption)}">'
            f'<button class="btn" type="submit" style="{btn_style}">{icon}{label}</button>'
            '</form>'
        )

    def caption_box(title: str, clip_filename: str, compact: bool = False) -> str:
        # Shows the generated caption (best YouTube title + hashtags) with a Copy
        # button, so it can be pasted when finishing a draft in the TikTok app.
        # Owner-only. Becomes the auto caption once Direct Post is audited.
        cap = tiktok_caption(title, clip_filename)
        cap_attr = html.escape(cap)
        copy_js = (
            "navigator.clipboard.writeText(this.getAttribute('data-cap'));"
            "var t=this.textContent;this.textContent='Copied';"
            "setTimeout(function(b){return function(){b.textContent=t}}(this),1300);"
        )
        if compact:
            return (
                f'<button class="btn" type="button" data-owner-only data-cap="{cap_attr}" '
                f'style="padding:4px 10px;font-size:12px" onclick="{copy_js}">Copy caption</button>'
            )
        preview = html.escape(cap.replace("\n\n", "  "))
        return (
            '<div data-owner-only style="margin-top:8px;text-align:left">'
            f'<div class="sub" style="font-size:11.5px;line-height:1.4;white-space:normal;'
            f'opacity:.8;margin-bottom:5px">{preview}</div>'
            f'<button class="btn" type="button" data-cap="{cap_attr}" '
            f'style="width:100%;justify-content:center;padding:5px 10px;font-size:12px" '
            f'onclick="{copy_js}">Copy caption</button>'
            '</div>'
        )

    all_days = tiktok_candidate_days()
    blocks = []
    for day in all_days:
        try:
            d = datetime.fromisoformat(str(day["date"])).date()
        except ValueError:
            continue
        if (today - d).days > 6:
            continue
        cand = list(day["candidates"])[:3]
        pods = []
        for i, c in enumerate(cand):
            title = _cap(str(c["title"]), str(c["clip_filename"]))
            clip_fn = str(c["clip_filename"])
            pods.append(
                f'<div class="pod {cls[i]}"><div class="medal">{medal[i]}</div><div class="w">{title}</div>'
                f'<div class="c">{html.escape(clip_fn)}</div>'
                f'<div class="met"><b>{int(c["views"]):,}</b> views · <b>{int(c["likes"]):,}</b> likes</div>'
                f'{download_btn(clip_fn)}{post_btn(clip_fn, _clean_title(str(c["title"]), clip_fn))}'
                f'{caption_box(str(c["title"]), clip_fn)}</div>'
            )
        while len(pods) < 3:
            pods.append('<div class="pod"><div class="met sub">—</div></div>')
        ordered = pods[1] + pods[0] + pods[2]
        age = (today - d).days
        if age == 0:
            qualifier = "Today"
        elif age == 1:
            qualifier = "Yesterday"
        else:
            qualifier = d.strftime("%A")  # weekday name for the rest of the week
        label = f'<b>{html.escape(qualifier)}</b> · {html.escape(format_stats_date(str(day["date"])))}'
        blocks.append(f'<div class="day-block"><h4>{label}</h4><div class="podium">{ordered}</div></div>')

    grid = "".join(blocks) or '<div class="panel"><div class="placeholder"><h3>No candidates in the past week</h3><div>Once clips have 24h of stats they appear here.</div></div></div>'

    # How-it-works strip: log in to TikTok, download a clip, post it yourself.
    how_panel = (
        '<div class="panel" style="margin-bottom:16px;display:flex;align-items:center;'
        'justify-content:space-between;gap:16px;flex-wrap:wrap">'
        '<div style="max-width:640px">'
        '<h3 style="margin:0 0 4px">Post them yourself, one tap at a time</h3>'
        '<span class="sub">Open the TikTok upload page and log in, then <b>Download clip</b> on any '
        'winner below and drag the file in. You decide what goes live — nothing posts automatically.</span>'
        '</div>'
        '<a class="btn primary" href="https://www.tiktok.com/tiktokstudio/upload" target="_blank" rel="noopener">'
        + TIKTOK_ICON + 'Open TikTok Upload</a>'
        '</div>'
    )

    # --- Owner-only TikTok connection panel + last-action banner -------------
    banner = ''
    if TIKTOK_RESULT.get("error"):
        banner = (
            '<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid #e5484d">'
            f'<b style="color:#e5484d">{html.escape(TIKTOK_RESULT["error"])}</b></div>'
        )
    elif TIKTOK_RESULT.get("message"):
        banner = (
            '<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid #30a46c">'
            f'<b style="color:#30a46c">{html.escape(TIKTOK_RESULT["message"])}</b></div>'
        )

    if tiktok_connected:
        disp = tiktok.connected_display()
        who = html.escape(disp.get("display_name") or "your TikTok account")
        connect_panel = (
            '<div class="panel" data-owner-only style="margin-bottom:16px;display:flex;'
            'align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap">'
            '<div style="max-width:640px">'
            f'<h3 style="margin:0 0 4px">Connected as {who} · draft upload is on</h3>'
            '<span class="sub">Hit <b>Send to TikTok</b> on any winner below and it uploads to your '
            'TikTok app as a <b>draft</b> — open TikTok, tap the notification, add a caption and post it '
            'when you want. Nothing goes live until you post it yourself.</span>'
            '</div>'
            '<a class="btn" href="/tiktok/disconnect">Disconnect</a>'
            '</div>'
        )
    else:
        connect_panel = (
            '<div class="panel" data-owner-only style="margin-bottom:16px;display:flex;'
            'align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap">'
            '<div style="max-width:640px">'
            '<h3 style="margin:0 0 4px">Connect your TikTok account</h3>'
            '<span class="sub">Authorize once to turn on one-click posting from this page. '
            f'Callback in use: <code>{html.escape(tiktok.redirect_uri())}</code></span>'
            '</div>'
            '<a class="btn primary" href="/tiktok/connect">' + TIKTOK_ICON + 'Connect TikTok</a>'
            '</div>'
        )

    # --- Collapsible full-history archive: top 5 winners per day -------------
    # Collapsed by default so it adds no visual noise and the browser doesn't
    # paint it until opened. Compact text rows (no video players) keep it fast.
    arch_days = []
    for day in all_days:
        cands = list(day["candidates"])[:5]
        if not cands:
            continue
        try:
            day_label = datetime.fromisoformat(str(day["date"])).date().strftime("%a · %b %d, %Y")
        except ValueError:
            day_label = str(day["date"])
        rows = []
        for i, c in enumerate(cands):
            clip_fn = str(c["clip_filename"])
            title = html.escape(_clean_title(str(c["title"]), clip_fn))
            exists = bool(clip_fn) and (config.CLIPS_DIR / clip_fn).exists()
            if exists:
                dl = (
                    f'<a class="btn" href="/clips/{quote(clip_fn)}" download '
                    'style="padding:4px 10px;font-size:12px">Download</a>'
                )
                post = post_btn(clip_fn, _clean_title(str(c["title"]), clip_fn), compact=True)
                cap = caption_box(str(c["title"]), clip_fn, compact=True)
            else:
                dl = '<span class="sub" style="font-size:11px">no file</span>'
                post = ''
                cap = ''
            rows.append(
                '<div style="display:flex;align-items:center;gap:10px;padding:7px 0;'
                'border-bottom:1px solid rgba(128,128,128,.18)">'
                f'<span style="width:26px;opacity:.6;font-weight:700">#{i + 1}</span>'
                '<span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;'
                f'white-space:nowrap">{title}</span>'
                f'<span class="sub" style="white-space:nowrap;font-size:12px">'
                f'{int(c["views"]):,} views · {int(c["likes"]):,} likes</span>'
                f'<span style="display:flex;gap:6px;flex-shrink:0">{dl}{post}{cap}</span>'
                '</div>'
            )
        arch_days.append(
            '<div style="margin:14px 0 4px;font-weight:700">' + html.escape(day_label) + '</div>'
            + ''.join(rows)
        )
    archive = ''
    if arch_days:
        archive = (
            '<details class="panel" style="margin-top:16px">'
            '<summary style="cursor:pointer;font-weight:700;font-size:15px">'
            'All past candidates · top 5 per day, full history</summary>'
            '<div class="sub" style="margin:6px 0 4px">Every winner ever, oldest days below newest. '
            'Post any of them privately with one tap — collapsed by default so it stays out of the way.</div>'
            + ''.join(arch_days)
            + '</details>'
        )

    body = banner + connect_panel + how_panel + grid + archive
    top_actions = (
        '<a class="btn" href="https://www.tiktok.com/tiktokstudio/upload" target="_blank" rel="noopener">'
        + TIKTOK_ICON + 'Open TikTok</a>'
        '<a class="btn" href="/tiktok-candidates.csv"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>Download CSV</a>'
    )
    return render_page(
        "tiktok", "YouTube winners → TikTok", "TikTok Candidates",
        "The daily podium of clips worth reposting — download a winner and post it to TikTok yourself.",
        body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
# TIKTOK STATS  (/tiktok-stats)   — separate from the YouTube data
# ---------------------------------------------------------------------------
TIKTOK_STATS_FILE = config.CREDENTIALS_DIR / "tiktok_video_stats.json"


def _tt_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def read_tiktok_video_stats() -> dict:
    """Read the cached TikTok video-stats snapshot: {fetched_at, videos:[...]}."""
    try:
        return json.loads(TIKTOK_STATS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_tiktok_video_stats(videos: list) -> dict:
    """Persist a fresh TikTok video-stats snapshot (kept separate from YouTube)."""
    snap = {
        "fetched_at": datetime.now(ZoneInfo(config.TIMEZONE)).isoformat(),
        "videos": list(videos or []),
    }
    TIKTOK_STATS_FILE.parent.mkdir(parents=True, exist_ok=True)
    TIKTOK_STATS_FILE.write_text(json.dumps(snap, indent=2), encoding="utf-8")
    return snap


def render_tiktok_stats_page() -> str:
    """Dedicated TikTok metrics page — kept fully separate from YouTube stats."""
    connected = tiktok.is_connected()
    snap = read_tiktok_video_stats()
    videos = list(snap.get("videos", []) or [])
    videos.sort(key=lambda v: _tt_int(v.get("view_count")), reverse=True)

    banner = ''
    if TIKTOK_RESULT.get("error"):
        banner = ('<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid #e5484d">'
                  f'<b style="color:#e5484d">{html.escape(TIKTOK_RESULT["error"])}</b></div>')
    elif TIKTOK_RESULT.get("message"):
        banner = ('<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid #30a46c">'
                  f'<b style="color:#30a46c">{html.escape(TIKTOK_RESULT["message"])}</b></div>')

    if not connected:
        body = banner + (
            '<div class="panel"><div class="placeholder"><h3>Connect TikTok to see your stats</h3>'
            '<div>Once your TikTok account is connected, refresh to pull view, like, comment and share '
            'counts for the videos you have posted. This data is stored separately from your YouTube stats.</div>'
            '<a class="btn primary" data-owner-only href="/tiktok/connect" style="margin-top:12px">'
            + TIKTOK_ICON + 'Connect TikTok</a></div></div>'
        )
        return render_page(
            "tiktokstats", "TikTok analytics", "TikTok Stats",
            "Views, likes and engagement on the clips you have posted to TikTok.", body,
        )

    tot_views = sum(_tt_int(v.get("view_count")) for v in videos)
    tot_likes = sum(_tt_int(v.get("like_count")) for v in videos)
    tot_comments = sum(_tt_int(v.get("comment_count")) for v in videos)
    tot_shares = sum(_tt_int(v.get("share_count")) for v in videos)
    chips = (
        '<div class="row r-4 mt" style="grid-template-columns:repeat(5,1fr)">'
        f'<div class="chip"><div class="l">Posts</div><div class="v">{len(videos):,}</div></div>'
        f'<div class="chip"><div class="l">Views</div><div class="v">{tot_views:,}</div></div>'
        f'<div class="chip"><div class="l">Likes</div><div class="v">{tot_likes:,}</div></div>'
        f'<div class="chip"><div class="l">Comments</div><div class="v">{tot_comments:,}</div></div>'
        f'<div class="chip"><div class="l">Shares</div><div class="v">{tot_shares:,}</div></div>'
        '</div>'
    )

    if videos:
        head = (
            '<tr style="text-align:left;border-bottom:1px solid rgba(128,128,128,.25)">'
            '<th style="padding:8px 6px">Video</th><th style="padding:8px 6px">Views</th>'
            '<th style="padding:8px 6px">Likes</th><th style="padding:8px 6px">Comments</th>'
            '<th style="padding:8px 6px">Shares</th><th style="padding:8px 6px">Posted</th></tr>'
        )
        rows = []
        for v in videos:
            raw_title = str(v.get("title") or v.get("video_description") or "").strip()
            title = html.escape(raw_title[:80] or "(no caption)")
            url = html.escape(str(v.get("share_url") or "#"))
            try:
                ct = _tt_int(v.get("create_time"))
                posted = datetime.fromtimestamp(ct, ZoneInfo(config.TIMEZONE)).strftime("%b %d, %Y") if ct else "—"
            except (ValueError, OSError, OverflowError):
                posted = "—"
            rows.append(
                '<tr style="border-bottom:1px solid rgba(128,128,128,.12)">'
                f'<td style="padding:8px 6px;max-width:340px"><a href="{url}" target="_blank" rel="noopener">{title}</a></td>'
                f'<td style="padding:8px 6px"><b>{_tt_int(v.get("view_count")):,}</b></td>'
                f'<td style="padding:8px 6px">{_tt_int(v.get("like_count")):,}</td>'
                f'<td style="padding:8px 6px">{_tt_int(v.get("comment_count")):,}</td>'
                f'<td style="padding:8px 6px">{_tt_int(v.get("share_count")):,}</td>'
                f'<td style="padding:8px 6px" class="sub">{posted}</td></tr>'
            )
        table = (
            '<div class="panel mt"><h3>Your TikTok videos '
            '<span style="color:var(--faint);font-weight:600;font-size:12px">· sorted by views</span></h3>'
            '<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:14px">'
            f'<thead>{head}</thead><tbody>{"".join(rows)}</tbody></table></div></div>'
        )
    else:
        table = (
            '<div class="panel mt"><div class="placeholder"><h3>No TikTok videos yet</h3>'
            '<div>Once you have posted clips to this account, hit <b>Refresh TikTok stats</b> to pull them. '
            'Only public posts show up here.</div></div></div>'
        )

    fetched_note = ''
    if snap.get("fetched_at"):
        try:
            ft = datetime.fromisoformat(snap["fetched_at"]).strftime("%b %d, %Y %I:%M %p")
            fetched_note = f'<div class="sub" style="margin-top:10px">Last refreshed {html.escape(ft)}</div>'
        except ValueError:
            pass

    body = banner + chips + table + fetched_note
    top_actions = (
        '<form class="inline" action="/tiktok-stats/refresh" method="post" data-owner-only>'
        '<button class="btn primary" type="submit">Refresh TikTok stats</button></form>'
    )
    return render_page(
        "tiktokstats", "TikTok analytics", "TikTok Stats",
        "Views, likes and engagement on the clips you have posted to TikTok — separate from your YouTube data.",
        body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
# VIDEO TRACKER  (/tracker)
# ---------------------------------------------------------------------------
def _recent_tracker_clips(limit: int = 14) -> list:
    rows = [r for r in build_queue_rows() if r.get("youtube_video_id") and r.get("status") == "uploaded"]
    rows.sort(key=lambda r: r.get("upload_time", ""), reverse=True)
    views = {r.get("youtube_video_id", ""): parse_stat_int(r.get("view_count", "")) for r in latest_video_stats()}
    out = []
    for r in rows[:limit]:
        vid = r.get("youtube_video_id", "")
        out.append({
            "caption": _clean_title(r.get("title", ""), r.get("clip_filename", "")),
            "clip": r.get("clip_filename", ""), "vid": vid, "views": views.get(vid, 0),
        })
    return out


def render_tracker_page() -> str:
    clips = _recent_tracker_clips(14)
    project = summarize_project_dataset(read_project_dataset())
    cards = "".join(
        f'<a class="alb" href="https://www.youtube.com/shorts/{html.escape(c["vid"])}" target="_blank" rel="noopener">'
        f'<div class="cover" style="background-image:url(\'https://i.ytimg.com/vi/{html.escape(c["vid"])}/mqdefault.jpg\')">'
        '<span class="play"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg></span></div>'
        f'<div class="meta"><b>{html.escape(c["caption"])}</b><small>{html.escape(c["clip"])} · {c["views"]:,} views</small></div></a>'
        for c in clips
    ) or '<p class="sub">No uploaded clips yet.</p>'

    body = (
        '<div class="row r-4 mt" style="grid-template-columns:repeat(3,1fr)">'
        f'<div class="chip"><div class="l">Clips in library</div><div class="v">{int(build_status()["clip_count"]):,}</div></div>'
        f'<div class="chip"><div class="l">Tracked on YouTube</div><div class="v">{len(latest_video_stats()):,}</div></div>'
        f'<div class="chip"><div class="l">With 24h data</div><div class="v">{project.get("completed_24h", 0):,}</div></div>'
        '</div>'
        '<div class="panel mt"><h3>Recent clips <span style="color:var(--faint);font-weight:600;font-size:12px">· latest 14 · click a cover to watch on YouTube</span></h3>'
        f'<div class="lib">{cards}</div></div>'
    )
    top_actions = (
        '<a class="dlbtn" href="/tracker.csv" data-owner-only><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>Download tracker CSV</a>'
    )
    return render_page(
        "tracker", "Automation records", "Video Tracker · Library",
        "Every clip as an album — click any cover to open it on YouTube.", body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
def render_data_science_page(selected_week: str = "", selected_sort: str = "recent",
                             stats_page: int = 1, selected_range: str = "1d") -> str:
    section = render_project_tracker_section(selected_week, selected_sort, stats_page, selected_range)
    back = '<a class="btn" href="/stats"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 18l-6-6 6-6"/></svg>Back to Stats</a>'
    return render_page(
        "dsci", "Performance Center · Experiment data", "Data-Science Tracker",
        "Every clip tagged for the 12-week experiment — filter by week, sort, and export.",
        section, top_actions=back,
    )


def render_project_tracker_section(selected_week: str, selected_sort: str,
                                   stats_page: int, selected_range: str,
                                   base_path: str = "/data-science") -> str:
    rows = read_project_dataset()
    show_all = str(selected_week).strip().lower() == "all"
    if not show_all:
        selected_week = normalize_project_week(rows, selected_week)
    selected_sort = normalize_project_sort(selected_sort)
    summary = summarize_project_dataset(rows)

    def week_href(token: str) -> str:
        return f'{base_path}?project_week={token.replace(" ", "%20")}&project_sort={selected_sort}'

    weeks = planned_project_weeks()

    # Per-week cover = the highest-viewed clip's YouTube thumbnail, and clip counts.
    covers: dict[str, tuple[int, str]] = {}
    counts: dict[str, int] = {}
    for r in rows:
        wk = r.get("project_week", "")
        counts[wk] = counts.get(wk, 0) + 1
        vid = r.get("youtube_video_id", "")
        if vid:
            try:
                cv = int(float(r.get("current_views") or 0))
            except ValueError:
                cv = 0
            if wk not in covers or cv > covers[wk][0]:
                covers[wk] = (cv, vid)

    def phase_for(label: str) -> str:
        if label == "Week 0":
            return "Pre-project baseline"
        try:
            n = int(label.split()[1])
        except (IndexError, ValueError):
            return ""
        if n <= 2:
            return "Baseline"
        if n <= 4:
            return "Posting-time test"
        if n <= 6:
            return "Caption test"
        if n <= 8:
            return "Frequency test"
        return "Content type + capstone"

    pin = '<svg class="apin" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2C8.7 2 6 4.7 6 8c0 4.5 6 12 6 12s6-7.5 6-12c0-3.3-2.7-6-6-6zm0 8.5A2.5 2.5 0 1112 5a2.5 2.5 0 010 5.5z"/></svg>'
    note = '<svg viewBox="0 0 24 24" fill="#04140a"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>'

    def album_row(key: str, title: str, subtitle: str, count: int, cover_vid: str,
                  is_all: bool = False, future: bool = False) -> str:
        sel = (show_all and is_all) or (not show_all and key == selected_week and not is_all)
        cls = "arow" + (" sel" if sel else "") + (" all" if is_all else "") + (" future" if future else "")
        if is_all:
            cov = f'<div class="acov all">{note}</div>'
        elif cover_vid:
            cov = f'<div class="acov" style="background-image:url(\'https://i.ytimg.com/vi/{html.escape(cover_vid)}/mqdefault.jpg\')"></div>'
        else:
            cov = '<div class="acov empty"></div>'
        return (
            f'<a class="{cls}" href="{week_href("all" if is_all else key)}">{cov}'
            f'<div class="atx"><div class="att">{pin}{html.escape(title)}</div><div class="ast">{html.escape(subtitle)}</div></div>'
            f'<span class="acount">{count}</span></a>'
        )

    list_html = [album_row("all", "All weeks", f"Full experiment · {len(rows)} clips", len(rows), "", is_all=True)]
    for wk in weeks:
        c = counts.get(wk, 0)
        future = c == 0
        subtitle = "Upcoming" if future else f"{phase_for(wk)} · {c} clips"
        list_html.append(album_row(wk, wk, subtitle, c, covers.get(wk, (0, ""))[1], future=future))
    album_list = '<div class="ds-list">' + "".join(list_html) + '</div>'

    if show_all:
        filtered = list(rows)
    else:
        filtered = [r for r in rows if r.get("project_week") == selected_week] if selected_week else rows
    visible = sort_project_rows(filtered, selected_sort)
    total = len(visible)

    columns = [
        ("Week", "project_week", "plain"), ("Clip", "clip_id", "clip"), ("Platform", "platform", "plain"),
        ("Caption", "caption_word", "word"), ("Style", "caption_style", "plain"), ("Group", "posting_time_group", "plain"),
        ("Length", "clip_length_seconds", "secs"), ("Orientation", "video_orientation", "plain"),
        ("Content Type", "content_type", "plain"), ("Live Views", "current_views", "int"),
        ("Live Like Rate", "current_like_rate", "rate"), ("24h Views", "views_24h", "int"),
        ("24h Like Rate", "like_rate_24h", "rate"), ("High Performer", "high_performing", "flag"),
        ("Last Updated", "last_checked_at", "time"),
    ]

    def fmt(kind, value):
        raw = "" if value is None else str(value).strip()
        if raw == "":
            return "—"
        if kind == "int":
            try:
                return f"{int(float(raw)):,}"
            except ValueError:
                return html.escape(raw)
        if kind == "rate":
            try:
                return f"{float(raw) * 100:.2f}%"
            except ValueError:
                return html.escape(raw)
        if kind == "secs":
            try:
                return f"{float(raw):.0f}s"
            except ValueError:
                return html.escape(raw)
        if kind == "flag":
            return "★ Yes" if raw in ("1", "1.0", "True", "true") else "No"
        if kind == "time":
            parsed = parse_iso_datetime(raw)
            return parsed.strftime("%b %-d, %-I:%M %p") if parsed else html.escape(raw[:16])
        if kind == "word":
            return html.escape(raw[:22])
        return html.escape(raw)

    trs = []
    for r in visible:
        cells = []
        for _lab, key, kind in columns:
            css = ' class="clip"' if kind == "clip" else (' class="word"' if kind == "word" else "")
            cells.append(f"<td{css}>{fmt(kind, r.get(key, ''))}</td>")
        trs.append("<tr>" + "".join(cells) + "</tr>")
    tbody = "".join(trs) or f'<tr><td colspan="{len(columns)}" class="sub">No rows for this week yet.</td></tr>'
    thead = "".join(f"<th>{html.escape(lab)}</th>" for lab, _k, _kd in columns)
    scope = "all weeks" if show_all else html.escape(str(selected_week))

    downloads = (
        '<div class="top-actions" data-owner-only>'
        '<a class="btn" href="/project-data.csv"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>CSV (all weeks)</a>'
        '<a class="btn" href="/project-data.xlsx"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>XLSX (all weeks)</a></div>'
    )
    return (
        '<div class="panel mt"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:16px">'
        '<h3 style="margin:0">Experiment library <span style="color:var(--faint);font-weight:600;font-size:12px">· pick a week like a playlist</span></h3>'
        f'<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap"><span class="sub" style="margin:0">{scope} · {total:,} clips</span>{downloads}</div></div>'
        f'<div class="ds-split">{album_list}'
        f'<div class="ds-scroll"><table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table></div></div></div>'
    )


def tiktok_all_weeks_csv() -> str:
    import io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["stats_date", "rank", "clip_filename", "youtube_video_id", "caption", "views", "likes", "comments", "score", "like_rate_pct"])
    for day in tiktok_candidate_days():
        date_str = str(day["date"])
        for i, c in enumerate(list(day["candidates"]), 1):
            writer.writerow([
                date_str, i, c.get("clip_filename", ""), c.get("youtube_video_id", ""),
                _clean_title(str(c.get("title", "")), str(c.get("clip_filename", ""))),
                int(c.get("views", 0)), int(c.get("likes", 0)), int(c.get("comments", 0)),
                int(c.get("score", 0)), f'{float(c.get("like_rate", 0)):.2f}',
            ])
    return buf.getvalue()


def queue_csv() -> str:
    import io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["clip_filename", "youtube_video_id", "caption", "scheduled_slot", "status"])
    for r in sort_queue_rows(build_queue_rows(), "oldest"):
        writer.writerow([
            r.get("clip_filename", ""), r.get("youtube_video_id", ""),
            _clean_title(r.get("title", ""), r.get("clip_filename", "")),
            r.get("display_time", ""), queue_status(r.get("status", ""), r.get("scheduled_publish_time", "")),
        ])
    return buf.getvalue()


def _warm_history_index() -> None:
    """Build/sync the stats-history index BEFORE serving, then keep it fresh in
    the background so no page load ever pays for ingesting a new snapshot."""
    started = time.time()
    try:
        info = _history_store().info()
        logger.info(
            "History index ready: %s rows / %s snapshots / %s videos in %.1fs (index %.0f MB, CSV %.0f MB)",
            f"{info['rows']:,}", f"{info['snapshots']:,}", f"{info['videos']:,}", time.time() - started,
            info["index_bytes"] / 1e6, info["csv_bytes"] / 1e6,
        )
    except Exception:  # noqa: BLE001 - pages will surface the error; don't block startup
        logger.exception("History index warm-up failed")

    def _loop() -> None:
        while True:
            time.sleep(20)
            try:
                _history_store().ensure()
            except Exception:  # noqa: BLE001
                logger.exception("Background history sync failed")

    threading.Thread(target=_loop, name="history-index-sync", daemon=True).start()


def _start_weekly_exports() -> None:
    """Keep metadata/weekly_datasets/ current (one CSV pair per project week). Never fatal."""

    def later() -> None:
        time.sleep(20)  # let the first page loads finish before the one-time backfill
        try:
            from weekly_exports import start_background_exporter
            start_background_exporter()
        except Exception:
            logger.exception("Weekly dataset exporter could not start (dashboard is unaffected)")

    threading.Thread(target=later, name="weekly-exporter-start", daemon=True).start()


def run_server() -> None:
    """Start the local dashboard server."""
    ensure_directories()
    configure_logging()
    _warm_history_index()
    if not TEST_INSTANCE:
        start_snapshot_scheduler()
        _start_weekly_exports()
    else:
        logger.info("TEST INSTANCE on port %s: read-only, background polling disabled.", PORT)
    server = _DashboardServer((HOST, PORT), DashboardHandler)
    url = f"http://localhost:{PORT}/"
    logger.info("Dashboard running at %s", url)
    print(f"Dashboard running at {url}")
    print("Press Control+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("")
        print("Dashboard stopped.")
    finally:
        server.server_close()


# NOTE: the `if __name__ == "__main__"` entrypoint used to sit here. It now
# lives at the very bottom of this file, because everything below — the
# Midnight Lofi renderers, the Forecast models and the INSTALL block — must be
# defined before the server starts serving requests.


# ============================================================================
#  MIDNIGHT LOFI  —  presentation layer
#  ---------------------------------------------------------------------------
#  Merged into dashboard.py on 2026-07-24 from the reviewed :8010 preview
#  (formerly dashboard_lofi_main.py). Everything below is PRESENTATION only:
#  the illustrated night room, the frosted-glass panels, the crystal sakura
#  decor, the seven rebuilt tabs and the Forecast tab with its clip-level
#  models.
#
#  It reads the same data through the same loaders and posts through the same
#  TikTok OAuth flow as before — no route, no credential path and no data
#  read was changed by this merge.
#
#  The render_* functions defined above this line are the previous theme.
#  They are superseded by the *_l versions below and are kept only as a
#  one-line rollback: the INSTALL block at the very bottom of this file is
#  what decides which theme the app actually serves.
# ============================================================================


# ---------------------------------------------------------------------------
#  FONTS
# ---------------------------------------------------------------------------
FONT_HEAD_L = (
    '<link rel="icon" href="/favicon.ico" type="image/svg+xml">'
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?'
    'family=Figtree:wght@400;500;600;700;800;900&display=swap" rel="stylesheet" media="print" onload="this.media=\'all\'">'
    '<noscript><link href="https://fonts.googleapis.com/css2?'
    'family=Figtree:wght@400;500;600;700;800;900&display=swap" rel="stylesheet"></noscript>'
)

# dashboard.py's own type stack: Figtree for display, the Apple system font for UI.
_UI_STACK = ("-apple-system,BlinkMacSystemFont,'SF Pro Text','Figtree',"
             "'Helvetica Neue',Helvetica,Arial,sans-serif")
_DISP_STACK = "'Figtree',-apple-system,BlinkMacSystemFont,'SF Pro Display',sans-serif"

# ---------------------------------------------------------------------------
#  SHARED SHELL CSS  (all seven tabs; the landing page carries its own layer
#  built on the same variables so the whole site reads as one system)
# ---------------------------------------------------------------------------
STYLE_L = r"""<style>
:root{
  /* ground — deep forest / pine at night, never black, still legibly green */
  --paper:#05091a;--paper2:#03060f;
  /* cards — v2: CLEAR glass, not a blue sheet. The tint drops from .40 to .18
     and backdrop-filter does the work instead; what makes a surface read as
     glass is the blur + the lit top hairline, not the fill. The live app runs
     even clearer (--panel:rgba(110,140,255,.06)) but it has no illustrated
     room behind it, so .18 is the floor before body text starts to fight the
     artwork. --card-solid is the heavier surface reserved for the dense data
     tabs (tables, log, ds-scroll) where small type must stay crisp. */
  --card:rgba(20,34,78,.18);--card2:rgba(14,26,64,.24);--well:rgba(6,12,34,.30);
  --card-solid:rgba(12,22,58,.62);
  /* greens — light sage / fern for text on the dark ground */
  --ink:#eef3ff;--soft:#9fb0d6;--faint:#7f92bd;
  --sage:#8fb4ff;--moss:#37e28b;--fern:#5cf0a8;--mint:#303859;--leaf:#2fe6d6;
  /* the desk lamp — one warm amber/wood accent, now it GLOWS in the dark room */
  --amber:#ffc24b;--lamp:#ffd98a;--wood:#d9a860;
  --good:#37e28b;--warn:#ffc24b;--err:#ff5c9d;
  --line:rgba(160,185,255,.13);--line2:rgba(160,185,255,.26);
  --shadow:0 30px 60px -30px rgba(0,0,0,.66);
  --r:18px;--maxw:1240px;
  --font:-apple-system,BlinkMacSystemFont,'SF Pro Text','Figtree','Helvetica Neue',Helvetica,Arial,sans-serif;
  --disp:'Figtree',-apple-system,BlinkMacSystemFont,'SF Pro Display',sans-serif;
  /* aliases the shared upload/live scripts rely on */
  --green:var(--good);--text:var(--ink);--muted:var(--soft);
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{background:var(--paper);color:var(--ink);font-family:var(--font);font-weight:500;
  line-height:1.62;-webkit-font-smoothing:antialiased;overflow-x:hidden}
/* base night wash — sits BEHIND the room backdrop (z-index:-3) so the room
   shows through. Same violet/blue/cyan/pink wash the live dashboard uses on
   its .stage, just quieter so the room and the data stay on top. */
body::before{content:"";position:fixed;inset:0;z-index:-3;pointer-events:none;
  background:
    radial-gradient(48% 40% at 20% 16%,rgba(162,115,255,.26),transparent 60%),
    radial-gradient(46% 42% at 84% 24%,rgba(77,132,255,.22),transparent 60%),
    radial-gradient(65% 55% at 50% 104%,rgba(47,230,214,.16),transparent 60%),
    radial-gradient(40% 40% at 92% 88%,rgba(255,92,157,.10),transparent 60%),
    radial-gradient(58vw 46vh at 6% -10%,rgba(255,194,75,.10),transparent 62%),
    linear-gradient(180deg,#0a1330,#05091a 60%,#03060f)}
/* paper grain, very quiet */
body::after{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;opacity:.04;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='140' height='140'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='2'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='.7'/%3E%3C/svg%3E")}
::selection{background:rgba(110,140,255,.3);color:#eef3ff}

/* ---- top bar ---- */
.bar{position:sticky;top:14px;z-index:40;display:flex;align-items:center;gap:14px;
  max-width:var(--maxw);margin:14px auto 0;padding:10px 14px;
  background:rgba(10,19,48,.72);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  border:1px solid var(--line);border-radius:999px;box-shadow:0 18px 40px -24px rgba(0,0,0,.7)}
.backhome{display:flex;align-items:center;gap:10px;font-family:var(--disp);font-weight:700;
  font-size:15.5px;color:var(--ink);text-decoration:none;letter-spacing:-.01em;white-space:nowrap}
.backhome .dot{width:30px;height:30px;border-radius:9px;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(150deg,#8a6a3b,#604925);box-shadow:inset 0 1px 0 rgba(226,238,255,.35)}
.backhome .dot svg{width:16px;height:16px}
.pills{display:flex;gap:4px;margin-left:auto}
.pills a{color:var(--soft);text-decoration:none;font-size:13.5px;font-weight:700;
  padding:8px 14px;border-radius:999px;transition:.2s;white-space:nowrap}
.pills a:hover{color:var(--fern);background:rgba(110,140,255,.14)}
.pills a.on{background:linear-gradient(150deg,#5c9d84,#3c755f);color:#f4f7ff;box-shadow:0 10px 22px -10px rgba(0,0,0,.6)}
.calmbtn{display:inline-flex;align-items:center;gap:7px;flex:none;background:none;
  border:1px solid var(--line);color:var(--soft);border-radius:999px;
  font:700 12px var(--font);padding:7px 13px;cursor:pointer;transition:.18s}
.calmbtn:hover{color:var(--fern);background:rgba(110,140,255,.12)}
.calmbtn.on{background:rgba(255,194,75,.16);color:var(--wood);border-color:transparent}
.calmbtn svg{width:13px;height:13px}

/* ---- page frame ---- */
.page{max-width:var(--maxw);margin:0 auto;padding:26px 22px 90px;position:relative;z-index:2}
.topline{display:flex;justify-content:space-between;align-items:flex-end;gap:18px;flex-wrap:wrap;margin-bottom:6px}
.eyebrow{font-size:11.5px;font-weight:800;letter-spacing:.14em;text-transform:uppercase;color:var(--sage);margin-bottom:6px}
.h2{font-family:var(--disp);font-weight:700;font-size:clamp(26px,3.4vw,34px);letter-spacing:-.02em;line-height:1.12}
.sub{color:var(--soft);font-size:13.5px;font-weight:500;margin-top:4px}
.sub b{color:var(--ink)}
.top-actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap}

/* ---- cards / rows ---- */
.mt{margin-top:18px}
.row{display:grid;gap:16px}
.r-2{grid-template-columns:1.35fr 1fr}
.r-4{grid-template-columns:repeat(4,1fr)}
@media(max-width:980px){.r-2,.r-4{grid-template-columns:1fr 1fr}}
@media(max-width:640px){.r-2,.r-4{grid-template-columns:1fr}}
.panel{background:var(--card);border:1px solid var(--line);border-radius:var(--r);
  padding:24px;box-shadow:0 16px 36px -30px rgba(58,90,65,.35)}
.panel h3{font-family:var(--disp);font-weight:700;font-size:16.5px;letter-spacing:-.01em;margin-bottom:12px}
.panel h3 small{color:var(--faint);font-family:var(--font);font-weight:600;font-size:12px;letter-spacing:0}
.chip{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:18px 20px}
.chip .l{font-size:11px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;color:var(--faint)}
.chip .v{font-family:var(--disp);font-weight:700;font-size:28px;margin-top:6px;
  font-variant-numeric:tabular-nums;letter-spacing:-.02em;color:var(--fern)}
.hero-num{font-family:var(--disp);font-weight:800;font-size:clamp(44px,6vw,64px);line-height:1;
  letter-spacing:-.03em;color:var(--fern);font-variant-numeric:tabular-nums;margin-top:8px}

/* ---- buttons ---- */
.btn{display:inline-flex;align-items:center;gap:8px;font:700 13.5px var(--font);
  color:var(--fern);background:var(--card);border:1px solid var(--line2);border-radius:999px;
  padding:9px 17px;cursor:pointer;text-decoration:none;transition:.2s;white-space:nowrap}
.btn svg{width:15px;height:15px}
.btn:hover{background:rgba(110,140,255,.14);transform:translateY(-1px)}
.btn.primary{background:linear-gradient(150deg,#5c9d84,#3c755f);color:#f4f7ff;border-color:transparent;
  box-shadow:0 14px 30px -14px rgba(0,0,0,.7)}
.btn.primary:hover{background:linear-gradient(150deg,#68b08f,#49876f);transform:translateY(-1px)}
.btn.stop{background:rgba(178,91,65,.12);color:var(--err);border-color:rgba(178,91,65,.4);padding:6px 13px}
.btn.stop:hover{background:rgba(178,91,65,.2)}
.dlbtn{display:inline-flex;align-items:center;gap:8px;font:700 13.5px var(--font);color:var(--fern);
  background:var(--card);border:1px solid var(--line2);border-radius:999px;padding:9px 17px;
  cursor:pointer;text-decoration:none;transition:.2s}
.dlbtn svg{width:15px;height:15px}
.dlbtn:hover{background:rgba(110,140,255,.14)}
.pill.ready{display:inline-flex;align-items:center;gap:8px;font:700 12.5px var(--font);
  color:var(--good);background:rgba(55,226,139,.1);border:1px solid rgba(55,226,139,.3);
  border-radius:999px;padding:7px 14px}
.pill.ready .d{width:8px;height:8px;border-radius:50%;background:var(--good);
  box-shadow:0 0 0 0 rgba(55,226,139,.5);animation:pulse 2.4s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(55,226,139,.45)}70%{box-shadow:0 0 0 9px rgba(55,226,139,0)}100%{box-shadow:0 0 0 0 rgba(55,226,139,0)}}

/* ---- inline forms ---- */
.inline{display:inline}
form.inline{margin:0}

/* ---- KPI tiles ---- */
.kpi{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:20px 22px;position:relative;overflow:hidden}
.kpi::before{content:"";position:absolute;left:0;top:14px;bottom:14px;width:3px;border-radius:3px;background:var(--sage)}
.kpi.kc-g::before{background:var(--good)}
.kpi.kc-b::before{background:var(--moss)}
.kpi.kc-t::before{background:var(--leaf)}
.kpi.kc-a::before{background:var(--amber)}
.kpi .lab{font-size:11px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;color:var(--faint)}
.kpi .val{font-family:var(--disp);font-weight:700;font-size:30px;margin-top:6px;letter-spacing:-.02em;
  font-variant-numeric:tabular-nums;color:var(--ink)}
.kpi .d{font-size:12.5px;font-weight:700;color:var(--good);margin-top:4px}
.spark{display:block;margin-top:9px;opacity:.95}

/* ---- lists: top performers / queue sets ---- */
.lead{display:flex;align-items:center;gap:14px;padding:11px 0;border-bottom:1px solid var(--line)}
.lead:last-child{border-bottom:none}
.lead .rk{width:30px;height:30px;flex:none;border-radius:10px;background:var(--card2);
  border:1px solid var(--line);display:flex;align-items:center;justify-content:center;
  font:800 13px var(--disp);color:var(--moss)}
.lead:first-child .rk{background:linear-gradient(150deg,var(--lamp),var(--amber));color:#fff;border:none}
.lead .nm{flex:1;min-width:0}
.lead .nm b{display:block;font-size:14px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lead .nm small{color:var(--faint);font-size:11.5px}
.lead .nu{text-align:right}
.lead .nu b{font-family:var(--disp);font-size:15px;font-variant-numeric:tabular-nums;color:var(--fern)}
.lead .nu small{display:block;color:var(--faint);font-size:11px}
.set{display:flex;align-items:center;gap:13px;padding:10px 0;border-bottom:1px solid var(--line)}
.set:last-child{border-bottom:none}
.set .np{width:30px;height:30px;flex:none;border-radius:50%;background:var(--mint);color:var(--fern);
  display:flex;align-items:center;justify-content:center}
.set .np svg{width:13px;height:13px}
.set .mid{flex:1;min-width:0}
.set .mid b{display:block;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.set .mid small{color:var(--faint);font-size:11.5px}
.set .time{font-size:12.5px;color:var(--soft);font-weight:700;white-space:nowrap;font-variant-numeric:tabular-nums}
.badge{font-size:10.5px;font-weight:800;letter-spacing:.06em;text-transform:uppercase;
  padding:4px 10px;border-radius:999px;white-space:nowrap}
.badge.sch{background:rgba(84,114,78,.14);color:var(--moss)}
.badge.up{background:rgba(55,226,139,.14);color:var(--good)}

/* ---- piano-key posting hours ---- */
.pk-wrap{display:flex;gap:6px;align-items:flex-end;height:170px;padding:14px 6px 0;
  border-top:3px solid var(--wood);background:linear-gradient(180deg,rgba(124,90,52,.07),transparent 30%);
  border-radius:6px 6px 12px 12px}
.pk{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;gap:6px}
.pk .v{font:700 11.5px var(--font);color:var(--soft);font-variant-numeric:tabular-nums}
.pk .col{width:100%;border-radius:7px 7px 3px 3px;background:linear-gradient(180deg,#fdfcf6,#d4dbeb);
  border:1px solid var(--line2);border-bottom:4px solid #b0d4c3;transition:.25s;min-height:6px}
.pk:hover .col{background:linear-gradient(180deg,#fff,var(--mint))}
.pk.best .col{background:linear-gradient(180deg,#f8e5c1,var(--lamp));border-color:rgba(169,126,63,.5);border-bottom-color:var(--amber)}
.pk .h{font:800 11px var(--font);color:var(--faint)}
.pk.best .h{color:var(--amber)}
.pk.best .v{color:var(--amber);font-weight:800}
</style>"""

# second shell layer: run-progress, quota, log, modal, toast, tables, albums,
# podium, octave, ds-split — every interactive class the live script patches.
STYLE_L2 = r"""<style>
/* ---- run progress / quota (ids + classes the live script drives) ---- */
.runprog{display:none;margin:0 0 14px}
.runprog.on{display:block}
.runprog .track{height:10px;border-radius:999px;background:var(--well);overflow:hidden}
.runprog .fill{height:100%;width:0%;border-radius:999px;background:linear-gradient(90deg,var(--sage),var(--lamp));transition:width .6s cubic-bezier(.2,.7,.2,1)}
.runprog .fill.indet{width:38%;transition:none;animation:indet 1.5s ease-in-out infinite}
@keyframes indet{0%{margin-left:-38%}100%{margin-left:100%}}
.runprog .lbl{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:8px;font-size:12.5px;color:var(--soft);font-weight:700;min-height:22px}
.quota{margin-top:14px}
.quota .qrow{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:6px}
.quota .ql{color:var(--ink);font-size:13px;font-weight:700;opacity:.85}
.quota .qv{font-size:12.5px;font-weight:800;color:var(--good);font-variant-numeric:tabular-nums}
.quota .qv.warn{color:var(--warn)}
.quota .qv.hot{color:var(--err)}
.quota .track{height:7px;border-radius:999px;background:var(--well);overflow:hidden}
.quota .fill{height:100%;width:0%;border-radius:999px;background:linear-gradient(90deg,var(--sage),var(--lamp));transition:width .5s}
.quota .fill.hot{background:var(--err)}

/* ---- log: a pale ledger, not a terminal ---- */
.logwrap{margin-top:14px}
.logbar{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.logbar .ll{color:var(--soft);font-size:12px;font-weight:800;letter-spacing:.04em}
.lastrun{margin-left:auto;color:var(--faint);font-size:11px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.logbar button{flex:none;background:none;border:1px solid var(--line);color:var(--soft);border-radius:8px;font:700 12px var(--font);padding:3px 9px;cursor:pointer}
.logbar button:hover{color:var(--fern);background:rgba(110,140,255,.12)}
.log{max-height:230px;overflow-y:auto;background:var(--well);border:1px solid var(--line);
  border-radius:12px;padding:12px 14px;font-size:12.5px;line-height:1.65}
.log .ln{padding:2px 0;color:var(--soft);white-space:pre-wrap;word-break:break-word}
.log .ln .t{color:var(--faint);margin-right:8px;font-variant-numeric:tabular-nums}
.log .ln.ok{color:var(--good)}
.log .ln.err{color:var(--err)}
.log .ln.clip{color:var(--amber)}
.log details.rg{margin:4px 0;border-left:2px solid var(--line2);padding-left:8px}
.log details.rg[open]{border-left-color:rgba(55,226,139,.6)}
.log details.rg summary{cursor:pointer;list-style:none;color:var(--ink);font-weight:700;padding:2px 0}
.log details.rg summary::-webkit-details-marker{display:none}
.log details.rg summary::before{content:"▸ ";color:var(--faint)}
.log details.rg[open] summary::before{content:"▾ "}
.chiplet{display:inline-block;margin-left:8px;font-size:10.5px;font-weight:800;padding:1px 8px;border-radius:999px;background:rgba(55,226,139,.14);color:var(--good)}
.chiplet.live{background:rgba(255,194,75,.16);color:var(--amber);animation:pulse 2s infinite}
.log.full{position:fixed;inset:20px;z-index:990;max-height:none;background:#070d22;font-size:13px;padding:20px 22px;box-shadow:var(--shadow)}
.skel{position:relative;overflow:hidden;background:rgba(110,140,255,.09);border-radius:6px;height:11px;margin:7px 0}
.skel::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(180,220,170,.22),transparent);animation:shim 1.2s infinite}
@keyframes shim{0%{transform:translateX(-100%)}100%{transform:translateX(100%)}}

/* ---- toast + modal ---- */
.toast{position:fixed;right:18px;bottom:18px;z-index:1000;max-width:min(420px,86vw);
  background:#131626;border:1px solid rgba(121,192,121,.45);color:var(--ink);padding:13px 17px;
  border-radius:16px;box-shadow:var(--shadow);font-size:13.5px;font-weight:700;
  opacity:0;transform:translateY(10px);transition:.35s;pointer-events:none}
.toast.on{opacity:1;transform:none}
.toast.err{border-color:rgba(229,138,102,.55);background:#261f17}
.modal-back{position:fixed;inset:0;z-index:995;background:rgba(6,14,10,.6);backdrop-filter:blur(5px);-webkit-backdrop-filter:blur(5px);display:none;place-items:center;padding:20px}
.modal-back.on{display:grid}
.modal{width:min(460px,94vw);border-radius:22px;background:#16192c;border:1px solid var(--line2);padding:24px;box-shadow:var(--shadow)}
.modal h3{margin:0 0 10px;font-family:var(--disp);font-size:17px;font-weight:700}
.modal .sub{font-size:13.5px;line-height:1.55}
.modal .sub b{color:var(--good)}
.modal-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:20px}

/* ---- now-card / upload zone (overview) ---- */
.now-card{display:flex;align-items:center;gap:14px;background:var(--card2);border:1px solid var(--line);border-radius:14px;padding:14px 16px}
.big-np{width:42px;height:42px;flex:none;border-radius:50%;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(150deg,var(--lamp),var(--amber));color:#fff;box-shadow:0 10px 22px -10px rgba(169,126,63,.7)}
.big-np svg{width:17px;height:17px}
.upzone{margin-top:14px;border:1.5px dashed var(--line2);border-radius:14px;padding:16px;text-align:center;background:rgba(204,218,187,.14)}

/* ---- tables ---- */
table{width:100%;border-collapse:collapse;font-size:13.5px}
th{font-size:11px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:var(--faint);
  text-align:left;padding:9px 10px;border-bottom:1px solid var(--line2);white-space:nowrap}
td{padding:9px 10px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
tbody tr:hover{background:rgba(204,218,187,.22)}
td.clip{font-weight:700;color:var(--fern);white-space:nowrap}
td.word{font-weight:800;color:var(--amber);letter-spacing:.02em}

/* ---- album/library grid (tracker) ---- */
.lib{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:16px;margin-top:8px}
.alb{display:block;text-decoration:none;color:var(--ink);border:1px solid var(--line);border-radius:16px;
  overflow:hidden;background:var(--card2);transition:.25s}
.alb:hover{transform:translateY(-4px);box-shadow:var(--shadow);border-color:var(--line2)}
.alb .cover{position:relative;aspect-ratio:16/10;background-size:cover;background-position:center;
  background-color:var(--well)}
.alb .cover .play{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;opacity:0;transition:.25s;background:rgba(43,55,44,.28)}
.alb:hover .cover .play{opacity:1}
.alb .cover .play svg{width:30px;height:30px;color:#fdfcf4}
.alb .meta{padding:11px 13px}
.alb .meta b{display:block;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.alb .meta small{color:var(--faint);font-size:11px}

/* ---- TikTok podium ---- */
.day-block{margin-top:18px}
.day-block h4{font-family:var(--disp);font-weight:700;font-size:15px;margin-bottom:10px}
.day-block h4 b{color:var(--fern)}
.podium{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;align-items:end}
@media(max-width:820px){.podium{grid-template-columns:1fr}}
.pod{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:18px;text-align:center;transition:.25s}
.pod:hover{transform:translateY(-4px);box-shadow:var(--shadow)}
.pod.gold{border-color:rgba(255,194,75,.5);background:linear-gradient(175deg,rgba(255,194,75,.2),var(--card));padding-top:26px;padding-bottom:26px}
.pod.silver{background:linear-gradient(175deg,rgba(174,194,150,.16),var(--card))}
.pod.bronze{background:linear-gradient(175deg,rgba(201,160,104,.16),var(--card))}
.pod .medal{font-size:24px}
.pod .w{font-family:var(--disp);font-weight:700;font-size:15px;margin-top:6px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pod .c{color:var(--faint);font-size:11px;margin-top:2px}
.pod .met{margin-top:8px;font-size:12.5px;color:var(--soft)}
.pod .met b{color:var(--fern);font-variant-numeric:tabular-nums}
.placeholder{text-align:center;padding:34px 10px;color:var(--soft)}
.placeholder h3{font-family:var(--disp);margin-bottom:6px}

/* ---- experiment octave ---- */
.octave{display:flex;gap:5px;align-items:flex-end;height:120px;padding:12px 6px 0;
  border-top:3px solid var(--wood);border-radius:6px 6px 12px 12px;
  background:linear-gradient(180deg,rgba(124,90,52,.07),transparent 32%)}
.wkey{flex:1;height:100%;position:relative;border-radius:0 0 9px 9px;
  background:linear-gradient(180deg,#fdfcf6,#dae0f0);border:1px solid var(--line2);border-bottom:5px solid #b0d4c3;transition:.2s}
.wkey .n{position:absolute;left:50%;bottom:8px;transform:translateX(-50%);font:800 12px var(--font);color:var(--faint)}
.wkey.done{background:linear-gradient(180deg,#d4dbec,var(--mint));border-bottom-color:var(--sage)}
.wkey.done .n{color:var(--moss)}
.wkey.live{background:linear-gradient(180deg,#f8e5c1,var(--lamp));border-color:rgba(169,126,63,.5);border-bottom-color:var(--amber);height:106%}
.wkey.live .n{color:#6f501e}
.prog{height:8px;border-radius:999px;background:var(--well);overflow:hidden;margin:16px 0 8px}
.prog i{display:block;height:100%;border-radius:999px;background:linear-gradient(90deg,var(--sage),var(--lamp))}
.phase{background:var(--card);border:1px solid var(--line);border-radius:var(--r);margin-top:12px;overflow:hidden}
.phase summary{display:flex;align-items:center;gap:16px;padding:17px 22px;cursor:pointer;list-style:none}
.phase summary::-webkit-details-marker{display:none}
.phase .wk{font:800 12px var(--disp);color:var(--sage);letter-spacing:.06em;white-space:nowrap}
.phase .pt{flex:1;min-width:0}
.phase .pt b{font-family:var(--disp);font-size:15px}
.phase .pt small{display:block;color:var(--soft);font-size:12.5px}
.phase .st{font-size:10.5px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;padding:4px 11px;border-radius:999px}
.phase .st.done{background:rgba(84,114,78,.14);color:var(--moss)}
.phase .st.live{background:rgba(255,194,75,.18);color:var(--amber)}
.phase .st.next{background:var(--well);color:var(--faint)}
.phase .body{padding:0 22px 20px;color:var(--soft);font-size:13.5px;line-height:1.6}
.phase .body .l{display:block;font-size:11px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;color:var(--sage);margin:12px 0 3px}
.phase[open]{border-color:var(--line2)}
.tag{display:inline-block;font-size:11px;font-weight:700;color:var(--moss);background:rgba(110,140,255,.14);border-radius:999px;padding:3px 11px;margin:10px 6px 0 0}

/* ---- data-science split ---- */
.ds-split{display:grid;grid-template-columns:290px 1fr;gap:18px;align-items:start}
@media(max-width:900px){.ds-split{grid-template-columns:1fr}}
.ds-list{display:flex;flex-direction:column;gap:8px;max-height:600px;overflow-y:auto;padding-right:4px}
.arow{display:flex;align-items:center;gap:12px;padding:9px;border-radius:14px;border:1px solid transparent;
  text-decoration:none;color:var(--ink);transition:.18s}
.arow:hover{background:rgba(204,218,187,.25)}
.arow.sel{background:var(--card2);border-color:var(--line2);box-shadow:0 10px 22px -18px rgba(58,90,65,.5)}
.arow.future{opacity:.5}
.acov{width:52px;height:52px;flex:none;border-radius:12px;background-size:cover;background-position:center;background-color:var(--well);border:1px solid var(--line)}
.acov.all{display:flex;align-items:center;justify-content:center;background:linear-gradient(150deg,var(--mint),var(--leaf))}
.acov.all svg{width:22px;height:22px}
.acov.empty{background:repeating-linear-gradient(45deg,var(--well),var(--well) 6px,var(--card2) 6px,var(--card2) 12px)}
.atx{flex:1;min-width:0}
.att{display:flex;align-items:center;gap:5px;font-weight:800;font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.apin{width:12px;height:12px;flex:none;color:var(--sage)}
.ast{color:var(--faint);font-size:11.5px;margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.acount{font:800 12px var(--disp);color:var(--moss);background:rgba(110,140,255,.14);border-radius:999px;padding:3px 10px;font-variant-numeric:tabular-nums}
.ds-scroll{overflow:auto;max-height:600px;border:1px solid var(--line);border-radius:14px;background:var(--card)}
.ds-scroll table{min-width:1080px}
.ds-scroll thead th{position:sticky;top:0;background:rgba(10,19,48,.92);backdrop-filter:blur(14px);z-index:2}

/* ---- CLEAR GLASS (v2) -----------------------------------------------------
   Goal: a lens over the room, not a blue sheet that happens to be blurred.
   The tint moved to --card (.18); everything here is the optics.

   Performance note: backdrop-filter is the expensive property on a Retina
   panel, and it costs per *element*, not per pixel. So the blur is applied to
   the small set of large surfaces that actually need it and is deliberately
   NOT inherited by the many small children inside them (.lead rows, .set rows,
   table cells, .arow items) — those sit on their parent's glass for free.
   ------------------------------------------------------------------------ */
.panel,.kpi,.chip,.now-card,.pod,.phase,.ds-scroll,.log,.alb,.upzone,.mood-card{
  backdrop-filter:blur(20px) saturate(160%);-webkit-backdrop-filter:blur(20px) saturate(160%);
  transform:translateZ(0)}
.panel,.kpi,.chip,.pod,.phase{border-color:rgba(160,185,255,.15);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.16),0 24px 60px -30px rgba(0,0,0,.55)}
/* the lit hairline across the top of a glass card — this, more than the fill,
   is what makes an edge read as glass, so it stays at full strength */
.panel{position:relative;overflow:hidden}
.panel::before{content:"";position:absolute;top:0;left:28px;right:28px;height:1px;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.45),transparent);z-index:1}

/* ---- LEGIBILITY FLOOR for dense data ---------------------------------------
   Headline panels can be as clear as they like; small type over an illustrated
   room cannot. Tables, the log, the data-science scroller and the sticky table
   head all get the heavier --card-solid surface. They don't have to match the
   headline panels, and they shouldn't. */
.ds-scroll,.log{background:var(--card-solid);border-color:rgba(160,185,255,.20)}
.ds-scroll thead th{background:rgba(9,17,44,.96);
  backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  box-shadow:0 1px 0 rgba(160,185,255,.22)}
/* any panel that contains a table gets the denser surface too — :has() is
   supported in every browser this preview targets, and the rule is a no-op
   where it isn't. */
.panel:has(table){background:var(--card-solid)}
.panel:has(table) tbody tr:hover{background:rgba(140,175,255,.10)}
/* dense tabs also push the room further back — see TAB_ROOM_CSS */

/* ---- reveals (tabs: IntersectionObserver only, instant on reduced motion) ---- */
.rv{opacity:0;transform:translateY(14px);transition:opacity .6s cubic-bezier(.2,.7,.2,1),transform .6s cubic-bezier(.2,.7,.2,1)}
.rv.in{opacity:1;transform:none}
body.calm .rv{opacity:1;transform:none;transition:none}

/* ---- calm mode + reduced motion ---- */
body.calm .pill.ready .d,body.calm .chiplet.live,body.calm .skel::after{animation:none}
@media (prefers-reduced-motion: reduce){
  html{scroll-behavior:auto}
  *{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important}
  .rv{opacity:1!important;transform:none!important}
}

/* ---- footer badge (with resident cat) ---- */
.cbadge{position:fixed;right:158px;bottom:14px;z-index:5;font:700 11px var(--font);color:var(--faint);
  background:rgba(10,19,48,.8);border:1px solid var(--line);border-radius:999px;padding:5px 12px;
  backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);
  display:flex;align-items:center;gap:8px}
.cbadge svg{width:32px;height:15px;flex:none}
@media(max-width:640px){
  .bar{margin:8px 10px 0;flex-wrap:wrap;border-radius:20px}
  .pills{margin-left:0;flex:1;flex-wrap:nowrap;overflow-x:auto;padding-bottom:2px;-webkit-overflow-scrolling:touch}
  .pills::-webkit-scrollbar{display:none}
  .page{padding:18px 12px 70px}
  .topline{flex-direction:column;align-items:flex-start}
  .top-actions{width:100%;flex-wrap:wrap}
  .hero-num{font-size:clamp(38px,11vw,56px)}
  .kpi .val{font-size:24px}
  .podium{grid-template-columns:1fr}
  .log.full{inset:8px}
  .toast{left:12px;right:12px;max-width:none}
}
</style>"""

# small shared script: calm-mode toggle + IntersectionObserver reveals
SHELL_SCRIPT_L = r"""<script>
(function(){
  var b=document.body,btn=document.getElementById('calmBtn');
  try{if(localStorage.getItem('v4calm')==='1')b.classList.add('calm');}catch(e){}
  if(btn){
    btn.classList.toggle('on',b.classList.contains('calm'));
    btn.addEventListener('click',function(){
      var on=b.classList.toggle('calm');
      btn.classList.toggle('on',on);
      try{localStorage.setItem('v4calm',on?'1':'0');}catch(e){}
    });
  }
  var rm=window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches;
  var els=document.querySelectorAll('.rv');
  if(rm||b.classList.contains('calm')||!('IntersectionObserver' in window)){
    els.forEach(function(el){el.classList.add('in');});return;
  }
  var io=new IntersectionObserver(function(es){
    es.forEach(function(e){if(e.isIntersecting){e.target.classList.add('in');io.unobserve(e.target);}});
  },{rootMargin:'0px 0px -8% 0px'});
  els.forEach(function(el){io.observe(el);});
})();
</script>"""

BRAND_SVG_L = ('<svg viewBox="0 0 24 24" fill="none"><rect x="4" y="5" width="4.6" height="14" rx="1.2" fill="#f4eedd"/>'
               '<rect x="9.7" y="5" width="4.6" height="14" rx="1.2" fill="#f4eedd"/>'
               '<rect x="15.4" y="5" width="4.6" height="14" rx="1.2" fill="#f4eedd"/>'
               '<rect x="7.4" y="5" width="2.6" height="8.4" rx="1" fill="#342a19"/>'
               '<rect x="13.1" y="5" width="2.6" height="8.4" rx="1" fill="#342a19"/></svg>')

LEAF_SVG_L = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7">'
              '<path d="M5 19C5 9 11 4 20 4c0 9-5 15-15 15z"/><path d="M5 19c3-5 7-9 11-11"/></svg>')


# ---------------------------------------------------------------------------
#  AMBIENT SCENERY — the lofi room, everywhere.
#  String lights along the top, a hanging plant, a monstera in the corner,
#  a wooden shelf under every page title (books, radio, plant, glowing lamp,
#  napping cat).  All pure inline SVG, all stilled by calm mode / reduced
#  motion, all pointer-events:none so the data stays fully usable.
# ---------------------------------------------------------------------------
_BULB_PTS = [(60, 24), (180, 36), (300, 27), (420, 22), (540, 28), (660, 26),
             (780, 24), (900, 27), (1020, 22), (1140, 24), (1260, 28), (1380, 24)]

STRING_LIGHTS_SVG = (
    '<svg viewBox="0 0 1440 70" preserveAspectRatio="xMidYMin slice" aria-hidden="true">'
    '<path d="M-10,16 Q180,44 360,22 T720,26 T1080,18 T1450,26" fill="none" '
    'stroke="#796037" stroke-width="2" opacity=".5"/>'
    + "".join(
        f'<g class="twk" style="animation-delay:{-((i * 0.7) % 4.2):.1f}s">'
        f'<line x1="{x}" y1="{y}" x2="{x}" y2="{y + 7}" stroke="#796037" stroke-width="1.6" opacity=".5"/>'
        f'<circle cx="{x}" cy="{y + 12}" r="9" fill="#e3b562" opacity=".16"/>'
        f'<circle cx="{x}" cy="{y + 12}" r="4.4" fill="#e9bd6a"/></g>'
        for i, (x, y) in enumerate(_BULB_PTS))
    + '</svg>')

HANG_PLANT_SVG = (
    '<svg viewBox="0 0 110 190" aria-hidden="true">'
    '<line x1="55" y1="0" x2="55" y2="44" stroke="#876f45" stroke-width="2"/>'
    '<path d="M34,44 h42 l-7,28 h-28 z" fill="#ba924d"/>'
    '<path d="M36,49 h38" stroke="#9f7d43" stroke-width="3"/>'
    '<path d="M40,46 C18,66 10,108 20,148" stroke="#467764" stroke-width="2.5" fill="none"/>'
    '<ellipse cx="20" cy="86" rx="9" ry="5" fill="#4c826d" transform="rotate(-38 20 86)"/>'
    '<ellipse cx="15" cy="118" rx="9" ry="5" fill="#467764" transform="rotate(-18 15 118)"/>'
    '<ellipse cx="21" cy="148" rx="10" ry="5.5" fill="#4c826d" transform="rotate(6 21 148)"/>'
    '<path d="M55,46 C56,84 48,126 54,168" stroke="#4c826d" stroke-width="2.5" fill="none"/>'
    '<ellipse cx="51" cy="92" rx="10" ry="5.5" fill="#61a289" transform="rotate(-10 51 92)"/>'
    '<ellipse cx="50" cy="130" rx="10" ry="5.5" fill="#4c826d" transform="rotate(8 50 130)"/>'
    '<ellipse cx="54" cy="166" rx="11" ry="6" fill="#61a289" transform="rotate(-4 54 166)"/>'
    '<path d="M70,46 C90,70 98,110 90,152" stroke="#467764" stroke-width="2.5" fill="none"/>'
    '<ellipse cx="90" cy="88" rx="9" ry="5" fill="#4c826d" transform="rotate(36 90 88)"/>'
    '<ellipse cx="95" cy="122" rx="9" ry="5" fill="#61a289" transform="rotate(16 95 122)"/>'
    '<ellipse cx="90" cy="152" rx="10" ry="5.5" fill="#467764" transform="rotate(-8 90 152)"/>'
    '</svg>')

MONSTERA_SVG = (
    '<svg viewBox="0 0 200 230" aria-hidden="true">'
    '<path d="M96,230 C92,170 80,140 44,122" stroke="#374167" stroke-width="5" fill="none"/>'
    '<path d="M44,122 C6,120 -6,80 12,52 C40,58 62,86 58,120 C54,130 50,126 44,122 Z" fill="#4a7e6a"/>'
    '<path d="M100,230 C102,160 108,120 140,96" stroke="#374167" stroke-width="5" fill="none"/>'
    '<path d="M140,96 C136,54 162,26 196,30 C202,66 180,100 146,104 C140,102 138,100 140,96 Z" fill="#56927b"/>'
    '<path d="M92,230 C94,180 96,150 92,128" stroke="#374167" stroke-width="5" fill="none"/>'
    '<path d="M92,128 C64,110 62,66 88,44 C116,62 122,106 100,130 C96,132 94,130 92,128 Z" fill="#61a289"/>'
    '<path d="M88,60 L96,120 M74,80 L92,116 M104,72 L96,118" stroke="#4a7e6a" stroke-width="2" opacity=".7"/>'
    '</svg>')

CAT_MINI_SVG = (
    '<svg viewBox="0 0 64 30" aria-hidden="true"><g class="catB">'
    '<path d="M8,24 q-8,-2 -6,-10 q1,-5 7,-6" stroke="#e9dfc8" stroke-width="4.5" fill="none" stroke-linecap="round"/>'
    '<ellipse cx="34" cy="19" rx="24" ry="10" fill="#efe6d0"/>'
    '<ellipse cx="42" cy="15" rx="9" ry="6" fill="#e3d3af"/>'
    '<circle cx="16" cy="14" r="8" fill="#efe6d0"/>'
    '<path d="M10,8 l2.4,-5 l3.6,3.4 z" fill="#efe6d0"/><path d="M18,6 l3.4,-4 l2.6,4.4 z" fill="#efe6d0"/>'
    '<path d="M12.5,14 q2,1.8 4,0 M18.5,14 q2,1.8 4,0" stroke="#887b5e" stroke-width="1.3" fill="none" stroke-linecap="round"/>'
    '</g></svg>')

SHELF_CLUSTER_SVG = (
    '<svg viewBox="0 0 250 84" preserveAspectRatio="xMaxYMax meet" aria-hidden="true">'
    '<rect x="2" y="46" width="13" height="38" rx="2" fill="#467764"/>'
    '<rect x="17" y="38" width="12" height="46" rx="2" fill="#c18f3f"/>'
    '<rect x="31" y="50" width="11" height="34" rx="2" fill="#61a289"/>'
    '<g transform="rotate(-14 52 84)"><rect x="46" y="42" width="12" height="42" rx="2" fill="#876f45"/></g>'
    '<path d="M74,84 l5,-20 h24 l5,20 z" fill="#ba924d"/>'
    '<path d="M86,64 C80,50 70,44 62,46 M91,64 C91,46 96,38 104,34 M96,64 C104,52 114,48 122,50" '
    'stroke="#467764" stroke-width="2.5" fill="none"/>'
    '<ellipse cx="62" cy="45" rx="7" ry="4.5" fill="#4c826d" transform="rotate(-30 62 45)"/>'
    '<ellipse cx="104" cy="33" rx="7.5" ry="4.5" fill="#61a289" transform="rotate(-64 104 33)"/>'
    '<ellipse cx="122" cy="49" rx="7" ry="4.5" fill="#4c826d" transform="rotate(22 122 49)"/>'
    '<rect x="136" y="56" width="52" height="28" rx="7" fill="#796037"/>'
    '<circle cx="150" cy="70" r="7" fill="#e8dcc0"/>'
    '<rect x="162" y="63" width="20" height="4" rx="2" fill="#e8dcc0" opacity=".7"/>'
    '<rect x="162" y="71" width="20" height="4" rx="2" fill="#e8dcc0" opacity=".45"/>'
    '<line x1="182" y1="56" x2="192" y2="40" stroke="#514225" stroke-width="2"/>'
    '<ellipse class="glowM" cx="226" cy="62" rx="34" ry="26" fill="#f7db9f" opacity=".45"/>'
    '<ellipse cx="228" cy="82" rx="15" ry="4" fill="#514225"/>'
    '<path d="M228,80 V56 Q228,44 216,42" stroke="#514225" stroke-width="4" fill="none" stroke-linecap="round"/>'
    '<g transform="rotate(-22 216 42)"><path d="M202,34 h28 l-6,18 h-16 z" fill="#c18f3f"/>'
    '<ellipse cx="216" cy="53" rx="7" ry="3" fill="#f7db9f"/></g>'
    '</svg>')

AMBIENT_CSS = r"""<style>
.deco{position:fixed;pointer-events:none;z-index:1}
.deco svg{width:100%;height:100%;display:block}
.deco-lights{top:0;left:0;right:0;height:70px}
.deco-hang{top:64px;right:14px;width:96px;height:170px;transform-origin:50% 0;
  animation:swingD 7.5s ease-in-out infinite alternate}
.deco-plant{left:-14px;bottom:-10px;width:190px;height:220px;transform-origin:20% 100%;
  animation:swayD 9s ease-in-out infinite alternate}
@keyframes swingD{from{transform:rotate(-2.6deg)}to{transform:rotate(2.6deg)}}
@keyframes swayD{from{transform:rotate(-1.5deg)}to{transform:rotate(1.4deg)}}
.twk{animation:twinkD 4.2s ease-in-out infinite}
@keyframes twinkD{0%,100%{opacity:.55}50%{opacity:1}}
.glowM{animation:glowP 4.5s ease-in-out infinite alternate;transform-box:fill-box;transform-origin:center}
@keyframes glowP{from{opacity:.4}to{opacity:.85}}
.catB{animation:breath 3.4s ease-in-out infinite alternate;transform-box:fill-box;transform-origin:center bottom}
@keyframes breath{from{transform:scaleY(1)}to{transform:scaleY(1.05)}}
.shelfline{position:relative;height:12px;margin:22px 0 30px;border-radius:7px;z-index:2;
  background:linear-gradient(180deg,#977b4d,#796037);box-shadow:0 3px 0 rgba(72,60,30,.16)}
.shelfline .cluster{position:absolute;left:50%;bottom:100%;width:250px;height:84px;display:block}
.shelfline .catnap{position:absolute;left:calc(50% - 110px);bottom:100%;width:64px;height:30px;display:block}
.shelfline svg{width:100%;height:100%;display:block}
@media(max-width:900px){.shelfline .cluster{display:none}.shelfline .catnap{left:auto;right:26px}}
@media(max-width:900px){.deco-hang{display:none}.deco-plant{width:130px;height:150px;opacity:.8}}
body.calm .deco-hang,body.calm .deco-plant,body.calm .twk,body.calm .glowM,body.calm .catB{animation:none}
</style>"""

AMBIENT_HTML = (
    f'<div class="deco deco-lights">{STRING_LIGHTS_SVG}</div>'
    f'<div class="deco deco-hang">{HANG_PLANT_SVG}</div>'
    f'<div class="deco deco-plant">{MONSTERA_SVG}</div>'
)

SHELF_HTML = (
    '<div class="shelfline" aria-hidden="true">'
    f'<span class="catnap">{CAT_MINI_SVG}</span>'
    f'<span class="cluster">{SHELF_CLUSTER_SVG}</span>'
    '</div>'
)

# v5: the tabs get the same nighttime room as a fixed, dimmed, blurred, scrimmed
# backdrop (static — no parallax — so dense data tabs stay fast). It fills the
# background with cozy depth without competing with the data on top.
TAB_ROOM_CSS = r"""<style>
#room.tabroom{position:fixed;inset:0;z-index:-2;overflow:hidden;pointer-events:none}
#room.tabroom #roomInner{position:absolute;left:-9%;top:-2%;width:118%;
  opacity:.66;filter:blur(1px) saturate(1.02)}
#room.tabroom #roomInner svg{width:100%;height:auto;display:block}
.tabscrim{position:fixed;inset:0;z-index:-1;pointer-events:none;
  background:
    radial-gradient(60vw 44vh at 84% 3%,rgba(255,194,75,.11),transparent 60%),
    linear-gradient(180deg,rgba(3,6,18,.5),rgba(3,6,18,.34) 26%,rgba(3,6,18,.42) 68%,rgba(3,6,18,.72))}
body.calm #room.tabroom #roomInner{opacity:.26}
/* v2 — DENSE TABS: Data-Science, Stats, TikTok candidates and TikTok Stats are
   walls of small numbers. The room drops to a third of its brightness and
   blurs harder behind them, and the scrim darkens, so nothing behind the glass
   is legible enough to interfere with a 12px table cell. Petals go too. */
body.dense #room.tabroom #roomInner{opacity:.22;filter:blur(3px) saturate(.9)}
body.dense .tabscrim{background:
  radial-gradient(60vw 44vh at 84% 3%,rgba(255,194,75,.07),transparent 60%),
  linear-gradient(180deg,rgba(3,6,18,.74),rgba(3,6,18,.66) 26%,rgba(3,6,18,.70) 68%,rgba(3,6,18,.86))}
body.dense .petal{display:none}
body.dense .vine{opacity:.34}
body.dense .spray{opacity:.32}
@media(max-width:640px){#room.tabroom #roomInner{opacity:.24;left:-20%;width:140%}}
@media (prefers-reduced-motion: reduce){#room.tabroom #roomInner{opacity:.3}}
</style>"""


# ---------------------------------------------------------------------------
#  LOFI-JAPAN DECOR — drifting sakura, a glowing paper lantern (chōchin), an
#  origami crane, and floating music notes.  All pointer-events:none, all
#  stilled by calm mode + prefers-reduced-motion, all kept off the data.
# ---------------------------------------------------------------------------
LANTERN_SVG = (
    '<svg viewBox="0 0 96 168" aria-hidden="true">'
    '<defs><radialGradient id="lanG"><stop offset="0" stop-color="#ffd78f" stop-opacity=".7"/>'
    '<stop offset="1" stop-color="#ffd78f" stop-opacity="0"/></radialGradient>'
    '<linearGradient id="lanB" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ff7fb4"/>'
    '<stop offset=".5" stop-color="#ff5c9d"/><stop offset="1" stop-color="#c93a72"/></linearGradient></defs>'
    '<ellipse class="lanGlow" cx="48" cy="92" rx="78" ry="86" fill="url(#lanG)"/>'
    '<line x1="48" y1="0" x2="48" y2="22" stroke="#43351f" stroke-width="2"/>'
    '<rect x="34" y="20" width="28" height="8" rx="2" fill="#342917"/>'
    '<ellipse cx="48" cy="92" rx="33" ry="56" fill="url(#lanB)"/>'
    '<g stroke="#ffd0e2" stroke-width="1.3" opacity=".5" fill="none">'
    '<path d="M48,40 v104"/><path d="M31,48 v88"/><path d="M65,48 v88"/><path d="M20,64 v56"/><path d="M76,64 v56"/></g>'
    '<g stroke="#ffd0e2" stroke-width="1" opacity=".38" fill="none">'
    '<path d="M15,66 Q48,58 81,66"/><path d="M15,92 Q48,84 81,92"/><path d="M15,118 Q48,110 81,118"/></g>'
    '<rect x="37" y="140" width="22" height="9" rx="2" fill="#342917"/>'
    '<rect x="45" y="149" width="6" height="14" rx="2" fill="#ff5c9d"/>'
    '<text x="48" y="104" text-anchor="middle" font-size="30" fill="#ffebc6" '
    'font-family="\'Figtree\',serif" font-weight="800">音</text>'
    '</svg>'
)

CRANE_SVG = (
    '<svg viewBox="0 0 130 96" aria-hidden="true">'
    '<path d="M64,56 L14,30 L60,50 Z" fill="#c8d0e3"/>'
    '<path d="M64,56 L116,28 L68,50 Z" fill="#99c8b2"/>'
    '<path d="M60,50 L68,50 L72,78 L56,78 Z" fill="#b9c3da"/>'
    '<path d="M62,52 L40,14 L52,22 Z" fill="#d4dae9"/>'
    '<path d="M40,14 L30,12 L41,20 Z" fill="#c02b62"/>'
    '<path d="M66,52 L104,80 L92,78 Z" fill="#8fc2aa"/>'
    '<path d="M56,78 L72,78 L78,88 L50,88 Z" fill="#99c8b2"/>'
    '</svg>'
)


# ---------------------------------------------------------------------------
#  CRYSTAL SAKURA
#  The blossoms and drifting petals are glass, not pink: a low-alpha white/
#  pale-cyan body, a bright refractive rim, a faceted inner highlight and a
#  faint prismatic edge (cyan on one side, violet on the other) so they
#  shimmer against the midnight-blue ground instead of sitting on top of it.
# ---------------------------------------------------------------------------
_CRYSTAL_UID = [0]


def _uid(prefix: str) -> str:
    """Document-unique id — inline <svg> defs share one HTML id namespace."""
    _CRYSTAL_UID[0] += 1
    return f"{prefix}{_CRYSTAL_UID[0]}"


def _petal_svg(col: str) -> str:
    """One falling crystal petal. `col` is the pale glass tint for this petal.

    v2 — SOFTENED. The silhouette, the facet and the prismatic refraction are
    all still here, but every high-contrast element has been pulled back:

      · the bright white specular rim is gone (it was the loudest single mark
        on the page — pure white on #05091a is the highest-contrast pairing in
        the whole palette, so it punched far harder than the old pink petals
        ever did on green)
      · the body gradient no longer starts at white; it starts at the petal's
        own pale blue tint, so the fill sits closer to the midnight ground
      · the prismatic rim is thinner and roughly half as opaque — a hint of
        refraction rather than an outline drawn around the shape
      · the facet highlight and centre vein are both dimmer

    Net effect is about half the visual presence, with the same crystal
    character. Read against the room, not on top of it.
    """
    g, h, p = _uid("cg"), _uid("ch"), _uid("cp")
    return (
        '<svg viewBox="0 0 22 22">'
        '<defs>'
        # body: glass gradient. Starts at the petal's own cool tint (not white)
        # so nothing in the fill reaches full contrast against the ground.
        f'<linearGradient id="{g}" x1="0" y1="0" x2=".35" y2="1">'
        f'<stop offset="0" stop-color="{col}" stop-opacity=".34"/>'
        f'<stop offset=".45" stop-color="{col}" stop-opacity=".19"/>'
        f'<stop offset="1" stop-color="#2fe6d6" stop-opacity=".10"/></linearGradient>'
        # inner facet highlight — dimmer, and tinted rather than pure white
        f'<linearGradient id="{h}" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0" stop-color="#dbe9ff" stop-opacity=".42"/>'
        '<stop offset="1" stop-color="#dbe9ff" stop-opacity="0"/></linearGradient>'
        # prismatic edge: still cyan → ivory → violet, at roughly half alpha
        f'<linearGradient id="{p}" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0" stop-color="#2fe6d6" stop-opacity=".42"/>'
        '<stop offset=".55" stop-color="#eef3ff" stop-opacity=".24"/>'
        '<stop offset="1" stop-color="#a273ff" stop-opacity=".38"/></linearGradient>'
        '</defs>'
        # tip notch + main petal body, filled with glass, rimmed with prism
        f'<path d="M11,1.5 C8.5,4 8.5,5.5 11,7 C13.5,5.5 13.5,4 11,1.5 Z" fill="url(#{g})" '
        f'stroke="url(#{p})" stroke-width=".34"/>'
        f'<path d="M11,6 C4.5,8.5 4.5,16.5 11,20 C17.5,16.5 17.5,8.5 11,6 Z" fill="url(#{g})" '
        f'stroke="url(#{p})" stroke-width=".46"/>'
        # faceted inner highlight — the "cut" that still reads as glass, quietly
        f'<path d="M11,7.4 C7.4,9.6 7.2,15 10.4,18.4 L11,12 Z" fill="url(#{h})" opacity=".30"/>'
        # (the bright white specular rim that used to run down the leading
        #  edge at opacity .72 is deliberately removed — see docstring)
        # centre vein, now barely there
        '<path d="M11,8 C11,12 11,16 11,19" stroke="#bcd4f2" stroke-width=".5" fill="none" opacity=".20"/>'
        '</svg>')


LOFI_DECOR_CSS = r"""<style>
.lofi{position:fixed;inset:0;z-index:1;pointer-events:none;overflow:hidden}
/* crystal petals: they catch light instead of casting shadow. v2 — the cyan
   drop-shadow glow is cut from 5px/.45 to 3px/.16 and the ivory halo is gone
   entirely, because a glow is what made these read as foreground objects.
   Peak opacity in the fall keyframes drops too, so they never fully assert. */
.petal{position:absolute;top:-8%;will-change:transform,opacity;
  animation:petalFall linear infinite;
  filter:drop-shadow(0 0 3px rgba(47,230,214,.16))}
.petal svg{width:100%;height:100%;display:block}
@keyframes petalFall{
  0%{transform:translate3d(0,-12vh,0) rotate(0);opacity:0}
  8%{opacity:.52}
  92%{opacity:.4}
  100%{transform:translate3d(var(--dx,50px),112vh,0) rotate(var(--rot,360deg));opacity:0}}
.lantern{position:fixed;top:76px;right:clamp(6px,2.2vw,30px);width:58px;height:100px;z-index:1;pointer-events:none;
  transform-origin:50% 6%;animation:lanSway 6.5s ease-in-out infinite alternate}
.lantern svg{width:100%;height:100%;display:block;overflow:visible}
.lanGlow{animation:lanPulse 5s ease-in-out infinite alternate;transform-box:fill-box;transform-origin:center}
@keyframes lanSway{from{transform:rotate(-3.2deg)}to{transform:rotate(3.2deg)}}
@keyframes lanPulse{from{opacity:.5}to{opacity:.95}}
.crane{position:fixed;left:clamp(6px,2vw,26px);bottom:74px;width:100px;height:75px;z-index:1;opacity:.5;pointer-events:none;
  animation:craneBob 7.5s ease-in-out infinite alternate}
@keyframes craneBob{from{transform:translateY(0) rotate(-1.5deg)}to{transform:translateY(-12px) rotate(1.8deg)}}
.lofinote{position:fixed;z-index:1;pointer-events:none;font-family:'Figtree',sans-serif;font-weight:800;
  color:var(--lamp);opacity:0;animation:noteRise ease-out infinite;text-shadow:0 2px 10px rgba(0,0,0,.4)}
@keyframes noteRise{0%{opacity:0;transform:translateY(8px) rotate(0)}18%{opacity:.85}
  100%{opacity:0;transform:translateY(-66px) translateX(var(--nx,16px)) rotate(var(--nr,14deg))}}
/* border foliage: framing, not decoration to be looked at. The cyan bloom is
   eased right off and the whole layer sits back a stop in opacity. */
.vine{position:fixed;top:0;bottom:0;width:clamp(70px,7.2vw,124px);z-index:1;pointer-events:none;opacity:.72;
  filter:drop-shadow(0 3px 8px rgba(0,0,0,.45)) drop-shadow(0 0 6px rgba(47,230,214,.08))}
.vine svg{width:100%;height:100%;display:block}
.vine.l{left:0}.vine.r{right:0;transform:scaleX(-1)}
.spray{position:fixed;width:clamp(150px,15vw,236px);z-index:1;pointer-events:none;opacity:.7;
  filter:drop-shadow(0 6px 15px rgba(0,0,0,.5)) drop-shadow(0 0 7px rgba(47,230,214,.07))}
.spray svg{width:100%;height:auto;display:block}
.spray.tl{top:-14px;left:-14px}.spray.tr{top:-14px;right:-14px;transform:scaleX(-1)}
.spray.br{bottom:-14px;right:-14px;transform:scale(-1,-1)}.spray.bl{bottom:-14px;left:-14px;transform:scaleY(-1)}
@media(max-width:1120px){.vine{opacity:.62;width:56px}.spray{width:128px;opacity:.64}}
@media(max-width:680px){.vine{display:none}.spray.tr,.spray.bl{display:none}.spray{width:96px;opacity:.55}}
@media(max-width:820px){.crane{display:none}}
@media(max-width:640px){.lantern{width:44px;height:78px;top:72px;right:14px}.lofinote{display:none}}
body.calm .petal,body.calm .lofinote{display:none}
body.calm .lantern,body.calm .crane,body.calm .lanGlow{animation:none}
@media (prefers-reduced-motion: reduce){.petal,.lofinote{display:none}.lantern,.crane,.lanGlow{animation:none}}
/* mission page: the whole sakura layer drifts WITH the scroll (set by JS) instead of sitting still */
#landDeco{position:fixed;inset:0;z-index:1;pointer-events:none;will-change:transform}
#landDeco .vine{top:-320px;bottom:-320px}
</style>"""

# Crystal petal tints — icy blue-white / pale cyan, used at low alpha inside
# the glass gradients above. Nothing here is pink.
#
# v2: each tint is pulled a few degrees toward the midnight ground (#0a1330).
# Same hue family, lower value — so the petals are low-contrast glass instead
# of bright glass. This matters more than opacity: dimming a near-white fill
# just makes grey, whereas starting from a blue-shifted tint keeps the colour.
_SAKURA = ["#b9d2ee", "#a3c4e8", "#aed3ea", "#b4c4ea", "#96bcd8"]


# ---- border foliage: sakura vines down the side edges + corner sprays --------
def _fol_leaf(cx, cy, s, rot, col):
    return (f'<g transform="rotate({rot:.0f} {cx:.1f} {cy:.1f})">'
            f'<path d="M{cx:.1f},{cy:.1f} C{cx-s*0.6:.1f},{cy-s*0.5:.1f} {cx-s*0.5:.1f},{cy-s*1.5:.1f} {cx:.1f},{cy-s*2:.1f} '
            f'C{cx+s*0.5:.1f},{cy-s*1.5:.1f} {cx+s*0.6:.1f},{cy-s*0.5:.1f} {cx:.1f},{cy:.1f} Z" fill="{col}"/>'
            f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{cx:.1f}" y2="{cy-s*1.8:.1f}" stroke="#343d61" stroke-width="{s*0.11:.1f}" opacity=".5"/></g>')


def _fol_blossom(cx, cy, s, hue, cen="#a8c6e4"):
    """A five-petal crystal sakura on the border foliage: translucent glass
    petals with a refractive rim and a lit core, rather than pink.

    v2 — SOFTENED to match `_petal_svg`: the white gradient origin becomes the
    blossom's own cool tint, the prismatic rim runs at roughly half alpha, the
    per-petal specular glints drop from .42 to .16, and the blossom core loses
    its pure-white centre dot (which was the brightest pixel on the border).
    """
    g, p = _uid("bg"), _uid("bp")
    defs = (
        '<defs>'
        f'<radialGradient id="{g}" cx=".34" cy=".28" r=".82">'
        f'<stop offset="0" stop-color="{hue}" stop-opacity=".40"/>'
        f'<stop offset=".55" stop-color="{hue}" stop-opacity=".18"/>'
        '<stop offset="1" stop-color="#2fe6d6" stop-opacity=".09"/></radialGradient>'
        f'<linearGradient id="{p}" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0" stop-color="#2fe6d6" stop-opacity=".40"/>'
        '<stop offset=".5" stop-color="#eef3ff" stop-opacity=".26"/>'
        '<stop offset="1" stop-color="#a273ff" stop-opacity=".38"/></linearGradient>'
        '</defs>')
    petals = []
    for k in range(5):
        px = cx + math.cos(math.radians(k * 72 - 90)) * s * 1.15
        py = cy + math.sin(math.radians(k * 72 - 90)) * s * 1.15
        petals.append(
            f'<ellipse cx="{px:.1f}" cy="{py:.1f}" rx="{s:.1f}" ry="{s*0.72:.1f}" '
            f'fill="url(#{g})" stroke="url(#{p})" stroke-width="{max(.34, s*0.05):.2f}" '
            f'transform="rotate({k*72:.0f} {px:.1f} {py:.1f})"/>'
            # small specular glint on each petal — now a whisper
            f'<ellipse cx="{px - s*0.28:.1f}" cy="{py - s*0.26:.1f}" rx="{s*0.30:.1f}" ry="{s*0.17:.1f}" '
            f'fill="#dbe9ff" opacity=".16" transform="rotate({k*72:.0f} {px:.1f} {py:.1f})"/>')
    core = (f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{s*.42:.1f}" fill="{cen}" opacity=".30"/>'
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{s*.20:.1f}" fill="#cfe0f5" opacity=".34"/>')
    return defs + "".join(petals) + core


# Foliage: cool teal-green leaves so the vines sit inside the app's cyan/green
# accent family; the blossoms are the pale glass tints the crystal gradients
# are built on (no pink anywhere).
#
# v2: both families are darkened toward the midnight ground for the same reason
# as _SAKURA — keep the hue, drop the contrast.
_FOL_GREENS = ["#2c8365", "#22735c", "#3c8f74", "#1e6753", "#4a9a7d"]
_FOL_PINKS = ["#9fc0dd", "#8fb4d8", "#a9c8e6", "#96bcd5", "#86aecd"]


def _side_vine(seed=1, h=1000):
    r = random.Random(seed)
    b = [f'<svg viewBox="0 0 130 {h}" preserveAspectRatio="xMidYMid slice" aria-hidden="true" xmlns="http://www.w3.org/2000/svg">']
    pts = [(26, -20)]
    y = -20
    while y < h + 20:
        y += r.uniform(70, 100)
        x = 20 + (28 if (len(pts) % 2 == 0) else 8) + r.uniform(-6, 6)
        pts.append((x, y))
    d = f'M{pts[0][0]:.0f},{pts[0][1]:.0f} '
    for i in range(1, len(pts)):
        px, py = pts[i-1]; cx, cy = pts[i]
        d += f'Q{(px+cx)/2+18:.0f},{(py+cy)/2:.0f} {cx:.0f},{cy:.0f} '
    b.append(f'<path d="{d}" fill="none" stroke="#514126" stroke-width="4.5" stroke-linecap="round"/>')
    for i in range(1, len(pts)):
        cx, cy = pts[i]
        side = 1 if i % 2 == 0 else -1
        for j in range(r.randint(2, 3)):
            b.append(_fol_leaf(cx + side*(10 + j*10) + r.uniform(-4, 4), cy - 14 + j*16,
                               r.uniform(9, 14), (side*60) + r.uniform(-25, 25), r.choice(_FOL_GREENS)))
        if r.random() < 0.55:
            b.append(_fol_blossom(cx + side*20, cy + 6, r.uniform(7, 10), r.choice(_FOL_PINKS)))
    b.append('</svg>')
    return "".join(b)


def _corner_spray(seed=5):
    r = random.Random(seed)
    b = ['<svg viewBox="0 0 260 260" aria-hidden="true" xmlns="http://www.w3.org/2000/svg">']
    b.append('<path d="M-8,-8 C50,26 92,44 150,70 C186,86 210,120 226,158" fill="none" stroke="#514126" stroke-width="5" stroke-linecap="round"/>')
    b.append('<path d="M60,30 C74,58 78,86 70,120 M150,70 C176,66 200,74 220,96 M120,54 C118,84 128,110 150,128" fill="none" stroke="#514126" stroke-width="3.4" stroke-linecap="round"/>')
    for (x, y) in [(30,16),(66,36),(96,50),(70,110),(120,120),(150,128),(210,92),(224,150),(180,74)]:
        for _k in range(r.randint(1, 2)):
            b.append(_fol_leaf(x + r.uniform(-8, 8), y + r.uniform(-6, 10), r.uniform(11, 17), r.uniform(0, 360), r.choice(_FOL_GREENS)))
    for (x, y, s) in [(60,30,12),(150,70,13),(120,54,10),(216,150,11),(96,120,10),(30,16,9)]:
        b.append(_fol_blossom(x, y, s, r.choice(_FOL_PINKS)))
    for (x, y) in [(88,34),(140,110),(198,116)]:
        # berry dots — dimmed with the rest of the foliage in v2
        b.append(f'<circle cx="{x}" cy="{y}" r="4" fill="#7e97a3" opacity=".7"/>'
                 f'<circle cx="{x}" cy="{y}" r="1.8" fill="#b39a5f" opacity=".8"/>')
    b.append('</svg>')
    return "".join(b)


FOLIAGE_HTML = (
    f'<div class="vine l" aria-hidden="true">{_side_vine(1)}</div>'
    f'<div class="vine r" aria-hidden="true">{_side_vine(4)}</div>'
    f'<div class="spray tl" aria-hidden="true">{_corner_spray(5)}</div>'
    f'<div class="spray tr" aria-hidden="true">{_corner_spray(8)}</div>'
    f'<div class="spray br" aria-hidden="true">{_corner_spray(11)}</div>'
    f'<div class="spray bl" aria-hidden="true">{_corner_spray(2)}</div>'
)



def _lofi_decor_html(petal_count: int = 12, note_count: int = 4) -> str:
    import random
    petals = []
    for i in range(petal_count):
        left = random.uniform(1, 97); size = random.uniform(10, 19)
        dur = random.uniform(10, 20); delay = -random.uniform(0, 20)
        dx = random.uniform(-70, 90); rot = random.choice([340, -320, 400, -380, 300])
        col = random.choice(_SAKURA); op = random.uniform(.5, .85)
        petals.append(
            f'<span class="petal" style="left:{left:.1f}%;width:{size:.0f}px;height:{size:.0f}px;'
            f'animation-duration:{dur:.1f}s;animation-delay:{delay:.1f}s;'
            f'--dx:{dx:.0f}px;--rot:{rot}deg;opacity:{op:.2f}">{_petal_svg(col)}</span>')
    glyphs = ["♪", "♫", "♩"]
    notes = []
    for i in range(note_count):
        left = random.uniform(3, 26); top = random.uniform(128, 250)
        dur = random.uniform(4.5, 7.2); delay = -random.uniform(0, 7)
        notes.append(
            f'<span class="lofinote" style="left:{left:.0f}%;top:{top:.0f}px;font-size:{random.randint(16,24)}px;'
            f'animation-duration:{dur:.1f}s;animation-delay:{delay:.1f}s;'
            f'--nx:{random.randint(-10,26)}px;--nr:{random.randint(-14,20)}deg">{random.choice(glyphs)}</span>')
    return ('<div class="lofi" aria-hidden="true">' + "".join(petals) + "".join(notes) + '</div>'
            + f'<div class="lantern" aria-hidden="true">{LANTERN_SVG}</div>'
            + f'<div class="crane" aria-hidden="true">{CRANE_SVG}</div>'
            + FOLIAGE_HTML)


def _recolor(script: str) -> str:
    """The live upload/progress scripts are reused verbatim. In the lofi-green
    build these had to be recoloured; here the app palette is unchanged, so
    this is a pass-through kept only so the call sites stay identical."""
    return script  # midnight-blue build: the live palette is already correct


def _topbar_l(active: str) -> str:
    pills = "".join(
        f'<a class="{"on" if (key == active or (active == "dsci" and key == "stats")) else ""}" href="{href}">{html.escape(label)}</a>'
        for key, href, label in PILLS
    )
    calm_btn = (
        '<button class="calmbtn" id="calmBtn" type="button" '
        'title="Calm mode — stills every animation" aria-label="Toggle calm mode">'
        + LEAF_SVG_L + 'Calm</button>'
    )
    return (
        '<header class="bar">'
        f'<a class="backhome" href="/"><span class="dot">{BRAND_SVG_L}</span>Piano Shorts</a>'
        f'<nav class="pills">{pills}</nav>'
        + calm_btn +
        '</header>'
    )


# Tabs whose job is small numbers in bulk. These get `body.tab.dense`, which
# pushes the illustrated room further back and stills the petals, so the data
# is never competing with the artwork. Headline tabs keep the full room.
_DENSE_TABS = {"dsci", "stats", "tiktok", "tiktokstats", "candidates"}


def render_page_l(active: str, eyebrow: str, title: str, sub: str, body: str,
                  head_extra: str = "", top_actions: str = "") -> str:
    """Full-page shell for a tab — cream paper, lamp glow, sticky pill bar."""
    topline = (
        '<div class="topline"><div>'
        f'<p class="eyebrow">{html.escape(eyebrow)}</p>'
        f'<h2 class="h2">{html.escape(title)}</h2>'
        + (f'<div class="sub">{sub}</div>' if sub else '')
        + '</div>'
        + (f'<div class="top-actions">{top_actions}</div>' if top_actions else '')
        + '</div>'
    )
    busy = ""
    if RUN_STATE.get("running") or RUN_STATE.get("stats_running"):
        busy = '<noscript><meta http-equiv="refresh" content="7"></noscript>'
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>Piano Shorts — {html.escape(title)}</title>'
        + FONT_HEAD_L + STYLE_L + STYLE_L2 + TAB_ROOM_CSS + LOFI_DECOR_CSS + head_extra
        + f'</head><body class="tab{" dense" if active in _DENSE_TABS else ""}">'
        + f'<div id="room" class="tabroom"><div id="roomInner">{ROOM_SVG_L}</div></div><div class="tabscrim"></div>'
        + _lofi_decor_html()
        + _topbar_l(active)
        + '<main class="page">' + topline + body + '</main>'
        + f'<div class="cbadge">{CAT_MINI_SVG}Piano Shorts · Midnight Lofi</div>'
        + busy + SHELL_SCRIPT_L + _recolor(LIVE_SCRIPT) + '</body></html>'
    )


# ---------------------------------------------------------------------------
#  LIGHT-PAPER SVG CHARTS  (server-rendered, no JS/CDN — legible on cream)
# ---------------------------------------------------------------------------
def bar_chart_l(labels: list, data: list, hot: list | None = None, height: int = 250) -> str:
    """Rounded sage bars on paper; `hot` marks amber (lamp-lit) bars."""
    W, pad_l, pad_r, pad_t, pad_b = 720, 46, 14, 14, 30
    plot_w, plot_h = W - pad_l - pad_r, height - pad_t - pad_b
    n = len(data) or 1
    maxv = max(data) if data and max(data) > 0 else 1
    slot = plot_w / n
    barw = min(40, slot * 0.62)
    base = pad_t + plot_h
    hot = hot or []
    parts = [
        '<defs>'
        '<linearGradient id="lgS" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#37e28b"/><stop offset="1" stop-color="#1f9d63"/></linearGradient>'
        '<linearGradient id="lgA" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#ffc24b"/><stop offset="1" stop-color="#e09a28"/></linearGradient>'
        '</defs>'
    ]
    for frac in (0.0, 0.5, 1.0):
        y = pad_t + plot_h * (1 - frac)
        val = int(maxv * frac)
        lab = f"{val // 1000}k" if val >= 1000 else str(val)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{W - pad_r}" y2="{y:.1f}" stroke="rgba(110,140,255,.14)"/>')
        parts.append(f'<text x="{pad_l - 7}" y="{y + 3:.1f}" text-anchor="end" font-size="10" fill="#6eb192">{lab}</text>')
    for i, v in enumerate(data):
        lb = str(labels[i]) if i < len(labels) else ""
        h = (v / maxv) * plot_h if maxv else 0
        x = pad_l + slot * i + (slot - barw) / 2
        y = base - h
        fill = "url(#lgA)" if i in hot else "url(#lgS)"
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{barw:.1f}" height="{max(1.5, h):.1f}" rx="6" fill="{fill}">'
            f'<title>{html.escape(lb)}: {v:,} views</title></rect>'
        )
        parts.append(
            f'<text x="{x + barw / 2:.1f}" y="{height - pad_b + 14}" text-anchor="middle" font-size="9.5" fill="#6eb192">{html.escape(lb)}</text>'
        )
    return (
        f'<svg viewBox="0 0 {W} {height}" style="width:100%;height:auto;display:block;margin-top:14px;'
        f"font-family:'Figtree',sans-serif\" preserveAspectRatio=\"xMidYMid meet\">{''.join(parts)}</svg>"
    )


# ---------------------------------------------------------------------------
#  THE ROOM — full-bleed nighttime study, panned by scroll (v5)
# ---------------------------------------------------------------------------
ROOM_SVG_L = r'''<svg id="roomSVG" viewBox="0 0 1440 2560" preserveAspectRatio="xMidYMin slice" aria-hidden="true" xmlns="http://www.w3.org/2000/svg">
<defs>
<linearGradient id="wallG" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#161a2d"/><stop offset=".5" stop-color="#121524"/><stop offset="1" stop-color="#060b1c"/></linearGradient>
<linearGradient id="skyG" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#1e3046"/><stop offset="1" stop-color="#304965"/></linearGradient>
<linearGradient id="deskG" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#342813"/><stop offset="1" stop-color="#1d150a"/></linearGradient>
<radialGradient id="glLamp"><stop offset="0" stop-color="#f9dea5" stop-opacity=".95"/><stop offset="1" stop-color="#f9dea5" stop-opacity="0"/></radialGradient>
<radialGradient id="glMoon"><stop offset="0" stop-color="#e6ecfb" stop-opacity=".9"/><stop offset="1" stop-color="#e6ecfb" stop-opacity="0"/></radialGradient>
<radialGradient id="glWarm"><stop offset="0" stop-color="#f1c167" stop-opacity=".55"/><stop offset="1" stop-color="#f1c167" stop-opacity="0"/></radialGradient>
<pattern id="rp1" width="46" height="120" patternUnits="userSpaceOnUse" patternTransform="rotate(11)"><line x1="10" y1="0" x2="10" y2="22" stroke="#c1d0df" stroke-width="1.8" stroke-linecap="round" opacity=".5"/></pattern>
<pattern id="rp2" width="64" height="150" patternUnits="userSpaceOnUse" patternTransform="rotate(11)"><line x1="30" y1="0" x2="30" y2="26" stroke="#acbfd1" stroke-width="1.4" stroke-linecap="round" opacity=".38"/></pattern>
<clipPath id="winC"><rect x="150" y="150" width="440" height="470" rx="8"/></clipPath>
<linearGradient id="ivory" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#efe8d4"/><stop offset=".8" stop-color="#e2dac4"/><stop offset="1" stop-color="#cfc7ae"/></linearGradient>
</defs>

<!-- ================= WALL ================= -->
<rect width="1440" height="2560" fill="url(#wallG)"/>

<!-- ============ BAND 1: WINDOW • DESK • PIANO • LAMP ============ -->
<!-- window -->
<rect x="128" y="128" width="484" height="514" rx="16" fill="#362914"/>
<rect x="150" y="150" width="440" height="470" rx="8" fill="url(#skyG)"/>
<g clip-path="url(#winC)">
  <circle cx="250" cy="250" r="140" fill="url(#glMoon)"/>
  <circle cx="250" cy="250" r="46" fill="#e1e6f3"/>
  <circle cx="278" cy="238" r="46" fill="#304965" opacity=".55"/>
  <circle cx="470" cy="220" r="2.4" fill="#c8d2e9"/><circle cx="520" cy="300" r="1.8" fill="#c8d2e9"/><circle cx="400" cy="200" r="1.6" fill="#c8d2e9"/><circle cx="540" cy="410" r="2" fill="#c8d2e9"/><circle cx="330" cy="420" r="1.6" fill="#c1d0df"/>
  <path d="M150,500 Q290,430 400,486 T590,470 V620 H150 Z" fill="#121524"/>
  <path d="M150,540 Q300,478 430,520 T590,520 V620 H150 Z" fill="#0d101b"/>
  <rect class="rainA" x="120" y="-320" width="500" height="900" fill="url(#rp1)"/>
  <rect class="rainB" x="120" y="-360" width="500" height="980" fill="url(#rp2)"/>
</g>
<!-- muntins -->
<rect x="366" y="150" width="10" height="470" fill="#362914"/>
<rect x="150" y="380" width="440" height="10" fill="#362914"/>
<!-- curtains -->
<rect x="108" y="112" width="524" height="10" rx="5" fill="#261d0e"/>
<path class="curt" d="M132,122 C158,240 122,430 150,632 q14,22 46,22 L196,122 Z" fill="#22273e" opacity=".96"/>
<path class="curt" d="M632,122 C606,240 642,430 614,632 q-14,22 -46,22 L568,122 Z" fill="#22273e" opacity=".96"/>
<!-- moonlight beam across the desk -->
<path d="M210,620 L470,620 L690,940 L120,940 Z" fill="#c1d0df" opacity=".05"/>

<!-- desk -->
<rect x="0" y="852" width="1440" height="200" fill="url(#deskG)"/>
<rect x="0" y="852" width="1440" height="8" fill="#423318" opacity=".9"/>
<path d="M80,910 q220,8 440,3 M840,946 q260,-8 520,4" stroke="#514126" stroke-width="2" opacity=".25" fill="none"/>

<!-- upright piano on the desk, ivory keys catching the lamp -->
<g>
  <rect x="470" y="590" width="470" height="262" rx="10" fill="#281f12"/>
  <rect x="470" y="590" width="470" height="30" rx="8" fill="#342917"/>
  <rect x="486" y="628" width="438" height="150" rx="6" fill="#201a0f"/>
  <rect x="512" y="650" width="386" height="104" rx="4" fill="#1a150c"/>
  <path d="M512,650 h386 v104" fill="none" stroke="#33241480" stroke-width="2"/>
  <!-- brass candle sconces -->
  <circle cx="560" cy="612" r="4" fill="#c89a45"/><circle cx="850" cy="612" r="4" fill="#c89a45"/>
  <!-- fallboard + keybed -->
  <rect x="470" y="778" width="470" height="18" fill="#1b150c"/>
  <rect x="486" y="796" width="438" height="46" fill="url(#ivory)"/>
  <g fill="#171411">
    <rect x="512" y="796" width="10" height="30"/><rect x="542" y="796" width="10" height="30"/>
    <rect x="586" y="796" width="10" height="30"/><rect x="616" y="796" width="10" height="30"/><rect x="646" y="796" width="10" height="30"/>
    <rect x="690" y="796" width="10" height="30"/><rect x="720" y="796" width="10" height="30"/>
    <rect x="764" y="796" width="10" height="30"/><rect x="794" y="796" width="10" height="30"/><rect x="824" y="796" width="10" height="30"/>
    <rect x="868" y="796" width="10" height="30"/><rect x="898" y="796" width="10" height="30"/>
  </g>
  <g stroke="#cbc2a8" stroke-width="1" opacity=".6"><line x1="504" y1="796" x2="504" y2="842"/><line x1="534" y1="796" x2="534" y2="842"/><line x1="564" y1="796" x2="564" y2="842"/><line x1="608" y1="796" x2="608" y2="842"/><line x1="638" y1="796" x2="638" y2="842"/><line x1="682" y1="796" x2="682" y2="842"/><line x1="712" y1="796" x2="712" y2="842"/><line x1="756" y1="796" x2="756" y2="842"/><line x1="786" y1="796" x2="786" y2="842"/><line x1="816" y1="796" x2="816" y2="842"/><line x1="860" y1="796" x2="860" y2="842"/><line x1="890" y1="796" x2="890" y2="842"/></g>
  <!-- warm rim light on the right edge from the lamp -->
  <rect x="930" y="590" width="10" height="262" fill="#f1c167" opacity=".18"/>
  <!-- pedals -->
  <rect x="670" y="852" width="14" height="26" rx="3" fill="#b38c44"/><rect x="726" y="852" width="14" height="26" rx="3" fill="#b38c44"/>
</g>

<!-- left of piano: books + headphones -->
<rect x="150" y="812" width="150" height="16" rx="3" fill="#3e6958"/>
<rect x="164" y="792" width="126" height="16" rx="3" fill="#b08234"/>
<rect x="178" y="772" width="104" height="16" rx="3" fill="#497b68"/>
<path d="M320,806 a44,44 0 0 1 88,0" stroke="#22283f" stroke-width="8" fill="none"/>
<rect x="304" y="782" width="22" height="30" rx="9" fill="#22283f"/><rect x="400" y="782" width="22" height="30" rx="9" fill="#22283f"/>

<!-- right of piano: mug + steam, sleeping cat, the desk lamp -->
<ellipse cx="1060" cy="852" rx="150" ry="26" fill="#f7db9f" opacity=".12"/>
<ellipse cx="1010" cy="850" rx="26" ry="5" fill="#514126" opacity=".5"/>
<rect x="984" y="800" width="52" height="50" rx="8" fill="#624d2b"/>
<path d="M1036,812 a14,14 0 0 1 0,26" stroke="#624d2b" stroke-width="7" fill="none"/>
<ellipse cx="1010" cy="801" rx="22" ry="6" fill="#43351f"/>
<path class="steamA" d="M1000,788 q-9,-16 0,-32 q9,-16 0,-24" stroke="#dfe4f0" stroke-width="4" fill="none" stroke-linecap="round" opacity=".5"/>
<path class="steamB" d="M1022,788 q9,-16 0,-32 q-9,-16 0,-24" stroke="#dfe4f0" stroke-width="3.2" fill="none" stroke-linecap="round" opacity=".4"/>
<g class="catB">
  <path class="tailF" d="M1092,838 q-34,-6 -28,-38 q5,-20 28,-20" stroke="#ddd1b4" stroke-width="13" fill="none" stroke-linecap="round"/>
  <ellipse cx="1188" cy="818" rx="84" ry="38" fill="#e2d7ba"/>
  <ellipse cx="1216" cy="806" rx="30" ry="19" fill="#d4c39b"/>
  <circle cx="1120" cy="800" r="28" fill="#e2d7ba"/>
  <path d="M1100,780 l9,-19 l13,13 z" fill="#e2d7ba"/><path d="M1128,774 l12,-16 l10,16 z" fill="#e2d7ba"/>
  <path d="M1105,777 l5,-11 l7,7 z" fill="#caa985"/><path d="M1130,772 l7,-10 l6,10 z" fill="#caa985"/>
  <path d="M1108,802 q6,4 12,0 M1128,802 q6,4 12,0" stroke="#786b4e" stroke-width="2.4" fill="none" stroke-linecap="round"/>
</g>
<text class="zzt z1" x="1150" y="748" font-size="24" fill="#7cb89c" font-family="Figtree,sans-serif" font-weight="800">z</text>
<text class="zzt z2" x="1176" y="720" font-size="19" fill="#7cb89c" font-family="Figtree,sans-serif" font-weight="800">z</text>
<text class="zzt z3" x="1198" y="695" font-size="15" fill="#7cb89c" font-family="Figtree,sans-serif" font-weight="800">z</text>
<!-- desk lamp -->
<ellipse class="lampGlow" cx="1250" cy="770" rx="240" ry="150" fill="url(#glLamp)" opacity=".7"/>
<ellipse cx="1300" cy="852" rx="44" ry="10" fill="#261d0e"/>
<path d="M1300,850 V720 Q1300,678 1256,672" stroke="#261d0e" stroke-width="9" fill="none" stroke-linecap="round"/>
<g transform="rotate(-24 1256 672)"><path d="M1210,650 h92 l-20,52 h-52 z" fill="#d6a03f"/><ellipse cx="1256" cy="702" rx="24" ry="9" fill="#f9dea5"/></g>

<!-- ============ BAND 2: SHELVES • PLANTS • ART • STRING LIGHTS ============ -->
<!-- string lights swagged across -->
<path d="M-10,1120 Q360,1210 720,1130 T1450,1150" fill="none" stroke="#261d0e" stroke-width="2.4" opacity=".7"/>
<g fill="#f1ca76">
  <circle cx="120" cy="1168" r="6"/><circle cx="300" cy="1196" r="6"/><circle cx="480" cy="1180" r="6"/><circle cx="660" cy="1146" r="6"/><circle cx="840" cy="1150" r="6"/><circle cx="1020" cy="1176" r="6"/><circle cx="1200" cy="1170" r="6"/><circle cx="1360" cy="1156" r="6"/>
</g>
<g fill="#f1ca76" opacity=".18">
  <circle cx="120" cy="1168" r="16"/><circle cx="300" cy="1196" r="16"/><circle cx="480" cy="1180" r="16"/><circle cx="660" cy="1146" r="16"/><circle cx="840" cy="1150" r="16"/><circle cx="1020" cy="1176" r="16"/><circle cx="1200" cy="1170" r="16"/><circle cx="1360" cy="1156" r="16"/>
</g>

<!-- big bookshelf -->
<rect x="150" y="1300" width="640" height="18" rx="4" fill="#382c15"/>
<rect x="150" y="1560" width="640" height="18" rx="4" fill="#382c15"/>
<!-- upper shelf: books, radio -->
<g>
  <rect x="176" y="1224" width="20" height="76" rx="2" fill="#3e6958"/><rect x="200" y="1240" width="18" height="60" rx="2" fill="#b08234"/>
  <rect x="222" y="1216" width="22" height="84" rx="2" fill="#497b68"/><rect x="248" y="1232" width="16" height="68" rx="2" fill="#8a3051"/>
  <g transform="rotate(-13 300 1300)"><rect x="290" y="1230" width="20" height="70" rx="2" fill="#333c5f"/></g>
  <rect x="360" y="1244" width="104" height="56" rx="10" fill="#201a11"/>
  <circle cx="388" cy="1272" r="12" fill="#0e0b08" stroke="#c89a45" stroke-width="2"/>
  <rect x="410" y="1258" width="40" height="7" rx="3.5" fill="#c89a45" opacity=".7"/>
  <rect x="410" y="1272" width="40" height="7" rx="3.5" fill="#c89a45" opacity=".45"/>
  <!-- trailing vine -->
  <g class="vineS"><path d="M556,1300 C574,1364 540,1430 566,1500" stroke="#384268" stroke-width="4" fill="none"/>
  <ellipse cx="570" cy="1360" rx="13" ry="8" fill="#4b806c" transform="rotate(-18 570 1360)"/>
  <ellipse cx="548" cy="1424" rx="13" ry="8" fill="#538d76" transform="rotate(14 548 1424)"/>
  <ellipse cx="568" cy="1486" rx="14" ry="9" fill="#4b806c" transform="rotate(-8 568 1486)"/></g>
  <rect x="600" y="1226" width="24" height="74" rx="2" fill="#3e6958"/><rect x="626" y="1240" width="18" height="60" rx="2" fill="#c18f3f"/><rect x="648" y="1220" width="22" height="80" rx="2" fill="#497b68"/>
</g>
<!-- lower shelf: camera, books, plant pot -->
<g>
  <rect x="176" y="1486" width="22" height="74" rx="2" fill="#497b68"/><rect x="200" y="1500" width="18" height="60" rx="2" fill="#a37731"/><rect x="222" y="1480" width="22" height="80" rx="2" fill="#3e6958"/>
  <rect x="300" y="1512" width="70" height="48" rx="8" fill="#201a11"/>
  <circle cx="335" cy="1536" r="16" fill="#0e0b08" stroke="#c89a45" stroke-width="3"/><rect x="308" y="1502" width="18" height="10" rx="3" fill="#201a11"/>
  <path d="M470,1560 l8,-40 h44 l8,40 z" fill="#604a29"/>
  <path d="M486,1520 C476,1500 460,1494 448,1498 M494,1520 C494,1496 502,1484 516,1478 M502,1520 C516,1508 532,1504 544,1508" stroke="#384268" stroke-width="4" fill="none"/>
  <ellipse cx="448" cy="1496" rx="12" ry="7" fill="#4b806c" transform="rotate(-28 448 1496)"/>
  <ellipse cx="516" cy="1476" rx="13" ry="7.5" fill="#538d76" transform="rotate(-58 516 1476)"/>
  <ellipse cx="544" cy="1506" rx="12" ry="7" fill="#4b806c" transform="rotate(20 544 1506)"/>
  <rect x="620" y="1484" width="22" height="76" rx="2" fill="#333c5f"/><rect x="644" y="1498" width="18" height="62" rx="2" fill="#8a3051"/>
</g>

<!-- framed prints on the right wall -->
<rect x="900" y="1200" width="150" height="196" rx="8" fill="#261d0e"/>
<rect x="918" y="1218" width="114" height="160" fill="#121524"/>
<path d="M930,1360 l30,-48 l24,30 l22,-36 l26,54 z" fill="#4b806c"/><circle cx="1006" cy="1252" r="15" fill="#ffc24b"/>
<rect x="1096" y="1250" width="120" height="120" rx="8" fill="#261d0e"/>
<rect x="1112" y="1266" width="88" height="88" fill="#121524"/>
<path d="M1126,1342 v-44 l48,-9 v44" stroke="#538d76" stroke-width="4" fill="none"/><circle cx="1126" cy="1345" r="6" fill="#538d76"/><circle cx="1174" cy="1336" r="6" fill="#538d76"/>
<!-- monstera in a corner pot -->
<g class="vineS">
<path d="M960,1600 C956,1520 940,1470 900,1440" stroke="#2b3250" stroke-width="7" fill="none"/>
<path d="M900,1440 C852,1436 838,1382 862,1348 C900,1372 924,1420 900,1452 C892,1460 906,1448 900,1440 Z" fill="#384268"/>
<path d="M1000,1600 C1006,1508 1016,1454 1060,1420" stroke="#2b3250" stroke-width="7" fill="none"/>
<path d="M1060,1420 C1054,1362 1090,1326 1140,1332 C1148,1384 1116,1428 1070,1432 C1062,1428 1058,1424 1060,1420 Z" fill="#4b806c"/>
<path d="M984,1600 C988,1524 992,1484 984,1452 C956,1430 954,1378 986,1350 C1024,1374 1030,1432 1000,1462 Z" fill="#538d76"/>
</g>
<rect x="936" y="1600" width="112" height="70" rx="10" fill="#604a29"/>
<path d="M936,1600 h112 l-10,70 h-92 z" fill="#513e21"/>

<!-- ============ BAND 3: READING NOOK • RECORD PLAYER • FLOOR LAMP ============ -->
<!-- round rug -->
<ellipse cx="720" cy="2260" rx="560" ry="150" fill="#16192c"/>
<ellipse cx="720" cy="2260" rx="560" ry="150" fill="none" stroke="#cba765" stroke-width="3" opacity=".5"/>
<ellipse cx="720" cy="2260" rx="470" ry="124" fill="none" stroke="#384268" stroke-width="2" opacity=".55"/>
<ellipse cx="720" cy="2260" rx="380" ry="100" fill="#121625"/>

<!-- floor lamp (left) with warm glow -->
<ellipse class="lampGlow" cx="250" cy="1980" rx="230" ry="220" fill="url(#glWarm)" opacity=".6"/>
<rect x="242" y="2010" width="16" height="300" rx="6" fill="#261d0e"/>
<ellipse cx="250" cy="2318" rx="60" ry="14" fill="#201a0f"/>
<path d="M206,2010 h88 l-20,-64 h-48 z" fill="#d6a03f"/>
<ellipse cx="250" cy="2012" rx="44" ry="10" fill="#f9dea5"/>

<!-- armchair (dark sage velvet) with curled cat -->
<g>
  <path d="M470,2300 v-150 q0,-70 70,-70 h150 q70,0 70,70 v150 Z" fill="#29304c"/>
  <path d="M470,2170 q-40,0 -40,60 v70 h50 v-120 Z" fill="#232941"/>
  <path d="M730,2170 q40,0 40,60 v70 h-50 v-120 Z" fill="#232941"/>
  <path d="M500,2150 q80,-26 200,0 v50 q-100,-22 -200,0 Z" fill="#323a5c"/>
  <path d="M480,2300 h300 v20 q0,10 -10,10 h-280 q-10,0 -10,-10 Z" fill="#20253b"/>
  <!-- curled cat on the seat -->
  <g class="catB"><ellipse cx="620" cy="2196" rx="70" ry="30" fill="#ddd1b4"/>
  <ellipse cx="588" cy="2188" rx="26" ry="18" fill="#cebf99"/>
  <path d="M574,2176 l6,-14 l12,10 z" fill="#ddd1b4"/><path d="M598,2172 l11,-13 l8,15 z" fill="#ddd1b4"/>
  <path class="tailF" d="M690,2200 q34,4 30,-24" stroke="#ddd1b4" stroke-width="12" fill="none" stroke-linecap="round"/></g>
</g>

<!-- record console (right) with turntable -->
<g>
  <rect x="900" y="2170" width="330" height="150" rx="10" fill="#342917"/>
  <rect x="900" y="2170" width="330" height="14" rx="6" fill="#423318"/>
  <rect x="922" y="2200" width="120" height="98" rx="6" fill="#201a0f"/>
  <rect x="1064" y="2200" width="146" height="98" rx="6" fill="#281f12"/>
  <!-- turntable on top -->
  <rect x="946" y="2110" width="220" height="60" rx="8" fill="#281f12"/>
  <circle class="disc" cx="1010" cy="2140" r="34" fill="#12110f"/>
  <circle cx="1010" cy="2140" r="12" fill="#c18f3f"/><circle cx="1010" cy="2140" r="3" fill="#201a0f"/>
  <circle cx="1010" cy="2140" r="26" fill="none" stroke="#35312d" stroke-width="1"/>
  <rect x="1120" y="2116" width="10" height="46" rx="3" fill="#514126"/>
  <line x1="1125" y1="2120" x2="1044" y2="2138" stroke="#887654" stroke-width="3"/>
  <!-- leaning vinyl records -->
  <g transform="rotate(-8 1200 2260)"><rect x="1176" y="2176" width="8" height="120" fill="#171411"/><circle cx="1180" cy="2236" r="0"/></g>
  <ellipse cx="1198" cy="2258" rx="52" ry="52" fill="#141210"/><ellipse cx="1198" cy="2258" rx="18" ry="18" fill="#3e6958"/>
</g>

<!-- tall plant (right of console) -->
<g class="vineS">
<rect x="1250" y="2150" width="90" height="150" rx="10" fill="#604a29"/>
<path d="M1250,2150 h90 l-8,150 h-74 z" fill="#513e21"/>
<path d="M1296,2150 C1290,2040 1300,1980 1330,1940" stroke="#2b3250" stroke-width="7" fill="none"/>
<path d="M1330,1940 C1326,1888 1360,1856 1404,1864 C1410,1912 1380,1952 1338,1954 Z" fill="#4b806c"/>
<path d="M1296,2150 C1290,2050 1270,2004 1236,1978" stroke="#2b3250" stroke-width="7" fill="none"/>
<path d="M1236,1978 C1196,1958 1190,1904 1218,1878 C1252,1904 1256,1954 1230,1982 Z" fill="#384268"/>
<path d="M1290,2150 C1294,2060 1298,2020 1290,1990" stroke="#2b3250" stroke-width="6" fill="none"/>
<path d="M1290,1990 C1262,1968 1260,1918 1292,1892 C1326,1916 1330,1968 1300,1996 Z" fill="#538d76"/>
</g>

<!-- side table + candle (between chair and console) -->
<rect x="820" y="2210" width="70" height="100" rx="6" fill="#342917"/>
<ellipse cx="855" cy="2210" rx="42" ry="10" fill="#423318"/>
<ellipse class="lampGlow" cx="855" cy="2168" rx="80" ry="70" fill="url(#glWarm)" opacity=".5"/>
<rect x="846" y="2168" width="18" height="34" rx="3" fill="#e7ddc4"/>
<ellipse cx="855" cy="2160" rx="7" ry="12" fill="#f7ca69"/><ellipse cx="855" cy="2158" rx="3" ry="7" fill="#fff1cf"/>

<!-- soft vignette over everything -->
<rect width="1440" height="2560" fill="url(#glMoon)" opacity="0"/>
</svg>'''


# ---------------------------------------------------------------------------
#  LANDING PAGE  (/)  — the Lofi Piano Desk mission page
# ---------------------------------------------------------------------------
_LANDING_L = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>PianoClip — Slow Piano, Sharp Data</title>
<meta name="description" content="PianoClip turns lamp-lit piano performances into a growing audience — a daily posting schedule, live analytics, and one-click cross-posting, all from one calm green desk.">
__FONTHEAD__
<style>
:root{
  --paper:#05091a;--paper2:#03060f;
  --card:rgba(20,34,78,.38);--card2:rgba(14,26,64,.44);--well:rgba(6,12,34,.4);
  --ink:#eef3ff;--soft:#9fb0d6;--faint:#7f92bd;
  --sage:#8fb4ff;--moss:#37e28b;--fern:#5cf0a8;--mint:#303859;--leaf:#2fe6d6;
  --amber:#ffc24b;--lamp:#ffd98a;--wood:#d9a860;
  --good:#37e28b;--err:#ff5c9d;
  --line:rgba(160,185,255,.13);--line2:rgba(160,185,255,.26);
  --shadow:0 30px 60px -30px rgba(0,0,0,.66);--maxw:1180px;
  --font:-apple-system,BlinkMacSystemFont,'SF Pro Text','Figtree','Helvetica Neue',Helvetica,Arial,sans-serif;
  --disp:'Figtree',-apple-system,BlinkMacSystemFont,'SF Pro Display',sans-serif;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{background:var(--paper);color:var(--ink);font-family:var(--font);font-weight:500;
  line-height:1.65;overflow-x:hidden;-webkit-font-smoothing:antialiased}
/* base night wash sitting behind the room; the lamp glow lives in #roomGlow.
   Mirrors the live dashboard's .stage wash (violet → blue → cyan → pink). */
body::before{content:"";position:fixed;inset:0;z-index:-2;pointer-events:none;
  background:
    radial-gradient(48% 40% at 20% 16%,rgba(162,115,255,.30),transparent 60%),
    radial-gradient(46% 42% at 84% 24%,rgba(77,132,255,.26),transparent 60%),
    radial-gradient(65% 55% at 50% 104%,rgba(47,230,214,.18),transparent 60%),
    radial-gradient(40% 40% at 92% 88%,rgba(255,92,157,.12),transparent 60%),
    linear-gradient(180deg,#0a1330,#05091a 60%,#03060f)}
body::after{content:"";position:fixed;inset:0;z-index:2;pointer-events:none;opacity:.04;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='140' height='140'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='2'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='.7'/%3E%3C/svg%3E")}
::selection{background:rgba(110,140,255,.3);color:#eef3ff}
.wrap{max-width:var(--maxw);margin:0 auto;padding:0 26px;position:relative;z-index:3}

/* ---- THE ROOM: full-bleed nighttime study, panned as you scroll ---- */
#room{position:fixed;inset:0;z-index:-1;overflow:hidden;pointer-events:none}
#roomInner{position:absolute;left:0;top:0;width:100%;will-change:transform}
#roomInner svg{width:100%;height:auto;display:block}
#roomGlow{position:fixed;inset:0;z-index:0;pointer-events:none;
  background:radial-gradient(44vw 40vh at 84% var(--gy,24%),rgba(255,205,130,.20),transparent 60%)}
#roomScrim{position:fixed;inset:0;z-index:0;pointer-events:none;
  background:linear-gradient(180deg,rgba(3,6,18,.62),rgba(3,6,18,.12) 24%,rgba(3,6,18,.1) 60%,rgba(3,6,18,.66)),
  radial-gradient(140vw 70vh at 50% 8%,transparent 40%,rgba(3,6,15,.5))}
/* rain + scene animations (scoped to the room SVG) */
#roomInner .rainA{animation:rainF1 1.1s linear infinite}
#roomInner .rainB{animation:rainF2 1.8s linear infinite}
@keyframes rainF1{to{transform:translateY(240px)}}
@keyframes rainF2{to{transform:translateY(300px)}}
#roomInner .curt{transform-box:fill-box;transform-origin:top center;animation:curtS 9s ease-in-out infinite alternate}
@keyframes curtS{from{transform:skewX(-1deg)}to{transform:skewX(1.3deg)}}
#roomInner .vineS{transform-box:fill-box;transform-origin:top center;animation:swayD 7.5s ease-in-out infinite alternate}
@keyframes swayD{from{transform:rotate(-1.4deg)}to{transform:rotate(1.4deg)}}
#roomInner .steamA,#roomInner .steamB{transform-box:fill-box;animation:steamUp 3.8s ease-in-out infinite}
#roomInner .steamB{animation-delay:1.8s}
@keyframes steamUp{0%{opacity:0;transform:translateY(10px)}30%{opacity:.5}100%{opacity:0;transform:translateY(-26px)}}
#roomInner .lampGlow{animation:glowP2 5s ease-in-out infinite alternate;transform-box:fill-box;transform-origin:center}
@keyframes glowP2{from{opacity:.5}to{opacity:.9}}
#roomInner .tailF{transform-box:fill-box;transform-origin:right center;animation:tailW 7s ease-in-out infinite}
@keyframes tailW{0%,70%,100%{transform:rotate(0)}80%{transform:rotate(8deg)}90%{transform:rotate(-4deg)}}
#roomInner .catB{animation:breath 3.6s ease-in-out infinite alternate;transform-box:fill-box;transform-origin:center bottom}
@keyframes breath{from{transform:scaleY(1)}to{transform:scaleY(1.04)}}
#roomInner .disc{animation:spinD 3.4s linear infinite;transform-box:fill-box;transform-origin:center}
@keyframes spinD{to{transform:rotate(360deg)}}
#roomInner .zzt{opacity:0;animation:zzz 4.6s ease-in-out infinite}
#roomInner .zzt.z2{animation-delay:.6s}#roomInner .zzt.z3{animation-delay:1.2s}
@keyframes zzz{0%,60%,100%{opacity:0;transform:translateY(4px)}20%,40%{opacity:.8;transform:translateY(-5px)}}
#motes{position:fixed;inset:0;width:100vw;height:100vh;z-index:2;pointer-events:none}
#progress{position:fixed;top:0;left:0;height:3px;width:0;z-index:50;background:linear-gradient(90deg,var(--sage),var(--lamp));border-radius:0 3px 3px 0}

/* ---- nav ---- */
nav{position:fixed;top:0;left:0;right:0;z-index:40;display:flex;align-items:center;justify-content:space-between;
  padding:16px clamp(18px,4vw,44px);transition:background .4s,box-shadow .4s,padding .4s}
nav.solid{background:rgba(8,15,40,.82);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);
  box-shadow:0 1px 0 var(--line),0 18px 40px -34px rgba(0,0,0,.7);padding-top:11px;padding-bottom:11px}
.brand{display:flex;align-items:center;gap:11px;font-family:var(--disp);font-weight:700;font-size:19px;
  letter-spacing:-.02em;color:var(--ink);text-decoration:none}
.brand .keys{width:32px;height:32px;border-radius:9px;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(150deg,#8a6a3b,#604925);box-shadow:inset 0 1px 0 rgba(226,238,255,.35)}
.brand .keys svg{width:17px;height:17px}
.navlinks{display:flex;gap:2px;background:rgba(18,32,74,.55);border:1px solid var(--line);
  padding:5px;border-radius:999px;backdrop-filter:blur(8px)}
.navlinks a{color:var(--soft);text-decoration:none;font-size:13.5px;padding:8px 14px;border-radius:999px;transition:.22s;white-space:nowrap;font-weight:700}
.navlinks a:hover{color:var(--fern);background:rgba(110,140,255,.14)}
.nav-cta{font-family:var(--disp);font-size:13px;font-weight:700;padding:9px 18px;border-radius:999px;
  background:linear-gradient(150deg,var(--lamp),var(--amber));color:#1d170a;text-decoration:none;transition:.22s;white-space:nowrap;
  box-shadow:0 12px 30px -12px rgba(255,194,75,.6)}
.nav-cta:hover{background:linear-gradient(150deg,#ffdb8c,#f1c167);transform:translateY(-1px)}
@media(max-width:980px){.navlinks{display:none}}

/* ---- hero ---- */
.hero{min-height:100vh;display:flex;flex-direction:column;justify-content:center;position:relative;padding-top:110px;padding-bottom:44px}
.eyebrow{display:inline-flex;align-items:center;gap:9px;font-size:12px;font-weight:800;letter-spacing:.14em;
  text-transform:uppercase;color:var(--moss);margin-bottom:24px}
.eyebrow .pulse{width:8px;height:8px;border-radius:50%;background:var(--good);box-shadow:0 0 0 0 rgba(55,226,139,.6);animation:pulse 2.4s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(55,226,139,.5)}70%{box-shadow:0 0 0 11px rgba(55,226,139,0)}100%{box-shadow:0 0 0 0 rgba(55,226,139,0)}}
h1.hero-title{font-family:var(--disp);font-weight:800;font-size:clamp(44px,8.2vw,108px);line-height:1.02;letter-spacing:-.04em;margin-bottom:28px}
h1.hero-title .soft{color:var(--sage)}
h1.hero-title .warm{color:var(--amber)}
.hero-title .line{display:block;overflow:hidden;padding-bottom:.08em;margin-bottom:-.08em}
.hero-title .line span{display:inline-block;transform:translateY(112%);animation:rise .9s cubic-bezier(.19,1,.22,1) forwards}
.hero-title .line:nth-child(2) span{animation-delay:.12s}
@keyframes rise{to{transform:translateY(0)}}
.hero-sub{max-width:640px;font-size:clamp(16px,1.9vw,19px);color:var(--soft);margin-bottom:36px;line-height:1.75;opacity:0;animation:fade 1s ease .5s forwards}
.hero-sub b{color:var(--fern)}
@keyframes fade{to{opacity:1}}
.hero-actions{display:flex;gap:13px;flex-wrap:wrap;opacity:0;animation:fade 1s ease .7s forwards}
.btn{font-family:var(--disp);font-size:14.5px;font-weight:700;padding:14px 27px;border-radius:999px;cursor:pointer;
  text-decoration:none;transition:.25s;border:none;display:inline-flex;align-items:center;gap:9px}
.btn-primary{background:linear-gradient(150deg,#5c9d84,#3c755f);color:#f4f7ff;box-shadow:0 16px 36px -16px rgba(0,0,0,.75)}
.btn-primary:hover{background:linear-gradient(150deg,#68b08f,#49876f);transform:translateY(-2px)}
.btn-ghost{background:rgba(18,32,74,.5);color:var(--fern);border:1px solid var(--line2);backdrop-filter:blur(6px)}
.btn-ghost:hover{background:rgba(110,140,255,.16)}

/* the hero now floats over the full-bleed room; a soft scrim keeps text legible */
.hero-scrim{position:absolute;left:0;right:0;top:0;height:78vh;z-index:-1;pointer-events:none;
  background:radial-gradient(80vw 60vh at 30% 34%,rgba(3,6,18,.66),transparent 70%)}
.hero .eyebrow{color:var(--sage)}
.hero-sub b{color:var(--fern)}
.scrolldown{margin-top:56px;display:inline-flex;align-items:center;gap:10px;color:var(--faint);
  font-size:12px;font-weight:800;letter-spacing:.14em;text-transform:uppercase;opacity:0;animation:fade 1.1s ease 1.1s forwards}
.scrolldown .mouse{width:22px;height:34px;border:2px solid var(--line2);border-radius:12px;position:relative}
.scrolldown .mouse::after{content:"";position:absolute;left:50%;top:6px;width:3px;height:7px;border-radius:2px;
  background:var(--lamp);transform:translateX(-50%);animation:wheel 1.8s ease-in-out infinite}
@keyframes wheel{0%,100%{opacity:.3;transform:translate(-50%,0)}50%{opacity:1;transform:translate(-50%,7px)}}
/* rolling-hills section divider */
.hills{position:relative;z-index:2;height:120px;margin:10px 0 -60px;pointer-events:none;opacity:.55}
.hills svg{width:100%;height:100%;display:block}

/* ---- sections ---- */
section{padding:clamp(90px,14vh,170px) 0;position:relative;z-index:3}
.sec-tag{font-size:12px;font-weight:800;letter-spacing:.14em;text-transform:uppercase;color:var(--sage);
  margin-bottom:16px;display:flex;align-items:center;gap:10px}
.sec-tag::before{content:"";width:34px;height:2px;background:var(--sage);opacity:.7;border-radius:2px}
h2.sec-title{font-family:var(--disp);font-weight:800;font-size:clamp(30px,4.6vw,54px);line-height:1.06;letter-spacing:-.03em;margin-bottom:24px}
h2.sec-title .soft{color:var(--sage)}
h2.sec-title .warm{color:var(--amber)}
.lede{max-width:640px;color:var(--soft);font-size:clamp(15px,1.8vw,18px);margin-bottom:8px;line-height:1.75}
.reveal{opacity:0;transform:translateY(34px);transition:opacity .85s cubic-bezier(.19,1,.22,1),transform .85s cubic-bezier(.19,1,.22,1)}
.reveal.in{opacity:1;transform:none}
.reveal.d1{transition-delay:.08s}.reveal.d2{transition-delay:.16s}.reveal.d3{transition-delay:.24s}.reveal.d4{transition-delay:.32s}

/* ---- mission cards ---- */
.mission-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;margin-top:56px}
@media(max-width:820px){.mission-grid{grid-template-columns:1fr}}
.mcard{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:36px 32px;position:relative;overflow:hidden;transition:.35s}
.mcard:hover{transform:translateY(-6px);border-color:var(--line2);box-shadow:var(--shadow)}
.mcard::after{content:"";position:absolute;left:32px;right:32px;top:0;height:3px;border-radius:3px;background:linear-gradient(90deg,var(--leaf),transparent)}
.mcard .num{font-family:var(--disp);font-size:12px;font-weight:700;color:var(--amber);letter-spacing:.1em}
.mcard h3{font-family:var(--disp);font-weight:700;font-size:21px;margin:16px 0 12px;letter-spacing:-.02em}
.mcard p{color:var(--soft);font-size:14.5px}
.mcard .glyph{position:absolute;right:14px;bottom:8px;width:74px;height:74px;opacity:.1;color:var(--moss)}

/* ---- stat strip ---- */
.statstrip{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin-top:64px}
@media(max-width:820px){.statstrip{grid-template-columns:repeat(2,1fr)}}
.stat{padding:26px 24px;border-radius:20px;background:var(--card);border:1px solid var(--line)}
.stat .n{font-family:var(--disp);font-weight:800;font-size:clamp(30px,4vw,46px);line-height:1;
  font-variant-numeric:tabular-nums;color:var(--fern);letter-spacing:-.02em}
.stat .l{color:var(--soft);font-size:13px;margin-top:10px;font-weight:700}
.stat .d{font-size:12.5px;margin-top:5px;font-weight:700;color:var(--good)}
.stat .d.neu{color:var(--faint)}

/* ---- statement ---- */
.statement{padding:clamp(110px,20vh,220px) 0;text-align:center}
.statement p{font-family:var(--disp);font-weight:800;font-size:clamp(28px,5.4vw,66px);line-height:1.1;letter-spacing:-.03em;max-width:17ch;margin:0 auto}
.statement .w{display:inline-block;opacity:.16;transition:opacity .12s linear}
.statement .warm{color:var(--amber)}

.dotc{width:11px;height:11px;border-radius:50%}

/* ---- moods slider ---- */
#moods .moods-wrap{margin-top:44px;position:relative}
.mood-slider{display:flex;gap:18px;overflow-x:auto;scroll-snap-type:x proximity;padding:6px 2px 24px;scrollbar-width:none;cursor:grab;-webkit-overflow-scrolling:touch}
.mood-slider::-webkit-scrollbar{display:none}
.mood-slider.dragging{cursor:grabbing;scroll-snap-type:none;scroll-behavior:auto}
.mood-card{flex:0 0 clamp(220px,25vw,290px);scroll-snap-align:start;border-radius:22px;padding:28px 26px;
  background:var(--card);border:1px solid var(--line);position:relative;overflow:hidden;min-height:320px;
  display:flex;flex-direction:column;justify-content:space-between;user-select:none}
.mood-card .rank{font-family:var(--disp);font-weight:700;font-size:12px;color:var(--faint);letter-spacing:.08em}
.mood-card .word{font-family:var(--disp);font-weight:800;font-size:clamp(30px,3.6vw,46px);letter-spacing:-.03em;line-height:1;margin:10px 0 4px;color:var(--fern)}
.mood-card .bignum{font-family:var(--disp);font-weight:800;font-size:40px;font-variant-numeric:tabular-nums;line-height:1;color:var(--ink)}
.mood-card .lbl{font-size:12.5px;color:var(--faint);font-weight:700}
.mood-card .spark{display:flex;gap:3px;align-items:flex-end;height:42px;margin-top:16px}
.mood-card .spark i{flex:1;border-radius:2px;background:var(--leaf);opacity:.9}
.mood-card.lead{border-color:rgba(255,194,75,.5);background:linear-gradient(175deg,rgba(255,194,75,.2),var(--card))}
.mood-card.lead .word{color:var(--amber)}
.mood-card.lead .spark i{background:var(--lamp)}
.mood-nav{display:flex;gap:10px;margin-top:4px}
.mood-nav button{width:44px;height:44px;border-radius:50%;border:1px solid var(--line2);background:var(--card);color:var(--fern);font-size:17px;cursor:pointer;transition:.22s;display:flex;align-items:center;justify-content:center}
.mood-nav button:hover{background:rgba(110,140,255,.14)}
.mood-nav button:disabled{opacity:.3;cursor:default}
.mood-hint{color:var(--faint);font-size:12px;font-weight:700;letter-spacing:.02em;margin-top:12px}

/* ---- charts ---- */
.chart-grid{display:grid;grid-template-columns:1.4fr 1fr;gap:20px;margin-top:52px}
@media(max-width:900px){.chart-grid{grid-template-columns:1fr!important}}
.panel{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:26px}
.panel h3{font-family:var(--disp);font-weight:700;font-size:18px;margin-bottom:3px;letter-spacing:-.02em}
.panel .psub{color:var(--faint);font-size:12.5px;margin-bottom:16px;font-weight:600}
.chart-box svg{width:100%;height:auto;display:block}
.datanote{margin-top:18px;font-size:12.5px;color:var(--soft);display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-weight:600}
.datanote .live{width:8px;height:8px;border-radius:50%;background:var(--good);animation:pulse 2.4s infinite}
.taplink{color:var(--amber);text-decoration:none;font-weight:800;white-space:nowrap}
.taplink:hover{text-decoration:underline}

/* ---- clip cards ---- */
.queue-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;margin-top:48px}
@media(max-width:900px){.queue-grid{grid-template-columns:1fr}}
.clip{background:var(--card);border:1px solid var(--line);border-radius:22px;overflow:hidden;transition:.35s}
.clip:hover{transform:translateY(-6px);border-color:var(--line2);box-shadow:var(--shadow)}
.clip .thumb{height:150px;position:relative;display:flex;align-items:center;justify-content:center;overflow:hidden;
  background:linear-gradient(165deg,#1a1e34,#121524)}
.clip .thumb .keysrow{position:absolute;left:0;right:0;bottom:0;display:flex;gap:4px;align-items:flex-end;height:38px;padding:0 18px;opacity:.5}
.clip .thumb .keysrow i{flex:1;background:linear-gradient(180deg,var(--leaf),var(--sage));border-radius:2px 2px 0 0;animation:eq 1.6s ease-in-out infinite}
@keyframes eq{0%,100%{height:22%}50%{height:100%}}
.clip .mood{position:relative;z-index:2;font-family:var(--disp);font-weight:800;font-size:34px;letter-spacing:-.02em;color:var(--fern)}
.clip .badge{position:absolute;top:12px;left:12px;font-weight:700;font-size:10.5px;background:rgba(12,22,16,.8);padding:5px 10px;border-radius:999px;border:1px solid var(--line);color:var(--soft)}
.clip .rank{position:absolute;top:12px;right:12px;font-weight:800;font-size:11px;color:var(--amber)}
.clip .body{padding:19px}
.clip .title{font-family:var(--disp);font-size:17px;font-weight:700;line-height:1.25;margin-bottom:9px;letter-spacing:-.01em}
.clip .cap{font-size:12.5px;color:var(--soft);background:var(--well);border:1px solid var(--line);border-radius:12px;padding:11px;line-height:1.5;margin-bottom:13px;word-break:break-word}
.clip .metrics{display:flex;gap:16px;font-size:12.5px;color:var(--soft);margin-bottom:14px;font-weight:600}
.clip .metrics b{color:var(--fern);font-family:var(--disp);font-weight:700;font-variant-numeric:tabular-nums}
.clip-actions{display:flex;gap:9px;align-items:stretch}
.clip-actions form{flex:1;margin:0;display:flex}
.pillbtn{flex:1;width:100%;text-align:center;font:700 12.5px var(--disp);padding:10px;border-radius:999px;cursor:pointer;transition:.22s;border:1px solid var(--line2);background:transparent;color:var(--fern)}
.pillbtn:hover{background:rgba(110,140,255,.14)}
.pillbtn.tt{background:linear-gradient(150deg,#5c9d84,#3c755f);color:#f4f7ff;border:none}
.pillbtn.tt:hover{background:linear-gradient(150deg,#68b08f,#49876f);transform:translateY(-1px)}
.pillbtn.copied{background:var(--good);color:#f4f7ff;border:none}

/* ---- tiktok ---- */
.tt-grid{display:grid;grid-template-columns:1fr 1.3fr;gap:20px;margin-top:52px;align-items:start}
@media(max-width:900px){.tt-grid{grid-template-columns:1fr}}
.tt-stats{display:grid;grid-template-columns:repeat(2,1fr);gap:13px}
.tt-stat{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:20px}
.tt-stat .n{font-family:var(--disp);font-weight:800;font-size:28px;font-variant-numeric:tabular-nums;color:var(--amber)}
.tt-stat .l{color:var(--soft);font-size:12.5px;margin-top:5px;font-weight:700}
.tt-badge{grid-column:1/-1;display:flex;align-items:center;gap:10px;font-size:13px;color:var(--wood);
  background:rgba(226,171,99,.14);border:1px solid rgba(255,194,75,.35);border-radius:14px;padding:13px 16px;font-weight:700}
.tt-badge.ok{color:var(--good);background:rgba(55,226,139,.1);border-color:rgba(55,226,139,.35)}
.flow{list-style:none}
.flow li{display:flex;gap:16px;padding:15px 0;border-bottom:1px solid var(--line)}
.flow li:last-child{border-bottom:none}
.flow .step{width:33px;height:33px;flex-shrink:0;border-radius:50%;display:flex;align-items:center;justify-content:center;
  font-family:var(--disp);font-weight:800;font-size:13.5px;background:var(--mint);color:var(--fern)}
.flow h4{font-family:var(--disp);font-size:15px;margin-bottom:2px;font-weight:700;letter-spacing:-.01em}
.flow p{font-size:13px;color:var(--soft)}

/* ---- cta + footer ---- */
.cta{text-align:center;padding:clamp(84px,13vh,150px) 0}
.cta h2{font-family:var(--disp);font-weight:800;font-size:clamp(32px,5.6vw,68px);line-height:1.04;margin-bottom:22px;letter-spacing:-.035em}
.cta h2 .warm{color:var(--amber)}
footer{border-top:1px solid var(--line);padding:52px 0 60px;position:relative;z-index:3;background:rgba(10,20,14,.66);backdrop-filter:blur(8px)}
.foot-top{display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:32px;margin-bottom:38px}
.foot-blurb{max-width:340px;color:var(--soft);font-size:14px;margin-top:13px}
.foot-tabs{display:flex;flex-wrap:wrap;gap:10px 18px;margin-top:16px}
.foot-tabs a{color:var(--soft);text-decoration:none;font-size:13px;font-weight:700;transition:.2s}
.foot-tabs a:hover{color:var(--fern)}
.socials{display:flex;gap:13px}
.socials a{width:50px;height:50px;border-radius:16px;display:flex;align-items:center;justify-content:center;
  border:1px solid var(--line);background:var(--card);color:var(--fern);transition:.25s;text-decoration:none}
.socials a:hover{transform:translateY(-4px);box-shadow:var(--shadow)}
.socials a svg{width:23px;height:23px;fill:currentColor}
.social-label{text-align:right}
.social-label .h{font-family:var(--disp);font-weight:700;font-size:15px}
.social-label .s{font-size:13px;color:var(--soft);margin-top:2px}
.foot-bottom{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:16px;padding-top:24px;border-top:1px solid var(--line);color:var(--faint);font-size:12.5px;font-weight:600}
.foot-bottom a{color:var(--soft);text-decoration:none;margin-left:18px;transition:.2s;font-weight:700}
.foot-bottom a:hover{color:var(--fern)}
.toast{position:fixed;bottom:26px;left:50%;transform:translateX(-50%) translateY(140%);z-index:60;
  background:var(--card);border:1px solid rgba(55,226,139,.5);color:var(--ink);padding:13px 22px;border-radius:999px;
  font-size:13.5px;font-weight:700;box-shadow:var(--shadow);opacity:0;pointer-events:none;
  transition:transform .4s cubic-bezier(.19,1,.22,1),opacity .3s}
.toast.show{transform:translateX(-50%) translateY(0);opacity:1}

/* ---- frosted glass: the room reads clearly through every panel ---- */
.mcard,.stat,.panel,.clip,.mood-card,.tt-stat,.tt-badge{
  backdrop-filter:blur(16px) saturate(1.14);-webkit-backdrop-filter:blur(16px) saturate(1.14)}
.mcard,.stat,.panel,.clip,.mood-card,.tt-stat{
  border-color:rgba(180,215,155,.16);
  box-shadow:inset 0 1px 0 rgba(206,232,186,.09),0 26px 50px -30px rgba(0,0,0,.6)}
section .sec-title,section .lede,.sec-tag,.statement p,.cta h2,.cta .lede,.stat .n,.mcard h3{text-shadow:0 2px 20px rgba(6,12,8,.5)}
.hills{opacity:.4}

/* ---- reduced motion: instant, still, fully readable ---- */
@media (prefers-reduced-motion: reduce){
  html{scroll-behavior:auto}
  *{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important}
  .reveal{opacity:1!important;transform:none!important}
  .hero-title .line span,.hero-sub,.hero-actions,.scrolldown{opacity:1!important;transform:none!important;animation:none!important}
  #motes{display:none!important}
  #roomInner{transform:none!important}
  #roomInner *{animation:none!important}
  #room{opacity:1!important}
  .statement .w{opacity:1!important}
  .clip .thumb .keysrow i{animation:none!important;height:55%}
}
body.calm #roomInner *{animation:none!important}
</style>
__AMBIENTCSS__
</head>
<body>
<div id="room"><div id="roomInner">__ROOM__</div></div>
<div id="roomGlow"></div>
<div id="roomScrim"></div>
<div id="progress"></div>
<canvas id="motes"></canvas>

<nav id="nav">
  <a href="#home" class="brand"><span class="keys">__BRANDSVG__</span>PianoClip</a>
  <div class="navlinks" id="navlinks">
    <a href="#mission">Mission</a>
    <a href="#moods">Themes</a>
    <a href="#stats">Stats</a>
    <a href="#queue">Clips</a>
    <a href="#tiktok">TikTok</a>
  </div>
  <a class="nav-cta" href="/overview">Open dashboard →</a>
</nav>

<header class="hero wrap" id="home">
  <div class="hero-scrim"></div>
  <div class="eyebrow"><span class="pulse"></span><span id="heroEyebrow">Loading…</span></div>
  <h1 class="hero-title">
    <span class="line"><span>Slow piano,</span></span>
    <span class="line"><span><span class="soft">sharp</span> <span class="warm">data.</span></span></span>
  </h1>
  <p class="hero-sub">A quiet room after dark — lamp-lit piano clips meeting honest numbers.
  A <b>standing daily schedule</b> and a study of what makes people stay, run one calm upload at a time.</p>
  <div class="hero-actions">
    <a class="btn btn-primary" href="/overview">Open the dashboard</a>
    <a class="btn btn-ghost" href="#mission">Read the mission ↓</a>
  </div>
  <div class="scrolldown"><span class="mouse"></span>Scroll through the room</div>
</header>

<div class="hills" aria-hidden="true"><svg viewBox="0 0 1440 120" preserveAspectRatio="none">
<path d="M0,70 C240,20 480,110 720,70 C960,30 1200,100 1440,60 V120 H0 Z" fill="#121625"/>
<path d="M0,90 C260,50 520,120 780,88 C1040,58 1240,110 1440,84 V120 H0 Z" fill="#070d22" opacity=".85"/>
</svg></div>

<section class="wrap" id="mission">
  <div class="sec-tag reveal">The mission</div>
  <h2 class="sec-title reveal d1">A tiny studio,<br>run like a <span class="soft">field study.</span></h2>
  <p class="lede reveal d2">Every clip is a small experiment. The dashboard behind this page catalogues each one,
  scores it against its siblings, and quietly reshapes tomorrow's plan.</p>
  <div class="mission-grid">
    <div class="mcard reveal d1"><div class="num">01 / CAPTURE</div><h3>Every performance, catalogued</h3>
      <p id="mCapture">Each piano clip is rendered, given a single mood-word title, and scored the moment it goes live.</p>
      <svg class="glyph" viewBox="0 0 24 24" fill="currentColor"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg></div>
    <div class="mcard reveal d2"><div class="num">02 / LEARN</div><h3>The data picks the winners</h3>
      <p id="mLearn">Which mood word lands? Which post hour travels? The dashboard surfaces top clips and best times.</p>
      <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 19L10 12l4 4 6-8"/></svg></div>
    <div class="mcard reveal d3"><div class="num">03 / GROW</div><h3>Winners travel further</h3>
      <p id="mGrow">The best clips cross to TikTok with one tap — same felt piano, new room, compounding reach.</p>
      <svg class="glyph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M5 19C5 9 11 4 20 4c0 9-5 15-15 15z"/><path d="M5 19c3-5 7-9 11-11"/></svg></div>
  </div>
  <div class="statstrip">
    <div class="stat reveal d1"><div class="n" id="statViews">0</div><div class="l">Total YouTube views</div><div class="d" id="statViewsD">▲ across public clips</div></div>
    <div class="stat reveal d2"><div class="n" id="statClips">0</div><div class="l">Clips published</div><div class="d">▲ ~90 / week</div></div>
    <div class="stat reveal d3"><div class="n" id="statLikes">0</div><div class="l">Total likes</div><div class="d" id="statLikesD">▲ comments too</div></div>
    <div class="stat reveal d4"><div class="n" id="statAvg">0</div><div class="l">Avg. views / clip</div><div class="d neu" id="statAvgD">median —</div></div>
  </div>
</section>

<section class="statement wrap"><p id="stmt" data-text="Every clip is a small experiment in what makes people |stay|."></p></section>

<section class="wrap" id="moods">
  <div class="sec-tag reveal">The vocabulary</div>
  <h2 class="sec-title reveal d1">Every title is <span class="soft">one word.</span></h2>
  <p class="lede reveal d2">The slider ranks every theme word by average views per clip — drag through and see which ones carry.</p>
  <div class="moods-wrap reveal d2">
    <div class="mood-slider" id="moodTrack"></div>
    <div class="mood-nav"><button id="moodPrev" aria-label="Previous moods">←</button><button id="moodNext" aria-label="Next moods">→</button></div>
    <div class="mood-hint">Drag, scroll, or use the arrows · ranked live from the tracker</div>
  </div>
</section>

<section class="wrap" id="stats">
  <div class="sec-tag reveal">The numbers</div>
  <h2 class="sec-title reveal d1">Live from the <span class="soft">desk.</span></h2>
  <p class="lede reveal d2">The same figures the studio tabs run on, drawn straight from the tracker files — no mockups, no screenshots.</p>
  <div class="chart-grid">
    <div class="panel reveal d1"><h3>Views by week</h3><div class="psub">last 12 calendar weeks · amber = this week</div>
      <div class="chart-box" id="chWeeks"></div>
      <div class="datanote"><span class="live"></span><span id="dataStamp">Live · pulled from PianoDashboard</span> · <a class="taplink" href="/stats">Open full stats →</a></div></div>
    <div class="panel reveal d2"><h3>Theme words by avg views</h3><div class="psub">top eight</div>
      <div class="chart-box" id="chMoods"></div></div>
    <div class="panel reveal d1"><h3>Best hours to post</h3><div class="psub">average views by scheduled hour</div>
      <div class="chart-box" id="chHours"></div></div>
    <div class="panel reveal d2"><h3>Top clips, all-time</h3><div class="psub">by lifetime views</div>
      <div class="chart-box" id="chTop"></div></div>
  </div>
</section>

<section class="wrap" id="queue">
  <div class="sec-tag reveal">The winners</div>
  <h2 class="sec-title reveal d1">Today's <span class="warm">lamp-lit</span> three.</h2>
  <p class="lede reveal d2">The three highest-viewed clips on the channel right now — caption ready, one tap from TikTok.</p>
  <div class="queue-grid" id="queueGrid"></div>
</section>

<section class="wrap" id="tiktok">
  <div class="sec-tag reveal">The second room</div>
  <h2 class="sec-title reveal d1">Same piano,<br><span class="soft">new audience.</span></h2>
  <div class="tt-grid">
    <div class="reveal d1">
      <div class="tt-stats">
        <div class="tt-stat"><div class="n" id="ttPosts">0</div><div class="l">Posts published</div></div>
        <div class="tt-stat"><div class="n" id="ttViews">0</div><div class="l">Total views</div></div>
        <div class="tt-stat"><div class="n" id="ttLikes">0</div><div class="l">Likes</div></div>
        <div class="tt-stat"><div class="n" id="ttShares">0</div><div class="l">Shares</div></div>
        <div class="tt-badge" id="ttBadge">⏳ Connect TikTok and refresh on the TikTok Stats tab — captions auto-fill and stats populate here.</div>
      </div>
    </div>
    <div class="panel reveal d2">
      <ul class="flow">
        <li><span class="step">1</span><div><h4>YouTube finds the winners</h4><p>24 hours of stats crown each day's top clips on the candidates tab.</p></div></li>
        <li><span class="step">2</span><div><h4>One tap to cross-post</h4><p>Send any winner to TikTok as a draft — caption and hashtags pre-filled.</p></div></li>
        <li><span class="step">3</span><div><h4>You stay in control</h4><p>Nothing goes live until you post it from the TikTok app yourself.</p></div></li>
        <li><span class="step">4</span><div><h4>Both rooms feed the study</h4><p>TikTok stats flow back into the same weekly dataset.</p></div></li>
      </ul>
    </div>
  </div>
</section>

<div class="hills" aria-hidden="true"><svg viewBox="0 0 1440 120" preserveAspectRatio="none">
<path d="M0,60 C260,110 520,26 780,66 C1040,104 1240,40 1440,72 V120 H0 Z" fill="#121625"/>
<path d="M0,88 C280,120 560,54 840,86 C1100,114 1280,70 1440,92 V120 H0 Z" fill="#070d22" opacity=".85"/>
</svg></div>

<section class="wrap cta">
  <div class="reveal">
    <h2 id="ctaWeek">The <span class="warm">song</span> keeps building.</h2>
    <p class="lede" style="margin:0 auto 30px;max-width:520px">Follow along, or step inside the studio and watch the numbers move.</p>
    <a class="btn btn-primary" href="/overview">Step into the studio</a>
  </div>
</section>

<footer>
  <div class="wrap">
    <div class="foot-top">
      <div>
        <a href="#home" class="brand"><span class="keys">__BRANDSVG__</span>PianoClip</a>
        <p class="foot-blurb">A lamp, a felt piano, and a spreadsheet that listens. Documenting the whole thing in public.</p>
        <div class="foot-tabs">
          <a href="/overview">Overview</a><a href="/stats">Stats</a><a href="/tracker">Tracker</a>
          <a href="/tiktok-candidates">TikTok Candidates</a><a href="/tiktok-stats">TikTok Stats</a>
          <a href="/data-science">Clip Data</a>
        </div>
      </div>
      <div>
        <div class="social-label" style="margin-bottom:14px"><div class="h">Follow the journey</div><div class="s" id="footWeek">New clips daily</div></div>
        <div class="socials">
          <a href="https://www.youtube.com/@dustin.nghiem" target="_blank" rel="noopener" aria-label="YouTube"><svg viewBox="0 0 24 24"><path d="M23 12s0-3.6-.46-5.3a2.8 2.8 0 0 0-2-2C18.8 4.2 12 4.2 12 4.2s-6.8 0-8.54.5a2.8 2.8 0 0 0-2 2C1 8.4 1 12 1 12s0 3.6.46 5.3a2.8 2.8 0 0 0 2 2c1.74.5 8.54.5 8.54.5s6.8 0 8.54-.5a2.8 2.8 0 0 0 2-2C23 15.6 23 12 23 12zM9.8 15.3V8.7l5.7 3.3z"/></svg></a>
          <a href="https://www.tiktok.com/@dustinnghiem" target="_blank" rel="noopener" aria-label="TikTok"><svg viewBox="0 0 24 24"><path d="M16.6 5.82A4.28 4.28 0 0 1 15.54 3h-3.09v12.4a2.59 2.59 0 1 1-1.84-2.48V9.75a5.76 5.76 0 0 0-1-.09 5.68 5.68 0 1 0 5.68 5.68V9.29a7.35 7.35 0 0 0 4.3 1.38V7.58a4.34 4.34 0 0 1-2.99-1.76z"/></svg></a>
          <a href="https://www.instagram.com/dustinspiano/" target="_blank" rel="noopener" aria-label="Instagram"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="3" width="18" height="18" rx="5"/><circle cx="12" cy="12" r="4"/><circle cx="17.5" cy="6.5" r="1" fill="currentColor" stroke="none"/></svg></a>
        </div>
      </div>
    </div>
    <div class="foot-bottom">
      <span>© 2026 PianoClip · a piano data experiment</span>
      <span><a href="/overview">Dashboard</a><a href="#home">Back to top</a></span>
    </div>
  </div>
</footer>

<div class="toast" id="toast">Caption copied ✓</div>

<script>
const D = /*__DATA__*/{};
const RM = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
const fmt = n => (n==null?0:n).toLocaleString('en-US');
function esc(s){const d=document.createElement('div');d.textContent=s==null?'':String(s);return d.innerHTML;}

/* ---------- nav + scroll progress ---------- */
(function(){
  const nav=document.getElementById('nav'),bar=document.getElementById('progress');
  addEventListener('scroll',()=>{
    nav.classList.toggle('solid',scrollY>40);
    const h=document.documentElement.scrollHeight-innerHeight;
    bar.style.width=(h>0?(scrollY/h*100):0)+'%';
  },{passive:true});
})();

/* ---------- reveals ---------- */
const rObs=('IntersectionObserver' in window)&&!RM
  ? new IntersectionObserver(es=>{es.forEach(e=>{if(e.isIntersecting){e.target.classList.add('in');rObs.unobserve(e.target);}});},{rootMargin:'0px 0px -8% 0px'})
  : null;
document.querySelectorAll('.reveal').forEach(el=>{rObs?rObs.observe(el):el.classList.add('in');});

/* ---------- hero copy from live data ---------- */
(function(){
  const eb=document.getElementById('heroEyebrow');
  eb.textContent=fmt(D.clip_count)+' clips live · '+fmt(D.total_views)+' views and counting';
  const cta=document.getElementById('ctaWeek');
  cta.innerHTML='<span class="warm">'+D.posts_per_day+' a day</span>, every day. The song keeps building.';
  const fw=document.getElementById('footWeek');fw.textContent=D.posts_per_day+' new clips daily · '+D.schedule_label;
})();

/* ---------- count-up stats ---------- */
(function(){
  const items=[['statViews',D.total_views],['statClips',D.clip_count],['statLikes',D.total_likes],['statAvg',D.avg_views],
               ['ttPosts',D.tiktok.posts],['ttViews',D.tiktok.views],['ttLikes',D.tiktok.likes],['ttShares',D.tiktok.shares]];
  document.getElementById('statViewsD').textContent='▲ across '+fmt(D.clip_count)+' public clips';
  document.getElementById('statLikesD').textContent='▲ '+fmt(D.total_comments)+' comments too';
  document.getElementById('statAvgD').textContent='median '+fmt(D.median_views);
  if(D.connected_tiktok){const b=document.getElementById('ttBadge');b.classList.add('ok');b.textContent='✓ TikTok connected — drafts upload with one tap from the candidates tab.';}
  function run(el,to){
    if(RM||to<=0){el.textContent=fmt(to);return;}
    const t0=performance.now(),ms=900;
    (function step(t){const p=Math.min(1,(t-t0)/ms),e=1-Math.pow(1-p,3);
      el.textContent=fmt(Math.round(to*e));if(p<1)requestAnimationFrame(step);})(t0);
  }
  const seen=new WeakSet();
  const io=('IntersectionObserver' in window)?new IntersectionObserver(es=>{
    es.forEach(e=>{if(e.isIntersecting&&!seen.has(e.target)){seen.add(e.target);run(e.target,e.target._to);io.unobserve(e.target);}});
  },{threshold:.4}):null;
  items.forEach(([id,v])=>{const el=document.getElementById(id);if(!el)return;el._to=v||0;io?io.observe(el):run(el,v||0);});
})();

/* ---------- scroll = travelling through the room (parallax pan + lamp glow) ---------- */
(function(){
  const room=document.getElementById('roomInner'),glow=document.getElementById('roomGlow'),
        inner=document.getElementById('roomSVG'),wrapEl=document.getElementById('room'),
        deco=document.getElementById('landDeco');
  if(!room||!inner)return;
  let travel=0,ticking=false;
  function measure(){
    /* the tall room SVG is width-driven; pan it from top to bottom across the whole scroll */
    const rh=room.getBoundingClientRect().height;
    travel=Math.max(0,rh-innerHeight);
  }
  function apply(){
    ticking=false;
    const max=document.documentElement.scrollHeight-innerHeight;
    const f=max>0?Math.min(1,Math.max(0,scrollY/max)):0;
    if(!RM){
      room.style.transform='translate3d(0,'+(-f*travel).toFixed(1)+'px,0)';
      wrapEl.style.opacity=(0.9-f*0.16).toFixed(3);        /* deepen as we sink into the room */
      /* the sakura layer travels up with the scroll — foliage drifts past, petals ride along */
      if(deco)deco.style.transform='translate3d(0,'+(-f*300).toFixed(1)+'px,0)';
    }
    if(glow)glow.style.setProperty('--gy',(20+f*60).toFixed(1)+'%');  /* lamp glow follows down */
  }
  function onScroll(){ if(!ticking){ticking=true;requestAnimationFrame(apply);} }
  addEventListener('load',()=>{measure();apply();});
  addEventListener('resize',()=>{measure();apply();},{passive:true});
  addEventListener('scroll',onScroll,{passive:true});
  measure();apply();
  /* fonts/late layout can change SVG height — re-measure a beat later */
  setTimeout(()=>{measure();apply();},600);
})();

/* ---------- dust motes (restrained; off under reduced motion / hidden tab) ---------- */
(function(){
  if(RM)return;
  const cv=document.getElementById('motes'),cx=cv.getContext('2d');
  let W,H,motes=[],raf=null;
  function size(){W=cv.width=innerWidth*devicePixelRatio;H=cv.height=innerHeight*devicePixelRatio;
    cv.style.width=innerWidth+'px';cv.style.height=innerHeight+'px';}
  size();addEventListener('resize',size);
  const N=Math.min(26,Math.round(innerWidth/56));
  for(let i=0;i<N;i++)motes.push({
    x:Math.random(),y:Math.random(),r:(Math.random()*1.6+.7)*devicePixelRatio,
    vx:(Math.random()-.5)*.00005,vy:-(Math.random()*.00006+.00002),
    a:Math.random()*.5+.15,ph:Math.random()*6.28,warm:Math.random()<.35});
  function tick(t){
    cx.clearRect(0,0,W,H);
    motes.forEach(m=>{
      m.x+=m.vx;m.y+=m.vy;
      if(m.y<-.02){m.y=1.02;m.x=Math.random();}
      if(m.x<-.02)m.x=1.02;if(m.x>1.02)m.x=-.02;
      const tw=.55+.45*Math.sin(t*.0006+m.ph);
      cx.beginPath();cx.arc(m.x*W,m.y*H,m.r,0,6.28);
      cx.fillStyle=m.warm?'rgba(245,205,130,'+(m.a*tw*.6)+')':'rgba(175,215,155,'+(m.a*tw*.5)+')';
      cx.fill();
    });
    raf=requestAnimationFrame(tick);
  }
  function go(on){if(on&&!raf)raf=requestAnimationFrame(tick);else if(!on&&raf){cancelAnimationFrame(raf);raf=null;}}
  document.addEventListener('visibilitychange',()=>go(!document.hidden));
  go(true);
})();

/* ---------- statement scroll highlight ---------- */
(function(){
  const p=document.getElementById('stmt');
  const words=p.dataset.text.split(' ').map(w=>{
    const warm=w.startsWith('|');const clean=w.replace(/\|/g,'');
    return '<span class="w'+(warm?' warm':'')+'">'+esc(clean)+'</span>';
  });
  p.innerHTML=words.join(' ');
  const ws=[...p.querySelectorAll('.w')];
  if(RM){ws.forEach(w=>w.style.opacity=1);return;}
  addEventListener('scroll',()=>{
    const r=p.getBoundingClientRect();
    const prog=Math.min(1,Math.max(0,(innerHeight*.78-r.top)/(innerHeight*.66)));
    const lit=Math.floor(prog*ws.length);
    ws.forEach((w,i)=>w.style.opacity=i<lit?1:.16);
  },{passive:true});
})();

/* ---------- moods slider ---------- */
(function(){
  const tr=document.getElementById('moodTrack');
  const max=Math.max(1,...D.moods.map(m=>m.avg));
  D.moods.forEach((m,i)=>{
    const el=document.createElement('div');
    el.className='mood-card'+(i===0?' lead':'');
    const bars=Array.from({length:10},(_,j)=>{
      const h=Math.max(8,Math.round((m.avg/max)*100*(.55+.45*Math.sin(j*1.7+i))));
      return '<i style="height:'+h+'%"></i>';}).join('');
    el.innerHTML='<div><div class="rank">'+(i===0?'★ LEADING WORD':'#'+(i+1)+' OF '+D.moods.length)+'</div>'
      +'<div class="word">'+esc(m.mood)+'</div>'
      +'<div class="lbl">'+fmt(m.n)+' clip'+(m.n===1?'':'s')+' titled this</div></div>'
      +'<div><div class="bignum">'+fmt(m.avg)+'</div><div class="lbl">avg views / clip · '+fmt(m.total)+' total</div>'
      +'<div class="spark">'+bars+'</div></div>';
    tr.appendChild(el);
  });
  const step=()=>Math.min(tr.clientWidth*.8,340);
  document.getElementById('moodPrev').onclick=()=>tr.scrollBy({left:-step(),behavior:RM?'auto':'smooth'});
  document.getElementById('moodNext').onclick=()=>tr.scrollBy({left:step(),behavior:RM?'auto':'smooth'});
  let down=false,sx=0,sl=0;
  tr.addEventListener('pointerdown',e=>{down=true;sx=e.clientX;sl=tr.scrollLeft;tr.classList.add('dragging');});
  addEventListener('pointermove',e=>{if(down)tr.scrollLeft=sl-(e.clientX-sx);});
  addEventListener('pointerup',()=>{down=false;tr.classList.remove('dragging');});
})();

/* ---------- calm SVG charts (no CDN, tiny, legible on paper) ---------- */
function barSVG(rows,opts){
  const o=Object.assign({h:230,padL:44,padR:10,padT:12,padB:30,rot:false},opts||{});
  const W=560,pw=W-o.padL-o.padR,ph=o.h-o.padT-o.padB;
  const max=Math.max(1,...rows.map(r=>r.v));
  const slot=pw/Math.max(1,rows.length),bw=Math.min(38,slot*.64),base=o.padT+ph;
  let s='<svg viewBox="0 0 '+W+' '+o.h+'" preserveAspectRatio="xMidYMid meet" style="font-family:Figtree,sans-serif">';
  s+='<defs><linearGradient id="gS" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#37e28b"/><stop offset="1" stop-color="#1f9d63"/></linearGradient>'
   +'<linearGradient id="gA" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffc24b"/><stop offset="1" stop-color="#e09a28"/></linearGradient></defs>';
  [0,.5,1].forEach(f=>{
    const y=o.padT+ph*(1-f),v=Math.round(max*f);
    const lab=v>=1000?(v/1000).toFixed(v>=10000?0:1)+'k':v;
    s+='<line x1="'+o.padL+'" y1="'+y+'" x2="'+(W-o.padR)+'" y2="'+y+'" stroke="rgba(110,140,255,.14)"/>'
     +'<text x="'+(o.padL-6)+'" y="'+(y+3)+'" text-anchor="end" font-size="10" fill="#6eb192">'+lab+'</text>';
  });
  rows.forEach((r,i)=>{
    const h=r.v/max*ph,x=o.padL+slot*i+(slot-bw)/2,y=base-h;
    s+='<rect x="'+x.toFixed(1)+'" y="'+y.toFixed(1)+'" width="'+bw.toFixed(1)+'" height="'+Math.max(1.5,h).toFixed(1)
     +'" rx="6" fill="url(#'+(r.hot?'gA':'gS')+')"><title>'+esc(r.l)+': '+fmt(r.v)+'</title></rect>';
    const tx=x+bw/2,ty=o.h-o.padB+13;
    s+=o.rot
      ?'<text x="'+tx.toFixed(1)+'" y="'+ty+'" font-size="9" fill="#6eb192" text-anchor="end" transform="rotate(-34 '+tx.toFixed(1)+' '+ty+')">'+esc(r.l)+'</text>'
      :'<text x="'+tx.toFixed(1)+'" y="'+ty+'" text-anchor="middle" font-size="9.5" fill="#6eb192">'+esc(r.l)+'</text>';
  });
  return s+'</svg>';
}
(function(){
  document.getElementById('chWeeks').innerHTML=barSVG(
    D.weekly_views.map(w=>({l:w.week,v:w.views,hot:!!w.current})),{h:260});
  document.getElementById('chMoods').innerHTML=barSVG(
    D.moods.slice(0,8).map((m,i)=>({l:m.mood.slice(0,7),v:m.avg,hot:i===0})),{h:230,rot:true});
  const hrs=[...D.best_hours].sort((a,b)=>b.avg-a.avg).slice(0,8).sort((a,b)=>a.hour-b.hour);
  const bestH=Math.max(1,...hrs.map(h=>h.avg));
  document.getElementById('chHours').innerHTML=barSVG(
    hrs.map(h=>({l:h.label,v:h.avg,hot:h.avg===bestH})),{h:230});
  document.getElementById('chTop').innerHTML=barSVG(
    D.top_clips.slice(0,6).map((c,i)=>({l:c.mood.slice(0,8),v:c.views,hot:i===0})),{h:260,rot:true});
  const dt=new Date();
  document.getElementById('dataStamp').textContent='Live · rendered '+dt.toLocaleDateString('en-US',{month:'short',day:'numeric'})+' '+dt.toLocaleTimeString('en-US',{hour:'numeric',minute:'2-digit'});
})();

/* ---------- top-clip cards + captions + TikTok post ---------- */
(function(){
  const HASH=D.hashtags.join(' '), EMO=(D.title_emoji==null?'🍃':D.title_emoji);
  const qg=document.getElementById('queueGrid');
  D.top_clips.slice(0,3).forEach((c,i)=>{
    const cap=[c.mood,EMO,HASH].filter(Boolean).join(' '),capEsc=esc(cap),file=c.id+'.mp4';
    const bars=Array.from({length:9},()=>'<i style="animation-delay:'+(Math.random()*1.6).toFixed(2)+'s"></i>').join('');
    const el=document.createElement('div');el.className='clip reveal d'+(i+1);
    el.innerHTML='<div class="thumb"><div class="keysrow">'+bars+'</div><span class="mood">'+esc(c.mood)+'</span>'
      +'<span class="badge">'+esc(c.id)+'.mp4</span><span class="rank">'+esc(c.rank)+'</span></div>'
      +'<div class="body"><div class="title">'+esc(c.mood)+(EMO?' '+EMO:'')+'</div>'
      +'<div class="cap">'+capEsc+'</div>'
      +'<div class="metrics"><span>Views <b>'+fmt(c.views)+'</b></span><span>Likes <b>'+fmt(c.likes)+'</b></span></div>'
      +'<div class="clip-actions">'
      +'<button class="pillbtn copy" data-cap="'+capEsc+'">Copy caption</button>'
      +'<form method="post" action="/tiktok/post" data-owner-only>'
      +'<input type="hidden" name="clip_filename" value="'+esc(file)+'">'
      +'<input type="hidden" name="caption" value="'+capEsc+'">'
      +'<button type="submit" class="pillbtn tt">Send to TikTok ▶</button>'
      +'</form></div></div>';
    qg.appendChild(el);rObs?rObs.observe(el):el.classList.add('in');
  });
  const toast=document.getElementById('toast');
  function showToast(m){toast.textContent=m;toast.classList.add('show');clearTimeout(toast._t);toast._t=setTimeout(()=>toast.classList.remove('show'),2200);}
  qg.addEventListener('click',e=>{const cp=e.target.closest('.copy');
    if(cp){const t=cp.dataset.cap;if(navigator.clipboard)navigator.clipboard.writeText(t);
      cp.textContent='Copied ✓';cp.classList.add('copied');showToast('Caption copied ✓');
      setTimeout(()=>{cp.textContent='Copy caption';cp.classList.remove('copied')},1800);}});
})();
</script>
</body>
</html>'''


# ---------------------------------------------------------------------------
#  PRELOADER — the "warming up the keys" splash, restyled for Midnight Lofi.
#
#  Same behaviour as the original on :8000: an octave of keys lights up left to
#  right while a progress bar fills, then it fades out. What changed is the
#  dress — the ground is the lofi room's ink-blue instead of flat #05091a, the
#  lit key glows in the app's green rather than electric blue, the bar runs
#  green -> cyan -> amber (the lamp), and the wordmark uses the same gradient
#  as the hero. It sits on the landing page only; the tabs stay instant.
#
#  Accessibility is unchanged and load-bearing: `finish()` runs immediately if
#  prefers-reduced-motion is set, there is a 6s watchdog so a slow frame can
#  never strand the page behind the splash, and it removes `body.loading` so
#  scrolling is restored no matter which path fired.
# ---------------------------------------------------------------------------
PRELOADER_CSS_L = r"""<style>
#preload{position:fixed;inset:0;z-index:400;display:flex;flex-direction:column;
  align-items:center;justify-content:center;
  background:
    radial-gradient(52% 44% at 50% 22%,rgba(77,132,255,.20),transparent 62%),
    radial-gradient(46% 40% at 82% 76%,rgba(47,230,214,.13),transparent 62%),
    radial-gradient(40% 38% at 14% 84%,rgba(162,115,255,.14),transparent 62%),
    linear-gradient(180deg,#0a1330,#05091a 62%,#03060f);
  transition:opacity .85s ease,visibility .85s}
#preload.done{opacity:0;visibility:hidden}
.pl-brand{font-family:'Figtree',sans-serif;font-weight:800;font-size:clamp(30px,5vw,52px);
  letter-spacing:-.04em;margin-bottom:8px;
  background:linear-gradient(115deg,#eef3ff,#2fe6d6 46%,#a273ff);
  -webkit-background-clip:text;background-clip:text;color:transparent}
.pl-tag{color:#9fb0d6;font-size:12.5px;font-weight:700;letter-spacing:.18em;
  text-transform:uppercase;margin-bottom:38px}
.pl-keys{display:flex;gap:5px;height:118px;align-items:flex-end}
.pl-keys .pk{position:relative;width:clamp(19px,3.8vw,32px);height:100%;
  background:linear-gradient(180deg,#16224c,#0a1330);
  border:1px solid rgba(160,185,255,.16);border-radius:0 0 7px 7px;
  transition:transform .12s,background .12s,box-shadow .12s;transform-origin:top}
.pl-keys .pk.lit{background:linear-gradient(180deg,#eef3ff,#37e28b);
  box-shadow:0 0 30px rgba(55,226,139,.62);transform:scaleY(.94)}
.pl-keys .pk.blk{width:clamp(11px,2.3vw,19px);height:62%;
  background:linear-gradient(180deg,#080e22,#02040c);z-index:2;margin:0 -11px;align-self:flex-start}
.pl-keys .pk.blk.lit{background:linear-gradient(180deg,#1f6f52,#2fe6d6);
  box-shadow:0 0 22px rgba(47,230,214,.7)}
.pl-meta{margin-top:34px;display:flex;flex-direction:column;align-items:center;gap:10px}
.pl-bar{width:min(320px,60vw);height:3px;background:rgba(160,185,255,.14);
  border-radius:100px;overflow:hidden}
.pl-fill{height:100%;width:0;border-radius:100px;
  background:linear-gradient(90deg,#37e28b,#2fe6d6,#ffc24b);
  box-shadow:0 0 14px rgba(47,230,214,.6)}
.pl-pct{font-family:'Figtree',sans-serif;font-weight:700;font-size:12.5px;
  color:#7f92bd;letter-spacing:.12em;font-variant-numeric:tabular-nums}
body.loading{overflow:hidden;height:100vh}
/* calm mode and reduced motion skip the splash entirely */
body.calm #preload{display:none}
@media (prefers-reduced-motion: reduce){
  #preload{display:none!important}
  body.loading{overflow:auto!important;height:auto!important}
}
</style>"""

PRELOADER_HTML_L = (
    '<div id="preload" aria-hidden="true">'
    '<div class="pl-brand">PianoClip</div>'
    '<div class="pl-tag">Warming up the keys</div>'
    '<div class="pl-keys" id="plKeys"></div>'
    '<div class="pl-meta"><div class="pl-bar"><div class="pl-fill" id="plFill"></div></div>'
    '<div class="pl-pct" id="plPct">0%</div></div>'
    '</div>'
)

PRELOADER_JS_L = r"""<script>
(function(){
  var wrap=document.getElementById('preload'),keys=document.getElementById('plKeys');
  var RM=false;
  try{RM=window.matchMedia('(prefers-reduced-motion: reduce)').matches;}catch(e){}
  try{if(localStorage.getItem('v4calm')==='1')RM=true;}catch(e){}
  function finish(){
    if(wrap)wrap.classList.add('done');
    document.body.classList.remove('loading');
  }
  if(RM||!wrap||!keys){finish();return;}
  var pat=['w','b','w','b','w','w','b','w','b','w','b','w','w','b','w','b','w','w','b','w','b','w'];
  var els=[];
  pat.forEach(function(t){
    var k=document.createElement('div');
    k.className='pk'+(t==='b'?' blk':'');
    keys.appendChild(k);els.push(k);
  });
  var ws=els.filter(function(e){return !e.classList.contains('blk');});
  var fill=document.getElementById('plFill'),pct=document.getElementById('plPct');
  var i=0,total=ws.length;
  (function step(){
    if(i<total){
      var k=ws[i];k.classList.add('lit');
      var idx=els.indexOf(k);
      if(els[idx+1]&&els[idx+1].classList.contains('blk'))els[idx+1].classList.add('lit');
      i++;
      var p=Math.round(i/total*100);
      if(fill)fill.style.width=p+'%';
      if(pct)pct.textContent=p+'%';
      setTimeout(step,110);
    }else{
      if(fill)fill.style.width='100%';
      if(pct)pct.textContent='100%';
      setTimeout(finish,340);
    }
  })();
  setTimeout(finish,6000);   /* watchdog — never strand the page */
})();
</script>"""


def render_landing_l() -> str:
    """The Lofi Piano Desk mission page at '/', wired to the same live data."""
    data = landing_page_data()
    return (
        _LANDING_L
        .replace("__FONTHEAD__", FONT_HEAD_L)
        .replace("__BRANDSVG__", BRAND_SVG_L)
        .replace("__ROOM__", ROOM_SVG_L)
        .replace("__AMBIENTCSS__", LOFI_DECOR_CSS + PRELOADER_CSS_L)
        .replace("<body>", '<body class="loading">' + PRELOADER_HTML_L, 1)
        .replace('<div id="roomScrim"></div>',
                 '<div id="roomScrim"></div><div id="landDeco">' + _lofi_decor_html() + '</div>')
        .replace("/*__DATA__*/{}", "/*__DATA__*/" + json.dumps(data))
        .replace("</body>", PRELOADER_JS_L + "</body>", 1)
    )


# ---------------------------------------------------------------------------
#  OVERVIEW  (/overview)
# ---------------------------------------------------------------------------
CLIP_PLAN_CSS_L = """<style>
.cplan .cp-file{border:1px solid var(--line2);border-radius:12px;padding:13px 15px;margin-top:11px;background:var(--well)}
.cplan .cp-top{display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap}
.cplan .cp-name{font-weight:650;font-size:13.5px;word-break:break-all}
.cplan .cp-sum{font-size:12px;color:var(--soft)}
.cplan .cp-bar{position:relative;height:16px;border-radius:5px;background:var(--line2);margin:11px 0 7px;overflow:hidden}
.cplan .cp-seg{position:absolute;top:0;bottom:0;background:linear-gradient(180deg,var(--fern),var(--good))}
.cplan .cp-gap{position:absolute;top:0;bottom:0;background:repeating-linear-gradient(45deg,var(--warn) 0 3px,transparent 3px 6px);opacity:.9}
.cplan .cp-drop{position:absolute;top:0;bottom:0;background:var(--muted);opacity:.32}
.cplan .cp-legend{display:flex;gap:14px;flex-wrap:wrap;font-size:11.5px;color:var(--soft)}
.cplan .cp-legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;vertical-align:middle}
.cplan .cp-rows{margin-top:8px;font-size:12px;color:var(--soft);line-height:1.75}
.cplan .cp-rows b{color:var(--ink);font-weight:600}
.cplan .cp-bad{color:var(--err)}
</style>"""


def _clip_plan_panel_l() -> str:
    """Overview panel: what Run Now will cut, before it cuts anything.

    Rendered from whatever the last scan produced; the small script below keeps it
    live by polling /api/clip-plan, so dropping a video into input/ shows its plan
    without a page reload and without ever blocking a render on ffmpeg.
    """
    payload = clip_plan_payload()
    rules = payload["rules"]
    slots = scheduler.slot_times_for_day(datetime.now(ZoneInfo(config.TIMEZONE)).date())
    rule_line = (
        f'Trim {rules["intro"][0]}-{rules["intro"][1]}s off the start and '
        f'{rules["outro"][0]}-{rules["outro"][1]}s off the end · clips {rules["clip"][0]}-{rules["clip"][1]}s · '
        + (f'silences of {rules["gap"]:.0f}s+ skipped (below {rules["noise_db"]:.0f} dB)'
           if rules["enabled"] else 'silence detection off')
    )
    schedule_line = "Posting " + " \u00b7 ".join(_slot_label(h, m) for h, m in slots) if slots else "No slots configured"
    legend = (
        '<div class="cp-legend">'
        '<span><i style="background:var(--good)"></i>Will be cut into clips</span>'
        '<span><i style="background:var(--warn)"></i>Silent gap - skipped</span>'
        '<span><i style="background:var(--muted);opacity:.5"></i>Trimmed / too short</span></div>'
    )
    return (
        CLIP_PLAN_CSS_L +
        '<div class="panel rv mt cplan" id="clipPlan">'
        '<h3>Clip plan <small>\u00b7 what Clip + Upload will cut</small></h3>'
        f'<div class="sub" style="margin-top:2px">{html.escape(rule_line)}</div>'
        f'<div class="sub" style="margin-top:4px">{html.escape(schedule_line)}</div>'
        f'<div id="cpBody">{_clip_plan_body_l(payload)}</div>'
        + legend +
        '</div>' + CLIP_PLAN_SCRIPT_L
    )


def _clip_plan_body_l(payload: dict) -> str:
    """The per-file part of the panel (also re-rendered client-side from the API)."""
    if payload.get("error"):
        return (f'<div class="sub cp-bad" style="margin-top:12px">Could not scan input/: '
                f'{html.escape(str(payload["error"])[:200])}</div>')
    if not payload.get("files"):
        return ('<div class="sub" style="margin-top:12px">Nothing waiting in <b>input/</b>. '
                'Drop a video above and its plan appears here before anything is cut.</div>')
    if payload.get("scanning") and not payload.get("rows"):
        return (f'<div class="sub" style="margin-top:12px">Listening to '
                f'{payload["files"]} video(s) for silence\u2026</div>')

    def clock(value: float) -> str:
        value = max(0.0, float(value))
        return f"{int(value // 60)}:{int(value % 60):02d}"

    out = []
    for row in payload.get("rows", []):
        duration = max(float(row.get("duration") or 0.0), 0.001)
        bars = []
        for start, end in row.get("segments", []):
            bars.append(f'<span class="cp-seg" style="left:{start / duration * 100:.3f}%;'
                        f'width:{max((end - start) / duration * 100, 0.4):.3f}%"></span>')
        for start, end in row.get("gaps", []):
            bars.append(f'<span class="cp-gap" style="left:{start / duration * 100:.3f}%;'
                        f'width:{max((end - start) / duration * 100, 0.4):.3f}%"></span>')
        for start, end in row.get("dropped", []):
            bars.append(f'<span class="cp-drop" style="left:{start / duration * 100:.3f}%;'
                        f'width:{max((end - start) / duration * 100, 0.4):.3f}%"></span>')
        detail = []
        for start, end in row.get("gaps", []):
            detail.append(f'<div>Silent gap <b>{clock(start)}\u2013{clock(end)}</b> '
                          f'({end - start:.0f}s) \u2014 skipped</div>')
        for start, end in row.get("segments", []):
            detail.append(f'<div>Cut from <b>{clock(start)}\u2013{clock(end)}</b> ({end - start:.0f}s)</div>')
        for start, end in row.get("dropped", []):
            detail.append(f'<div>Dropped <b>{clock(start)}\u2013{clock(end)}</b> '
                          f'({end - start:.0f}s) \u2014 under the minimum clip length</div>')
        head_cls = "cp-sum" + ("" if row.get("ok") else " cp-bad")
        summary = str(row.get("summary", ""))
        if ": " in summary:
            summary = summary.split(": ", 1)[1]
        out.append(
            '<div class="cp-file">'
            f'<div class="cp-top"><span class="cp-name">{html.escape(str(row.get("file", "")))}</span>'
            f'<span class="{head_cls}">{html.escape(summary)}</span></div>'
            + (f'<div class="cp-bar">{"".join(bars)}</div>' if row.get("ok") else "")
            + (f'<div class="cp-rows">{"".join(detail)}</div>' if detail else "")
            + '</div>'
        )
    if payload.get("scanning"):
        out.append('<div class="sub" style="margin-top:10px">Still scanning\u2026</div>')
    return "".join(out)


CLIP_PLAN_SCRIPT_L = """<script>
(function(){
  var box=document.getElementById('cpBody'); if(!box) return;
  function esc(v){return String(v==null?'':v).replace(/[&<>"]/g,function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
  function clock(v){v=Math.max(0,+v||0);return Math.floor(v/60)+':'+String(Math.floor(v%60)).padStart(2,'0');}
  function band(cls,a,b,dur){var l=a/dur*100,w=Math.max((b-a)/dur*100,0.4);
    return '<span class="'+cls+'" style="left:'+l.toFixed(3)+'%;width:'+w.toFixed(3)+'%"></span>';}
  function render(p){
    if(p.error){box.innerHTML='<div class="sub cp-bad" style="margin-top:12px">Could not scan input/: '+esc(p.error)+'</div>';return;}
    if(!p.files){box.innerHTML='<div class="sub" style="margin-top:12px">Nothing waiting in <b>input/</b>. '+
      'Drop a video above and its plan appears here before anything is cut.</div>';return;}
    if(p.scanning&&!(p.rows||[]).length){box.innerHTML='<div class="sub" style="margin-top:12px">Listening to '+
      p.files+' video(s) for silence\u2026</div>';return;}
    var h='';
    (p.rows||[]).forEach(function(r){
      var dur=Math.max(+r.duration||0,0.001),bars='',det='';
      (r.segments||[]).forEach(function(s){bars+=band('cp-seg',s[0],s[1],dur);});
      (r.gaps||[]).forEach(function(s){bars+=band('cp-gap',s[0],s[1],dur);});
      (r.dropped||[]).forEach(function(s){bars+=band('cp-drop',s[0],s[1],dur);});
      (r.gaps||[]).forEach(function(s){det+='<div>Silent gap <b>'+clock(s[0])+'\u2013'+clock(s[1])+'</b> ('+
        Math.round(s[1]-s[0])+'s) \u2014 skipped</div>';});
      (r.segments||[]).forEach(function(s){det+='<div>Cut from <b>'+clock(s[0])+'\u2013'+clock(s[1])+'</b> ('+
        Math.round(s[1]-s[0])+'s)</div>';});
      (r.dropped||[]).forEach(function(s){det+='<div>Dropped <b>'+clock(s[0])+'\u2013'+clock(s[1])+'</b> ('+
        Math.round(s[1]-s[0])+'s) \u2014 under the minimum clip length</div>';});
      var sum=String(r.summary||''); var ix=sum.indexOf(': '); if(ix>=0)sum=sum.slice(ix+2);
      h+='<div class="cp-file"><div class="cp-top"><span class="cp-name">'+esc(r.file)+'</span>'+
         '<span class="cp-sum'+(r.ok?'':' cp-bad')+'">'+esc(sum)+'</span></div>'+
         (r.ok?'<div class="cp-bar">'+bars+'</div>':'')+
         (det?'<div class="cp-rows">'+det+'</div>':'')+'</div>';
    });
    if(p.scanning)h+='<div class="sub" style="margin-top:10px">Still scanning\u2026</div>';
    box.innerHTML=h;
  }
  var timer=null;
  function poll(){
    fetch('/api/clip-plan',{headers:{'X-Requested-With':'fetch'}}).then(function(r){return r.json();})
      .then(function(p){render(p);schedule(p.scanning?2500:20000);})
      .catch(function(){schedule(30000);});
  }
  function schedule(ms){clearTimeout(timer);timer=setTimeout(poll,ms);}
  schedule(1500);
  document.addEventListener('visibilitychange',function(){if(!document.hidden)schedule(500);});
})();
</script>"""


def render_overview_l() -> str:
    status = build_status()
    latest_rows = latest_video_stats()
    total_views = sum(parse_stat_int(r.get("view_count", "")) for r in latest_rows)
    hours = best_posting_hours()
    best_hour = str(hours[0]["hour"]) if hours else "—"
    delta = _today_views_delta()
    running = bool(status["run"]["running"])
    stats_running = bool(status["run"].get("stats_running"))
    input_count = int(status["input_count"])
    clip_count = int(status["clip_count"])
    uploaded_today = _uploaded_today_count()

    now = datetime.now(ZoneInfo(config.TIMEZONE))
    future = sorted(
        [r for r in build_queue_rows() if (p := parse_iso_datetime(r.get("scheduled_publish_time", ""))) and p > now],
        key=lambda r: parse_iso_datetime(r.get("scheduled_publish_time", "")),
    )
    next_post = html.escape(future[0]["display_time"]) if future else "None scheduled"

    rows1d = chart_view_gains("1d")
    labels = [str(r.get("label", "")) for r in rows1d]
    data = [int(r.get("views", 0)) for r in rows1d]
    hot = [i for i, r in enumerate(rows1d) if r.get("fill")]
    chart_svg = bar_chart_l(labels, data, hot)

    log_lines = live_dashboard_log_lines(40)
    log_html = "".join(
        f'<div class="ln {_log_line_class(l[8:].lstrip())}"><span class="t">{html.escape(l[:5])}</span>'
        f'{html.escape(_pretty_log_message(l[8:180].lstrip()))}</div>'
        for l in log_lines
    ) or '<div class="skel" style="width:82%"></div><div class="skel" style="width:64%"></div><div class="skel" style="width:73%"></div>'

    pending = count_pending_clips()
    staged = count_staged_clips()
    run_mode = upload_run_mode()
    # How many of the pending clips this run can actually take: one day's free
    # slots (config.SCHEDULE_HORIZON_DAYS). None when the cap is switched off.
    try:
        daily_cap = scheduler.daily_slot_capacity()
    except Exception:  # noqa: BLE001 - the button must render even if this fails
        daily_cap = None
    try:
        first_slot = format_queue_time(generate_schedule(1)[0].isoformat()) if pending else ""
    except Exception:  # noqa: BLE001 - a scheduling hiccup must not break the page
        first_slot = ""
    quota = quota_status()
    quota_pct = min(100, round(int(quota["used"]) / int(quota["cap"]) * 100))
    if quota["exhausted"]:
        quota_txt = f'{quota["used"]} of {quota["cap"]} · daily limit hit'
        quota_cls = " hot"
    elif int(quota["remaining"]) <= max(1, int(quota["cap"]) // 10):
        quota_txt = f'{quota["used"]} of {quota["cap"]} · {quota["remaining"]} left'
        quota_cls = " warn"
    else:
        quota_txt = f'{quota["used"]} of {quota["cap"]} · {quota["remaining"]} left'
        quota_cls = ""
    busy = running or stats_running

    run_progress = (
        f'<div class="runprog{" on" if busy else ""}" id="runProg">'
        '<div class="track"><div class="fill indet" id="runFill"></div></div>'
        '<div class="lbl"><span id="runLabel">'
        + ("Run in progress…" if running else ("Refreshing YouTube stats…" if stats_running else ""))
        + '</span>'
        '<form class="inline" action="/stop" method="post" data-owner-only id="stopForm"'
        + ('' if running else ' style="display:none"') +
        '><input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn stop" type="submit">■ Stop</button></form>'
        '</div></div>'
    )
    quota_meter = (
        '<div class="quota" data-owner-only>'
        '<div class="qrow"><span class="ql">YouTube uploads today</span>'
        f'<span class="qv{quota_cls}" id="quotaTxt">{quota_txt}</span></div>'
        f'<div class="track"><div class="fill{" hot" if quota["exhausted"] else ""}" id="quotaFill" style="width:{quota_pct}%"></div></div>'
        '</div>'
    )
    log_feed = (
        '<div class="logwrap" data-owner-only>'
        '<div class="logbar"><span class="ll">Live activity log</span>'
        '<span class="lastrun" id="lastRun"></span>'
        '<button type="button" id="logFullBtn">⛶ Expand</button></div>'
        f'<div class="log" id="liveLog">{log_html}</div></div>'
    )
    confirm_modal = (
        '<div class="modal-back" id="runModal" data-owner-only>'
        '<div class="modal"><h3>Start Clip + Upload?</h3>'
        '<p class="sub" id="runModalText"></p>'
        '<div class="modal-actions">'
        '<button class="btn" type="button" id="runCancel">Cancel</button>'
        '<button class="btn primary" type="button" id="runConfirm">Yes, start the run</button>'
        '</div></div></div>'
    )

    body = (
        '<div class="row r-2 mt">'
        '<div class="panel rv"><p class="eyebrow">Total channel views</p>'
        f'<div class="hero-num" data-live="total_views">{total_views:,}</div>'
        f'<div class="sub" style="margin-top:8px">+<b style="color:var(--good)" data-live="today_views">{delta:,}</b> overnight · best hour <b style="color:var(--amber)">{html.escape(best_hour)}</b> · today’s gains below</div>'
        f'{chart_svg}</div>'
        '<div class="panel rv"><h3>Live activity</h3>'
        + run_progress + quota_meter +
        '<div class="now-card" style="margin-top:14px"><div class="big-np"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg></div>'
        f'<div><b style="font-size:15px" id="liveState">{"Pipeline running…" if running else ("Refreshing YouTube stats…" if stats_running else "Pipeline idle · ready")}</b>'
        '<div class="sub" style="margin-top:2px">Drop videos in input, then Clip + Upload</div></div></div>'
        '<form id="upform" class="upzone" action="/upload" method="post" enctype="multipart/form-data" data-owner-only>'
        '<input type="hidden" name="upload_action" value="upload_and_clip">'
        '<input id="upfile" type="file" name="videos" accept=".mp4,.mov" multiple style="color:var(--soft);font-size:12px;margin-bottom:10px"><br>'
        + content_type_select_html(
            "background:var(--well);color:var(--ink);border:1px solid var(--line2);"
            "border-radius:8px;padding:7px 10px;font-size:12px;margin-bottom:12px;max-width:260px"
        ) +
        '<button class="btn primary" type="submit">Upload &amp; clip</button>'
        '<div id="upprog" style="display:none;margin-top:12px">'
        '<div style="height:9px;border-radius:6px;background:var(--well);overflow:hidden">'
        '<div id="upbar" style="height:100%;width:0%;background:linear-gradient(90deg,var(--sage),var(--lamp));transition:width .15s"></div></div>'
        '<div id="upmsg" class="sub" style="margin-top:7px;font-size:12px">Uploading… 0%</div></div>'
        '</form>'
        + log_feed + '</div>'
        '</div>'
        '<div class="row r-4 mt">'
        f'<div class="chip rv"><div class="l">Input videos</div><div class="v" id="inputCount" data-live="input_count">{input_count}</div></div>'
        f'<div class="chip rv"><div class="l">Clips ready</div><div class="v" data-live="clip_count">{clip_count:,}</div></div>'
        f'<div class="chip rv"><div class="l">Next post</div><div class="v" style="font-size:15px" data-live-text="next_post">{next_post}</div></div>'
        f'<div class="chip rv"><div class="l">Uploaded today</div><div class="v" data-live="uploaded_today">{uploaded_today}</div></div>'
        '</div>'
        + _clip_plan_panel_l()
        + confirm_modal + _recolor(UPLOAD_PROGRESS_SCRIPT)
    )
    pill_label = "Running" if running else ("Refreshing stats…" if stats_running else "Ready")
    ready = '<span class="pill ready"><span class="d"></span><span id="livePill">' + pill_label + '</span></span>'
    top_actions = ready + (
        f'<form class="inline" action="/run" method="post" data-owner-only id="runForm" '
        f'data-pending="{len(pending)}" data-first-slot="{html.escape(first_slot)}" '
        f'data-cap="{daily_cap if daily_cap is not None else ""}" '
        f'data-upload-mode="{run_mode}" data-staged="{len(staged)}">'
        '<input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn primary" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 5v14M5 12h14"/></svg>Clip + Upload</button></form>'
        '<form class="inline" action="/refresh-stats" method="post" data-owner-only><input type="hidden" name="redirect_to" value="/overview">'
        '<button class="btn" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-3-6.7M21 4v5h-5"/></svg>Refresh</button></form>'
    )
    return render_page_l(
        "overview", "The desk", "Overview",
        "Your whole Shorts studio, one calm glance.", body,
        top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  YOUTUBE STATS  (/stats)
# ---------------------------------------------------------------------------
def render_stats_l(selected_range: str = "1d", *_ignore, **_kw) -> str:
    latest_rows = latest_video_stats()
    total_views = sum(parse_stat_int(r.get("view_count", "")) for r in latest_rows)
    total_likes = sum(parse_stat_int(r.get("like_count", "")) for r in latest_rows)
    total_comments = sum(parse_stat_int(r.get("comment_count", "")) for r in latest_rows)
    engagement = ((total_likes + total_comments) / total_views * 100) if total_views else 0.0
    tracked = len(latest_rows)
    delta = _today_views_delta()
    uploads = count_upload_records()
    clips_ready = int(build_status()["clip_count"])
    uploaded_today = _uploaded_today_count()

    rows1w = chart_view_gains("1w")
    labels = [str(r.get("label", "")) for r in rows1w]
    data = [int(r.get("views", 0)) for r in rows1w]
    top_i = data.index(max(data)) if data and max(data) > 0 else -1
    chart_svg = bar_chart_l(labels, data, [top_i] if top_i >= 0 else [])

    def kpi(cls, lab, val, delta_txt, dcolor="", live="", spark=""):
        style = f' style="color:{dcolor}"' if dcolor else ""
        live_attr = f' data-live="{live}"' if live else ""
        return (
            f'<div class="kpi rv {cls}"><div class="lab">{lab}</div><div class="val"{live_attr}>{val}</div>'
            f'<div class="d"{style}>{delta_txt}</div>{spark}</div>'
        )

    views_7d = [int(r.get("views", 0)) for r in rows1w]
    kpis = (
        '<div class="row r-4 mt">'
        + kpi("kc-g", "Total Views", f"{total_views:,}", f'▲ <span data-live="today_views">{delta:,}</span> today',
              live="total_views", spark=svg_sparkline(views_7d, "#4a8770"))
        + kpi("kc-b", "Tracked Clips", f"{tracked:,}", f'<span data-live="clip_count">{clips_ready:,}</span> clips ready')
        + kpi("kc-t", "Upload Records", f"{uploads:,}", f'▲ <span data-live="uploaded_today">{uploaded_today}</span> today',
              live="upload_records", spark=svg_sparkline(_uploads_last_7_days(), "#c18f3f"))
        + kpi("kc-a", "Engagement", f"{engagement:.2f}%", f"{total_likes:,} likes · {total_comments:,} comments", "var(--faint)")
        + '</div>'
    )

    ranked = sorted(latest_rows, key=lambda r: parse_stat_int(r.get("view_count", "")), reverse=True)[:6]
    top_rows = []
    for i, r in enumerate(ranked, 1):
        cap = _cap(r.get("title", ""), r.get("clip_filename", ""))
        top_rows.append(
            f'<div class="lead"><div class="rk">{i}</div><div class="nm"><b>{cap}</b><small>{html.escape(r.get("clip_filename", ""))}</small></div>'
            f'<div class="nu"><b>{parse_stat_int(r.get("view_count", "")):,}</b><small>{parse_stat_int(r.get("like_count", "")):,} likes</small></div></div>'
        )
    top_html = "".join(top_rows) or '<p class="sub">No ranked videos yet.</p>'

    hours = best_posting_hours()[:8]
    maxv = max((float(h["average_views"]) for h in hours), default=1) or 1
    pk = "".join(
        f'<div class="pk {"best" if i == 0 else ""}"><div class="v">{float(h["average_views"]):,.0f}</div>'
        f'<div class="col" style="height:{max(6, round(float(h["average_views"]) / maxv * 100))}%"></div><div class="h">{html.escape(str(h["hour"]))}</div></div>'
        for i, h in enumerate(hours)
    )

    from collections import Counter
    qrows = build_queue_rows()
    counts = Counter(queue_status(r.get("status", ""), r.get("scheduled_publish_time", "")) for r in qrows)
    now = datetime.now(ZoneInfo(config.TIMEZONE))
    upcoming = sorted(
        [r for r in qrows if (p := parse_iso_datetime(r.get("scheduled_publish_time", ""))) and p > now],
        key=lambda r: parse_iso_datetime(r.get("scheduled_publish_time", "")),
    )[:8]
    play = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>'
    qlog_rows = []
    for i, r in enumerate(upcoming):
        np = play if i == 0 else f'<b style="font-size:13px">{i + 1}</b>'
        cap = _cap(r.get("title", ""), r.get("clip_filename", ""))
        qlog_rows.append(
            f'<div class="set"><div class="np">{np}</div>'
            f'<div class="mid"><b>{cap}</b><small>{html.escape(r.get("clip_filename", ""))}</small></div>'
            f'<div class="time">{html.escape(r.get("display_time", ""))}</div><span class="badge sch">Scheduled</span></div>'
        )
    qlog = "".join(qlog_rows) or '<p class="sub">Nothing scheduled ahead.</p>'

    ds_btn = '<a class="btn" href="/data-science"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h16M4 18h10"/></svg>Data-Science Tracker</a>'

    body = (
        kpis
        + '<div class="row r-2 mt">'
        f'<div class="panel rv"><h3>Views gained · last 7 days <small>· amber = best day</small></h3>{chart_svg}</div>'
        f'<div class="panel rv"><h3>Top performers</h3>{top_html}</div>'
        '</div>'
        f'<div class="panel mt rv"><h3>Best posting hours <small>· taller key = more avg views · amber = the lamp-lit hour</small></h3><div class="pk-wrap">{pk}</div></div>'
        '<div class="panel mt rv"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:12px">'
        '<h3 style="margin:0">Upcoming queue <small>· next tracks cued to post</small></h3>'
        f'<span style="color:var(--soft);font-size:12.5px;font-weight:800"><span style="color:var(--good)">{counts.get("uploaded", 0)}</span> uploaded · <span style="color:var(--moss)">{counts.get("scheduled", 0)}</span> scheduled</span></div>'
        f'{qlog}</div>'
    )
    top_actions = ds_btn + (
        '<form class="inline" action="/refresh-stats" method="post" data-owner-only><input type="hidden" name="redirect_to" value="/stats">'
        '<button class="btn primary" type="submit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-3-6.7M21 4v5h-5"/></svg>Refresh Stats</button></form>'
    )
    return render_page_l(
        "stats", "The listening room", "YouTube Stats",
        "Where and when your clips actually land.", body,
        top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  TIKTOK CANDIDATES  (/tiktok-candidates)
# ---------------------------------------------------------------------------
def render_tiktok_candidates_l(selected_date: str = "") -> str:
    _ = selected_date
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    medal = ["\U0001f947", "\U0001f948", "\U0001f949"]
    cls = ["gold", "silver", "bronze"]

    def download_btn(clip_filename: str) -> str:
        if not clip_filename:
            return ''
        if not (config.CLIPS_DIR / clip_filename).exists():
            return '<div class="sub" style="margin-top:12px;font-size:11.5px">clip file not on disk</div>'
        href = "/clips/" + quote(clip_filename)
        return (
            f'<a class="btn primary" href="{html.escape(href)}" download '
            'style="width:100%;justify-content:center;margin-top:12px">'
            + DOWNLOAD_CLIP_ICON + 'Download clip</a>'
        )

    tiktok_connected = tiktok.is_connected()

    def post_btn(clip_filename: str, caption: str, compact: bool = False) -> str:
        if not clip_filename or not (config.CLIPS_DIR / clip_filename).exists():
            return ''
        label = 'Send' if compact else 'Send to TikTok'
        icon = '' if compact else TIKTOK_ICON
        if compact:
            btn_style = 'padding:4px 10px;font-size:12px'
            wrap_style = 'display:inline'
        else:
            btn_style = 'width:100%;justify-content:center'
            wrap_style = 'margin-top:8px;width:100%'
        if not tiktok_connected:
            a_style = btn_style if compact else 'width:100%;justify-content:center;margin-top:8px'
            return (
                f'<a class="btn" data-owner-only href="/tiktok/connect" style="{a_style}" '
                f'title="Connect your TikTok account first">{icon}{label}</a>'
            )
        return (
            f'<form class="inline" action="/tiktok/post" method="post" data-owner-only '
            "onsubmit=\"return confirm('Send this clip to your TikTok inbox as a draft? "
            "You will finish the caption and post it from the TikTok app.');\" "
            f'style="{wrap_style}">'
            f'<input type="hidden" name="clip_filename" value="{html.escape(clip_filename)}">'
            f'<input type="hidden" name="caption" value="{html.escape(caption)}">'
            f'<button class="btn" type="submit" style="{btn_style}">{icon}{label}</button>'
            '</form>'
        )

    def caption_box(title: str, clip_filename: str, compact: bool = False) -> str:
        cap = tiktok_caption(title, clip_filename)
        cap_attr = html.escape(cap)
        copy_js = (
            "navigator.clipboard.writeText(this.getAttribute('data-cap'));"
            "var t=this.textContent;this.textContent='Copied';"
            "setTimeout(function(b){return function(){b.textContent=t}}(this),1300);"
        )
        if compact:
            return (
                f'<button class="btn" type="button" data-owner-only data-cap="{cap_attr}" '
                f'style="padding:4px 10px;font-size:12px" onclick="{copy_js}">Copy caption</button>'
            )
        preview = html.escape(cap.replace("\n\n", "  "))
        return (
            '<div data-owner-only style="margin-top:8px;text-align:left">'
            f'<div class="sub" style="font-size:11.5px;line-height:1.4;white-space:normal;'
            f'opacity:.85;margin-bottom:5px">{preview}</div>'
            f'<button class="btn" type="button" data-cap="{cap_attr}" '
            f'style="width:100%;justify-content:center;padding:5px 10px;font-size:12px" '
            f'onclick="{copy_js}">Copy caption</button>'
            '</div>'
        )

    all_days = tiktok_candidate_days()
    blocks = []
    for day in all_days:
        try:
            day_d = datetime.fromisoformat(str(day["date"])).date()
        except ValueError:
            continue
        if (today - day_d).days > 6:
            continue
        cand = list(day["candidates"])[:3]
        pods = []
        for i, c in enumerate(cand):
            title = _cap(str(c["title"]), str(c["clip_filename"]))
            clip_fn = str(c["clip_filename"])
            pods.append(
                f'<div class="pod {cls[i]}"><div class="medal">{medal[i]}</div><div class="w">{title}</div>'
                f'<div class="c">{html.escape(clip_fn)}</div>'
                f'<div class="met"><b>{int(c["views"]):,}</b> views · <b>{int(c["likes"]):,}</b> likes</div>'
                f'{download_btn(clip_fn)}{post_btn(clip_fn, _clean_title(str(c["title"]), clip_fn))}'
                f'{caption_box(str(c["title"]), clip_fn)}</div>'
            )
        while len(pods) < 3:
            pods.append('<div class="pod"><div class="met sub">—</div></div>')
        ordered = pods[1] + pods[0] + pods[2]
        age = (today - day_d).days
        if age == 0:
            qualifier = "Today"
        elif age == 1:
            qualifier = "Yesterday"
        else:
            qualifier = day_d.strftime("%A")
        label = f'<b>{html.escape(qualifier)}</b> · {html.escape(format_stats_date(str(day["date"])))}'
        blocks.append(f'<div class="day-block rv"><h4>{label}</h4><div class="podium">{ordered}</div></div>')

    grid = "".join(blocks) or '<div class="panel"><div class="placeholder"><h3>No candidates in the past week</h3><div>Once clips have 24h of stats they appear here.</div></div></div>'

    how_panel = (
        '<div class="panel rv" style="margin-bottom:16px;display:flex;align-items:center;'
        'justify-content:space-between;gap:16px;flex-wrap:wrap">'
        '<div style="max-width:640px">'
        '<h3 style="margin:0 0 4px">Post them yourself, one tap at a time</h3>'
        '<span class="sub">Open the TikTok upload page and log in, then <b>Download clip</b> on any '
        'winner below and drag the file in. You decide what goes live — nothing posts automatically.</span>'
        '</div>'
        '<a class="btn primary" href="https://www.tiktok.com/tiktokstudio/upload" target="_blank" rel="noopener">'
        + TIKTOK_ICON + 'Open TikTok Upload</a>'
        '</div>'
    )

    banner = ''
    if TIKTOK_RESULT.get("error"):
        banner = (
            '<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid var(--err)">'
            f'<b style="color:var(--err)">{html.escape(TIKTOK_RESULT["error"])}</b></div>'
        )
    elif TIKTOK_RESULT.get("message"):
        banner = (
            '<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid var(--good)">'
            f'<b style="color:var(--good)">{html.escape(TIKTOK_RESULT["message"])}</b></div>'
        )

    if tiktok_connected:
        disp = tiktok.connected_display()
        who = html.escape(disp.get("display_name") or "your TikTok account")
        connect_panel = (
            '<div class="panel rv" data-owner-only style="margin-bottom:16px;display:flex;'
            'align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap">'
            '<div style="max-width:640px">'
            f'<h3 style="margin:0 0 4px">Connected as {who} · draft upload is on</h3>'
            '<span class="sub">Hit <b>Send to TikTok</b> on any winner below and it uploads to your '
            'TikTok app as a <b>draft</b> — open TikTok, tap the notification, add a caption and post it '
            'when you want. Nothing goes live until you post it yourself.</span>'
            '</div>'
            '<a class="btn" href="/tiktok/disconnect">Disconnect</a>'
            '</div>'
        )
    else:
        connect_panel = (
            '<div class="panel rv" data-owner-only style="margin-bottom:16px;display:flex;'
            'align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap">'
            '<div style="max-width:640px">'
            '<h3 style="margin:0 0 4px">Connect your TikTok account</h3>'
            '<span class="sub">Authorize once to turn on one-click posting from this page. '
            f'Callback in use: <code>{html.escape(tiktok.redirect_uri())}</code></span>'
            '</div>'
            '<a class="btn primary" href="/tiktok/connect">' + TIKTOK_ICON + 'Connect TikTok</a>'
            '</div>'
        )

    arch_days = []
    for day in all_days:
        cands = list(day["candidates"])[:5]
        if not cands:
            continue
        try:
            day_label = datetime.fromisoformat(str(day["date"])).date().strftime("%a · %b %d, %Y")
        except ValueError:
            day_label = str(day["date"])
        rows = []
        for i, c in enumerate(cands):
            clip_fn = str(c["clip_filename"])
            title = html.escape(_clean_title(str(c["title"]), clip_fn))
            exists = bool(clip_fn) and (config.CLIPS_DIR / clip_fn).exists()
            if exists:
                dl = (
                    f'<a class="btn" href="/clips/{quote(clip_fn)}" download '
                    'style="padding:4px 10px;font-size:12px">Download</a>'
                )
                post = post_btn(clip_fn, _clean_title(str(c["title"]), clip_fn), compact=True)
                cap = caption_box(str(c["title"]), clip_fn, compact=True)
            else:
                dl = '<span class="sub" style="font-size:11px">no file</span>'
                post = ''
                cap = ''
            rows.append(
                '<div style="display:flex;align-items:center;gap:10px;padding:7px 0;'
                'border-bottom:1px solid var(--line)">'
                f'<span style="width:26px;color:var(--faint);font-weight:800">#{i + 1}</span>'
                '<span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;'
                f'white-space:nowrap">{title}</span>'
                f'<span class="sub" style="white-space:nowrap;font-size:12px">'
                f'{int(c["views"]):,} views · {int(c["likes"]):,} likes</span>'
                f'<span style="display:flex;gap:6px;flex-shrink:0">{dl}{post}{cap}</span>'
                '</div>'
            )
        arch_days.append(
            '<div style="margin:14px 0 4px;font-weight:800">' + html.escape(day_label) + '</div>'
            + ''.join(rows)
        )
    archive = ''
    if arch_days:
        archive = (
            '<details class="panel" style="margin-top:16px">'
            '<summary style="cursor:pointer;font-weight:800;font-size:15px;font-family:var(--disp)">'
            'All past candidates · top 5 per day, full history</summary>'
            '<div class="sub" style="margin:6px 0 4px">Every winner ever, oldest days below newest. '
            'Post any of them privately with one tap — collapsed by default so it stays out of the way.</div>'
            + ''.join(arch_days)
            + '</details>'
        )

    body = banner + connect_panel + how_panel + grid + archive
    top_actions = (
        '<a class="btn" href="https://www.tiktok.com/tiktokstudio/upload" target="_blank" rel="noopener">'
        + TIKTOK_ICON + 'Open TikTok</a>'
        '<a class="btn" href="/tiktok-candidates.csv"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>Download CSV</a>'
    )
    return render_page_l(
        "tiktok", "YouTube winners → TikTok", "TikTok Candidates",
        "The daily podium of clips worth reposting — download a winner and post it yourself.",
        body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  TIKTOK STATS  (/tiktok-stats)
# ---------------------------------------------------------------------------
def render_tiktok_stats_l() -> str:
    connected = tiktok.is_connected()
    snap = read_tiktok_video_stats()
    videos = list(snap.get("videos", []) or [])
    videos.sort(key=lambda v: _tt_int(v.get("view_count")), reverse=True)

    banner = ''
    if TIKTOK_RESULT.get("error"):
        banner = ('<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid var(--err)">'
                  f'<b style="color:var(--err)">{html.escape(TIKTOK_RESULT["error"])}</b></div>')
    elif TIKTOK_RESULT.get("message"):
        banner = ('<div class="panel" data-owner-only style="margin-bottom:16px;border-left:3px solid var(--good)">'
                  f'<b style="color:var(--good)">{html.escape(TIKTOK_RESULT["message"])}</b></div>')

    if not connected:
        body = banner + (
            '<div class="panel"><div class="placeholder"><h3>Connect TikTok to see your stats</h3>'
            '<div>Once your TikTok account is connected, refresh to pull view, like, comment and share '
            'counts for the videos you have posted. This data is stored separately from your YouTube stats.</div>'
            '<a class="btn primary" data-owner-only href="/tiktok/connect" style="margin-top:12px">'
            + TIKTOK_ICON + 'Connect TikTok</a></div></div>'
        )
        return render_page_l(
            "tiktokstats", "The second room", "TikTok Stats",
            "Views, likes and engagement on the clips you have posted to TikTok.", body,
        )

    tot_views = sum(_tt_int(v.get("view_count")) for v in videos)
    tot_likes = sum(_tt_int(v.get("like_count")) for v in videos)
    tot_comments = sum(_tt_int(v.get("comment_count")) for v in videos)
    tot_shares = sum(_tt_int(v.get("share_count")) for v in videos)
    chips = (
        '<div class="row r-4 mt" style="grid-template-columns:repeat(5,1fr)">'
        f'<div class="chip rv"><div class="l">Posts</div><div class="v">{len(videos):,}</div></div>'
        f'<div class="chip rv"><div class="l">Views</div><div class="v">{tot_views:,}</div></div>'
        f'<div class="chip rv"><div class="l">Likes</div><div class="v">{tot_likes:,}</div></div>'
        f'<div class="chip rv"><div class="l">Comments</div><div class="v">{tot_comments:,}</div></div>'
        f'<div class="chip rv"><div class="l">Shares</div><div class="v">{tot_shares:,}</div></div>'
        '</div>'
    )

    if videos:
        head = ('<tr><th>Video</th><th>Views</th><th>Likes</th><th>Comments</th><th>Shares</th><th>Posted</th></tr>')
        rows = []
        for v in videos:
            raw_title = str(v.get("title") or v.get("video_description") or "").strip()
            title = html.escape(raw_title[:80] or "(no caption)")
            url = html.escape(str(v.get("share_url") or "#"))
            try:
                ct = _tt_int(v.get("create_time"))
                posted = datetime.fromtimestamp(ct, ZoneInfo(config.TIMEZONE)).strftime("%b %d, %Y") if ct else "—"
            except (ValueError, OSError, OverflowError):
                posted = "—"
            rows.append(
                '<tr>'
                f'<td style="max-width:340px"><a style="color:var(--fern);font-weight:700" href="{url}" target="_blank" rel="noopener">{title}</a></td>'
                f'<td><b>{_tt_int(v.get("view_count")):,}</b></td>'
                f'<td>{_tt_int(v.get("like_count")):,}</td>'
                f'<td>{_tt_int(v.get("comment_count")):,}</td>'
                f'<td>{_tt_int(v.get("share_count")):,}</td>'
                f'<td class="sub">{posted}</td></tr>'
            )
        table = (
            '<div class="panel mt rv"><h3>Your TikTok videos <small>· sorted by views</small></h3>'
            f'<div style="overflow-x:auto"><table><thead>{head}</thead><tbody>{"".join(rows)}</tbody></table></div></div>'
        )
    else:
        table = (
            '<div class="panel mt"><div class="placeholder"><h3>No TikTok videos yet</h3>'
            '<div>Once you have posted clips to this account, hit <b>Refresh TikTok stats</b> to pull them. '
            'Only public posts show up here.</div></div></div>'
        )

    fetched_note = ''
    if snap.get("fetched_at"):
        try:
            ft = datetime.fromisoformat(snap["fetched_at"]).strftime("%b %d, %Y %I:%M %p")
            fetched_note = f'<div class="sub" style="margin-top:10px">Last refreshed {html.escape(ft)}</div>'
        except ValueError:
            pass

    body = banner + chips + table + fetched_note
    top_actions = (
        '<form class="inline" action="/tiktok-stats/refresh" method="post" data-owner-only>'
        '<button class="btn primary" type="submit">Refresh TikTok stats</button></form>'
    )
    return render_page_l(
        "tiktokstats", "The second room", "TikTok Stats",
        "Views, likes and engagement on your TikTok posts — separate from the YouTube data.",
        body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  VIDEO TRACKER  (/tracker)
# ---------------------------------------------------------------------------
def render_tracker_l() -> str:
    clips = _recent_tracker_clips(14)
    project = summarize_project_dataset(read_project_dataset())
    cards = "".join(
        f'<a class="alb rv" href="https://www.youtube.com/shorts/{html.escape(c["vid"])}" target="_blank" rel="noopener">'
        f'<div class="cover" style="background-image:url(\'https://i.ytimg.com/vi/{html.escape(c["vid"])}/mqdefault.jpg\')">'
        '<span class="play"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg></span></div>'
        f'<div class="meta"><b>{html.escape(c["caption"])}</b><small>{html.escape(c["clip"])} · {c["views"]:,} views</small></div></a>'
        for c in clips
    ) or '<p class="sub">No uploaded clips yet.</p>'

    body = (
        '<div class="row r-4 mt" style="grid-template-columns:repeat(3,1fr)">'
        f'<div class="chip rv"><div class="l">Clips in library</div><div class="v">{int(build_status()["clip_count"]):,}</div></div>'
        f'<div class="chip rv"><div class="l">Tracked on YouTube</div><div class="v">{len(latest_video_stats()):,}</div></div>'
        f'<div class="chip rv"><div class="l">With 24h data</div><div class="v">{project.get("completed_24h", 0):,}</div></div>'
        '</div>'
        '<div class="panel mt rv"><h3>Recent clips <small>· latest 14 · click a cover to watch on YouTube</small></h3>'
        f'<div class="lib">{cards}</div></div>'
    )
    top_actions = (
        '<a class="dlbtn" href="/tracker.csv" data-owner-only><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>Download tracker CSV</a>'
    )
    return render_page_l(
        "tracker", "The shelf", "Video Tracker · Library",
        "Every clip as an album — click any cover to open it on YouTube.", body, top_actions=top_actions,
    )


# ---------------------------------------------------------------------------
#  DATA-SCIENCE TRACKER  (/data-science)
# ---------------------------------------------------------------------------
def render_data_science_l(selected_week: str = "", selected_sort: str = "recent",
                          stats_page: int = 1, selected_range: str = "1d") -> str:
    section = render_project_tracker_section_l(selected_week, selected_sort, stats_page, selected_range)
    back = '<a class="btn" href="/stats"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 18l-6-6 6-6"/></svg>Back to Stats</a>'
    return render_page_l(
        "dsci", "The listening room", "Clip Data",
        "Every clip with its measured numbers — sort, inspect, and export.",
        section, top_actions=back,
    )


def render_project_tracker_section_l(selected_week: str, selected_sort: str,
                                     stats_page: int, selected_range: str,
                                     base_path: str = "/data-science") -> str:
    """Every clip in the dataset as one flat, sortable table.

    This used to be an album rail of the twelve project weeks. That project
    finished on 2026-09-06 and its pages were removed on 2026-11-02, so the page
    now shows the whole library at once. `selected_week` is still accepted so an
    old bookmarked ?project_week=... link keeps working; it is ignored.
    """
    rows = read_project_dataset()
    show_all = True
    selected_sort = normalize_project_sort(selected_sort)
    if show_all:
        filtered = list(rows)
    else:
        filtered = [r for r in rows if r.get("project_week") == selected_week] if selected_week else rows
    visible = sort_project_rows(filtered, selected_sort)
    total = len(visible)

    columns = [
        ("Clip", "clip_id", "clip"), ("Platform", "platform", "plain"),
        ("Caption", "caption_word", "word"), ("Style", "caption_style", "plain"), ("Group", "posting_time_group", "plain"),
        ("Length", "clip_length_seconds", "secs"), ("Orientation", "video_orientation", "plain"),
        ("Content Type", "content_type", "plain"), ("Live Views", "current_views", "int"),
        ("Live Like Rate", "current_like_rate", "rate"), ("24h Views", "views_24h", "int"),
        ("24h Like Rate", "like_rate_24h", "rate"), ("High Performer", "high_performing", "flag"),
        ("Last Updated", "last_checked_at", "time"),
    ]

    def fmt(kind, value):
        raw = "" if value is None else str(value).strip()
        if raw == "":
            return "—"
        if kind == "int":
            try:
                return f"{int(float(raw)):,}"
            except ValueError:
                return html.escape(raw)
        if kind == "rate":
            try:
                return f"{float(raw) * 100:.2f}%"
            except ValueError:
                return html.escape(raw)
        if kind == "secs":
            try:
                return f"{float(raw):.0f}s"
            except ValueError:
                return html.escape(raw)
        if kind == "flag":
            return "★ Yes" if raw in ("1", "1.0", "True", "true") else "No"
        if kind == "time":
            parsed = parse_iso_datetime(raw)
            return parsed.strftime("%b %-d, %-I:%M %p") if parsed else html.escape(raw[:16])
        if kind == "word":
            return html.escape(raw[:22])
        return html.escape(raw)

    trs = []
    for r in visible:
        cells = []
        for _lab, key, kind in columns:
            css = ' class="clip"' if kind == "clip" else (' class="word"' if kind == "word" else "")
            cells.append(f"<td{css}>{fmt(kind, r.get(key, ''))}</td>")
        trs.append("<tr>" + "".join(cells) + "</tr>")
    tbody = "".join(trs) or f'<tr><td colspan="{len(columns)}" class="sub">No clips in the dataset yet.</td></tr>'
    thead = "".join(f"<th>{html.escape(lab)}</th>" for lab, _k, _kd in columns)

    downloads = (
        '<div class="top-actions" data-owner-only>'
        '<a class="btn" href="/project-data.csv"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>CSV</a>'
        '<a class="btn" href="/project-data.xlsx"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 002 2h12a2 2 0 002-2v-2"/></svg>XLSX</a></div>'
    )
    return (
        '<div class="panel mt"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:16px">'
        '<h3 style="margin:0">Clip library <small>· every clip and its measured numbers</small></h3>'
        f'<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap"><span class="sub" style="margin:0">{total:,} clips</span>{downloads}</div></div>'
        f'<div class="ds-scroll"><table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table></div></div>'
    )


# ---------------------------------------------------------------------------
#  LIVE VIEW FORECAST  (/forecast)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
#  FORECAST  (/forecast) — live channel-view projection, recomputed each load
# ---------------------------------------------------------------------------
import collections as _collections

try:
    import numpy as _np
    import pandas as _pd
    _FORECAST_OK = True
except Exception:  # numpy/pandas missing → tab degrades gracefully
    _FORECAST_OK = False

_WD_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

# ===========================================================================
#  CLIP-LEVEL MODELS  (v2 — the Clips / Segments / Accuracy sections)
#
#  Design rules these all follow, because ~91 clips a week is a SMALL sample:
#    · simple and explainable beats sophisticated
#    · every segment shows its n, and anything under MIN_SEG is greyed out
#      rather than crowned a winner
#    · every estimate ships with an interval; no bare point estimates
#    · anything that turns out to be a constant column gets *said*, not charted
# ===========================================================================
MIN_SEG = 20          # below this many clips a segment is not worth reading
MATURE_H = 48         # a clip younger than this hasn't finished its run

# columns the schema offers that turn out to carry no information in this
# dataset — checked at runtime, reported on the page rather than silently
# dropped, so the absence is visible instead of looking like an oversight.
_CANDIDATE_SEGS = [
    ("caption_style", "Caption style"),
    ("posting_time_group", "Posting time group"),
    ("day_of_week", "Day of week"),
    ("posting_hour", "Posting hour"),
    ("_len_bucket", "Clip length"),
    ("video_orientation", "Orientation"),
    ("content_type", "Content type"),
    ("shot_type", "Shot type"),
    ("hashtag_count", "Hashtag count"),
]


def _clip_frame():
    """The per-clip experiment table, read through dashboard.py's own loader so
    caching and column handling stay consistent with the rest of the app."""
    rows = read_project_dataset()
    if not rows:
        return None
    df = _pd.DataFrame(rows)
    for c in ("clip_length_seconds", "current_views", "views_1h", "views_6h",
              "views_24h", "likes_24h", "comments_24h", "hashtag_count"):
        if c in df:
            df[c] = _pd.to_numeric(df[c], errors="coerce")
    df["_pub"] = _pd.to_datetime(df.get("actual_publish_time"), errors="coerce", utc=True)
    now = _pd.Timestamp.now(tz="UTC")
    df["_age_h"] = (now - df["_pub"]).dt.total_seconds() / 3600.0
    if "clip_length_seconds" in df:
        df["_len_bucket"] = _pd.cut(df["clip_length_seconds"], [0, 21, 24, 27, 999],
                                    labels=["under 21s", "21–24s", "24–27s", "27s +"])
    return df


def _constant_cols(df) -> list:
    """Which of the candidate segment columns are single-valued (and therefore
    tell us nothing). Reported on the page — see the honesty note."""
    out = []
    for col, label in _CANDIDATE_SEGS:
        if col in df.columns and df[col].nunique(dropna=True) <= 1:
            val = df[col].dropna()
            out.append((label, str(val.iloc[0]) if len(val) else "—"))
    return out


# ---------------------------------------------------------------------------
#  1 · EARLY-SIGNAL CLIP PREDICTOR
# ---------------------------------------------------------------------------
def _early_signal_model(df) -> dict:
    """Predict a clip's *final* view count from its first hours.

    Plain English: on a log scale, a clip's views at 1h / 6h / 24h are fitted
    against the views it eventually settled at. The fit gives a multiplier plus
    an honest spread, so a fresh clip's early number can be turned into a
    prediction with a range instead of a single confident-looking number.

    We use "views the clip has now, once it is at least MATURE_H old" as the
    settled figure. That is defensible here because — as the maturity curve on
    the page shows — these Shorts are effectively finished within a day.
    """
    if df is None or "views_24h" not in df:
        return {"ok": False}
    mat = df[(df["_age_h"] >= MATURE_H)].copy()
    # final = the best figure we have for a finished clip
    mat["_final"] = mat[["current_views", "views_24h"]].max(axis=1, skipna=True)
    mat = mat[mat["_final"].notna() & (mat["_final"] > 0)]
    if len(mat) < 40:
        return {"ok": False}

    fits = {}
    for src, hrs in (("views_1h", 1), ("views_6h", 6), ("views_24h", 24)):
        if src not in mat:
            continue
        s = mat[mat[src].notna() & (mat[src] > 0)]
        if len(s) < 30:
            continue
        x = _np.log1p(s[src].to_numpy(dtype=float))
        y = _np.log1p(s["_final"].to_numpy(dtype=float))
        slope, icept = _np.polyfit(x, y, 1)
        pred = icept + slope * x
        resid = y - pred
        ss_res = float((resid ** 2).sum())
        ss_tot = float(((y - y.mean()) ** 2).sum())
        fits[hrs] = {
            "slope": float(slope), "icept": float(icept),
            "r2": (1 - ss_res / ss_tot) if ss_tot else 0.0,
            # residual quantiles → the prediction interval, taken from the
            # model's ACTUAL misses rather than a normal assumption
            "q10": float(_np.quantile(resid, .10)),
            "q50": float(_np.quantile(resid, .50)),
            "q90": float(_np.quantile(resid, .90)),
            "n": int(len(s)),
        }
    if not fits:
        return {"ok": False}

    # maturity curve: what share of final views has landed by each checkpoint
    curve = []
    for src, hrs in (("views_1h", 1), ("views_6h", 6), ("views_24h", 24)):
        if src in mat:
            s = mat[mat[src].notna()]
            if len(s) >= 20:
                r = (s[src] / s["_final"]).clip(0, 1)
                curve.append({"h": hrs, "med": float(r.median()),
                              "lo": float(r.quantile(.25)), "hi": float(r.quantile(.75))})
    curve.append({"h": 72, "med": 1.0, "lo": 1.0, "hi": 1.0})

    # live clips: young enough that the prediction is still actionable
    live = []
    if "_age_h" in df:
        young = df[(df["_age_h"] >= 0.5) & (df["_age_h"] < MATURE_H)].copy()
        young = young.sort_values("_age_h")
        for _i, r in young.iterrows():
            age = float(r["_age_h"])
            # use the latest checkpoint the clip has actually reached
            use = None
            for src, hrs in (("views_24h", 24), ("views_6h", 6), ("views_1h", 1)):
                v = r.get(src)
                if hrs <= age + .6 and _pd.notna(v) and float(v) > 0 and hrs in fits:
                    use = (hrs, float(v)); break
            if use is None:
                v = r.get("current_views")
                if _pd.notna(v) and float(v) > 0 and 1 in fits and age >= .9:
                    use = (1, float(v))
            if use is None:
                continue
            hrs, obs = use
            f = fits[hrs]
            base = f["icept"] + f["slope"] * math.log1p(obs)
            p50 = math.expm1(base + f["q50"])
            p10 = math.expm1(base + f["q10"])
            p90 = math.expm1(base + f["q90"])
            live.append({
                "clip": str(r.get("clip_id") or "—"),
                "week": str(r.get("project_week") or ""),
                "age_h": age, "checkpoint": hrs, "observed": obs,
                "p10": max(0.0, p10), "p50": max(0.0, p50), "p90": max(0.0, p90),
                "hour": str(r.get("posting_hour") or ""),
                "style": str(r.get("caption_style") or ""),
                "vid": str(r.get("youtube_video_id") or ""),
            })
    # benchmark: the median final views of a mature clip, so "hot / cold" means
    # something concrete rather than vibes
    bench = float(mat["_final"].median())
    for c in live:
        c["ratio"] = (c["p50"] / bench) if bench else 0.0
    live.sort(key=lambda c: -c["p50"])
    return {"ok": True, "fits": fits, "curve": curve, "live": live,
            "bench": bench, "n_mature": int(len(mat))}


# ---------------------------------------------------------------------------
#  2 · SEGMENT COMPARISON WITH CONFIDENCE BANDS
# ---------------------------------------------------------------------------
def _segment_table(df, col: str) -> dict:
    """Week-adjusted lift for one segment column, with a 95% interval.

    Plain English: weeks differ enormously (Week 1 averaged ~740 views a clip,
    Week 2 ~150), so comparing raw averages across a variant mostly measures
    *when* the clips went out. Each clip is therefore scored against its own
    week's average on a log scale, and the segment's average of those scores is
    reported as a % lift. Overlapping bars mean the difference is not real yet.
    """
    if df is None or col not in df.columns:
        return {"ok": False}
    m = df[(df["_age_h"] >= MATURE_H) & df["views_24h"].notna()].copy()
    if len(m) < 30:
        return {"ok": False}
    m["_lv"] = _np.log1p(m["views_24h"].astype(float))
    m["_adj"] = m["_lv"] - m.groupby("project_week")["_lv"].transform("mean")
    rows = []
    for key, g in m.groupby(col, observed=True, dropna=True):
        n = int(len(g))
        mu = float(g["_adj"].mean())
        sd = float(g["_adj"].std(ddof=1)) if n > 1 else 0.0
        se = sd / math.sqrt(n) if n else 0.0
        rows.append({
            "key": str(key), "n": n,
            "lift": (math.exp(mu) - 1) * 100,
            "lo": (math.exp(mu - 1.96 * se) - 1) * 100,
            "hi": (math.exp(mu + 1.96 * se) - 1) * 100,
            "median_views": float(g["views_24h"].median()),
            "thin": n < MIN_SEG,
        })
    if not rows:
        return {"ok": False}
    rows.sort(key=lambda r: -r["lift"])
    solid = [r for r in rows if not r["thin"]]
    # "separated" = the best and worst usable bars don't overlap at all
    sep = bool(len(solid) >= 2 and solid[0]["lo"] > solid[-1]["hi"])
    return {"ok": True, "rows": rows, "n": int(len(m)),
            "separated": sep,
            "best": solid[0] if solid else None,
            "worst": solid[-1] if solid else None,
            "n_usable": len(solid)}


# ---------------------------------------------------------------------------
#  3 · BACKTEST — how the channel forecast actually did
# ---------------------------------------------------------------------------
def _backtest(days_back: int = 24, horizon: int = 7, n_sims: int = 300) -> dict:
    """Re-run the channel model as it would have run `days_back` days ago and
    score it against what really happened.

    Plain English: pretend it is two weeks ago, hide everything after that,
    forecast the next week, then compare with reality. If the model is honest,
    reality should land inside the 80% band about 80% of the time.
    """
    try:
        daily = _daily_totals()
    except Exception:
        return {"ok": False}
    if daily is None or len(daily[0]) < days_back + 14:
        return {"ok": False}
    dates, totals = daily
    checks = []
    inside = 0
    # Roll the cut-off across every origin we can afford, so one lucky week
    # can't flatter the score. Each origin needs >= 14 days of history behind
    # it (the trend window) and `horizon` days of reality ahead of it.
    origins = [len(totals) - days_back + k for k in range(0, days_back + 1)]
    origins = [o for o in origins if o >= 16 and o + horizon <= len(totals)]
    if not origins:
        return {"ok": False}
    for o in origins:
        sim = _project_from(totals[:o], horizon=horizon, n_sims=n_sims)
        if not sim:
            continue
        if o + horizon - 1 >= len(totals):
            continue
        actual = totals[o + horizon - 1]
        lo, med, hi = sim["lo"][-1], sim["med"][-1], sim["hi"][-1]
        ok = bool(lo <= actual <= hi)
        inside += int(ok)
        checks.append({"date": dates[o + horizon - 1].isoformat(),
                       "origin": dates[o - 1].isoformat(),
                       "actual": float(actual), "lo": float(lo),
                       "med": float(med), "hi": float(hi), "inside": ok,
                       "err_pct": ((actual - med) / med * 100) if med else 0.0})
    if not checks:
        return {"ok": False}
    cov = inside / len(checks) * 100
    mape = float(_np.mean([abs(c["err_pct"]) for c in checks]))
    bias = float(_np.mean([c["err_pct"] for c in checks]))

    # How much wider would the band have to be to actually contain reality 80%
    # of the time? Measured, not guessed: the ratio of the 80th-percentile
    # actual miss to the band's own half-width. This turns a bad grade into
    # something usable — "multiply the band by this" — instead of just a scold.
    widen = 1.0
    try:
        miss = _np.array([abs(c["actual"] - c["med"]) for c in checks])
        half = _np.array([max(1.0, (c["hi"] - c["lo"]) / 2) for c in checks])
        widen = float(_np.quantile(miss / half, 0.8))
    except Exception:
        widen = 1.0

    if cov >= 75:
        verdict = ("Well calibrated", "good",
                   "Reality landed inside the 80% band about as often as it should. "
                   "The bands on this page can be read at face value.")
    elif cov >= 55:
        verdict = ("Slightly overconfident", "warn",
                   "Reality fell outside the 80% band more often than it should. "
                   "Treat the bands as a little narrower than the truth.")
    else:
        drift = ("under-shot then over-shot as the channel's pace changed"
                 if abs(bias) < 6 else
                 ("run consistently high — it has been over-predicting" if bias < 0
                  else "run consistently low — it has been under-predicting"))
        verdict = ("Overconfident", "err",
                   "Reality fell outside the 80% band far more often than it should, so the "
                   f"bands elsewhere on this page are too narrow. The forecast has {drift}. "
                   "The cause is structural: the simulation resamples day-to-day noise but "
                   "assumes its own trend estimate is correct, and most of the real error "
                   "comes from the trend itself shifting.")
    return {"ok": True, "checks": checks, "coverage": cov, "mape": mape,
            "n": len(checks), "horizon": horizon, "bias": bias, "widen": widen,
            "verdict": verdict[0], "vclass": verdict[1], "vnote": verdict[2]}


_DAILY_CACHE: dict = {}


def _daily_totals():
    """One total-views figure per day, from the stats history. Shared by the
    channel forecast, the backtest and the cadence scenario.

    The history file is tens of MB and three models want it on every page load,
    so the rolled-up result is memoised against the file's mtime — the same
    mtime-keyed pattern the rest of this module uses (see
    `_cached_read_stats_history` and `_QUEUE_ROWS_CACHE`).

    Freshness guarantee: the key is `st_mtime_ns` **and** the file size, so the
    moment the snapshotter appends a row the key changes and every number that
    depends on it is recomputed on the next request. When the file has NOT
    changed, the rolled-up dailies cannot have changed either, so serving them
    from memory is not staleness — it is the same answer, faster. Anything that
    depends on the clock rather than the file (clip ages, the "in flight"
    board, the Monte-Carlo fan) is deliberately outside this cache and is
    recomputed on every single request.
    """
    key = _hist_version()
    if key == -1:
        key = None
    if key is not None and _DAILY_CACHE.get("key") == key:
        return _DAILY_CACHE["val"]
    val, snaps, live = _daily_totals_uncached()
    if key is not None:
        _DAILY_CACHE.clear()
        _DAILY_CACHE.update(key=key, val=val, snaps=snaps, live=live)
    return val


def _daily_totals_uncached():
    # One pre-aggregated row per snapshot (sum of every row's view_count) comes
    # straight from the history index - no re-read of the 270 MB CSV.
    local_tz = ZoneInfo(config.TIMEZONE)
    sums = _history_store().snapshot_sums()
    snap_rows = sorted(
        ((_HISTORY_EPOCH + timedelta(microseconds=us), float(total)) for _ca, us, total, _n in sums),
        key=lambda item: item[0],
    )
    last_per_day: dict = {}
    for moment, total in snap_rows:
        last_per_day[moment.astimezone(local_tz).date()] = (moment, total)
    ordered = sorted(last_per_day.items(), key=lambda kv: kv[1][0])
    dates = [day for day, _ in ordered]; totals = [value[1] for _, value in ordered]
    # The newest snapshot of all, INCLUDING today's incomplete day. The model
    # forecasts from the last *complete* day (a half-finished day would drag the
    # trend down), but the page still reports this so the Forecast total and the
    # Overview total visibly reconcile instead of looking stale.
    live = (dates[-1], totals[-1]) if dates else None
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    if dates and dates[-1] == today and len(dates) > 2:
        dates, totals = dates[:-1], totals[:-1]
    return (dates, totals), len(sums), live


_PROJECT_CACHE: "OrderedDict" = OrderedDict()


def _project_from(totals, horizon=7, n_sims=300, gain_scale=1.0):
    """Memoised wrapper: the engine is fully deterministic (fixed seed), so the
    same history slice always yields the same projection. The accuracy section
    re-ran it ~22x on every /forecast load for inputs that rarely change."""
    try:
        key = (tuple(float(x) for x in totals), int(horizon), int(n_sims), round(float(gain_scale), 9))
    except (TypeError, ValueError):
        return _project_from_uncached(totals, horizon, n_sims, gain_scale)
    hit = _PROJECT_CACHE.get(key)
    if hit is not None:
        _PROJECT_CACHE.move_to_end(key)
        return _deepcopy(hit[0])
    value = _project_from_uncached(totals, horizon, n_sims, gain_scale)
    _PROJECT_CACHE[key] = (_deepcopy(value),)
    while len(_PROJECT_CACHE) > 160:
        _PROJECT_CACHE.popitem(last=False)
    return value


def _project_from_uncached(totals, horizon=7, n_sims=300, gain_scale=1.0):
    """The same damped-trend + bootstrap engine `_forecast_compute` uses, but
    callable on an arbitrary history slice — that is what makes the backtest and
    the cadence scenario honest: they exercise the *same* model, not a stand-in.
    `gain_scale` multiplies expected daily gain (the posting-volume scenario)."""
    if len(totals) < 8:
        return None
    t = _np.asarray(totals, dtype=float)
    gains = _np.diff(t)
    win = min(21, len(gains))
    rg = gains[-win:]
    xw = _np.arange(win)
    slope, icept = _np.linalg.lstsq(_np.vstack([xw, _np.ones(win)]).T, rg, rcond=None)[0]
    level = float(icept + slope * (win - 1))
    phi = 0.9
    cum = _np.cumsum([phi ** i for i in range(1, horizon + 1)])
    floor = max(0.0, level * 0.35)
    exp = _np.array([max(floor, level + slope * cum[k - 1]) for k in range(1, horizon + 1)]) * gain_scale
    res = rg - _np.maximum(0.0, icept + slope * xw)
    if res.size == 0:
        res = _np.array([0.0])
    rng = _np.random.default_rng(20260724)  # fixed seed: a backtest must be stable
    sims = _np.empty((n_sims, horizon))
    anchor = float(t[-1])
    for s in range(n_sims):
        c = anchor
        draws = rng.choice(res, size=horizon)
        for j in range(horizon):
            c += max(0.0, exp[j] + draws[j] * gain_scale)
            sims[s, j] = c
    return {"lo": _np.percentile(sims, 10, axis=0),
            "med": _np.percentile(sims, 50, axis=0),
            "hi": _np.percentile(sims, 90, axis=0),
            "anchor": anchor}


# ---------------------------------------------------------------------------
#  4 · POSTING-VOLUME SCENARIO
# ---------------------------------------------------------------------------
def _cadence_scenario(df, horizon: int = 30) -> dict:
    """What does a different weekly output buy?

    Plain English: the model's recent daily gain reflects the cadence actually
    being run. Views scale roughly with the number of clips published, so
    posting k× as many clips scales the expected daily gain by k. This is a
    deliberately crude, linear assumption — it ignores audience saturation and
    any quality drop from producing more — and the page says so.
    """
    try:
        dates, totals = _daily_totals()
    except Exception:
        return {"ok": False}
    if len(totals) < 10:
        return {"ok": False}
    # current cadence, measured not assumed
    base_week = 91
    if df is not None and "project_week" in df:
        counts = df.groupby("project_week").size()
        counts = counts[counts > 5]
        if len(counts):
            base_week = int(round(float(counts.tail(4).median())))
    out = []
    for mult, label in ((0.66, None), (1.0, "current"), (1.33, None), (1.65, None)):
        clips = int(round(base_week * mult))
        sim = _project_from(totals, horizon=horizon, n_sims=400, gain_scale=mult)
        if not sim:
            continue
        out.append({"clips": clips, "mult": mult, "tag": label,
                    "add": float(sim["med"][-1] - sim["anchor"]),
                    "lo": float(sim["lo"][-1] - sim["anchor"]),
                    "hi": float(sim["hi"][-1] - sim["anchor"])})
    if not out:
        return {"ok": False}
    return {"ok": True, "rows": out, "base_week": base_week, "horizon": horizon}



def _forecast_compute(n_sims: int = 600, horizon: int = 30) -> dict:
    """Build a live view forecast from logs/youtube_stats_history.csv.

    Method: daily channel-view *gains* are modelled with a damped linear trend
    (least-squares on the last 21 days, trend damping phi=0.9 so momentum fades
    but growth never collapses to zero) times a shrunk day-of-week factor. A
    bootstrap Monte-Carlo (resampling in-sample forecast errors) fans out
    `n_sims` future paths; the p10/p50/p90 percentiles give the band + median.
    The Monte-Carlo is reseeded every call, so the fan + sample paths shift a
    little on every page load while the underlying estimate stays honest.
    """
    # v2: the day-level roll-up is shared with the backtest and the cadence
    # scenario, and memoised against the history file's mtime, so a page load
    # parses the 70MB+ history once instead of three times.
    dates, totals = _daily_totals()
    n_snaps = _DAILY_CACHE.get("snaps", len(dates))
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    partial_today = bool(dates and dates[-1] == today)
    if len(totals) < 6:
        return {"ok": False}

    anchor_date, anchor_total = dates[-1], totals[-1]
    gains = _np.diff(totals); gdates = dates[1:]
    win = min(21, len(gains)); rg = gains[-win:]; xw = _np.arange(win)
    slope, intercept = _np.linalg.lstsq(_np.vstack([xw, _np.ones(win)]).T, rg, rcond=None)[0]
    level = float(intercept + slope * (win - 1))

    wd = _collections.defaultdict(list)
    for dt, g in zip(gdates, gains):
        wd[dt.weekday()].append(g)
    gm = _np.mean([_np.mean(v) for v in wd.values() if len(v)]) or 1.0
    dow = {k: 1 + 0.6 * ((float(_np.mean(wd[k])) / gm - 1) if wd[k] else 0.0) for k in range(7)}

    phi = 0.9
    cum_phi = _np.cumsum([phi ** i for i in range(1, horizon + 1)])
    fut = [anchor_date + timedelta(days=k) for k in range(1, horizon + 1)]
    floor = max(0.0, level * 0.35)
    exp = _np.array([max(floor, level + slope * cum_phi[k - 1]) * dow[fd.weekday()]
                     for k, fd in enumerate(fut, 1)])

    res = _np.array([rg[i] - max(0.0, intercept + slope * i) * dow[dt.weekday()]
                     for i, dt in enumerate(gdates[-win:])])
    if res.size == 0:
        res = _np.array([0.0])
    rng = _np.random.default_rng()
    sims = _np.empty((n_sims, horizon))
    for s in range(n_sims):
        c = anchor_total
        draws = rng.choice(res, size=horizon)
        for j in range(horizon):
            c += max(0.0, exp[j] + draws[j]); sims[s, j] = c
    p10 = _np.percentile(sims, 10, axis=0)
    p50 = _np.percentile(sims, 50, axis=0)
    p90 = _np.percentile(sims, 90, axis=0)
    sample_idx = rng.choice(n_sims, size=min(6, n_sims), replace=False)
    samples = [[float(v) for v in sims[i]] for i in sample_idx]

    avg7 = float(_np.mean(gains[-7:])) if len(gains) >= 7 else float(_np.mean(gains))
    prior7 = float(_np.mean(gains[-14:-7])) if len(gains) >= 14 else avg7
    momentum = ((avg7 - prior7) / prior7 * 100) if prior7 else 0.0
    dow_rank = sorted(range(7), key=lambda k: dow[k], reverse=True)

    def pack(h):
        i = h - 1
        return {"add": p50[i] - anchor_total, "add_lo": p10[i] - anchor_total,
                "add_hi": p90[i] - anchor_total, "end": p50[i], "lo": p10[i], "hi": p90[i]}

    hist_n = min(30, len(totals))
    return {
        "ok": True,
        "anchor_date": anchor_date, "anchor_total": anchor_total,
        "hist_dates": [d.isoformat() for d in dates[-hist_n:]],
        "hist_totals": totals[-hist_n:],
        "fut_dates": [d.isoformat() for d in fut],
        "med": [float(v) for v in p50], "lo": [float(v) for v in p10], "hi": [float(v) for v in p90],
        "samples": samples,
        "history_days": len(dates), "n_snaps": n_snaps, "partial_today": partial_today,
        "avg7": avg7, "prior7": prior7, "momentum": momentum,
        "trend_slope": float(slope), "level": level,
        "best_wd": _WD_NAMES[dow_rank[0]], "worst_wd": _WD_NAMES[dow_rank[-1]],
        "best_wd_fac": dow[dow_rank[0]], "worst_wd_fac": dow[dow_rank[-1]],
        "week": pack(7), "month": pack(min(30, horizon)),
        "n_sims": n_sims,
        "live": _DAILY_CACHE.get("live"),
        "stamp": datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%b %-d, %-I:%M %p"),
    }


def _fmt_k(v: float) -> str:
    v = float(v)
    if abs(v) >= 1000:
        return f"{v/1000:.0f}k" if abs(v) >= 10000 else f"{v/1000:.1f}k"
    return f"{int(round(v))}"


# ---------------------------------------------------------------------------
#  v2 CHART RENDERERS — all server-rendered SVG, matching forecast_chart_svg.
#  Every gradient/filter id goes through _uid() because inline <svg> shares one
#  HTML id namespace across the whole document.
# ---------------------------------------------------------------------------
def maturity_curve_svg(curve, height: int = 210) -> str:
    """Share of a clip's final views that has landed by each age checkpoint,
    with the interquartile band. This is the chart that justifies treating a
    24-hour number as a clip's final number."""
    W, padL, padR, padT, padB = 470, 42, 16, 16, 30
    plotW, plotH = W - padL - padR, height - padT - padB
    gid = _uid("matg")
    xs = [c["h"] for c in curve]
    lx = [math.log10(max(1.0, x)) for x in xs]
    xmin, xmax = min(lx), max(lx)
    span = (xmax - xmin) or 1.0

    def X(h): return padL + (math.log10(max(1.0, h)) - xmin) / span * plotW
    def Y(f): return padT + plotH * (1 - max(0.0, min(1.0, f)))
    p = [f'<defs><linearGradient id="{gid}" x1="0" y1="0" x2="0" y2="1">'
         '<stop offset="0" stop-color="#2fe6d6" stop-opacity=".28"/>'
         '<stop offset="1" stop-color="#2fe6d6" stop-opacity=".04"/></linearGradient></defs>']
    for f in (0, .25, .5, .75, 1.0):
        y = Y(f)
        p.append(f'<line x1="{padL}" y1="{y:.1f}" x2="{W-padR}" y2="{y:.1f}" stroke="rgba(110,140,255,.12)"/>')
        p.append(f'<text x="{padL-7}" y="{y+3.5:.1f}" text-anchor="end" font-size="9.5" fill="#7f92bd">{int(f*100)}%</text>')
    band = ([f"{X(c['h']):.1f},{Y(c['hi']):.1f}" for c in curve]
            + [f"{X(c['h']):.1f},{Y(c['lo']):.1f}" for c in reversed(curve)])
    p.append(f'<polygon points="{" ".join(band)}" fill="url(#{gid})"/>')
    line = " ".join(f"{X(c['h']):.1f},{Y(c['med']):.1f}" for c in curve)
    p.append(f'<polyline points="{line}" fill="none" stroke="#2fe6d6" stroke-width="2.4"/>')
    for c in curve:
        p.append(f'<circle cx="{X(c["h"]):.1f}" cy="{Y(c["med"]):.1f}" r="3.4" fill="#2fe6d6"/>')
        p.append(f'<text x="{X(c["h"]):.1f}" y="{height-padB+15}" text-anchor="middle" '
                 f'font-size="9.5" fill="#7f92bd">{c["h"]}h</text>')
        p.append(f'<text x="{X(c["h"]):.1f}" y="{Y(c["med"])-9:.1f}" text-anchor="middle" '
                 f'font-size="10.5" font-weight="700" fill="#eef3ff">{c["med"]*100:.0f}%</text>')
    return (f'<svg viewBox="0 0 {W} {height}" preserveAspectRatio="xMidYMid meet" '
            f"style=\"width:100%;height:auto;display:block;font-family:'Figtree',sans-serif\">"
            f"{''.join(p)}</svg>")


def segment_bars_svg(rows, height_per: int = 30) -> str:
    """Horizontal lift bars with 95% intervals. The whole point of the chart is
    the WHISKER, not the dot — overlapping whiskers are the honest answer to
    'is this difference real?'. Thin segments render greyed and unranked."""
    W, padL, padR, padT = 470, 118, 14, 16
    n = len(rows)
    height = padT + n * height_per + 30
    plotW = W - padL - padR
    lo = min([r["lo"] for r in rows] + [0]) * 1.12
    hi = max([r["hi"] for r in rows] + [0]) * 1.12
    if hi - lo < 10:
        lo, hi = lo - 10, hi + 10

    def X(v): return padL + (v - lo) / (hi - lo) * plotW
    p = []
    zx = X(0)
    p.append(f'<line x1="{zx:.1f}" y1="{padT-6}" x2="{zx:.1f}" y2="{padT + n*height_per + 2}" '
             'stroke="rgba(160,185,255,.34)" stroke-dasharray="3 3"/>')
    p.append(f'<text x="{zx:.1f}" y="{padT + n*height_per + 22}" text-anchor="middle" '
             'font-size="9.5" fill="#7f92bd">week average</text>')
    for i, r in enumerate(rows):
        y = padT + i * height_per + height_per / 2
        thin = r["thin"]
        col = "#7f92bd" if thin else ("#37e28b" if r["lift"] >= 0 else "#ff5c9d")
        op = ".42" if thin else "1"
        p.append(f'<text x="{padL-10}" y="{y+4:.1f}" text-anchor="end" font-size="11" '
                 f'font-weight="700" fill="#eef3ff" opacity="{op}">{html.escape(r["key"][:16])}</text>')
        p.append(f'<line x1="{X(r["lo"]):.1f}" y1="{y:.1f}" x2="{X(r["hi"]):.1f}" y2="{y:.1f}" '
                 f'stroke="{col}" stroke-width="2.2" opacity="{op}" stroke-linecap="round"/>')
        for e in (r["lo"], r["hi"]):
            p.append(f'<line x1="{X(e):.1f}" y1="{y-4:.1f}" x2="{X(e):.1f}" y2="{y+4:.1f}" '
                     f'stroke="{col}" stroke-width="1.6" opacity="{op}"/>')
        p.append(f'<circle cx="{X(r["lift"]):.1f}" cy="{y:.1f}" r="4.2" fill="{col}" opacity="{op}"/>')
        lbl = f'{r["lift"]:+.0f}%  n={r["n"]}' + ("  · too few" if thin else "")
        lx = min(X(r["hi"]) + 8, W - padR - 4)
        anch = "start" if lx < W - padR - 74 else "end"
        if anch == "end":
            lx = X(r["lo"]) - 8
        p.append(f'<text x="{lx:.1f}" y="{y+3.6:.1f}" text-anchor="{anch}" font-size="10" '
                 f'font-weight="700" fill="{col}" opacity="{op}">{lbl}</text>')
    return (f'<svg viewBox="0 0 {W} {height}" preserveAspectRatio="xMidYMid meet" '
            f"style=\"width:100%;height:auto;display:block;font-family:'Figtree',sans-serif\">"
            f"{''.join(p)}</svg>")


def backtest_svg(checks, height: int = 230) -> str:
    """Each backtest origin as a predicted band with the actual value marked —
    green when reality landed inside the band, pink when it escaped."""
    W, padL, padR, padT, padB = 470, 48, 14, 16, 32
    plotW, plotH = W - padL - padR, height - padT - padB
    vals = [v for c in checks for v in (c["lo"], c["hi"], c["actual"])]
    ymin, ymax = min(vals), max(vals)
    pad = (ymax - ymin) * .14 or 1.0
    ymin -= pad; ymax += pad
    n = len(checks)
    step = plotW / max(1, n)

    def Y(v): return padT + plotH * (1 - (v - ymin) / (ymax - ymin))
    p = []
    for f in (0, .5, 1.0):
        yv = ymin + (ymax - ymin) * f; y = Y(yv)
        p.append(f'<line x1="{padL}" y1="{y:.1f}" x2="{W-padR}" y2="{y:.1f}" stroke="rgba(110,140,255,.12)"/>')
        p.append(f'<text x="{padL-7}" y="{y+3.4:.1f}" text-anchor="end" font-size="9.5" fill="#7f92bd">{_fmt_k(yv)}</text>')
    for i, c in enumerate(checks):
        x = padL + step * (i + .5)
        col = "#37e28b" if c["inside"] else "#ff5c9d"
        p.append(f'<rect x="{x-7:.1f}" y="{Y(c["hi"]):.1f}" width="14" '
                 f'height="{max(1.5, Y(c["lo"])-Y(c["hi"])):.1f}" rx="4" '
                 'fill="rgba(255,194,75,.20)" stroke="rgba(255,194,75,.34)"/>')
        p.append(f'<line x1="{x-9:.1f}" y1="{Y(c["med"]):.1f}" x2="{x+9:.1f}" y2="{Y(c["med"]):.1f}" '
                 'stroke="#ffd98a" stroke-width="2" stroke-dasharray="4 3"/>')
        p.append(f'<circle cx="{x:.1f}" cy="{Y(c["actual"]):.1f}" r="4.4" fill="{col}"/>')
        try:
            lab = datetime.fromisoformat(c["date"]).strftime("%-m/%-d")
        except Exception:
            lab = ""
        p.append(f'<text x="{x:.1f}" y="{height-padB+15}" text-anchor="middle" font-size="9" fill="#7f92bd">{lab}</text>')
    return (f'<svg viewBox="0 0 {W} {height}" preserveAspectRatio="xMidYMid meet" '
            f"style=\"width:100%;height:auto;display:block;font-family:'Figtree',sans-serif\">"
            f"{''.join(p)}</svg>")


def cadence_svg(rows, height: int = 210) -> str:
    """Projected 30-day gain at each posting cadence, each with its 80% range."""
    W, padL, padR, padT, padB = 470, 52, 16, 16, 42
    plotW, plotH = W - padL - padR, height - padT - padB
    hi = max(r["hi"] for r in rows) * 1.08 or 1.0
    n = len(rows)
    step = plotW / n

    def Y(v): return padT + plotH * (1 - v / hi)
    p = []
    for f in (0, .5, 1.0):
        yv = hi * f; y = Y(yv)
        p.append(f'<line x1="{padL}" y1="{y:.1f}" x2="{W-padR}" y2="{y:.1f}" stroke="rgba(110,140,255,.12)"/>')
        p.append(f'<text x="{padL-7}" y="{y+3.4:.1f}" text-anchor="end" font-size="9.5" fill="#7f92bd">{_fmt_k(yv)}</text>')
    for i, r in enumerate(rows):
        x = padL + step * (i + .5)
        cur = r["tag"] == "current"
        fill = "#ffc24b" if cur else "rgba(110,140,255,.42)"
        bw = 26
        p.append(f'<rect x="{x-bw/2:.1f}" y="{Y(r["add"]):.1f}" width="{bw}" '
                 f'height="{max(1.5, plotH+padT-Y(r["add"])):.1f}" rx="6" fill="{fill}" '
                 f'opacity="{".92" if cur else ".72"}"/>')
        p.append(f'<line x1="{x:.1f}" y1="{Y(r["lo"]):.1f}" x2="{x:.1f}" y2="{Y(r["hi"]):.1f}" '
                 'stroke="#eef3ff" stroke-width="1.6" opacity=".55"/>')
        for e in (r["lo"], r["hi"]):
            p.append(f'<line x1="{x-5:.1f}" y1="{Y(e):.1f}" x2="{x+5:.1f}" y2="{Y(e):.1f}" '
                     'stroke="#eef3ff" stroke-width="1.6" opacity=".55"/>')
        p.append(f'<text x="{x:.1f}" y="{Y(r["hi"])-7:.1f}" text-anchor="middle" font-size="10.5" '
                 f'font-weight="700" fill="#eef3ff">+{_fmt_k(r["add"])}</text>')
        p.append(f'<text x="{x:.1f}" y="{height-padB+15}" text-anchor="middle" font-size="10" '
                 f'font-weight="700" fill="{"#ffc24b" if cur else "#9fb0d6"}">{r["clips"]}/wk</text>')
        if cur:
            p.append(f'<text x="{x:.1f}" y="{height-padB+28}" text-anchor="middle" font-size="9" '
                     'fill="#ffc24b">current</text>')
    return (f'<svg viewBox="0 0 {W} {height}" preserveAspectRatio="xMidYMid meet" '
            f"style=\"width:100%;height:auto;display:block;font-family:'Figtree',sans-serif\">"
            f"{''.join(p)}</svg>")


def forecast_chart_svg(hist_totals, fut_med, fut_lo, fut_hi, samples,
                       hist_tail: int, fut_len: int, anchor_total: float,
                       hist_dates=None, fut_dates=None, height: int = 320) -> str:
    """Server-rendered line chart: history (sage) → forecast median (amber,
    dashed) with a p10–p90 confidence fan and faint Monte-Carlo sample paths."""
    W, padL, padR, padT, padB = 760, 52, 16, 18, 34
    plotW, plotH = W - padL - padR, height - padT - padB
    ht = hist_totals[-hist_tail:] if hist_tail else hist_totals
    nh = len(ht)
    anchor_x = nh - 1
    med = fut_med[:fut_len]; lo = fut_lo[:fut_len]; hi = fut_hi[:fut_len]
    xmax = anchor_x + fut_len
    allv = list(ht) + list(hi) + list(lo) + [anchor_total]
    ymin, ymax = min(allv), max(allv)
    pad = (ymax - ymin) * 0.10 or 1.0
    ymin -= pad; ymax += pad
    def X(x): return padL + (x / xmax) * plotW
    def Y(v): return padT + plotH * (1 - (v - ymin) / (ymax - ymin))
    parts = ['<defs><linearGradient id="fanG" x1="0" y1="0" x2="0" y2="1">'
             '<stop offset="0" stop-color="#ffc24b" stop-opacity=".34"/>'
             '<stop offset="1" stop-color="#ffc24b" stop-opacity=".05"/></linearGradient></defs>']
    # y gridlines
    for f in (0.0, 0.25, 0.5, 0.75, 1.0):
        yv = ymin + (ymax - ymin) * f; y = Y(yv)
        parts.append(f'<line x1="{padL}" y1="{y:.1f}" x2="{W-padR}" y2="{y:.1f}" stroke="rgba(110,140,255,.12)"/>')
        parts.append(f'<text x="{padL-7}" y="{y+3:.1f}" text-anchor="end" font-size="10" fill="#6eb192">{_fmt_k(yv)}</text>')
    # confidence fan polygon (anchor → future hi, back along future lo)
    up = [(X(anchor_x), Y(anchor_total))] + [(X(anchor_x + k + 1), Y(hi[k])) for k in range(fut_len)]
    dn = [(X(anchor_x + k + 1), Y(lo[k])) for k in range(fut_len)][::-1] + [(X(anchor_x), Y(anchor_total))]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in up + dn)
    parts.append(f'<polygon points="{poly}" fill="url(#fanG)"/>')
    # sample paths
    for sp in samples:
        s = sp[:fut_len]
        pts = f"{X(anchor_x):.1f},{Y(anchor_total):.1f} " + " ".join(f"{X(anchor_x+k+1):.1f},{Y(s[k]):.1f}" for k in range(fut_len))
        parts.append(f'<polyline points="{pts}" fill="none" stroke="#ffc24b" stroke-width="1" opacity=".16"/>')
    # history line
    hpts = " ".join(f"{X(i):.1f},{Y(ht[i]):.1f}" for i in range(nh))
    parts.append(f'<polyline points="{hpts}" fill="none" stroke="#8fb4ff" stroke-width="2.4"/>')
    # median forecast line (dashed)
    mpts = f"{X(anchor_x):.1f},{Y(anchor_total):.1f} " + " ".join(f"{X(anchor_x+k+1):.1f},{Y(med[k]):.1f}" for k in range(fut_len))
    parts.append(f'<polyline points="{mpts}" fill="none" stroke="#ffd98a" stroke-width="2.6" stroke-dasharray="7 5"/>')
    # now divider + anchor dot
    parts.append(f'<line x1="{X(anchor_x):.1f}" y1="{padT}" x2="{X(anchor_x):.1f}" y2="{padT+plotH}" stroke="rgba(110,140,255,.28)" stroke-dasharray="3 4"/>')
    parts.append(f'<circle cx="{X(anchor_x):.1f}" cy="{Y(anchor_total):.1f}" r="4" fill="#8fb4ff"/>')
    parts.append(f'<circle cx="{X(xmax):.1f}" cy="{Y(med[-1]):.1f}" r="4.5" fill="#ffd98a"/>')
    parts.append(f'<text x="{X(anchor_x):.1f}" y="{padT-5:.1f}" text-anchor="middle" font-size="9.5" font-weight="700" fill="#6eb192">now</text>')
    # x labels
    if hist_dates and fut_dates:
        import datetime as _dt
        def lab(iso):
            try: return _dt.date.fromisoformat(iso).strftime("%-m/%-d")
            except Exception: return ""
        hd = hist_dates[-hist_tail:] if hist_tail else hist_dates
        marks = [(0, hd[0])]
        marks.append((anchor_x, hd[-1]))
        marks.append((xmax, fut_dates[fut_len-1]))
        if fut_len > 10:
            marks.insert(2, (anchor_x + fut_len//2, fut_dates[fut_len//2 - 1]))
        for xx, iso in marks:
            parts.append(f'<text x="{X(xx):.1f}" y="{height-padB+16}" text-anchor="middle" font-size="9.5" fill="#6eb192">{lab(iso)}</text>')
    return (f'<svg viewBox="0 0 {W} {height}" preserveAspectRatio="xMidYMid meet" '
            f"style=\"width:100%;height:auto;display:block;font-family:'Figtree',sans-serif\">{''.join(parts)}</svg>")


# ---------------------------------------------------------------------------
#  5 · SCOPE FILTER
#  Deliberately applied to the CLIP-LEVEL sections only (Clips, Segments).
#  The Channel projection and the backtest run off channel-wide daily totals,
#  which cannot be sliced by experiment week without becoming meaningless — so
#  the filter says so on the page rather than pretending to affect them.
# ---------------------------------------------------------------------------
_FC_SCOPES = [
    ("all", "All weeks", "every clip in the tracker"),
    ("official", "Official only", "excludes the pre-project baseline week"),
    ("recent", "Last 4 weeks", "the most recent four experiment weeks"),
]


def _apply_scope(df, scope: str):
    """Returns (filtered_df, human_label). Unknown scope falls back to all."""
    if df is None or scope == "all" or scope not in {s for s, *_ in _FC_SCOPES}:
        return df, "all weeks"
    if scope == "official" and "project_phase" in df:
        out = df[df["project_phase"].astype(str).str.lower() != "baseline"]
        return (out, "official weeks only") if len(out) > 40 else (df, "all weeks")
    if scope == "recent" and "project_week" in df:
        def _wk_num(s):
            try:
                return int(str(s).strip().lower().replace("week", "").strip())
            except Exception:
                return -1
        nums = sorted({_wk_num(w) for w in df["project_week"].dropna()} - {-1})
        keep = set(nums[-4:])
        out = df[df["project_week"].map(_wk_num).isin(keep)]
        return (out, f"weeks {min(keep)}–{max(keep)}") if len(out) > 40 else (df, "all weeks")
    return df, "all weeks"


def _fc_scope_nav(scope: str) -> str:
    """Server-rendered links, not JS — the filter changes what the models are
    fitted on, so it has to round-trip to the server."""
    btns = "".join(
        f'<a class="ftg{" on" if key == scope else ""}" href="/forecast?scope={key}#clips" '
        f'title="{html.escape(desc)}">{html.escape(label)}</a>'
        for key, label, desc in _FC_SCOPES)
    return f'<div class="fc-toggle scopetabs">{btns}</div>'


def _fc_live_row(fc: dict) -> str:
    """Today's running total, shown next to the model's anchor.

    Without this the tab looks stale: the model anchors on the last *complete*
    day, so its headline total sits below the live figure the Overview shows.
    They are both correct and measure different things — this row says so.
    """
    live = fc.get("live")
    if not live:
        return ""
    ldate, ltotal = live
    anchor = float(fc.get("anchor_total") or 0)
    gained = float(ltotal) - anchor
    if abs(gained) < 1:
        return ""
    try:
        when = ldate.strftime("%b %-d")
    except Exception:
        when = str(ldate)
    return ('<div class="frow"><div class="fl">Today so far <span class="fu">(not yet '
            'in the model)</span></div>'
            f'<div class="fv" style="color:var(--good)">{int(round(float(ltotal))):,}</div>'
            f'<div class="fs">+{int(round(gained)):,} since {when} · the projection starts from '
            'the last complete day, so a half-finished day never drags the trend down</div></div>')


def _fc_fail(name: str, exc: Exception) -> str:
    """A model that blows up degrades to a visible, honest panel rather than
    taking the whole tab down with it."""
    return ('<div class="panel rv"><h3>' + html.escape(name) + ' section unavailable</h3>'
            '<p class="fmethod">This section could not be computed from the current data.</p>'
            '<p class="fmethod dim">' + html.escape(f"{type(exc).__name__}: {exc}"[:220]) + '</p></div>')


def _fc_section(key: str, inner: str, on: bool = False) -> str:
    """One swap-in section of the Forecast tab. Only one is visible at a time —
    that is the whole point of the sub-nav: this tab must never become an
    endless scroll of panels."""
    return (f'<section class="fcsec" id="fcs-{key}" data-sec="{key}"'
            f'{"" if on else " hidden"}>{inner}</section>')


def _fc_clips_section(df) -> str:
    """CLIPS · the early-signal predictor + the maturity curve that licenses it."""
    es = _early_signal_model(df)
    if not es.get("ok"):
        return ('<div class="panel rv"><h3>Not enough finished clips yet</h3>'
                '<p class="fmethod">The early-signal model needs a few dozen clips that have '
                'run their course before it can say anything useful about a fresh one.</p></div>')
    fits, live, bench = es["fits"], es["live"], es["bench"]
    best_h = max(fits, key=lambda h: fits[h]["r2"])

    def fit_row(h):
        f = fits.get(h)
        if not f:
            return ""
        strength = ("strong" if f["r2"] >= .85 else "moderate" if f["r2"] >= .6 else "weak")
        col = ("var(--good)" if f["r2"] >= .85 else "var(--warn)" if f["r2"] >= .6 else "var(--err)")
        return (f'<div class="frow"><div class="fl">Views at {h}h</div>'
                f'<div class="fv" style="color:{col}">{f["r2"]*100:.0f}% <span class="fu">of the '
                f'variation explained</span></div>'
                f'<div class="fs">{strength} signal · fitted on {f["n"]} finished clips</div></div>')

    # the live board — clips still in flight, where a prediction can change a decision
    if live:
        head = ('<tr><th>Clip</th><th>Age</th><th>Views so far</th>'
                '<th>Projected final</th><th>Range (80%)</th><th>Read</th></tr>')
        body_rows = []
        for c in live[:14]:
            r = c["ratio"]
            if r >= 1.35:
                tag, tc = "tracking hot", "var(--good)"
            elif r >= .75:
                tag, tc = "on pace", "var(--soft)"
            elif r >= .4:
                tag, tc = "soft", "var(--warn)"
            else:
                tag, tc = "cold", "var(--err)"
            age = (f'{c["age_h"]:.0f}h' if c["age_h"] >= 1 else "<1h")
            body_rows.append(
                f'<tr><td class="clip">{html.escape(c["clip"])}</td>'
                f'<td>{age}</td>'
                f'<td>{int(round(c["observed"])):,} <span class="fu">@{c["checkpoint"]}h</span></td>'
                f'<td><b style="color:var(--lamp)">{int(round(c["p50"])):,}</b></td>'
                f'<td class="fu">{int(round(c["p10"])):,} – {int(round(c["p90"])):,}</td>'
                f'<td style="color:{tc};font-weight:800">{tag}</td></tr>')
        board = (f'<div style="overflow:auto"><table><thead>{head}</thead>'
                 f'<tbody>{"".join(body_rows)}</tbody></table></div>'
                 f'<div class="fc-note flow" style="margin-top:12px">'
                 f'{len(live)} clip{"s" if len(live) != 1 else ""} still inside their first '
                 f'{MATURE_H}h · a typical finished clip lands at <b>{int(round(bench)):,}</b> views, '
                 f'which is what &ldquo;on pace&rdquo; is measured against</div>')
    else:
        board = ('<p class="fmethod">Nothing published in the last '
                 f'{MATURE_H} hours, so there is no clip in flight to call yet. '
                 'This board fills up as soon as something goes out.</p>')

    left = ('<div class="panel rv"><h3>Clips in flight <small>· is this one tracking hot or cold?</small></h3>'
            + board + '</div>')

    curve = es["curve"]
    first24 = next((c for c in curve if c["h"] == 24), None)
    right = (
        '<div class="panel rv"><h3>How fast a clip finishes</h3>'
        + maturity_curve_svg(curve)
        + '<p class="fmethod">Share of a clip\'s <b>final</b> view count that has already arrived, '
        'by age. The band is the middle half of clips.</p>'
        + (f'<p class="fmethod">By 24 hours the median clip has <b>{first24["med"]*100:.0f}%</b> '
           'of the views it will ever get. These Shorts are essentially finished within a day — '
           'which is why the board on the left calls a 30-day number off a 6-hour reading, and why '
           'there is no point waiting a week to judge one.</p>' if first24 else '')
        + '<h3 style="margin-top:20px">How I got here</h3>'
        '<p class="fmethod">I line up every finished clip\'s early view count against the total it '
        'ended on, and fit a straight line through both on a log scale. Then I read a fresh clip\'s '
        'early number off that line, and use the model\'s own past misses to draw the range around it.</p>'
        + "".join(fit_row(h) for h in (1, 6, 24))
        + f'<p class="fmethod dim">The {best_h}-hour reading is the most reliable one. An hour in, the '
        'signal is much weaker — the ranges the board shows for very young clips are wide on purpose, '
        'and a wide range is the honest answer, not a broken one.</p>'
        '</div>')
    return '<div class="row r-2">' + left + right + '</div>'


def _fc_segments_section(df) -> str:
    """SEGMENTS · which variant actually wins, with the uncertainty shown."""
    segs = [("posting_hour", "Posting hour"),
            ("caption_style", "Caption style"),
            ("posting_time_group", "Time of day"),
            ("day_of_week", "Day of week"),
            ("_len_bucket", "Clip length")]
    built = []
    for col, label in segs:
        t = _segment_table(df, col)
        if t.get("ok"):
            built.append((col, label, t))
    if not built:
        return ('<div class="panel rv"><h3>Not enough finished clips to compare</h3>'
                '<p class="fmethod">Segment comparison needs clips that have run their course.</p></div>')

    tabs = "".join(
        f'<button class="ftg{" on" if i == 0 else ""}" data-seg="{col}" type="button">{label}</button>'
        for i, (col, label, _t) in enumerate(built))
    charts = "".join(
        f'<div class="segpane" data-seg="{col}"{"" if i == 0 else " hidden"}>'
        f'{segment_bars_svg(t["rows"])}</div>'
        for i, (col, label, t) in enumerate(built))
    notes = []
    for i, (col, label, t) in enumerate(built):
        b, w = t.get("best"), t.get("worst")
        if b and w and b["key"] != w["key"]:
            if t["separated"]:
                verdict = (f'<b style="color:var(--good)">Real difference.</b> <b>{html.escape(b["key"])}</b> '
                           f'({b["lift"]:+.0f}%, n={b["n"]}) sits entirely above <b>{html.escape(w["key"])}</b> '
                           f'({w["lift"]:+.0f}%, n={w["n"]}) — the intervals do not touch, so this is not noise.')
            else:
                verdict = (f'<b style="color:var(--warn)">Not settled.</b> <b>{html.escape(b["key"])}</b> leads at '
                           f'{b["lift"]:+.0f}% (n={b["n"]}) but its interval overlaps '
                           f'<b>{html.escape(w["key"])}</b> at {w["lift"]:+.0f}% — on this much data '
                           'that gap could still be chance. Keep running it.')
        else:
            verdict = 'Not enough usable groups in this split to call a winner.'
        thin = [r for r in t["rows"] if r["thin"]]
        thin_note = (f' <span class="fu">{len(thin)} group'
                     f'{"s" if len(thin) != 1 else ""} greyed out for having fewer than '
                     f'{MIN_SEG} clips.</span>' if thin else "")
        notes.append(f'<div class="segnote" data-seg="{col}"{"" if i == 0 else " hidden"}>'
                     f'<p class="fmethod">{verdict}{thin_note}</p></div>')

    const = _constant_cols(df) if df is not None else []
    const_html = ""
    if const:
        const_html = (
            '<h3 style="margin-top:20px">Columns with nothing to say</h3>'
            '<p class="fmethod">These are in the schema but hold a single value across every clip, '
            'so there is no comparison to draw. Charting them would look informative and mean nothing:</p>'
            '<p class="fmethod dim">'
            + " · ".join(f'<b>{html.escape(l)}</b> — all “{html.escape(v)}”' for l, v in const)
            + '</p>')

    left = ('<div class="panel rv">'
            '<div class="fc-head"><div><h3>Which variant actually wins</h3>'
            '<div class="psubf">lift vs the same week\'s average · 95% interval</div></div></div>'
            f'<div class="fc-toggle segtabs" role="tablist">{tabs}</div>'
            f'<div class="mt">{charts}</div>'
            '<div class="fc-legend"><span><i class="sw good"></i>above the week average</span>'
            '<span><i class="sw bad"></i>below</span>'
            '<span><i class="sw thin"></i>too few clips to read</span></div>'
            '</div>')
    right = ('<div class="panel rv"><h3>What this says</h3>'
             + "".join(notes)
             + '<h3 style="margin-top:20px">How I got here</h3>'
             '<p class="fmethod">Weeks differ enormously — an early week averaged several times what a '
             'later one did — so comparing raw averages across a variant mostly measures <i>when</i> the '
             'clips went out. Instead each clip is scored against <b>its own week\'s average</b>, and I '
             'report the average of those scores as a percentage lift.</p>'
             '<p class="fmethod">The bar is the estimate; the whisker is the 95% interval. '
             '<b>If two whiskers overlap, the difference is not established yet</b> — that is the whole '
             'reason the whiskers are drawn at all.</p>'
             f'<p class="fmethod dim">Only clips at least {MATURE_H}h old are included, so a batch '
             f'published this morning can\'t drag a group down for not having had time to run. '
             f'Groups under {MIN_SEG} clips are greyed out rather than ranked.</p>'
             + const_html
             + '</div>')
    return '<div class="row r-2">' + left + right + '</div>'


def _fc_accuracy_section(df) -> str:
    """ACCURACY · backtest of the channel model + the cadence scenario."""
    bt = _backtest()
    cad = _cadence_scenario(df)
    if bt.get("ok"):
        vcol = {"good": "var(--good)", "warn": "var(--warn)", "err": "var(--err)"}[bt["vclass"]]
        left = ('<div class="panel rv">'
                '<div class="fc-head"><div><h3>Did the forecast actually work?</h3>'
                f'<div class="psubf">{bt["n"]} rolling {bt["horizon"]}-day tests on held-out history</div></div>'
                f'<div class="fverdict" style="color:{vcol};border-color:{vcol}">{bt["verdict"]}</div></div>'
                + backtest_svg(bt["checks"])
                + '<div class="fc-legend"><span><i class="sw fan"></i>predicted 80% band</span>'
                '<span><i class="sw med"></i>predicted median</span>'
                '<span><i class="sw good"></i>actual, inside band</span>'
                '<span><i class="sw bad"></i>actual, outside</span></div>'
                '</div>')
        right_bt = (
            '<h3>What the score means</h3>'
            + f'<div class="frow"><div class="fl">Reality landed inside the 80% band</div>'
              f'<div class="fv" style="color:{vcol}">{bt["coverage"]:.0f}% of the time</div>'
              f'<div class="fs">an honest model should score close to 80%</div></div>'
            + f'<div class="frow"><div class="fl">Typical miss on the median</div>'
              f'<div class="fv">{bt["mape"]:.1f}%</div>'
              f'<div class="fs">average absolute error {bt["horizon"]} days out</div></div>'
            + (f'<div class="frow"><div class="fl">Band width needed to actually hit 80%</div>'
               f'<div class="fv" style="color:{vcol}">about {bt["widen"]:.1f}× wider</div>'
               f'<div class="fs">measured from the real misses — a usable correction factor</div></div>'
               if bt.get("widen", 1) > 1.15 else "")
            + f'<p class="fmethod">{bt["vnote"]}</p>'
            + (f'<p class="fmethod">Practical version: when the Channel view quotes a range, '
               f'stretch it roughly <b>{bt["widen"]:.0f}×</b> around the median before you rely on it. '
               'The median itself is fine — the typical miss on it is only '
               f'<b>{bt["mape"]:.1f}%</b>. It is the confidence, not the estimate, that is wrong.'
               '</p>' if bt.get("widen", 1) > 1.15 else "")
            + '<h3 style="margin-top:20px">How I got here</h3>'
            '<p class="fmethod">I pretend it is a couple of weeks ago, hide everything after that date, '
            'and let <b>the same model</b> forecast the following week. Then I check the number it '
            'didn\'t get to see. Repeating that from several starting points stops one lucky week '
            'from flattering the score.</p>'
            '<p class="fmethod dim">This is a small number of tests on one channel\'s history, so read '
            'the coverage figure as a rough grade, not a precise one. It is reported exactly as '
            'measured — including when it is unflattering.</p>')
    else:
        left = ('<div class="panel rv"><h3>Not enough history to backtest</h3>'
                '<p class="fmethod">Scoring the model against held-out history needs a few more weeks '
                'of daily snapshots. Until then, treat the bands on the Channel view as untested.</p></div>')
        right_bt = ('<h3>Backtest pending</h3><p class="fmethod">Come back once there are a few more '
                    'weeks of snapshots and this panel will grade the model honestly.</p>')

    if cad.get("ok"):
        cur = next((r for r in cad["rows"] if r["tag"] == "current"), None)
        up = [r for r in cad["rows"] if r["mult"] > 1.05]
        delta = ""
        if cur and up:
            u = up[0]
            delta = (f'<p class="fmethod">Going from <b>{cur["clips"]}</b> to <b>{u["clips"]}</b> clips a '
                     f'week projects to roughly <b>+{_fmt_k(u["add"] - cur["add"])}</b> extra views over '
                     f'{cad["horizon"]} days — though the ranges overlap heavily, so treat it as a '
                     'direction, not a promise.')
        cad_panel = ('<div class="panel rv"><h3>What more posting buys '
                     '<small>· 30-day projection by cadence</small></h3>'
                     + cadence_svg(cad["rows"])
                     + delta
                     + '<h3 style="margin-top:18px">How I got here</h3>'
                     '<p class="fmethod">The model\'s recent daily gain reflects the cadence actually being '
                     f'run (about <b>{cad["base_week"]}</b> clips a week). I scale that expected daily gain '
                     'in proportion to the number of clips and re-run the same simulation.</p>'
                     '<p class="fmethod dim">This assumes views scale linearly with output — it ignores '
                     'audience saturation and any drop in quality from making more. It is the crudest model '
                     'on this page and the bars are wide for a reason.</p>'
                     '</div>')
    else:
        cad_panel = ('<div class="panel rv"><h3>Cadence scenario unavailable</h3>'
                     '<p class="fmethod">Needs a longer run of daily snapshots.</p></div>')

    right = '<div class="panel rv">' + right_bt + '</div>'
    return ('<div class="row r-2">' + left + right + '</div>'
            + '<div class="row r-2 mt">' + cad_panel
            + '<div class="panel rv"><h3>Reading this page honestly</h3>'
            '<p class="fmethod">Roughly 91 clips a week is a <b>small sample</b>. Everything here is '
            'deliberately simple and explainable rather than clever, because a confident-looking wrong '
            'number is worse than a vague right one.</p>'
            '<p class="fmethod">Three rules the whole tab follows:</p>'
            f'<p class="fmethod">· every segment shows its <b>n</b>, and anything under {MIN_SEG} clips is '
            'greyed out instead of being crowned a winner<br>'
            '· nothing is shown as a bare point estimate — if there is a number, there is a range<br>'
            '· the backtest score is printed as measured, including when it makes the model look bad</p>'
            '<p class="fmethod dim">None of these models know anything outside this channel\'s own history. '
            'A clip going viral, a posting break, or an algorithm change can put reality outside every band '
            'on this page at once.</p>'
            '<p class="fmethod dim">The <b>Clip data</b> filter on the Clips and Segments views does not '
            'apply here. This section and the Channel projection run off channel-wide daily view totals, '
            'which can\'t be sliced by experiment week without becoming meaningless.</p>'
            '</div></div>')


def render_forecast_l(scope: str = "all") -> str:
    """Live view-forecast tab — recomputed from the stats history on every load.

    v2 structure: a segmented sub-nav swaps between four sections, each roughly
    two panels wide, keeping the existing chart + plain-English-notes pairing as
    the template. Everything is server-rendered SVG; the client-side JS does
    nothing but switch views.
    """
    if not _FORECAST_OK:
        body = ('<div class="panel rv" style="margin-top:18px"><h3>Forecast unavailable</h3>'
                '<div class="sub">The forecast needs numpy + pandas, which aren\'t installed in this environment.</div></div>')
        return render_page_l("forecast", "The projection", "Forecast",
                             "Where the numbers are heading.", body)
    fc = _forecast_compute()
    if not fc.get("ok"):
        body = ('<div class="panel rv" style="margin-top:18px"><h3>Not enough history yet</h3>'
                '<div class="sub">A few more days of stats snapshots and the projection will light up here.</div></div>')
        return render_page_l("forecast", "The projection", "Forecast",
                             "Where the numbers are heading.", body)

    wk, mo = fc["week"], fc["month"]
    week_svg = forecast_chart_svg(fc["hist_totals"], fc["med"], fc["lo"], fc["hi"], fc["samples"],
                                  hist_tail=14, fut_len=7, anchor_total=fc["anchor_total"],
                                  hist_dates=fc["hist_dates"], fut_dates=fc["fut_dates"])
    month_svg = forecast_chart_svg(fc["hist_totals"], fc["med"], fc["lo"], fc["hi"], fc["samples"],
                                   hist_tail=30, fut_len=30, anchor_total=fc["anchor_total"],
                                   hist_dates=fc["hist_dates"], fut_dates=fc["fut_dates"])
    mom = fc["momentum"]
    mom_word = "accelerating" if mom > 6 else ("cooling off" if mom < -6 else "holding steady")
    mom_col = "var(--good)" if mom >= 0 else "var(--warn)"
    trend_word = ("still climbing but easing" if fc["trend_slope"] < -20
                  else ("picking up speed" if fc["trend_slope"] > 20 else "roughly linear"))

    legend = ('<div class="fc-legend">'
              '<span><i class="sw hist"></i>Recorded views</span>'
              '<span><i class="sw med"></i>Projected (median)</span>'
              '<span><i class="sw fan"></i>80% range</span></div>')

    chart_panel = (
        '<div class="panel rv">'
        '<div class="fc-head"><div><h3>Projected total channel views</h3>'
        '<div class="psubf">where the last ' + str(fc["history_days"]) + ' days point next</div></div>'
        '<div class="fc-toggle" role="tablist">'
        '<button class="ftg on" id="ftgWeek" type="button">Next 7 days</button>'
        '<button class="ftg" id="ftgMonth" type="button">Next 30 days</button>'
        '</div></div>'
        f'<div id="fcWeek">{week_svg}</div>'
        f'<div id="fcMonth" style="display:none">{month_svg}</div>'
        + legend +
        '<div class="fc-note"><span class="live"></span>Recomputed live from <b>youtube_stats_history.csv</b> · '
        + fc["stamp"] + ' · ' + f'{fc["n_sims"]:,}' + ' Monte-Carlo runs</div>'
        '</div>'
    )

    def srow(label, value, sub=""):
        subhtml = f'<div class="fs">{sub}</div>' if sub else ""
        return (f'<div class="frow"><div class="fl">{label}</div>'
                f'<div class="fv">{value}</div>{subhtml}</div>')

    notes_panel = (
        '<div class="panel rv">'
        '<h3>What the model sees</h3>'
        + srow("Views recorded so far", f'{int(fc["anchor_total"]):,}', f'as of {datetime.fromisoformat(fc["anchor_date"].isoformat()).strftime("%b %-d") if hasattr(fc["anchor_date"],"isoformat") else fc["anchor_date"]}')
        + _fc_live_row(fc)
        + srow("Recent pace", f'~{int(round(fc["avg7"])):,} views / day', 'trailing 7-day average')
        + srow("Momentum", f'<span style="color:{mom_col}">{mom:+.0f}%</span> · {mom_word}', 'last 7 days vs the 7 before')
        + srow("Strongest / quietest day", f'{fc["best_wd"]} · {fc["worst_wd"]}', f'{fc["best_wd_fac"]:.2f}× vs {fc["worst_wd_fac"]:.2f}× a typical day')
        + '<h3 style="margin-top:20px">How I got here</h3>'
        '<p class="fmethod">I take every stats snapshot in the history file, roll it up to one '
        'total-views figure per day, and model the <b>daily gains</b>. A damped linear trend on the '
        'last 21 days sets the pace (right now ' + trend_word + '), nudged by a day-of-week pattern '
        'so weekends and weekdays differ. Then a bootstrap Monte-Carlo resamples the model\'s own '
        'recent misses to fan out ' + f'{fc["n_sims"]:,}' + ' possible futures — the dashed line is the '
        'median of those, the shaded band is the middle 80%.</p>'
        '<p class="fmethod dim">It only knows this channel\'s past cadence — a clip going viral, a posting '
        'break, or an algorithm shift can push reality outside the band. Treat it as a compass, not a promise. '
        'The fan is re-simulated on every reload, so it shimmers a little each visit.</p>'
        '</div>'
    )

    chips = (
        '<div class="row r-4 mt">'
        f'<div class="chip rv"><div class="l">Views today</div><div class="v">{int(fc["anchor_total"]):,}</div></div>'
        f'<div class="chip rv"><div class="l">Projected · 7 days</div><div class="v" style="color:var(--lamp)">+{int(round(wk["add"])):,}</div><div class="sub" style="margin-top:4px">range +{int(round(wk["add_lo"])):,} to +{int(round(wk["add_hi"])):,}</div></div>'
        f'<div class="chip rv"><div class="l">Projected · 30 days</div><div class="v" style="color:var(--lamp)">+{int(round(mo["add"])):,}</div><div class="sub" style="margin-top:4px">→ ~{int(round(mo["end"])):,} total</div></div>'
        f'<div class="chip rv"><div class="l">Momentum</div><div class="v" style="color:{mom_col}">{mom:+.0f}%</div><div class="sub" style="margin-top:4px">7-day vs prior 7</div></div>'
        '</div>'
    )

    # ---- the four sections -------------------------------------------------
    df = None
    try:
        df = _clip_frame()
    except Exception:
        df = None

    fdf, scope_label = _apply_scope(df, scope)
    n_scope = int(len(fdf)) if fdf is not None else 0
    scope_bar = ""
    if df is not None:
        scope_bar = ('<div class="scopebar">'
                     '<span class="scopelab">Clip data</span>'
                     + _fc_scope_nav(scope)
                     + f'<span class="fu">{scope_label} · {n_scope:,} clips</span>'
                     '</div>')

    channel_inner = ('<div class="row r-2">' + chart_panel + notes_panel + '</div>' + chips)
    try:
        clips_inner = scope_bar + _fc_clips_section(fdf)
    except Exception as exc:  # a broken model must never take the tab down
        clips_inner = _fc_fail("Clips", exc)
    try:
        segs_inner = scope_bar + _fc_segments_section(fdf)
    except Exception as exc:
        segs_inner = _fc_fail("Segments", exc)
    try:
        acc_inner = _fc_accuracy_section(df)
    except Exception as exc:
        acc_inner = _fc_fail("Accuracy", exc)

    subnav = (
        '<div class="fc-subnav" role="tablist">'
        '<button class="fsec on" data-sec="channel" type="button">Channel</button>'
        '<button class="fsec" data-sec="clips" type="button">Clips</button>'
        '<button class="fsec" data-sec="segments" type="button">Segments</button>'
        '<button class="fsec" data-sec="accuracy" type="button">Accuracy</button>'
        '</div>')

    sections = (_fc_section("channel", channel_inner, on=True)
                + _fc_section("clips", clips_inner)
                + _fc_section("segments", segs_inner)
                + _fc_section("accuracy", acc_inner))

    toggle_js = (
        '<script>(function(){'
        # week / 30-day toggle on the Channel chart
        'var w=document.getElementById("fcWeek"),m=document.getElementById("fcMonth"),'
        'bw=document.getElementById("ftgWeek"),bm=document.getElementById("ftgMonth");'
        'if(w&&m&&bw&&bm){function set(week){w.style.display=week?"":"none";m.style.display=week?"none":"";'
        'bw.classList.toggle("on",week);bm.classList.toggle("on",!week);}'
        'bw.addEventListener("click",function(){set(true);});'
        'bm.addEventListener("click",function(){set(false);});}'
        # sub-nav: swap whole sections, remember the choice for this visit only
        'var navs=document.querySelectorAll(".fc-subnav .fsec"),secs=document.querySelectorAll(".fcsec");'
        'function show(k){navs.forEach(function(b){b.classList.toggle("on",b.dataset.sec===k);});'
        'secs.forEach(function(s){s.hidden=(s.dataset.sec!==k);});'
        'try{sessionStorage.setItem("fcsec",k);}catch(e){}'
        'if(window.__fcReveal)window.__fcReveal();}'
        'navs.forEach(function(b){b.addEventListener("click",function(){show(b.dataset.sec);});});'
        'try{var k=sessionStorage.getItem("fcsec");if(k)show(k);}catch(e){}'
        # segment sub-tabs inside the Segments section
        'var st=document.querySelectorAll(".segtabs .ftg");'
        'st.forEach(function(b){b.addEventListener("click",function(){'
        'st.forEach(function(o){o.classList.toggle("on",o===b);});'
        'document.querySelectorAll(".segpane").forEach(function(p){p.hidden=(p.dataset.seg!==b.dataset.seg);});'
        'document.querySelectorAll(".segnote").forEach(function(p){p.hidden=(p.dataset.seg!==b.dataset.seg);});'
        '});});'
        # sections start hidden, so the shared IntersectionObserver never fires
        # on them — reveal anything visible in a freshly-shown section by hand
        'window.__fcReveal=function(){document.querySelectorAll(".fcsec:not([hidden]) .rv")'
        '.forEach(function(e){e.classList.add("in");});};window.__fcReveal();'
        '})();</script>'
    )

    head_extra = (
        '<style>'
        '.fc-head{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;flex-wrap:wrap;margin-bottom:6px}'
        '.psubf{color:var(--faint);font-size:12.5px;font-weight:600;margin-top:2px}'
        # ---- section sub-nav: the layout discipline for this tab ----
        '.fc-subnav{display:inline-flex;gap:3px;margin:18px 0 16px;padding:4px;border-radius:999px;'
        'background:rgba(8,15,40,.42);border:1px solid var(--line);'
        'backdrop-filter:blur(18px) saturate(150%);-webkit-backdrop-filter:blur(18px) saturate(150%)}'
        '.fsec{border:none;background:none;color:var(--soft);font:800 13px var(--font);'
        'padding:8px 18px;border-radius:999px;cursor:pointer;transition:.18s;white-space:nowrap}'
        '.fsec:hover{color:var(--fern)}'
        '.fsec.on{background:linear-gradient(150deg,#5c9d84,#3c755f);color:#f4f7ff;'
        'box-shadow:0 10px 22px -12px rgba(0,0,0,.7)}'
        '.fc-toggle{display:inline-flex;flex-wrap:wrap;background:var(--well);border:1px solid var(--line);border-radius:999px;padding:4px}'
        '.ftg{border:none;background:none;color:var(--soft);font:700 12.5px var(--font);padding:7px 15px;border-radius:999px;cursor:pointer;transition:.18s}'
        '.ftg.on{background:linear-gradient(150deg,var(--lamp),var(--amber));color:#1d170a}'
        '.segtabs{margin-top:12px}'
        # scope filter bar — sits above the Clips / Segments sections only
        '.scopebar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px}'
        '.scopelab{font-size:11px;font-weight:800;letter-spacing:.12em;text-transform:uppercase;color:var(--sage)}'
        '.scopetabs a{border:none;color:var(--soft);font:700 12.5px var(--font);padding:7px 15px;'
        'border-radius:999px;cursor:pointer;transition:.18s;text-decoration:none;display:inline-block}'
        '.scopetabs a:hover{color:var(--fern)}'
        '.scopetabs a.on{background:linear-gradient(150deg,var(--lamp),var(--amber));color:#1d170a}'
        '.fc-legend{display:flex;gap:20px;flex-wrap:wrap;margin-top:12px;color:var(--soft);font-size:12px;font-weight:700}'
        '.fc-legend span{display:flex;align-items:center;gap:7px}'
        '.fc-legend .sw{width:16px;height:4px;border-radius:2px;display:inline-block}'
        '.fc-legend .sw.hist{background:#8fb4ff}.fc-legend .sw.med{background:#ffd98a}'
        '.fc-legend .sw.fan{background:rgba(255,194,75,.4)}'
        '.fc-legend .sw.good{background:#37e28b}.fc-legend .sw.bad{background:#ff5c9d}'
        '.fc-legend .sw.thin{background:#7f92bd;opacity:.45}'
        '.fc-note{display:flex;align-items:center;gap:9px;margin-top:14px;color:var(--faint);font-size:12px;font-weight:600}'
        '.fc-note .live{width:8px;height:8px;border-radius:50%;background:var(--good);animation:pulse 2.4s infinite;flex:none}'
        '.fc-note b{color:var(--soft);font-weight:700}'
        # a note that is a SENTENCE, not a status row — must not be a flex
        # container or inline <b> gets promoted to a flex item and breaks out
        '.fc-note.flow{display:block;line-height:1.6}'
        '.frow{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 12px;padding:11px 0;border-bottom:1px solid var(--line)}'
        '.frow .fl{flex:1;min-width:130px;color:var(--soft);font-size:13px;font-weight:600}'
        '.frow .fv{font-family:var(--disp);font-weight:700;font-size:15.5px;color:var(--ink);font-variant-numeric:tabular-nums}'
        '.frow .fs{flex-basis:100%;color:var(--faint);font-size:11.5px}'
        '.fu{color:var(--faint);font-weight:600;font-size:11.5px}'
        '.fverdict{font:800 11.5px var(--font);letter-spacing:.05em;text-transform:uppercase;'
        'border:1px solid;border-radius:999px;padding:6px 14px;white-space:nowrap}'
        '.fmethod{color:var(--soft);font-size:13.5px;line-height:1.62;margin-top:6px}'
        '.fmethod b{color:var(--ink)}.fmethod.dim{color:var(--faint);margin-top:10px;font-size:12.5px}'
        # the clips board is a dense table — give it the legibility floor
        '.fcsec .panel:has(table){background:var(--card-solid)}'
        '@media(max-width:640px){.fc-subnav{width:100%;overflow-x:auto;justify-content:flex-start}}'
        '</style>'
    )

    body = subnav + sections + toggle_js
    return render_page_l("forecast", "The projection", "Forecast",
                         "Where this channel's views are most likely heading — recomputed live.",
                         body, head_extra=head_extra)


# ============================================================================
#  INSTALL — the Midnight Lofi renderers become the app's renderers.
#  This is the single switch for the whole theme: comment this block out and
#  dashboard.py serves the previous look again, with no other change needed.
# ============================================================================
render_dashboard = render_landing_l
render_overview = render_overview_l
render_stats_page = render_stats_l
render_tiktok_candidates_page = render_tiktok_candidates_l
render_tiktok_stats_page = render_tiktok_stats_l
render_tracker_page = render_tracker_l
render_data_science_page = render_data_science_l
render_project_tracker_section = render_project_tracker_section_l


# ============================================================================
#  ENTRYPOINT — must be last. Everything above has to exist before the server
#  accepts a request, or routes like /forecast resolve to a NameError.
# ============================================================================
if __name__ == "__main__":
    run_server()
