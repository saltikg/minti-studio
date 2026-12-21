from __future__ import annotations
from app.video_shorts.services import tenant_media
from app.video_shorts.services import render_timing
from app.video_shorts.services import render_jobs

import errno
import json
import os
import re
import signal
import socket
import time
import tempfile
import shutil
import secrets
import subprocess
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import logging, urllib.request
logger = logging.getLogger(__name__)


from flask import g

from app import create_app
from app.video_shorts.config import (
    DISCOVERY_IDLE_LOAD_1M_MAX,
    DISCOVERY_IDLE_LOG_INTERVAL_SECONDS,
    DISCOVERY_IDLE_MEM_AVAILABLE_MB_MIN,
    DISCOVERY_IDLE_WAIT_SECONDS,
    DISCOVERY_IDLE_WEB_WINDOW_SECONDS,
    DISCOVERY_IDLE_DISK_USAGE_PCT_MAX,
    DISCOVERY_TEMP_JANITOR_INTERVAL_SECONDS,
    DISCOVERY_TEMP_JANITOR_MAX_AGE_SECONDS,
    DEMO_PARTIAL_DOWNLOAD_ENABLED,
    DEMO_SOURCE_MAX_MINUTES,
    ORPHAN_PROCESS_JANITOR_INTERVAL_SECONDS,
    ORPHAN_PROCESS_JANITOR_MAX_AGE_SECONDS,
    DISCOVERY_NIGHT_END_HOUR_PT,
    DISCOVERY_NIGHT_START_HOUR_PT,
    DISK_GUARD_PCT,
    JOB_POLL_INTERVAL_SECONDS,
    MAX_GLOBAL_CONCURRENT_JOBS,
    STALE_JOB_TIMEOUT_SECONDS,
    WORKER_CONCURRENCY,
    WORKER_MODE,
    VIDEO_SHORTS_TMP_DIR,
)
from app.video_shorts.routes import generation
from app.video_shorts.routes import quick_short as quick_short_routes
from app.video_shorts.services.db import get_db_readonly
from app.video_shorts.services.media_utils import (
    _cleanup_resolved_source_video,
    _probe_video_stream_info,
    _resolve_source_video,
    evict_source_cache,
    normalize_s3_source_video_for_upload,
    purge_source_cache_for_video,
    resolve_s3_source_video_cached,
)
from app.video_shorts.services.export_resolution import resolve_export_resolution
from app.video_shorts.services.media_utils import MediaSubprocessStartError, MediaSubprocessTimeoutError
from app.video_shorts.services.media_duration import (
    get_or_backfill_media_duration_seconds,
    probe_exact_media_duration_seconds,
)
from app.video_shorts.services.quick_short_flow import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_INGESTING,
    STATUS_PUBLISHING,
    STATUS_RENDERING,
    STATUS_REVIEW,
    get_session,
    update_session,
)
from app.video_shorts.services.render_jobs import (
    JOB_TYPE_AUTO_SUGGEST_RENDER,
    JOB_TYPE_ADMIN_PROXY_TRANSCRIPT,
    JOB_TYPE_NICHE_CAPTION_ARCHIVE,
    JOB_TYPE_NICHE_SHORT_IDEAS,
    JOB_TYPE_NICHE_BUILD,
    JOB_TYPE_NICHE_JUDGE_TEST,
    JOB_TYPE_NICHE_AUDIT,
    JOB_TYPE_ENRICH_AUTOPILOT_DISCOVERY_EMAILS,
    JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
    JOB_TYPE_GENERATE_COVER,
    GUEST_JOB_ORIGIN,
    JOB_TYPE_INGEST_YOUTUBE,
    JOB_TYPE_INSTAGRAM_COMMENT_WEBHOOK,
    JOB_TYPE_NORMALIZE_UPLOAD,
    JOB_TYPE_PREVIEW_FRAME,
    JOB_TYPE_PREPARE_COVER_CANDIDATES,
    JOB_TYPE_PUBLISH_SHORT,
    JOB_TYPE_PURGE_VIDEO,
    mark_job_deferred,
    JOB_TYPE_RENDER_SHORT,
    JOB_TYPE_TRANSCRIBE_UPLOAD,
    JOB_TYPE_TRANSCRIPTION_LAB,
    claim_next_job,
    customer_media_gate_snapshot,
    count_processing_jobs,
    enqueue_preview_frame_job,
    finalize_job_success,
    get_job,
    mark_job_done,
    mark_job_failed,
    recover_processing_discovery_jobs_on_startup,
    requeue_dead_local_worker_jobs,
    requeue_job,
    requeue_timed_out_jobs,
    render_job_heartbeat,
    update_job_payload,
    update_job_result,
)
from app.video_shorts.services.youtube_quota import YoutubeQuotaCapExceeded, next_quota_resume_at
from app.video_shorts.services.free_tool_cache import load_text_cache, write_transcript_cache
from app.video_shorts.services.storage import put_file_for_owner
from app.video_shorts.services.autopilot_email_enrichment import enrich_autopilot_discovery_email_batch
from app.video_shorts.services.discovery_email_enrichment import enrich_discovery_email_batch
from app.video_shorts.services.discovery_automation import process_due_discovery_automation_cycle
from app.video_shorts.services.discovery_backlog_enrichment import process_due_backlog_enrichment
from app.video_shorts.services.discovery_promote_queue import process_next_discovery_promote_request
from app.video_shorts.services.discovery_frame_review import process_next_discovery_frame_review
from app.video_shorts.services.instagram_comment_webhook import process_instagram_comment_webhook_job
from app.video_shorts.services.lead_pipeline import record_lead_pipeline_event_for_scope
from app.video_shorts.services.discovery_health import (
    evaluate_discovery_health,
    reconcile_failed_discovery_downloads,
    send_discovery_alert_once,
)
from app.video_shorts.services.outreach_email_send import process_due_scheduled_outreach_email
from app.video_shorts.services.email_sequence import process_due_signup_nurture_email
from app.video_shorts.services.disk_guard import disk_guard_triggered
from app.video_shorts.services.storage import (
    build_storage_reference,
    get_media_storage,
    is_storage_reference,
    storage_reference_key,
)
from app.video_shorts.services.transcript_service import (
    _transcribe_with_whisper,  # compatibility hook for worker tests and diagnostics
    load_cached_english_track,
    transcribe_for_brand,
    translate_segments_to_english,
)
from app.video_shorts.services.brands import get_brand_language_settings
from app.video_shorts.services.usage_metering import add_transcription_minutes
from app.video_shorts.services.billing import process_autopilot_billing_deadlines
from app.video_shorts.services.scheduled_clip_customer_actions import process_due_batches as process_due_scheduled_clip_customer_actions
from app.video_shorts.services.usage_metering import (
    check_source_video_quota,
    is_transcription_quota_exempt_user,
)
from app.video_shorts.services.user_events import prepare_transcript_completed_transition, track_event
from app.video_shorts.services.youtube_oauth import has_refresh_token
from app.video_shorts.services import youtube_scheduling
from app.video_shorts.services.instagram_queue import enqueue_instagram_clip
from app.video_shorts.services.job_context import clean_job_context
from app.video_shorts.services.db import (
    _ensure_transcript_schema,
    _ensure_video_crop_schema,
    ensure_postgres_youtube_transcripts_id_default,
    get_db,
    get_db_readonly,
)
from src.trends.instagram_tokens import InstagramTokenStoreError, get_instagram_credentials

try:
    import yt_dlp
except ImportError:  # pragma: no cover
    yt_dlp = None


class PermanentRenderJobError(RuntimeError):
    pass


RENDER_MUTATION_LEASE_WAIT_SECONDS = 5.0
RENDER_MUTATION_LEASE_POLL_SECONDS = 0.1


def _acquire_render_mutation_guard(video_pk: int, plan_index: int):
    """Wait out the request lease that can briefly overlap a newly claimed job."""
    deadline = time.monotonic() + RENDER_MUTATION_LEASE_WAIT_SECONDS
    while True:
        try:
            return generation._guard_youtube_clip_mutation(
                video_pk,
                plan_index,
                state="rendering",
                raise_on_busy=True,
            )
        except youtube_scheduling.ClipMutationLeaseBusy as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # This remains retryable by the normal render-job retry path.
                raise RuntimeError(str(exc)) from exc
            time.sleep(min(RENDER_MUTATION_LEASE_POLL_SECONDS, remaining))


ACCESS_LOG_PATH = Path(os.getenv("GUNICORN_ACCESS_LOG_PATH", "/home/ubuntu/apps/minti_studio/logs/gunicorn-access.log"))
ACCESS_LOG_TIME_RE = re.compile(r"\[(?P<ts>[^\]]+)\]")
BOT_UA_RE = re.compile(r"(bot|crawl|spider|slurp|facebookexternalhit|preview|uptime|monitor|health)", re.I)
ACCESS_LOG_REQUEST_RE = re.compile(r'"(?:GET|POST|HEAD|OPTIONS)\s+(?P<target>\S+)')
_PT = ZoneInfo("America/Los_Angeles")
_last_idle_skip_log: Dict[str, float] = {}
_last_discovery_temp_janitor_run = 0.0
_last_orphan_process_janitor_run = 0.0

_MINTI_TMP_PATTERNS = (
    "vs_quick_*",
    "word_highlight_overlay_*",
    "track_*",
    "minti-*",
    "minti_*",
    "split-smoke-*",
    "split_smoke_*",
    "overlay-compare*",
    "overlay_compare*",
    "switch-frames*",
    "switch_frames*",
    "switch-encode*",
    "switch_encode*",
    "preview-candidate*",
    "preview_candidate*",
    "quality-test*",
    "quality_test*",
    "plan*_profile*",
    "hoca-encode*",
    "hoca_encode*",
)

_TEST_BROWSER_MARKERS = (
    "playwright",
    "chrome-headless-shell",
    "chromium --headless",
    "chromium-browser --headless",
    "google-chrome --headless",
    "test_design_preview_smoke.py",
    "test_share_yes_intent_browser_smoke.py",
)


def _proc_snapshot() -> Dict[int, Dict[str, Any]]:
    """Return the minimum /proc data needed by the orphan process janitor."""
    try:
        uptime_seconds = float(Path("/proc/uptime").read_text().split()[0])
        clock_ticks = float(os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, IndexError):
        logger.exception("Orphan process janitor could not read host uptime")
        return {}
    snapshot: Dict[int, Dict[str, Any]] = {}
    for proc_dir in Path("/proc").glob("[0-9]*"):
        try:
            pid = int(proc_dir.name)
            stat_text = (proc_dir / "stat").read_text()
            stat_tail = stat_text[stat_text.rfind(")") + 2 :].split()
            ppid = int(stat_tail[1])
            started_after_boot = float(stat_tail[19]) / clock_ticks
            cmdline = (proc_dir / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", "replace"
            ).strip()
            cgroup = (proc_dir / "cgroup").read_text(errors="replace")
        except (OSError, PermissionError, ValueError, IndexError):
            continue
        snapshot[pid] = {
            "pid": pid,
            "ppid": ppid,
            "age_seconds": max(0.0, uptime_seconds - started_after_boot),
            "cmdline": cmdline,
            "cgroup": cgroup,
        }
    return snapshot


def _active_processing_worker_pids() -> Optional[set[int]]:
    """Fail closed: None means ffmpeg cleanup must be skipped."""
    conn = get_db_readonly()
    try:
        rows = conn.execute(
            """
            SELECT worker_id
            FROM shorts_render_jobs
            WHERE status = 'processing' AND worker_id IS NOT NULL
            """
        ).fetchall()
    except Exception:
        logger.exception("Orphan process janitor could not read processing jobs")
        return None
    finally:
        conn.close()
    local_hostname = socket.gethostname()
    worker_pids: set[int] = set()
    for row in rows:
        worker_id = str(row[0] or "").strip()
        if ":" not in worker_id:
            continue
        worker_host, worker_pid = worker_id.rsplit(":", 1)
        if worker_host != local_hostname:
            continue
        try:
            worker_pids.add(int(worker_pid))
        except ValueError:
            continue
    return worker_pids


def _is_descendant_of(pid: int, ancestors: set[int], snapshot: Dict[int, Dict[str, Any]]) -> bool:
    seen: set[int] = set()
    current = pid
    while current > 1 and current not in seen:
        if current in ancestors:
            return True
        seen.add(current)
        current = int((snapshot.get(current) or {}).get("ppid") or 0)
    return False


def _is_stale_test_browser_process(process: Dict[str, Any]) -> bool:
    command = str(process.get("cmdline") or "").lower()
    if not command or "bgutil-pot-provider" in command:
        return False
    cgroup = str(process.get("cgroup") or "")
    if "/system.slice/" in cgroup and ".service" in cgroup:
        return False
    return any(marker in command for marker in _TEST_BROWSER_MARKERS)


def run_orphan_process_janitor(*, force: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    """Terminate only old test-browser trees and ffmpeg without a processing job."""
    global _last_orphan_process_janitor_run
    now = time.time()
    if not force and now - _last_orphan_process_janitor_run < float(
        ORPHAN_PROCESS_JANITOR_INTERVAL_SECONDS
    ):
        return {"killed": [], "skipped": "interval"}
    if not dry_run:
        _last_orphan_process_janitor_run = now

    snapshot = _proc_snapshot()
    processing_worker_pids = _active_processing_worker_pids()
    candidates: list[Dict[str, Any]] = []
    for process in snapshot.values():
        if process["pid"] in {1, os.getpid()}:
            continue
        if process["age_seconds"] < float(ORPHAN_PROCESS_JANITOR_MAX_AGE_SECONDS):
            continue
        command = str(process.get("cmdline") or "")
        executable = command.split(" ", 1)[0].rsplit("/", 1)[-1].lower()
        if executable == "ffmpeg":
            if processing_worker_pids is None:
                continue
            if _is_descendant_of(process["pid"], processing_worker_pids, snapshot):
                continue
            process["reason"] = "ffmpeg_without_processing_job"
            candidates.append(process)
        elif _is_stale_test_browser_process(process):
            process["reason"] = "stale_test_browser"
            candidates.append(process)

    # Children first prevents a parent exit from hiding descendants before they
    # are logged and signalled individually.
    candidates.sort(key=lambda item: int(item["pid"]), reverse=True)
    killed: list[Dict[str, Any]] = []
    for process in candidates:
        record = {
            "pid": int(process["pid"]),
            "reason": str(process["reason"]),
            "age_seconds": int(process["age_seconds"]),
            "cmdline": str(process.get("cmdline") or "")[:1000],
        }
        if not dry_run:
            try:
                os.kill(record["pid"], signal.SIGTERM)
            except ProcessLookupError:
                continue
            except (PermissionError, OSError):
                logger.exception("Orphan process janitor could not kill pid=%s", record["pid"])
                continue
        killed.append(record)
        logger.warning(
            "Orphan process janitor %s pid=%s reason=%s age_seconds=%s command=%s",
            "would kill" if dry_run else "killed",
            record["pid"],
            record["reason"],
            record["age_seconds"],
            record["cmdline"],
        )
    return {"dry_run": bool(dry_run), "killed": killed}


def _worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _worker_mode() -> str:
    mode = str(WORKER_MODE or "all").strip().lower()
    if mode not in {"all", "customer", "discovery"}:
        logger.warning("Invalid WORKER_MODE=%s; using all", mode)
        return "all"
    return mode


def _tail_lines(path: Path, *, max_lines: int = 2000, chunk_size: int = 8192) -> list[str]:
    if not path.exists():
        return []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        buffer = b""
        lines: deque[bytes] = deque()
        while position > 0 and len(lines) <= max_lines:
            read_size = min(chunk_size, position)
            position -= read_size
            handle.seek(position)
            buffer = handle.read(read_size) + buffer
            parts = buffer.splitlines()
            if position > 0:
                buffer = parts[0]
                parts = parts[1:]
            else:
                buffer = b""
            for part in reversed(parts):
                lines.appendleft(part)
                if len(lines) > max_lines:
                    lines.popleft()
        if buffer:
            lines.appendleft(buffer)
        return [line.decode("utf-8", errors="replace") for line in lines]


def _parse_access_log_time(line: str) -> Optional[datetime]:
    match = ACCESS_LOG_TIME_RE.search(line)
    if not match:
        return None
    try:
        return datetime.strptime(match.group("ts"), "%d/%b/%Y:%H:%M:%S %z").astimezone(timezone.utc)
    except ValueError:
        return None


def _access_log_path(line: str) -> str:
    match = ACCESS_LOG_REQUEST_RE.search(line)
    if not match:
        return ""
    target = str(match.group("target") or "")
    parsed = urlsplit(target)
    return parsed.path or target.split("?", 1)[0]


def _is_ignored_web_hit(line: str) -> bool:
    lowered = line.lower()
    path = _access_log_path(line).lower()
    if BOT_UA_RE.search(line):
        return True
    if path.startswith(
        (
            "/video_shorts/api/admin",
            "/video_shorts/admin",
            "/video_shorts/static",
            "/admin",
            "/static",
            "/assets",
            "/favicon",
            "/health",
        )
    ):
        return True
    if "/api/client-error" in path:
        return True
    if (
        path.endswith("/status")
        or "/render-jobs/" in path
        or "/api/jobs/" in path
        or "/notifications" in path
        or "/heartbeat" in path
        or path.endswith("/auto-suggest-render-status")
    ):
        return True
    if "gokhansaltik" in lowered:
        return True
    return False


def _recent_real_web_activity(now_utc: datetime) -> int:
    cutoff = now_utc - timedelta(seconds=int(DISCOVERY_IDLE_WEB_WINDOW_SECONDS))
    hits = 0
    for line in reversed(_tail_lines(ACCESS_LOG_PATH)):
        parsed = _parse_access_log_time(line)
        if parsed is None:
            continue
        if parsed < cutoff:
            break
        if not _is_ignored_web_hit(line):
            hits += 1
    return hits


def _mem_available_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                return int(int(parts[1]) / 1024)
    except Exception:
        logger.exception("Could not read MemAvailable")
    return 0


def _root_disk_usage_pct() -> int:
    try:
        usage = shutil.disk_usage("/")
        return int(round((usage.used / usage.total) * 100))
    except Exception:
        logger.exception("Could not read root disk usage")
        return 100


def _payload_values(value: Any) -> list[str]:
    values: list[str] = []
    if isinstance(value, dict):
        for item in value.values():
            values.extend(_payload_values(item))
    elif isinstance(value, list):
        for item in value:
            values.extend(_payload_values(item))
    elif value is not None:
        text = str(value).strip()
        if text:
            values.append(text)
    return values


def _active_job_temp_refs() -> set[str]:
    conn = get_db_readonly()
    refs: set[str] = set()
    try:
        rows = conn.execute(
            """
            SELECT status, payload_json
            FROM shorts_render_jobs
            WHERE status IN ('queued', 'processing')
            """
        ).fetchall()
    except Exception:
        logger.exception("Discovery temp janitor could not read active job refs")
        return refs
    finally:
        conn.close()
    for row in rows:
        if str(row[0] or "").lower() == "processing":
            refs.add("__processing_job__")
        payload = row[1]
        if isinstance(payload, str):
            try:
                payload = json.loads(payload or "{}")
            except Exception:
                payload = {}
        for value in _payload_values(payload):
            if value.startswith(("/tmp/", str(VIDEO_SHORTS_TMP_DIR))):
                refs.add(value)
            if re.fullmatch(r"[A-Za-z0-9_-]{6,}", value):
                refs.add(value)
    return refs


def _path_is_referenced(path: Path, refs: set[str]) -> bool:
    path_text = str(path)
    name = path.name
    for ref in refs:
        if not ref:
            continue
        if path_text.startswith(ref) or ref.startswith(path_text):
            return True
        if len(ref) >= 6 and ref in name:
            return True
    return False


def _path_has_open_handle(path: Path) -> bool:
    """Best-effort check for Minti worker file descriptors under a temp path."""
    try:
        resolved = path.resolve()
    except OSError:
        return True
    for fd_dir in Path("/proc").glob("[0-9]*/fd"):
        try:
            handles = list(fd_dir.iterdir())
        except (OSError, PermissionError):
            continue
        for handle in handles:
            try:
                target = handle.resolve(strict=True)
            except (OSError, PermissionError, RuntimeError):
                continue
            if target == resolved or resolved in target.parents:
                return True
    return False


def _delete_path(path: Path) -> int:
    try:
        if path.is_dir():
            size = 0
            for child in path.rglob("*"):
                try:
                    if child.is_file() or child.is_symlink():
                        size += child.stat().st_size
                except OSError:
                    pass
            shutil.rmtree(path, ignore_errors=True)
            return size
        size = path.stat().st_size
        path.unlink(missing_ok=True)
        return size
    except Exception:
        logger.exception("Discovery temp janitor could not delete path=%s", path)
        return 0


def run_discovery_temp_janitor(*, force: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    global _last_discovery_temp_janitor_run
    now = time.time()
    if not force and now - _last_discovery_temp_janitor_run < float(DISCOVERY_TEMP_JANITOR_INTERVAL_SECONDS):
        return {"deleted": [], "bytes_freed": 0, "skipped": "interval"}
    if not dry_run:
        _last_discovery_temp_janitor_run = now
    cutoff = now - float(DISCOVERY_TEMP_JANITOR_MAX_AGE_SECONDS)
    refs = _active_job_temp_refs()
    candidates: list[Path] = []
    for pattern in _MINTI_TMP_PATTERNS:
        candidates.extend(Path("/tmp").glob(pattern))
    tmp_dir = Path(VIDEO_SHORTS_TMP_DIR)
    if tmp_dir.exists():
        if "__processing_job__" not in refs:
            candidates.extend(path for path in tmp_dir.iterdir() if path.is_file())
        else:
            logger.info("Discovery temp janitor skipped %s files because a job is processing", tmp_dir)

    deleted: list[str] = []
    skipped_open: list[str] = []
    bytes_freed = 0
    for path in sorted(set(candidates), key=lambda item: str(item)):
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime >= cutoff:
            continue
        if _path_is_referenced(path, refs):
            continue
        if _path_has_open_handle(path):
            skipped_open.append(str(path))
            continue
        if dry_run:
            try:
                size = path.stat().st_size if path.is_file() else sum(
                    child.stat().st_size
                    for child in path.rglob("*")
                    if child.is_file() or child.is_symlink()
                )
            except OSError:
                size = 0
            bytes_freed += size
            deleted.append(str(path))
            continue
        freed = _delete_path(path)
        if freed or not path.exists():
            bytes_freed += freed
            deleted.append(str(path))
    if deleted:
        logger.info(
            "Discovery temp janitor deleted %s path(s), freed %s bytes: %s",
            len(deleted),
            bytes_freed,
            deleted,
        )
    else:
        logger.info("Discovery temp janitor deleted 0 paths, freed 0 bytes")
    return {
        "dry_run": bool(dry_run),
        "deleted": deleted,
        "bytes_freed": bytes_freed,
        "skipped_open": skipped_open,
    }


def run_discovery_hourly_maintenance(
    app,
    *,
    force: bool = False,
    dry_run: bool = False,
    send_alerts: bool = True,
) -> Dict[str, Any]:
    process_janitor = run_orphan_process_janitor(force=force, dry_run=dry_run)
    janitor = run_discovery_temp_janitor(force=force, dry_run=dry_run)
    if janitor.get("skipped"):
        return {
            "skipped": janitor["skipped"],
            "janitor": janitor,
            "process_janitor": process_janitor,
        }
    cache = evict_source_cache(dry_run=dry_run)
    reconciliation = reconcile_failed_discovery_downloads(dry_run=dry_run)
    gate_reason = discovery_idle_skip_reason(app, include_disk_gate=True)
    health = evaluate_discovery_health(
        gate_reason=gate_reason,
        in_night_window=_in_discovery_night_window(),
        dry_run=dry_run,
        send_alerts=send_alerts,
    )
    result = {
        "dry_run": bool(dry_run),
        "janitor": janitor,
        "process_janitor": process_janitor,
        "source_cache": cache,
        "reconciliation": reconciliation,
        "health": health,
    }
    logger.info(
        "Discovery hourly maintenance dry_run=%s cache_removed=%s temp_removed=%s reconciled=%s disk_pct=%s",
        dry_run,
        len(cache.get("removed") or []),
        len(janitor.get("deleted") or []),
        len(reconciliation.get("changed") or []),
        health.get("disk_usage_pct"),
    )
    return result


def _in_discovery_night_window(now_utc: Optional[datetime] = None) -> bool:
    now_pt = (now_utc or datetime.now(timezone.utc)).astimezone(_PT)
    hour = now_pt.hour
    start = int(DISCOVERY_NIGHT_START_HOUR_PT)
    end = int(DISCOVERY_NIGHT_END_HOUR_PT)
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _log_idle_skip(reason: str) -> None:
    now = time.time()
    last = _last_idle_skip_log.get(reason, 0.0)
    if now - last >= float(DISCOVERY_IDLE_LOG_INTERVAL_SECONDS):
        logger.info("discovery worker skipped: %s", reason)
        _last_idle_skip_log[reason] = now


def discovery_idle_skip_reason(
    app,
    *,
    include_disk_gate: bool = False,
    include_customer_media_gate: bool = True,
) -> Optional[str]:
    if include_customer_media_gate:
        conn = get_db()
        try:
            gate = customer_media_gate_snapshot(conn)
            if gate["blocked"]:
                return "customer job queued/processing: " + ",".join(gate["job_ids"])
        finally:
            conn.close()

    mem_available = _mem_available_mb()
    if mem_available < int(DISCOVERY_IDLE_MEM_AVAILABLE_MB_MIN):
        return f"MemAvailable {mem_available}MB below {DISCOVERY_IDLE_MEM_AVAILABLE_MB_MIN}MB"

    if include_disk_gate:
        usage_pct = _root_disk_usage_pct()
        if usage_pct > int(DISCOVERY_IDLE_DISK_USAGE_PCT_MAX):
            return f"root disk usage {usage_pct}% > {DISCOVERY_IDLE_DISK_USAGE_PCT_MAX}%"

    if _in_discovery_night_window():
        return None

    load_1m = os.getloadavg()[0]
    if load_1m >= float(DISCOVERY_IDLE_LOAD_1M_MAX):
        return f"load1 {load_1m:.2f} >= {DISCOVERY_IDLE_LOAD_1M_MAX:.2f}"

    recent_hits = _recent_real_web_activity(datetime.now(timezone.utc))
    if recent_hits:
        return f"{recent_hits} real web request(s) in last {DISCOVERY_IDLE_WEB_WINDOW_SECONDS}s"
    return None


def _discovery_worker_should_wait(
    app,
    *,
    include_disk_gate: bool = False,
    include_customer_media_gate: bool = True,
) -> bool:
    reason = discovery_idle_skip_reason(
        app,
        include_disk_gate=include_disk_gate,
        include_customer_media_gate=include_customer_media_gate,
    )
    if not reason:
        return False
    _log_idle_skip(reason)
    time.sleep(float(DISCOVERY_IDLE_WAIT_SECONDS))
    return True


def _load_user_context(user_id: str, brand_id: Optional[str]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    conn = get_db_readonly()
    try:
        row = conn.execute(
            """
            SELECT id, name, email, username, role, plan_id
            FROM shorts_users
            WHERE id = ?
            """,
            [user_id],
        ).fetchone()
        brand = None
        if brand_id:
            brand_row = conn.execute(
                """
                SELECT id, name, slug, is_default
                FROM shorts_brands
                WHERE id = ? AND owner_user_id = ?
                """,
                [brand_id, user_id],
            ).fetchone()
            if brand_row:
                brand = {
                    "id": brand_row[0],
                    "name": brand_row[1],
                    "slug": brand_row[2],
                    "is_default": bool(brand_row[3]),
                }
    finally:
        conn.close()
    if not row:
        raise PermanentRenderJobError("User not found for queued render job.")
    user = {
        "id": str(row[0]),
        "name": row[1],
        "email": row[2],
        "username": row[3],
        "role": row[4],
        "plan_id": row[5],
    }
    return user, brand


def _normalize_response(result: Any) -> Tuple[int, Dict[str, Any]]:
    response = result
    status_code = getattr(response, "status_code", None)
    if isinstance(result, tuple):
        response = result[0]
        if len(result) > 1 and isinstance(result[1], int):
            status_code = result[1]
    payload = {}
    if hasattr(response, "get_json"):
        try:
            payload = response.get_json(silent=True) or {}
        except Exception:
            payload = {}
    if status_code is None:
        status_code = 200
    return int(status_code), payload


def _mark_plan_failure(job: Dict[str, Any], error_message: str) -> None:
    payload = job.get("payload") or {}
    source_video_id = str(payload.get("source_video_id") or "").strip()
    plan_index = payload.get("plan_index")
    if not source_video_id or plan_index is None:
        return
    try:
        entries = generation._load_plan_entries(
            source_video_id,
            video_pk=payload.get("video_pk"),
            owner_user_id=job.get("user_id"),
            brand_id=payload.get("brand_id"),
        )
        generation._update_plan_entry_job_state(
            source_video_id,
            entries,
            plan_index=int(plan_index),
            status="failed",
            error_message=error_message,
         video_pk=payload.get("video_pk"))
        generation._evaluate_lead_generation_approval_gate(
            owner_user_id=job.get("user_id"),
            brand_id=payload.get("brand_id"),
            video_pk=payload.get("video_pk"),
            video_id=source_video_id,
            failed_plan_index=int(plan_index),
            failure_message=error_message,
        )
    except Exception:
        pass


def _update_plan_status(job: Dict[str, Any], status: str) -> None:
    payload = job.get("payload") or {}
    source_video_id = str(payload.get("source_video_id") or "").strip()
    plan_index = payload.get("plan_index")
    if not source_video_id or plan_index is None:
        return
    try:
        entries = generation._load_plan_entries(
            source_video_id,
            video_pk=payload.get("video_pk"),
            owner_user_id=job.get("user_id"),
            brand_id=payload.get("brand_id"),
        )
        generation._update_plan_entry_job_state(
            source_video_id,
            entries,
            plan_index=int(plan_index),
            status=status,
            render_job_id=job.get("id"),
         video_pk=payload.get("video_pk"))
    except Exception:
        pass


def _set_quick_session_state(session_id: Optional[str], **updates: Any) -> None:
    if not session_id:
        return
    try:
        update_session(session_id, **updates)
    except Exception:
        pass


def _session_result_status_done(value: Any) -> bool:
    normalized = str(value or "").strip().lower()
    return normalized in {"completed", "ready", "skipped", "fallback"}


def _merge_session_nested(existing: Dict[str, Any], key: str, value: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not value:
        return existing
    current = existing.get(key)
    merged_child = dict(current) if isinstance(current, dict) else {}
    merged_child.update(value)
    existing[key] = merged_child
    return existing


def _processing_message_from_result(result_payload: Dict[str, Any]) -> str:
    normalize_status = ((result_payload.get("normalize") or {}).get("status"))
    transcript_status = ((result_payload.get("transcript") or {}).get("status"))
    if not _session_result_status_done(normalize_status):
        return "Preparing your video on the server..."
    if not _session_result_status_done(transcript_status):
        return "Preparing your transcript..."
    return "Ready to review."


def _normalize_percent_payload(percent: Any) -> int:
    try:
        return max(0, min(100, int(round(float(percent)))))
    except (TypeError, ValueError):
        return 0


def _update_upload_session_progress(
    session_id: Optional[str],
    *,
    user_id: Optional[str],
    normalize: Optional[Dict[str, Any]] = None,
    transcript: Optional[Dict[str, Any]] = None,
    clip_updates: Optional[Dict[str, Any]] = None,
) -> None:
    if not session_id:
        return
    try:
        quick_session = get_session(session_id, user_id=user_id) or {}
        existing_result = dict((quick_session.get("result") or {}))
        _merge_session_nested(existing_result, "normalize", normalize)
        _merge_session_nested(existing_result, "transcript", transcript)
        normalize_done = _session_result_status_done(((existing_result.get("normalize") or {}).get("status")))
        transcript_done = _session_result_status_done(((existing_result.get("transcript") or {}).get("status")))
        updates: Dict[str, Any] = {"result": existing_result}
        if clip_updates:
            updates.update(clip_updates)
        if normalize_done and transcript_done:
            existing_result["stage"] = "ready"
            existing_result["message"] = "Ready to review."
            updates["status"] = STATUS_REVIEW
        else:
            existing_result["stage"] = "preparing"
            existing_result["message"] = _processing_message_from_result(existing_result)
            updates["status"] = STATUS_INGESTING
        update_session(session_id, **updates)
    except Exception:
        pass


def _mark_job_terminal_failure(job: Dict[str, Any], message: str, *, notify_admin: bool = True) -> None:
    is_render = job.get("type") == JOB_TYPE_RENDER_SHORT
    if is_render:
        _mark_plan_failure(job, message)
    timing_json = render_timing.terminal_payload() if is_render else None
    try:
        mark_job_failed(
            job["id"],
            message,
            release_reservation=is_render and not (job.get("payload") or {}).get("regenerate"),
            timing_json=timing_json,
            notify_admin=notify_admin,
        )
    finally:
        if is_render:
            render_timing.clear()
    quick_session_id = str((job.get("payload") or {}).get("quick_session_id") or "").strip()
    if quick_session_id:
        quick_session = get_session(quick_session_id, user_id=job.get("user_id")) or {}
        existing_result = quick_session.get("result") or {}
        _set_quick_session_state(
            quick_session_id,
            status=STATUS_DONE if job.get("type") == JOB_TYPE_PUBLISH_SHORT else STATUS_FAILED,
            result=(
                {**existing_result, "publish": {"status": "failed", "message": message}}
                if job.get("type") == JOB_TYPE_PUBLISH_SHORT
                else {"message": message}
            ),
        )


def _is_oom_killed_media_process(exc: BaseException) -> bool:
    current: Optional[BaseException] = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        returncode = getattr(current, "returncode", None)
        if isinstance(current, subprocess.CalledProcessError) and returncode in {-9, 137}:
            return True
        current = current.__cause__ or current.__context__
    return False


def _is_discovery_render(job: Dict[str, Any]) -> bool:
    return bool(
        job.get("type") == JOB_TYPE_RENDER_SHORT
        and str((job.get("payload") or {}).get("job_origin") or "").strip() == "discovery_demo"
    )


def _discovery_oom_fallback_available(job: Dict[str, Any]) -> bool:
    payload = job.get("payload") or {}
    return bool(
        _is_discovery_render(job)
        and not payload.get("discovery_fill_fallback")
        and int(job.get("attempts") or 0) < int(job.get("max_attempts") or 1)
    )


def _read_cgroup_memory_snapshot(
    *,
    proc_cgroup_path: Path = Path("/proc/self/cgroup"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> Dict[str, Optional[float]]:
    """Best-effort cgroup v2 memory values for the current worker process."""
    result: Dict[str, Optional[float]] = {
        "cgroup_memory_peak_mb": None,
        "cgroup_memory_current_mb": None,
    }
    try:
        cgroup_path = None
        for raw_line in proc_cgroup_path.read_text(errors="replace").splitlines():
            hierarchy_id, controllers, relative_path = (raw_line.split(":", 2) + ["", ""])[:3]
            if hierarchy_id == "0" and not controllers:
                cgroup_path = cgroup_root / relative_path.lstrip("/")
                break
        if cgroup_path is None:
            return result
        for filename, result_key in (
            ("memory.peak", "cgroup_memory_peak_mb"),
            ("memory.current", "cgroup_memory_current_mb"),
        ):
            raw_value = (cgroup_path / filename).read_text(errors="replace").strip()
            if raw_value and raw_value != "max":
                result[result_key] = round(int(raw_value) / (1024 * 1024), 2)
    except (FileNotFoundError, PermissionError, OSError, ValueError):
        pass
    return result


def _log_discovery_render_metrics(
    app,
    job: Dict[str, Any],
    timing_json: Optional[Dict[str, Any]],
    *,
    status: str,
) -> None:
    if not _is_discovery_render(job):
        return
    timing = timing_json or {}
    cgroup_memory = _read_cgroup_memory_snapshot()
    app.logger.info(
        "Discovery render metrics job_id=%s status=%s peak_rss_mb=%s cgroup_memory_peak_mb=%s "
        "cgroup_memory_current_mb=%s segment_count=%s retry_flag=%s attempts=%s",
        job.get("id"),
        status,
        timing.get("peak_rss_mb"),
        cgroup_memory.get("cgroup_memory_peak_mb"),
        cgroup_memory.get("cgroup_memory_current_mb"),
        timing.get("layout_segment_count"),
        bool(timing.get("discovery_retry_used")),
        timing.get("attempt_count") or job.get("attempts"),
    )


def _user_facing_timeout_message(job: Dict[str, Any]) -> str:
    if job.get("type") == JOB_TYPE_RENDER_SHORT:
        return "This video took too long to process. Please try again. If it keeps happening, contact support."
    return "This job took too long to finish. Please try again. If it keeps happening, contact support."


def _user_facing_terminal_media_message(job: Dict[str, Any], exc: Exception) -> str:
    if job.get("type") == JOB_TYPE_GENERATE_COVER:
        from app.video_shorts.services.clip_covers import CoverValidationError

        if isinstance(exc, CoverValidationError):
            return str(exc)
    if isinstance(exc, FileNotFoundError):
        if job.get("type") == JOB_TYPE_RENDER_SHORT:
            return "This source video could not be found. Please upload or download it again, then try again."
        return "This source file could not be found. Please try again."
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
        return "The system is busy right now. Please try again in a few minutes."
    if job.get("type") == JOB_TYPE_RENDER_SHORT:
        return "This video could not be processed right now. Please try again. If it keeps happening, contact support."
    return "This job could not be completed right now. Please try again. If it keeps happening, contact support."


def _set_job_progress(job_id: str, *, stage: str, message: str, status: Optional[str] = None, extra: Optional[Dict[str, Any]] = None) -> None:
    payload = {"stage": stage, "message": message}
    if status:
        payload["status"] = status
    if extra:
        payload.update(extra)
    update_job_result(job_id, payload)


def _transcription_progress_callback(
    job_id: str,
    *,
    session_id: str = "",
    user_id: str = "",
):
    stage_percent = {
        "start": 2,
        "language_probe": 5,
        "language_mode": 8,
        "prepare_audio": 10,
        "prepare_audio_done": 15,
        "prepare_chunks": 10,
        "prepare_chunks_done": 15,
        "whisper_start": 20,
        "language_passthrough": 96,
        "tagging": 97,
        "db_write": 99,
        "cleanup": 99,
        "done": 100,
    }

    def _progress(stage: str, message: str, extra: Dict[str, Any]) -> None:
        percent = stage_percent.get(str(stage or "").strip().lower())
        chunk_count = int((extra or {}).get("chunk_count") or 0)
        chunk_index = int((extra or {}).get("chunk_index") or 0)
        if chunk_count > 0 and chunk_index > 0:
            completed = chunk_index if str(stage).endswith("_done") else max(0, chunk_index - 1)
            percent = 20 + int(round(75 * min(completed, chunk_count) / chunk_count))
        progress = {
            "percent": percent,
            "transcription_stage": stage,
            **(extra or {}),
        }
        _set_job_progress(
            job_id,
            stage="transcribing",
            message=message or "Transcribing source audio.",
            status="processing",
            extra=progress,
        )
        if session_id:
            _update_upload_session_progress(
                session_id,
                user_id=user_id,
                transcript={
                    "status": "processing",
                    "message": message or "Preparing your transcript...",
                    "percent": _normalize_percent_payload(percent),
                },
            )

    return _progress


def _worker_should_wait_before_claim(app) -> bool:
    processing_jobs = count_processing_jobs()
    if processing_jobs >= int(MAX_GLOBAL_CONCURRENT_JOBS):
        app.logger.debug(
            "Worker claim paused by global concurrency cap processing_jobs=%s cap=%s",
            processing_jobs,
            MAX_GLOBAL_CONCURRENT_JOBS,
        )
        return True
    if disk_guard_triggered(operation="worker_claim", log=app.logger):
        app.logger.warning(
            "Worker claim paused by disk guard threshold_pct=%s",
            DISK_GUARD_PCT,
        )
        return True
    return False


def _duration_minutes(duration_seconds: Any) -> float:
    try:
        seconds = float(duration_seconds or 0)
    except Exception:
        seconds = 0.0
    if seconds <= 0:
        return 0.0
    return round(seconds / 60.0, 2)


def _format_transcription_minutes_label(minutes: Any) -> str:
    try:
        rounded = int(round(float(minutes or 0)))
    except Exception:
        rounded = 0
    if rounded == 1:
        return "1 minute"
    return f"{rounded} minutes"


def _transcription_quota_message(duration_seconds: Any, remaining_minutes: Any) -> str:
    needed_minutes = _duration_minutes(duration_seconds)
    return (
        f"This video is {_format_transcription_minutes_label(needed_minutes)}, "
        f"but you have {_format_transcription_minutes_label(remaining_minutes)} of transcription left this month."
    )


def _source_video_quota_message(duration_seconds: Any, quota: Dict[str, Any]) -> str:
    if quota.get("reason") == "video_duration":
        return quick_short_routes._duration_limit_message(
            duration_seconds=int(float(duration_seconds or 0)),
            plan_label=str(quota.get("plan_label") or "Current"),
            limit_seconds=int(quota.get("max_duration_seconds") or 0),
        )
    return _transcription_quota_message(duration_seconds, quota.get("remaining_minutes"))


def _enforce_source_video_quota(owner_user_id: str, duration_seconds: Any) -> None:
    if _duration_minutes(duration_seconds) <= 0:
        return
    quota = check_source_video_quota(owner_user_id, duration_seconds)
    if not quota.get("allowed", False):
        raise PermanentRenderJobError(_source_video_quota_message(duration_seconds, quota))

def _inject_sessid(proxy_url: str, sessid: str) -> str:
    """DataImpulse proxy URL'ine ;sessid ekle — username sonuna, şifreden önce.

    Girdi:  http://<user>__cr.us:<pass>@gw.dataimpulse.com:823
    Çıktı:  http://<user>__cr.us;sessid.<id>:<pass>@gw.dataimpulse.com:823

    sessid, o indirme boyunca aynı IP'yi tutar (~30 dk) → uzun video kesilmez.
    Her yeni çağrı yeni sessid → yeni IP → retry'da kötü IP'den kaçış.
    Parse edilemezse orijinal URL döner (proxy yine çalışır, sadece sessid'siz).
    """
    try:
        scheme, rest = proxy_url.split("://", 1)
        creds, hostpart = rest.split("@", 1)
        user, password = creds.split(":", 1)  # ilk ':' şifreyi ayırır
        return f"{scheme}://{user};sessid.{sessid}:{password}@{hostpart}"
    except Exception:
        return proxy_url

def _download_youtube_video(
    video_url: str,
    video_id: str,
    *,
    progress_cb=None,
    prefer_1440p: bool = False,
    section_end_seconds: Optional[float] = None,
    metrics_out: Optional[Dict[str, Any]] = None,
) -> Path:
    if yt_dlp is None:
        raise PermanentRenderJobError("yt_dlp is not installed on the worker.")
    work_dir = Path(tempfile.mkdtemp(prefix=f"vs_quick_{video_id}_"))
    target = work_dir / f"{video_id}.mp4"
    proxy_url = str(os.getenv("INGEST_PROXY_URL") or "").strip()
    cookies_path = str(os.getenv("INGEST_PROXY_COOKIES") or "").strip()
    download_parts: Dict[str, Dict[str, float]] = {}
    last_progress_write = 0.0

    def _download_progress(update: Dict[str, Any]) -> None:
        """Collapse yt-dlp's separate video/audio transfers into one progress value."""
        nonlocal last_progress_write
        if not progress_cb or not isinstance(update, dict):
            return
        info = update.get("info_dict") or {}
        for requested in info.get("requested_formats") or []:
            if not isinstance(requested, dict):
                continue
            part_id = str(requested.get("format_id") or requested.get("url") or len(download_parts))
            known_total = requested.get("filesize") or requested.get("filesize_approx") or 0
            part = download_parts.setdefault(part_id, {"downloaded": 0.0, "total": 0.0})
            if known_total:
                part["total"] = max(part["total"], float(known_total))

        part_id = str(info.get("format_id") or update.get("filename") or "download")
        part = download_parts.setdefault(part_id, {"downloaded": 0.0, "total": 0.0})
        downloaded = float(update.get("downloaded_bytes") or 0)
        total = float(update.get("total_bytes") or update.get("total_bytes_estimate") or 0)
        part["downloaded"] = max(part["downloaded"], downloaded)
        if total:
            part["total"] = max(part["total"], total)
        if update.get("status") == "finished" and part["total"]:
            part["downloaded"] = max(part["downloaded"], part["total"])

        now = time.monotonic()
        if (now - last_progress_write) < 2.0:
            return
        known_parts = [value for value in download_parts.values() if value["total"] > 0]
        total_bytes = sum(value["total"] for value in known_parts)
        downloaded_bytes = sum(min(value["downloaded"], value["total"]) for value in known_parts)
        if metrics_out is not None:
            metrics_out["proxy_bytes_downloaded"] = max(
                int(metrics_out.get("proxy_bytes_downloaded") or 0),
                int(downloaded_bytes or downloaded),
            )
        percent = round((downloaded_bytes / total_bytes) * 100, 1) if total_bytes else None
        speed = update.get("speed")
        eta = update.get("eta")
        if speed and total_bytes and downloaded_bytes < total_bytes:
            eta = max(0, int(round((total_bytes - downloaded_bytes) / float(speed))))
        last_progress_write = now
        progress_cb(
            {
                "percent": percent,
                "downloaded_bytes": int(downloaded_bytes or downloaded),
                "total_bytes": int(total_bytes or total),
                "speed_bps": int(float(speed)) if speed else None,
                "eta_seconds": int(float(eta)) if eta is not None else None,
                "transfer_status": str(update.get("status") or "downloading"),
            }
        )

    current_format = (
        "bestvideo[vcodec^=avc1][width<=1920][height<=1920][fps<=60]+bestaudio[ext=m4a]/"
        "bestvideo[vcodec^=avc1][width<=1920][height<=1920][fps<=60]+bestaudio/"
        "bestvideo[width<=1920][height<=1920][fps<=60]+bestaudio[ext=m4a]/"
        "bestvideo[width<=1920][height<=1920][fps<=60]+bestaudio/"
        "best[width<=1920][height<=1920]"
    )
    hq_format = (
        "271[protocol!*=m3u8]+bestaudio[protocol!*=m3u8]/"
        "400[protocol!*=m3u8]+bestaudio[protocol!*=m3u8]/"
        + current_format
    )
    opts = {
        "outtmpl": str(work_dir / f"{video_id}.%(ext)s"),
        "merge_output_format": "mp4",
        # Keep resolution ahead of frame rate. Slash-separated 30/60 fps
        # alternatives would accept a low-resolution 30 fps format before yt-dlp
        # ever considers a 60 fps HD format. Bounding both dimensions at 1920
        # admits 1920x1080 and its 1080x1920 vertical equivalent, but not 1440p/4K.
        "format": hq_format if prefer_1440p else current_format,
        "format_sort": ["res:1440", "fps:30"] if prefer_1440p else ["res:1080", "fps:30"],
        "quiet": True,
        "noprogress": True,
        "legacy_server_connect": True,
        "nocheckcertificate": True,
        "retries": 5,
        "fragment_retries": 5,
        "progress_hooks": [_download_progress],

        "extractor_args": {
            "youtube": {
                "player_client": ["mweb", "default"]
            }
        },
        "js_runtimes": {"node": {}},
    }
    if section_end_seconds is not None and float(section_end_seconds) > 0:
        from yt_dlp.utils import download_range_func

        opts["download_ranges"] = download_range_func(None, [(0, float(section_end_seconds))])
        # Starting at zero does not need a forced keyframe. Keeping this disabled
        # lets yt-dlp's ffmpeg downloader use stream copy instead of re-encoding
        # fifteen minutes at roughly half real-time.
        opts["force_keyframes_at_cuts"] = False

    if proxy_url:
        session_id = secrets.token_hex(4)          # her indirmede yeni IP
        proxy_url = _inject_sessid(proxy_url, session_id)
        opts["proxy"] = proxy_url
        if section_end_seconds is not None and float(section_end_seconds) > 0:
            # yt-dlp exports this exact authenticated session through HTTP_PROXY.
            # An explicit -http_proxy breaks some YouTube audio URLs with 403,
            # so keep the environment transport and harden the input behavior.
            opts["external_downloader_args"] = {
                "ffmpeg_i1": ["-http_persistent", "0"],
                "ffmpeg_i": [
                    "-reconnect", "1",
                    "-reconnect_streamed", "1",
                    "-reconnect_delay_max", "5",
                ],
            }
        _log_exit_ip(proxy_url, video_id)

    if cookies_path:
        opts["cookiefile"] = cookies_path
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([video_url])
        if target.exists():
            if metrics_out is not None:
                metrics_out["proxy_bytes_downloaded"] = max(
                    int(metrics_out.get("proxy_bytes_downloaded") or 0),
                    int(target.stat().st_size),
                )
            return target
        candidates = sorted(work_dir.glob(f"{video_id}.*"))
        if not candidates:
            raise FileNotFoundError(f"download output missing for {video_id}")
        candidates[0].rename(target)
        if metrics_out is not None:
            metrics_out["proxy_bytes_downloaded"] = max(
                int(metrics_out.get("proxy_bytes_downloaded") or 0),
                int(target.stat().st_size),
            )
        return target
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


def _demo_download_section_seconds(job_origin: str, duration_seconds: Any) -> Optional[float]:
    if str(job_origin or "").strip() != "discovery_demo":
        return None
    try:
        duration = float(duration_seconds or 0)
    except (TypeError, ValueError):
        return None
    limit_seconds = float(DEMO_SOURCE_MAX_MINUTES * 60)
    return limit_seconds if duration > limit_seconds else None


def _demo_effective_duration_seconds(
    media_duration_seconds: Any,
    source_duration_seconds: Any,
    demo_max_seconds: Optional[float],
) -> float:
    duration = float(media_duration_seconds or source_duration_seconds or demo_max_seconds or 0.0)
    if demo_max_seconds is not None:
        duration = min(duration, float(demo_max_seconds))
    return max(0.0, duration)


def _classify_demo_download_failure(exc: Exception) -> str:
    """Return a bounded, credential-free reason suitable for logs and job JSON."""
    message = str(exc or "").lower()
    if "sign in to confirm" in message or "not a bot" in message:
        return "youtube_bot_check"
    if "no_host_connection" in message or "unable to connect to proxy" in message:
        return "proxy_connection"
    if "ffmpeg exited" in message:
        return "ffmpeg_exit"
    if "timed out" in message or "timeout" in message:
        return "timeout"
    return type(exc).__name__.lower()[:80] or "download_error"


def _alert_customer_ingest_bot_check(job: Dict[str, Any], exc: Exception) -> bool:
    if str(job.get("type") or "") != JOB_TYPE_INGEST_YOUTUBE:
        return False
    payload = job.get("payload") or {}
    origin = str(payload.get("job_origin") or "").strip().lower()
    customer_origins = {
        render_jobs.ADMIN_JOB_ORIGIN,
        render_jobs.CUSTOMER_JOB_ORIGIN,
        render_jobs.AUTO_RENDER_JOB_ORIGIN,
    }
    if origin not in customer_origins or _classify_demo_download_failure(exc) != "youtube_bot_check":
        return False
    job_id = str(job.get("id") or "unknown")
    return send_discovery_alert_once(
        f"customer_ingest_bot_check:{job_id}",
        "customer_ingest_youtube_bot_check",
        {
            "job_id": job_id,
            "job_origin": origin,
            "video_id": str(payload.get("video_id") or ""),
            "video_pk": str(payload.get("video_pk") or ""),
            "attempt": int(job.get("attempts") or 0),
        },
    )


def _trim_demo_source_stream_copy(source_path: Path, *, max_seconds: float, video_id: str) -> Path:
    trim_dir = Path(tempfile.mkdtemp(prefix=f"vs_demo_trim_{video_id}_"))
    output_path = trim_dir / f"{video_id}.mp4"
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source_path),
        "-t",
        str(float(max_seconds)),
        "-map",
        "0",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    try:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
        if not output_path.exists() or output_path.stat().st_size <= 0:
            raise RuntimeError("trim output missing")
        return output_path
    except Exception:
        shutil.rmtree(trim_dir, ignore_errors=True)
        raise RuntimeError("demo source stream-copy trim failed") from None


def _cleanup_download_path(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
        path.parent.rmdir()
    except Exception:
        pass


def _download_youtube_video_for_ingest(
    app,
    video_url: str,
    video_id: str,
    *,
    progress_cb=None,
    prefer_1440p: bool = False,
    demo_section_seconds: Optional[float] = None,
) -> tuple[Path, bool, bool, Dict[str, Any]]:
    started_at = time.monotonic()
    proxy_bytes_downloaded = 0
    failure_reasons: list[str] = []
    if demo_section_seconds is not None and not DEMO_PARTIAL_DOWNLOAD_ENABLED:
        full_metrics: Dict[str, Any] = {}
        full_path = _download_youtube_video(
            video_url,
            video_id,
            progress_cb=progress_cb,
            prefer_1440p=prefer_1440p,
            metrics_out=full_metrics,
        )
        proxy_bytes_downloaded += int(full_metrics.get("proxy_bytes_downloaded") or 0)
        trimmed_path = _trim_demo_source_stream_copy(
            full_path,
            max_seconds=float(demo_section_seconds),
            video_id=video_id,
        )
        _cleanup_download_path(full_path)
        return (
            trimmed_path,
            False,
            False,
            {
                "download_path": "full_trimmed",
                "failure_reason": "",
                "proxy_bytes_downloaded": proxy_bytes_downloaded,
                "download_seconds": round(time.monotonic() - started_at, 3),
            },
        )
    # Proxy exits are intentionally rotated: bot checks and 502s are commonly
    # session-specific, while a failed extraction transfers very little data.
    partial_attempts = 5 if demo_section_seconds is not None else 1
    for attempt in range(1, partial_attempts + 1):
        attempt_metrics: Dict[str, Any] = {}
        try:
            path = _download_youtube_video(
                video_url,
                video_id,
                progress_cb=progress_cb,
                prefer_1440p=prefer_1440p,
                section_end_seconds=demo_section_seconds,
                metrics_out=attempt_metrics,
            )
            proxy_bytes_downloaded += int(attempt_metrics.get("proxy_bytes_downloaded") or 0)
            break
        except Exception as exc:
            proxy_bytes_downloaded += int(attempt_metrics.get("proxy_bytes_downloaded") or 0)
            if demo_section_seconds is None:
                raise
            reason = _classify_demo_download_failure(exc)
            if reason not in failure_reasons:
                failure_reasons.append(reason)
            if attempt < partial_attempts:
                app.logger.warning(
                    "Demo partial download failed; retrying with a fresh proxy session "
                    "video_id=%s max_seconds=%s attempt=%s/%s failure_reason=%s",
                    video_id,
                    int(demo_section_seconds),
                    attempt,
                    partial_attempts,
                    reason,
                )
                continue
            app.logger.warning(
                "Demo partial download failed; falling back to full source video_id=%s max_seconds=%s "
                "failure_reason=%s",
                video_id,
                int(demo_section_seconds),
                reason,
            )
            full_metrics: Dict[str, Any] = {}
            full_path = _download_youtube_video(
                video_url,
                video_id,
                progress_cb=progress_cb,
                prefer_1440p=prefer_1440p,
                metrics_out=full_metrics,
            )
            proxy_bytes_downloaded += int(full_metrics.get("proxy_bytes_downloaded") or 0)
            trimmed_path = _trim_demo_source_stream_copy(
                full_path,
                max_seconds=float(demo_section_seconds),
                video_id=video_id,
            )
            _cleanup_download_path(full_path)
            return (
                trimmed_path,
                False,
                True,
                {
                    "download_path": "full_fallback_trimmed",
                    "failure_reason": ",".join(failure_reasons),
                    "proxy_bytes_downloaded": proxy_bytes_downloaded,
                    "download_seconds": round(time.monotonic() - started_at, 3),
                },
            )
    if demo_section_seconds is not None:
        app.logger.info(
            "Demo partial download completed video_id=%s max_seconds=%s",
            video_id,
            int(demo_section_seconds),
        )
        return (
            path,
            True,
            False,
            {
                "download_path": "partial",
                "failure_reason": ",".join(failure_reasons),
                "proxy_bytes_downloaded": proxy_bytes_downloaded,
                "download_seconds": round(time.monotonic() - started_at, 3),
            },
        )
    return path, False, False, {
        "download_path": "full",
        "failure_reason": "",
        "proxy_bytes_downloaded": proxy_bytes_downloaded,
        "download_seconds": round(time.monotonic() - started_at, 3),
    }


def _log_exit_ip(proxy_url: str, video_id: str) -> None:
    """Proxy üstünden çıkış IP'sini logla (şifre loglanmaz)."""
    try:
        handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        opener = urllib.request.build_opener(handler)
        ip = opener.open("https://api.ipify.org", timeout=10).read().decode().strip()
        logger.info("INGEST proxy exit IP for %s: %s", video_id, ip)
    except Exception as e:
        logger.warning("INGEST exit IP check failed for %s: %s", video_id, e)

def _download_youtube_audio_with_proxy(video_url: str, video_id: str) -> tuple[Path, bool, bool]:
    """Download lowest-bitrate source audio using the Video-from-URL proxy path."""
    if yt_dlp is None:
        raise PermanentRenderJobError("yt_dlp is not installed on the worker.")
    work_dir = Path(tempfile.mkdtemp(prefix=f"vs_proxy_audio_{video_id}_"))
    proxy_url = str(os.getenv("INGEST_PROXY_URL") or "").strip()
    cookies_path = str(os.getenv("INGEST_PROXY_COOKIES") or "").strip()
    opts = {
        "outtmpl": str(work_dir / f"{video_id}.%(ext)s"),
        "format": "worstaudio[protocol!*=m3u8]/worstaudio/bestaudio[abr<=64]/bestaudio",
        "quiet": True,
        "noprogress": True,
        "legacy_server_connect": True,
        "nocheckcertificate": True,
        "retries": 0,
        "fragment_retries": 0,
        "extractor_retries": 0,
        "extractor_args": {"youtube": {"player_client": ["mweb", "default"]}},
        "js_runtimes": {"node": {}},
    }
    if proxy_url:
        proxy_url = _inject_sessid(proxy_url, secrets.token_hex(4))
        opts["proxy"] = proxy_url
    if cookies_path:
        opts["cookiefile"] = cookies_path
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([video_url])
        candidates = sorted(path for path in work_dir.glob(f"{video_id}.*") if path.is_file())
        if not candidates:
            raise FileNotFoundError(f"audio download output missing for {video_id}")
        return candidates[0], bool(proxy_url), bool(cookies_path)
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


def _is_unconverted_discovery_demo_transcription(
    *,
    owner_user_id: str,
    brand_id: str,
    video_pk: int,
    job_origin: str = "",
) -> bool:
    if str(job_origin or "").strip() == "discovery_demo":
        return True
    clean_owner = str(owner_user_id or "").strip()
    clean_brand = str(brand_id or "").strip()
    if not clean_owner or not clean_brand or not video_pk:
        return False
    conn = get_db_readonly()
    try:
        row = conn.execute(
            """
            SELECT 1
            FROM autopilot_leads
            WHERE CAST(user_id AS VARCHAR) = CAST(? AS VARCHAR)
              AND CAST(brand_id AS VARCHAR) = CAST(? AS VARCHAR)
              AND first_video_id = ?
              AND converted_at IS NULL
            LIMIT 1
            """,
            [clean_owner, clean_brand, int(video_pk)],
        ).fetchone()
        return bool(row)
    except Exception:
        logger.debug(
            "Could not resolve discovery-demo transcription scope user=%s brand=%s video_pk=%s",
            clean_owner,
            clean_brand,
            video_pk,
            exc_info=True,
        )
        return False
    finally:
        conn.close()


def _save_transcript(
    video_id: str,
    *,
    full_text: str,
    segments: list[dict],
    detected_language: str = "",
    full_text_en: str = "",
    segments_en: Optional[list[dict]] = None,
    owner_user_id: Optional[str],
    duration_seconds: Any,
    bill_usage: bool = True,
) -> None:
    segments_json = generation.json.dumps(segments, ensure_ascii=False)
    segments_en_json = generation.json.dumps(segments_en, ensure_ascii=False) if segments_en else None
    conn = get_db()
    try:
        _ensure_video_crop_schema(conn)
        _ensure_transcript_schema(conn)
        ensure_postgres_youtube_transcripts_id_default(conn)
        event_video_id, should_emit_transcript_completed = prepare_transcript_completed_transition(
            conn,
            video_id=video_id,
        )
        existing = conn.execute("SELECT 1 FROM youtube_transcripts WHERE video_id = ?", [video_id]).fetchone()
        if existing:
            conn.execute(
                """UPDATE youtube_transcripts
                   SET full_text = ?, segments_json = ?, whisper_segments_json = ?, detected_language = ?,
                       segments_en_json = ?, full_text_en = ?, translated_to = ?
                   WHERE video_id = ?""",
                [full_text, segments_json, segments_json, detected_language or None,
                 segments_en_json, full_text_en or None, "en" if segments_en_json else None, video_id],
            )
        else:
            conn.execute(
                """INSERT INTO youtube_transcripts
                   (video_id, full_text, segments_json, whisper_segments_json, detected_language,
                    segments_en_json, full_text_en, translated_to)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [video_id, full_text, segments_json, segments_json, detected_language or None,
                 segments_en_json, full_text_en or None, "en" if segments_en_json else None],
            )
        conn.execute(
            """
            UPDATE youtube_videos
            SET transcript_status = 'done',
                fetch_transcript = FALSE,
                last_checked_at = CURRENT_TIMESTAMP
            WHERE video_id = ?
            """,
            [video_id],
        )
        conn.commit()
    finally:
        conn.close()
    try:
        write_transcript_cache(video_id, full_text=full_text, segments=segments)
    except Exception:
        logger.warning("free_tool_text_cache transcript hook failed video_id=%s", video_id, exc_info=True)
    if should_emit_transcript_completed and owner_user_id:
        track_event(
            str(owner_user_id),
            "transcript_completed",
            video_id=event_video_id or video_id,
            status="completed",
        )
    if owner_user_id and bill_usage:
        minutes = _duration_minutes(duration_seconds)
        if minutes > 0:
            video_title = None
            try:
                conn = get_db()
                try:
                    row = conn.execute(
                        "SELECT title FROM youtube_videos WHERE video_id = ?",
                        [video_id],
                    ).fetchone()
                    if row:
                        video_title = row[0]
                finally:
                    conn.close()
            except Exception:
                video_title = None
            add_transcription_minutes(
                str(owner_user_id),
                minutes,
                video_id=video_id,
                video_title=video_title,
            )


def _brand_transcript_tracks(
    source_path: Path,
    *,
    video_id: str,
    brand_id: str,
    owner_user_id: str = "",
    video_pk: Optional[int] = None,
    job_id: str = "",
    job_origin: str = "",
    progress_cb=None,
) -> tuple[str, list[dict], str, str, list[dict], str]:
    tracks = transcribe_for_brand(
        source_path,
        video_id=video_id,
        brand_id=brand_id,
        owner_user_id=owner_user_id,
        video_pk=video_pk,
        job_id=job_id,
        job_origin=job_origin,
        progress_cb=progress_cb,
    )
    return (
        tracks["full_text"], tracks["segments"], tracks["detected_language"],
        tracks["full_text_en"], tracks["segments_en"],
        tracks["engine_used"],
    )


def _english_track_for_brand(
    *,
    video_id: str,
    caption_language: str,
    detected_language: str,
    segments: list[dict],
) -> tuple[str, list[dict]]:
    full_text_en = ""
    segments_en: list[dict] = []
    if caption_language == "en" and detected_language != "en":
        full_text_en, segments_en = load_cached_english_track(video_id)
        if not segments_en:
            full_text_en, segments_en = translate_segments_to_english(segments)
    return full_text_en, segments_en


def _execute_admin_proxy_transcript_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    """Transcribe a lead source through yt-dlp audio only; never write source video to S3."""
    payload = job.get("payload") or {}
    video_pk = int(payload.get("video_pk") or 0)
    video_id = str(payload.get("video_id") or "").strip()
    video_url = str(payload.get("video_url") or "").strip()
    owner_user_id = str(job.get("user_id") or "").strip()
    brand_id = str(payload.get("brand_id") or "").strip()
    job_origin = str(payload.get("job_origin") or "").strip()
    previous_status = str(payload.get("previous_download_status") or "pending").strip().lower() or "pending"
    if not video_pk or not video_id or not video_url or not owner_user_id or not brand_id:
        raise PermanentRenderJobError("Proxy transcript job is missing its scoped source.")

    audio_path: Optional[Path] = None
    result: Dict[str, Any] = {
        "proxy_used": bool(str(os.getenv("INGEST_PROXY_URL") or "").strip()),
        "cookies_configured": bool(str(os.getenv("INGEST_PROXY_COOKIES") or "").strip()),
        "audio_size_mb": None,
        "transcript_status": "processing",
        "segment_count": 0,
        "error": None,
    }
    try:
        _set_job_progress(job["id"], stage="downloading_audio", message="Downloading source audio.", status="processing", extra=result)
        audio_path, proxy_used, cookies_configured = _download_youtube_audio_with_proxy(video_url, video_id)
        result["proxy_used"] = proxy_used
        result["cookies_configured"] = cookies_configured
        result["audio_size_mb"] = round(audio_path.stat().st_size / (1024 * 1024), 2)
        _set_job_progress(job["id"], stage="transcribing", message="Transcribing source audio.", status="processing", extra=result)
        transcript_text, segments, detected_language, transcript_text_en, segments_en, engine_used = _brand_transcript_tracks(
            audio_path,
            video_id=video_id,
            brand_id=brand_id,
            owner_user_id=owner_user_id,
            video_pk=video_pk,
            job_id=str(job["id"]),
            job_origin=job_origin,
        )
        result["engine_used"] = engine_used
        bill_usage = not _is_unconverted_discovery_demo_transcription(
            owner_user_id=owner_user_id,
            brand_id=brand_id,
            video_pk=video_pk,
            job_origin=job_origin,
        )
        _save_transcript(
            video_id,
            full_text=transcript_text,
            segments=segments,
            detected_language=detected_language,
            full_text_en=transcript_text_en,
            segments_en=segments_en,
            owner_user_id=owner_user_id,
            duration_seconds=payload.get("duration_seconds"),
            bill_usage=bill_usage,
        )
        conn = get_db()
        try:
            updated = conn.execute(
                """
                UPDATE youtube_videos
                SET download_status = 'audio_only', transcript_status = 'done', last_checked_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_user_id = ? AND brand_id = ?
                  AND download_status = 'audio_transcribing'
                """,
                [video_pk, owner_user_id, brand_id],
            )
            if getattr(updated, "rowcount", 1) == 0:
                raise PermanentRenderJobError("Proxy transcript source scope changed before completion.")
            conn.commit()
        finally:
            conn.close()
        result.update({"transcript_status": "done", "segment_count": len(segments or [])})
        return result
    except Exception as exc:
        result.update({"transcript_status": "failed", "error": str(exc)})
        try:
            conn = get_db()
            try:
                conn.execute(
                    """
                    UPDATE youtube_videos
                    SET download_status = ?, last_checked_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_user_id = ? AND brand_id = ?
                      AND download_status = 'audio_transcribing'
                    """,
                    [previous_status, video_pk, owner_user_id, brand_id],
                )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            app.logger.exception("Failed to restore proxy transcript source status video_pk=%s", video_pk)
        update_job_result(job["id"], result)
        if isinstance(exc, PermanentRenderJobError):
            raise
        raise PermanentRenderJobError(f"Proxy audio transcription failed: {exc}") from exc
    finally:
        if audio_path:
            shutil.rmtree(audio_path.parent, ignore_errors=True)


def _execute_niche_caption_archive_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    from app.video_shorts.services.niche_caption_archive import backfill_brand_caption_archive
    from app.video_shorts.services.niche_weekly_ideas import compute_brand_weekly_ideas

    payload = job.get("payload") or {}
    brand_id = str(payload.get("brand_id") or "").strip()
    if not brand_id:
        raise PermanentRenderJobError("Niche caption archive job is missing brand_id")
    max_videos = payload.get("max_videos")
    archive = backfill_brand_caption_archive(
        brand_id,
        max_videos=int(max_videos) if max_videos not in (None, "") else None,
        whisper_budget_usd=float(payload.get("whisper_budget_usd") or 10.0),
    )
    if archive.get("stopped"):
        return {"archive": archive, "ideas": None}
    ideas = compute_brand_weekly_ideas(brand_id)
    return {"archive": archive, "ideas": ideas}


def _execute_niche_short_ideas_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    from app.video_shorts.services.niche_short_ideas import compute_niche_short_ideas

    niche_slug = str((job.get("payload") or {}).get("niche_slug") or "").strip()
    if not niche_slug:
        raise PermanentRenderJobError("Niche short ideas job is missing niche_slug")
    return compute_niche_short_ideas(niche_slug)


def _execute_niche_build_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    from app.video_shorts.services.brand_owned_niches import (
        execute_niche_build, mark_niche_build_deferred, mark_niche_build_failed,
    )
    payload = job.get("payload") or {}
    niche_id = str(payload.get("niche_id") or "").strip()
    if not niche_id:
        raise PermanentRenderJobError("Niche build job is missing niche_id")
    try:
        return execute_niche_build(niche_id, int(payload.get("revision") or 0))
    except YoutubeQuotaCapExceeded as exc:
        mark_niche_build_deferred(niche_id, exc, next_quota_resume_at())
        raise
    except Exception as exc:
        mark_niche_build_failed(niche_id, exc)
        raise


def _execute_niche_judge_test_job(job: Dict[str, Any]) -> Dict[str, Any]:
    from app.video_shorts.services.niche_judges import execute_judge_test, mark_judge_test_failed

    payload = job.get("payload") or {}
    niche_id = str(payload.get("niche_id") or "").strip()
    run_id = str(payload.get("run_id") or "").strip()
    if not niche_id or not run_id:
        raise PermanentRenderJobError("Niche judge test job is missing niche_id or run_id")
    try:
        return execute_judge_test(niche_id, run_id)
    except Exception as exc:
        mark_judge_test_failed(run_id, exc)
        raise


def _execute_niche_audit_job(job: Dict[str, Any]) -> Dict[str, Any]:
    from app.video_shorts.services.niche_auditor import execute_queued_audit, mark_audit_failed

    payload = job.get("payload") or {}
    niche_id = str(payload.get("niche_id") or "").strip()
    run_id = str(payload.get("run_id") or "").strip()
    if not niche_id or not run_id:
        raise PermanentRenderJobError("Niche audit job is missing niche_id or run_id")
    try:
        return execute_queued_audit(
            niche_id, run_id, include_test=bool(payload.get("include_test", True)),
        )
    except Exception as exc:
        mark_audit_failed(run_id, exc)
        raise


def _suggest_clip(segments: list[dict], duration_seconds: Any) -> Tuple[float, float, str, str]:
    if segments:
        first = segments[0] or {}
        start = float(first.get("start") or 0.0)
        end = float(first.get("end") or 0.0)
        if end <= start:
            end = start + 20.0
        end = min(end, start + 30.0)
        title = str((first.get("tr_text") or first.get("text") or "First short").strip())[:80] or "First short"
        excerpt = str((first.get("tr_text") or first.get("text") or "").strip())
        return round(start, 3), round(end, 3), title, excerpt
    duration = float(duration_seconds or 30.0)
    end = min(duration, 30.0)
    return 0.0, round(end, 3), "First short", ""


def _execute_ingest_youtube_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    payload = job.get("payload") or {}
    session_id = str(payload.get("quick_session_id") or "").strip()
    video_url = str(payload.get("video_url") or "").strip()
    video_id = str(payload.get("video_id") or "").strip()
    video_pk = int(payload.get("video_pk"))
    owner_user_id = str(job["user_id"])
    brand_id = str(payload.get("brand_id") or "").strip()
    duration_seconds = payload.get("duration_seconds")
    job_origin = str(payload.get("job_origin") or "").strip()
    ingest_source = str(payload.get("ingest_source") or "").strip()
    quota_exempt = bool(payload.get("quota_exempt")) or is_transcription_quota_exempt_user(owner_user_id)
    bill_usage = not quota_exempt and not _is_unconverted_discovery_demo_transcription(
        owner_user_id=owner_user_id,
        brand_id=brand_id,
        video_pk=video_pk,
        job_origin=job_origin,
    )
    prefer_1440p = resolve_export_resolution(owner_user_id).is_hq
    if not video_pk or not video_id or not video_url or not owner_user_id or not brand_id:
        raise PermanentRenderJobError("YouTube ingest job is missing its scoped source.")
    if bill_usage:
        _enforce_source_video_quota(owner_user_id, duration_seconds)
    _set_quick_session_state(session_id, status=STATUS_INGESTING)
    _set_job_progress(job["id"], stage="queued", message="Queued for ingest.", status="queued")
    _set_job_progress(job["id"], stage="downloading", message="Downloading the source video.", status="processing")
    storage = get_media_storage()
    source_key = next((f"videos/{video_id}{suffix}" for suffix in tenant_media.SOURCE_VIDEO_SUFFIXES
                       if storage.exists(f"videos/{video_id}{suffix}")), None)
    replace_existing_source = False
    demo_section_seconds = _demo_download_section_seconds(job_origin, duration_seconds)
    demo_partial_fallback = False
    demo_partial_download_used = False
    demo_download_metrics: Dict[str, Any] = {
        "download_path": "",
        "failure_reason": "",
        "proxy_bytes_downloaded": 0,
        "download_seconds": 0.0,
    }
    if source_key:
        local_path = storage.download_to_temp(source_key)
        if getattr(storage, "backend_name", "local") == "local":
            copied = Path(tempfile.mkdtemp(prefix="ingest-existing-")) / Path(source_key).name
            shutil.copyfile(local_path, copied)
            local_path = copied
        if prefer_1440p:
            source_info = _probe_video_stream_info(local_path, log=app.logger)
            if max(int(source_info.get("width") or 0), int(source_info.get("height") or 0)) < 2560:
                try:
                    local_path.unlink(missing_ok=True)
                    local_path.parent.rmdir()
                except Exception:
                    pass
                replace_existing_source = True
                source_key = None
    if not source_key:
        def _record_download_progress(progress: Dict[str, Any]) -> None:
            _set_job_progress(
                job["id"],
                stage="downloading",
                message="Downloading from YouTube.",
                status="processing",
                extra=progress,
            )

        (
            local_path,
            demo_partial_download_used,
            demo_partial_fallback,
            demo_download_metrics,
        ) = _download_youtube_video_for_ingest(
            app,
            video_url,
            video_id,
            progress_cb=_record_download_progress,
            prefer_1440p=prefer_1440p,
            demo_section_seconds=demo_section_seconds,
        )
    elif demo_section_seconds is not None:
        trimmed_existing = _trim_demo_source_stream_copy(
            Path(local_path),
            max_seconds=float(demo_section_seconds),
            video_id=video_id,
        )
        _cleanup_download_path(Path(local_path))
        local_path = trimmed_existing
        demo_download_metrics["download_path"] = "existing_source_trimmed"
    try:
        try:
            exact_media_duration = probe_exact_media_duration_seconds(
                local_path,
                context=f"youtube_ingest video_pk={video_pk} video_id={video_id}",
            )
        except Exception:
            app.logger.warning("Exact media duration probe failed video_pk=%s", video_pk, exc_info=True)
            exact_media_duration = None
        if (
            demo_section_seconds is not None
            and exact_media_duration is not None
            and float(exact_media_duration) > float(demo_section_seconds)
        ):
            trimmed_path = _trim_demo_source_stream_copy(
                Path(local_path),
                max_seconds=float(demo_section_seconds),
                video_id=video_id,
            )
            _cleanup_download_path(Path(local_path))
            local_path = trimmed_path
            exact_media_duration = probe_exact_media_duration_seconds(
                local_path,
                context=f"youtube_ingest_demo_trim video_pk={video_pk} video_id={video_id}",
            )
        effective_duration_seconds = _demo_effective_duration_seconds(
            exact_media_duration,
            duration_seconds,
            demo_section_seconds,
        )
        if demo_section_seconds is not None:
            app.logger.info(
                "Demo ingest download video_id=%s download_path=%s failure_reason=%s "
                "proxy_bytes_downloaded=%s download_seconds=%s media_duration_seconds=%s "
                "transcription_minutes=%s",
                video_id,
                demo_download_metrics.get("download_path") or "unknown",
                demo_download_metrics.get("failure_reason") or "none",
                int(demo_download_metrics.get("proxy_bytes_downloaded") or 0),
                float(demo_download_metrics.get("download_seconds") or 0.0),
                round(float(exact_media_duration or 0.0), 3),
                round(float(effective_duration_seconds or 0.0) / 60.0, 3),
            )
        if bill_usage:
            _enforce_source_video_quota(owner_user_id, effective_duration_seconds)
        if not source_key:
            source_key = f"videos/{video_id}{local_path.suffix or '.mp4'}"
            if replace_existing_source:
                storage.put_file(local_path, source_key)
                purge_source_cache_for_video(video_id)
            else:
                put_file_for_owner(local_path, source_key, owner_user_id=owner_user_id)
        conn = get_db()
        try:
            updated = conn.execute(
                """
                UPDATE youtube_videos
                SET download_status = 'downloaded',
                    video_url = ?,
                    media_duration_seconds = ?,
                    downloaded_at = CURRENT_TIMESTAMP,
                    last_checked_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_user_id = ? AND brand_id = ?
                """,
                [build_storage_reference(source_key), exact_media_duration, video_pk, owner_user_id, brand_id],
            )
            if getattr(updated, "rowcount", 1) == 0:
                raise PermanentRenderJobError("YouTube ingest source scope changed before S3 upload completion.")
            conn.commit()
            try:
                record_lead_pipeline_event_for_scope(
                    owner_user_id=owner_user_id,
                    brand_id=brand_id,
                    video_pk=video_pk,
                    event_type="download_completed",
                    to_state="downloaded",
                    detail={
                        "video_pk": video_pk,
                        "video_id": video_id,
                        "job_id": job.get("id"),
                        "source_key": source_key,
                    },
                )
            except Exception as exc:
                app.logger.warning("Failed to record lead download event video_pk=%s job_id=%s: %s", video_pk, job.get("id"), exc)
        finally:
            conn.close()
        enqueue_preview_frame_job(
            owner_user_id=owner_user_id,
            brand_id=brand_id,
            video_pk=video_pk,
            source_key=source_key,
            duration_seconds=effective_duration_seconds,
            job_origin=job_origin,
            parent_job_id=str(job.get("id") or "") or None,
        )
        brand_language_settings = {"spoken_language": "auto", "caption_language": "same"}
        direct_english_translation = False
        if job_origin == GUEST_JOB_ORIGIN:
            settings_conn = get_db_readonly()
            try:
                brand_language_settings = get_brand_language_settings(settings_conn, brand_id)
            finally:
                settings_conn.close()
            direct_english_translation = (
                brand_language_settings["caption_language"] == "en"
                and brand_language_settings["spoken_language"] not in {"auto", "en"}
            )
        text_cache = (
            load_text_cache(video_id)
            if job_origin == GUEST_JOB_ORIGIN and not direct_english_translation
            else None
        )
        if text_cache and text_cache.get("full_text") and text_cache.get("segments"):
            transcript_text = str(text_cache.get("full_text") or "")
            segments = list(text_cache.get("segments") or [])
            detected_language = next(
                (str(segment.get("lang") or "").strip().lower() for segment in segments if segment.get("lang")),
                "",
            )
            transcript_text_en, segments_en = _english_track_for_brand(
                video_id=video_id,
                caption_language=brand_language_settings["caption_language"],
                detected_language=detected_language,
                segments=segments,
            )
            _set_job_progress(job["id"], stage="transcribing", message="Transcript cache hit.", status="processing")
            _save_transcript(
                video_id,
                full_text=transcript_text,
                segments=segments,
                detected_language=detected_language,
                full_text_en=transcript_text_en,
                segments_en=segments_en,
                owner_user_id=owner_user_id,
                duration_seconds=effective_duration_seconds,
                bill_usage=False,
            )
            app.logger.info("free_tool_text_cache transcript HIT video_id=%s video_pk=%s", video_id, video_pk)
        else:
            _set_job_progress(job["id"], stage="transcribing", message="Transcribing source audio.", status="processing")
            transcript_text, segments, detected_language, transcript_text_en, segments_en, engine_used = _brand_transcript_tracks(
                local_path,
                video_id=video_id,
                brand_id=brand_id,
                owner_user_id=owner_user_id,
                video_pk=video_pk,
                job_id=str(job["id"]),
                job_origin=job_origin,
                progress_cb=_transcription_progress_callback(
                    job["id"],
                    session_id=session_id,
                    user_id=owner_user_id,
                ),
            )
            _save_transcript(
                video_id,
                full_text=transcript_text,
                segments=segments,
                detected_language=detected_language,
                full_text_en=transcript_text_en,
                segments_en=segments_en,
                owner_user_id=owner_user_id,
                duration_seconds=effective_duration_seconds,
                bill_usage=bill_usage,
            )
            try:
                record_lead_pipeline_event_for_scope(
                    owner_user_id=owner_user_id,
                    brand_id=brand_id,
                    video_pk=video_pk,
                    event_type="transcript_completed",
                    to_state="downloaded",
                    detail={
                        "video_pk": video_pk,
                        "video_id": video_id,
                        "job_id": job.get("id"),
                        "source": "ingest_youtube",
                    },
                )
            except Exception as exc:
                app.logger.warning("Failed to record lead transcript event video_pk=%s job_id=%s: %s", video_pk, job.get("id"), exc)
        try:
            enqueue_auto_result = generation.enqueue_auto_suggest_render_job_after_transcript(
                owner_user_id=owner_user_id,
                brand_id=brand_id,
                video_pk=video_pk,
                video_id=video_id,
                job_origin=job_origin,
                ingest_source=ingest_source,
                admin_job_metadata=(
                    {
                        key: payload.get(key)
                        for key in ("job_origin", "made_by_admin", "quota_exempt", "acting_admin_id", "admin_operation_kind")
                        if payload.get(key) is not None
                    }
                    if quota_exempt
                    else None
                ),
            )
            if enqueue_auto_result:
                app.logger.info(
                    "auto_suggest_render_enqueue video_id=%s video_pk=%s kind=%s job_id=%s",
                    video_id,
                    video_pk,
                    enqueue_auto_result.get("kind"),
                    (enqueue_auto_result.get("job") or {}).get("id"),
                )
        except Exception as exc:
            app.logger.warning("Failed to enqueue auto_suggest_render video_pk=%s: %s", video_pk, exc)
        clip_start, clip_end, clip_title, excerpt = _suggest_clip(segments, effective_duration_seconds)
        enqueue_preview_frame_job(
            owner_user_id=owner_user_id,
            brand_id=brand_id,
            video_pk=video_pk,
            source_key=source_key,
            duration_seconds=effective_duration_seconds,
            clip_start_seconds=clip_start,
            clip_end_seconds=clip_end,
            job_origin=job_origin,
            parent_job_id=str(job.get("id") or "") or None,
        )
        result = {
            "stage": "ready",
            "message": "Ready to review.",
            "video_pk": video_pk,
            "video_id": video_id,
            "clip_start_seconds": clip_start,
            "clip_end_seconds": clip_end,
            "clip_title": clip_title,
            "excerpt": excerpt,
            "source_url": build_storage_reference(source_key),
            "demo_source_max_seconds": int(demo_section_seconds) if demo_section_seconds else None,
            "demo_partial_download_used": demo_partial_download_used,
            "demo_partial_download_fallback": demo_partial_fallback,
            "demo_download_path": demo_download_metrics.get("download_path") or None,
            "demo_download_failure_reason": demo_download_metrics.get("failure_reason") or None,
            "demo_proxy_bytes_downloaded": int(demo_download_metrics.get("proxy_bytes_downloaded") or 0),
            "demo_download_seconds": float(demo_download_metrics.get("download_seconds") or 0.0),
            "demo_transcription_minutes": round(float(effective_duration_seconds or 0.0) / 60.0, 3)
            if demo_section_seconds is not None
            else None,
        }
        _set_quick_session_state(
            session_id,
            status=STATUS_REVIEW,
            video_pk=video_pk,
            video_id=video_id,
            clip_start_seconds=clip_start,
            clip_end_seconds=clip_end,
            clip_title=clip_title,
            result=result,
        )
        return result
    finally:
        try:
            local_path.unlink(missing_ok=True)
            local_path.parent.rmdir()
        except Exception:
            pass


def _execute_transcribe_upload_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    payload = job.get("payload") or {}
    session_id = str(payload.get("quick_session_id") or "").strip()
    video_id = str(payload.get("video_id") or "").strip()
    source_key = str(payload.get("source_key") or "").strip()
    video_pk = int(payload.get("video_pk"))
    owner_user_id = str(job["user_id"])
    brand_id = str(payload.get("brand_id") or "").strip()
    duration_seconds = payload.get("duration_seconds")
    job_origin = str(payload.get("job_origin") or "").strip()
    ingest_source = str(payload.get("ingest_source") or "").strip()
    quota_exempt = bool(payload.get("quota_exempt")) or is_transcription_quota_exempt_user(owner_user_id)
    bill_usage = not quota_exempt and not _is_unconverted_discovery_demo_transcription(
        owner_user_id=owner_user_id,
        brand_id=brand_id,
        video_pk=video_pk,
        job_origin=job_origin,
    )
    if bill_usage:
        _enforce_source_video_quota(owner_user_id, duration_seconds)
    _set_quick_session_state(session_id, status=STATUS_INGESTING)
    _update_upload_session_progress(
        session_id,
        user_id=owner_user_id,
        transcript={"status": "processing", "message": "Preparing your transcript...", "percent": 5},
    )
    _set_job_progress(job["id"], stage="uploaded", message="Preparing your video.", status="processing")
    source_path, is_temp = _resolve_source_video(video_id, video_pk=video_pk)
    if not source_path or not source_path.exists():
        raise PermanentRenderJobError("Uploaded source file could not be found.")
    try:
        get_or_backfill_media_duration_seconds(video_pk, video_id, source_path=source_path)
        _set_job_progress(job["id"], stage="transcribing", message="Preparing your transcript.", status="processing")
        transcript_text, segments, detected_language, transcript_text_en, segments_en, engine_used = _brand_transcript_tracks(
            source_path,
            video_id=video_id,
            brand_id=brand_id,
            owner_user_id=owner_user_id,
            video_pk=video_pk,
            job_id=str(job["id"]),
            job_origin=job_origin,
            progress_cb=_transcription_progress_callback(
                job["id"],
                session_id=session_id,
                user_id=owner_user_id,
            ),
        )
        _save_transcript(
            video_id,
            full_text=transcript_text,
            segments=segments,
            detected_language=detected_language,
            full_text_en=transcript_text_en,
            segments_en=segments_en,
            owner_user_id=owner_user_id,
            duration_seconds=duration_seconds,
            bill_usage=bill_usage,
        )
        try:
            enqueue_auto_result = generation.enqueue_auto_suggest_render_job_after_transcript(
                owner_user_id=owner_user_id,
                brand_id=brand_id,
                video_pk=video_pk,
                video_id=video_id,
                job_origin=job_origin,
                ingest_source=ingest_source,
                admin_job_metadata=(
                    {
                        key: payload.get(key)
                        for key in ("job_origin", "made_by_admin", "quota_exempt", "acting_admin_id", "admin_operation_kind")
                        if payload.get(key) is not None
                    }
                    if quota_exempt
                    else None
                ),
            )
            if enqueue_auto_result:
                app.logger.info(
                    "auto_suggest_render_enqueue video_id=%s video_pk=%s kind=%s job_id=%s",
                    video_id,
                    video_pk,
                    enqueue_auto_result.get("kind"),
                    (enqueue_auto_result.get("job") or {}).get("id"),
                )
        except Exception as exc:
            app.logger.warning("Failed to enqueue auto_suggest_render video_pk=%s: %s", video_pk, exc)
        clip_start, clip_end, clip_title, excerpt = _suggest_clip(segments, duration_seconds)
        conn = get_db()
        try:
            conn.execute(
                """
                UPDATE youtube_videos
                SET download_status = 'downloaded',
                    downloaded_at = CURRENT_TIMESTAMP,
                    last_checked_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                [video_pk],
            )
            conn.commit()
            try:
                record_lead_pipeline_event_for_scope(
                    owner_user_id=owner_user_id,
                    brand_id=brand_id,
                    video_pk=video_pk,
                    event_type="transcript_completed",
                    to_state="downloaded",
                    detail={
                        "video_pk": video_pk,
                        "video_id": video_id,
                        "job_id": job.get("id"),
                        "source": "transcribe_upload",
                    },
                )
            except Exception as exc:
                app.logger.warning("Failed to record lead transcript event video_pk=%s job_id=%s: %s", video_pk, job.get("id"), exc)
        finally:
            conn.close()
        if source_key and brand_id:
            enqueue_preview_frame_job(
                owner_user_id=owner_user_id,
                brand_id=brand_id,
                video_pk=video_pk,
                source_key=source_key,
                duration_seconds=duration_seconds,
                clip_start_seconds=clip_start,
                clip_end_seconds=clip_end,
                job_origin=str(payload.get("job_origin") or "").strip() or None,
                parent_job_id=str(job.get("id") or "") or None,
            )
        result = {
            "stage": "ready",
            "message": "Ready to review.",
            "video_pk": video_pk,
            "video_id": video_id,
            "clip_start_seconds": clip_start,
            "clip_end_seconds": clip_end,
            "clip_title": clip_title,
            "excerpt": excerpt,
        }
        _set_quick_session_state(
            session_id,
            video_pk=video_pk,
            video_id=video_id,
            clip_start_seconds=clip_start,
            clip_end_seconds=clip_end,
            clip_title=clip_title,
        )
        _update_upload_session_progress(
            session_id,
            user_id=owner_user_id,
            transcript={"status": "completed", "message": "Transcript ready.", "percent": 100},
            clip_updates={
                "video_pk": video_pk,
                "video_id": video_id,
                "clip_start_seconds": clip_start,
                "clip_end_seconds": clip_end,
                "clip_title": clip_title,
            },
        )
        return result
    finally:
        _cleanup_resolved_source_video(source_path, is_temp)


def _execute_normalize_upload_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    payload = job.get("payload") or {}
    session_id = str(payload.get("quick_session_id") or "").strip()
    video_id = str(payload.get("video_id") or "").strip()
    source_key = str(payload.get("source_key") or "").strip()
    video_pk = int(payload.get("video_pk") or 0)
    owner_user_id = str(payload.get("owner_user_id") or job.get("user_id") or "").strip()
    brand_id = str(payload.get("brand_id") or "").strip()
    duration_seconds = payload.get("duration_seconds")
    if not video_id or not source_key or not video_pk or not owner_user_id or not brand_id:
        app.logger.warning(
            "normalize fallback job_id=%s video_id=%s key=%s error=missing-payload",
            job.get("id"),
            video_id,
            source_key,
        )
        return {"normalized": False, "reason": "missing-payload"}

    storage = get_media_storage()
    source_path = None
    try:
        def enqueue_preview(preview_source_key: str) -> Dict[str, Any]:
            try:
                return enqueue_preview_frame_job(
                    owner_user_id=owner_user_id,
                    brand_id=brand_id,
                    video_pk=video_pk,
                    source_key=preview_source_key,
                    duration_seconds=duration_seconds,
                    job_origin=str(payload.get("job_origin") or "").strip() or None,
                    parent_job_id=str(job.get("id") or "") or None,
                )
            except Exception as preview_exc:
                app.logger.warning(
                    "preview enqueue skipped after normalize job_id=%s video_id=%s key=%s error=%s",
                    job.get("id"),
                    video_id,
                    preview_source_key,
                    preview_exc,
                )
                return {"kind": "error", "error": str(preview_exc)}

        def handle_normalize_progress(percent: int) -> None:
            _update_upload_session_progress(
                session_id,
                user_id=owner_user_id,
                normalize={
                    "status": "processing",
                    "message": "Preparing your video on the server...",
                    "percent": _normalize_percent_payload(percent),
                },
            )

        _update_upload_session_progress(
            session_id,
            user_id=owner_user_id,
            normalize={"status": "processing", "message": "Preparing your video on the server...", "percent": 0},
        )
        source_path = resolve_s3_source_video_cached(video_id, source_key, storage=storage)
        if not source_path:
            raise PermanentRenderJobError("Uploaded source file could not be found in S3.")
        new_key = normalize_s3_source_video_for_upload(
            video_id,
            source_key,
            Path(source_path),
            target_key=source_key,
            log=app.logger,
            progress_callback=handle_normalize_progress,
            owner_user_id=owner_user_id,
        )
        if not new_key:
            _update_upload_session_progress(
                session_id,
                user_id=owner_user_id,
                normalize={"status": "completed", "message": "Video preparation finished.", "percent": 100},
            )
            return {
                "normalized": False,
                "reason": "already-streamable-or-fallback",
                "db_field": "youtube_videos.video_url",
                "preview": enqueue_preview(source_key),
            }
        conn = get_db()
        try:
            updated = conn.execute(
                """
                UPDATE youtube_videos
                SET video_url = ?
                WHERE id = ? AND owner_user_id = ? AND brand_id = ?
                """,
                [build_storage_reference(new_key), video_pk, owner_user_id, brand_id],
            )
            if getattr(updated, "rowcount", 1) == 0:
                raise PermanentRenderJobError("Upload normalize source scope changed before completion.")
            conn.commit()
        finally:
            conn.close()
        _update_upload_session_progress(
            session_id,
            user_id=owner_user_id,
            normalize={"status": "completed", "message": "Video preparation finished.", "percent": 100},
        )
        return {
            "normalized": True,
            "source_key": source_key,
            "streamable_key": new_key,
            "db_field": "youtube_videos.video_url",
            "preview": enqueue_preview(new_key),
        }
    except PermanentRenderJobError:
        raise
    except Exception as exc:
        app.logger.warning(
            "normalize fallback job_id=%s video_id=%s key=%s error=%s",
            job.get("id"),
            video_id,
            source_key,
            exc,
        )
        _update_upload_session_progress(
            session_id,
            user_id=owner_user_id,
            normalize={"status": "fallback", "message": "Video preparation finished.", "percent": 100},
        )
        return {
            "normalized": False,
            "reason": "fallback",
            "source_key": source_key,
            "db_field": "youtube_videos.video_url",
            "preview": enqueue_preview(source_key),
        }
    finally:
        _cleanup_resolved_source_video(
            Path(source_path) if source_path else None,
            bool(source_path) and getattr(storage, "backend_name", "local") != "local",
        )


def _execute_preview_frame_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    payload = job.get("payload") or {}
    video_pk = int(payload.get("video_pk") or 0)
    video_id = str(payload.get("video_id") or "").strip()
    source_key = str(payload.get("source_key") or "").strip().lstrip("/")
    owner_user_id = str(payload.get("owner_user_id") or "").strip()
    brand_id = str(payload.get("brand_id") or "").strip()
    duration_seconds = payload.get("duration_seconds")
    clip_start_seconds = payload.get("clip_start_seconds")
    clip_end_seconds = payload.get("clip_end_seconds")
    if not video_pk or not video_id or not source_key or not owner_user_id or not brand_id:
        raise PermanentRenderJobError("Preview frame job is missing its scoped source.")
    if str(job.get("user_id") or "").strip() != owner_user_id:
        raise PermanentRenderJobError("Preview frame job user scope does not match payload.")

    expected_prefix = f"videos/{video_id}."
    if not source_key.startswith(expected_prefix) or "/" in source_key[len("videos/") :]:
        raise PermanentRenderJobError("Preview frame source key does not match the scoped video.")

    conn = get_db_readonly()
    try:
        row = conn.execute(
            """
            SELECT video_id, video_url, duration_seconds
            FROM youtube_videos
            WHERE id = ? AND owner_user_id = ? AND brand_id = ?
            """,
            [video_pk, owner_user_id, brand_id],
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise PermanentRenderJobError("Preview frame source was not found in tenant scope.")
    row_video_id = str(row[0] or "").strip()
    row_source = str(row[1] or "").strip()
    if row_video_id != video_id:
        raise PermanentRenderJobError("Preview frame source video changed before processing.")
    if is_storage_reference(row_source) and storage_reference_key(row_source) != source_key:
        raise PermanentRenderJobError("Preview frame source key changed before processing.")
    if duration_seconds is None:
        duration_seconds = row[2]

    storage = get_media_storage()
    source_path = None
    try:
        source_path = resolve_s3_source_video_cached(video_id, source_key, storage=storage)
        if not source_path:
            raise PermanentRenderJobError("Preview frame source file could not be found in S3.")
        with app.app_context():
            preview_path = generation._ensure_preview_frame(video_id, Path(source_path), duration_seconds)
            if not preview_path:
                raise RuntimeError("Preview frame was not created.")
            track_path = generation._ensure_preview_face_track(
                video_id,
                Path(source_path),
                clip_start_seconds,
                clip_end_seconds,
                duration_seconds,
            )
            applied_crop = generation._maybe_apply_face_centered_default_crop(
                video_row_id=video_pk,
                video_id=video_id,
                owner_user_id=owner_user_id,
                brand_id=brand_id,
                preview_metadata=generation._load_preview_frame_metadata(video_id),
            )
        return {
            "video_pk": video_pk,
            "video_id": video_id,
            "source_key": source_key,
            "preview_path": str(preview_path),
            "metadata_path": str(generation._preview_frame_metadata_path(video_id)),
            "track_path": str(track_path) if track_path else None,
            "track_smooth_path": (
                str(generation._preview_face_track_smooth_path(video_id, clip_start_seconds, clip_end_seconds))
                if track_path and generation._preview_face_track_smooth_path(video_id, clip_start_seconds, clip_end_seconds).exists()
                else None
            ),
            "crop_applied": bool(applied_crop),
        }
    finally:
        _cleanup_resolved_source_video(
            Path(source_path) if source_path else None,
            bool(source_path) and getattr(storage, "backend_name", "local") != "local",
        )


def _execute_render_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    from app.video_shorts.services.render_jobs import validate_render_job_scope
    validate_render_job_scope(job)
    payload = job.get("payload") or {}
    video_pk = int(payload.get("video_pk"))
    plan_index = int(payload.get("plan_index"))
    title = str(payload.get("title") or "").strip()
    user, brand = _load_user_context(job["user_id"], payload.get("brand_id"))
    with clean_job_context(
        app,
        request_path=f"/video_shorts/generate/{video_pk}/autoclip",
        request_method="POST",
        request_data={
            "plan_index": str(plan_index),
            "title": title,
            "_queued_job": "1",
            "_regenerate_job": "1" if payload.get("regenerate") else "",
            "_render_settings_hash": str(payload.get("render_settings_hash") or ""),
            "_render_settings_options": json.dumps(payload.get("options") or {}, separators=(",", ":")),
            "_discovery_demo_job": "1" if str(payload.get("job_origin") or "").strip() == "discovery_demo" else "",
            "_discovery_fill_fallback": "1" if bool(payload.get("discovery_fill_fallback")) else "",
        },
        request_headers={"X-Requested-With": "XMLHttpRequest"},
        g_values={
            "vs_current_user": user,
            "vs_current_brand": brand,
            # Only the durable worker may ask the route to consume a frozen,
            # server-built render settings snapshot.
            "vs_render_worker_job": job,
        },
    ):
        try:
            completed = _render_job_completion_from_assets(job)
            if completed:
                return completed
            guarded = _acquire_render_mutation_guard(video_pk, plan_index)
            result = guarded if guarded is not None else generation.autoclip_video(video_pk)
        finally:
            generation._release_youtube_clip_mutation_lease()
        status_code, response_payload = _normalize_response(result)
    if status_code >= 500:
        raise RuntimeError(response_payload.get("message") or "Render job failed.")
    if status_code >= 400:
        raise PermanentRenderJobError(response_payload.get("message") or "Render job failed.")
    if not response_payload.get("success"):
        raise RuntimeError(response_payload.get("message") or "Render job returned unsuccessful response.")
    return response_payload


def _enqueue_cover_candidate_precompute(job: Dict[str, Any], result: Dict[str, Any]) -> None:
    payload = job.get("payload") or {}
    if str(payload.get("job_origin") or "").strip() == GUEST_JOB_ORIGIN:
        return
    clip_filename = str(result.get("clip_filename") or "").strip()
    source_video_id = str(payload.get("source_video_id") or "").strip()
    brand_id = str(payload.get("brand_id") or "").strip()
    if not clip_filename or not source_video_id or not brand_id:
        return
    from app.video_shorts.services.clip_covers import find_generated_video_id

    generated_id = find_generated_video_id(
        owner_user_id=str(job["user_id"]), brand_id=brand_id,
        video_pk=int(payload["video_pk"]), source_video_id=source_video_id,
        clip_filename=clip_filename,
    )
    if not generated_id:
        logger.warning("Cover candidate precompute target missing render_job=%s", job.get("id"))
        return
    render_jobs.enqueue_worker_job(
        user_id=str(job["user_id"]),
        job_type=JOB_TYPE_PREPARE_COVER_CANDIDATES,
        payload={
            "generated_video_id": int(generated_id),
            "video_pk": int(payload["video_pk"]),
            "brand_id": brand_id,
            "job_origin": str(payload.get("job_origin") or "").strip() or render_jobs.AUTO_RENDER_JOB_ORIGIN,
            "parent_job_id": str(job.get("id") or "").strip() or None,
        },
        input_hash=f"cover-candidates:{job.get('id')}:{generated_id}",
        max_attempts=2,
        priority=-100,
    )


def _execute_cover_candidate_precompute_job(job: Dict[str, Any]) -> Dict[str, Any]:
    payload = job.get("payload") or {}
    from app.video_shorts.services.ai_covers import phase2_candidate_frames

    result = phase2_candidate_frames(
        owner=str(job["user_id"]), brand=str(payload["brand_id"]),
        generated_id=int(payload["generated_video_id"]), video_pk=int(payload["video_pk"]),
    )
    return {
        "generated_video_id": int(payload["generated_video_id"]),
        "candidate_cache_hit": bool(result.get("candidate_cache_hit")),
        "elapsed_ms": int(result.get("elapsed_ms") or 0),
        "candidate_count": len(result.get("candidates") or []),
    }


def _execute_publish_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    payload = job.get("payload") or {}
    if payload.get("youtube_schedule_id"):
        user, brand = _load_user_context(job["user_id"], payload.get("brand_id"))
        with clean_job_context(
            app,
            request_path="/video_shorts/youtube/deferred",
            request_method="POST",
            g_values={"vs_current_user": user, "vs_current_brand": brand},
        ):
            return youtube_scheduling.execute_scheduled_upload(payload["youtube_schedule_id"])
    session_id = str(payload.get("quick_session_id") or "").strip()
    video_pk = int(payload.get("video_pk"))
    video_id = str(payload.get("video_id") or "").strip()
    clip_filename = str(payload.get("clip_filename") or "").strip()
    title = str(payload.get("title") or "Short").strip()[:100] or "Short"
    description = str(payload.get("description") or title).strip()
    target = str(payload.get("target") or "").strip().lower()
    publish_at_iso = payload.get("publish_at_iso")
    publish_at_local = payload.get("publish_at_local")
    user, brand = _load_user_context(job["user_id"], payload.get("brand_id"))
    brand_id = (brand or {}).get("id")
    _set_quick_session_state(session_id, status=STATUS_PUBLISHING)
    _set_job_progress(job["id"], stage="queued", message="Publish queued.", status="queued")

    from app.video_shorts.services.media_access import authorize_file
    authorize_file(clip_filename, owner_user_id=user.get("id"), brand_id=brand_id, video_pk=video_pk)

    clip_path = generation._resolve_short_path_for_processing(clip_filename)
    if not clip_path or not clip_path.exists():
        raise PermanentRenderJobError("Short file could not be found for publishing.")

    if target == "youtube":
        if not has_refresh_token(user.get("id"), brand_id=brand_id):
            raise PermanentRenderJobError("Connect YouTube first.")
        _set_job_progress(job["id"], stage="uploading", message="Uploading to YouTube.", status="processing")
        try:
            response = youtube_scheduling.schedule_youtube_upload(
                video_path=str(clip_path),
                title=title,
                description=description,
                publish_at=publish_at_iso,
                privacy_status="private",
                user_id=user.get("id"),
                brand_id=brand_id,
                video_pk=video_pk, plan_index="1", publish_at_local=publish_at_local, clip_filename=clip_filename,
            ) or {}
        except Exception as exc:
            if "invalid_grant" in str(exc):
                raise PermanentRenderJobError("YouTube connection is invalid. Reconnect and try again.") from exc
            raise
        youtube_id = response.get("id")
        publish_status = response["status"]
        with clean_job_context(
            app,
            request_path="/video_shorts/shorts/quick",
            request_method="POST",
            g_values={"vs_current_user": user, "vs_current_brand": brand},
        ):
            generation._update_plan_entry_publish_state(
                video_pk=video_pk,
                plan_index="1",
                filename=clip_filename,
                publish_status=publish_status,
                publish_at_local=publish_at_local,
                publish_at_iso=publish_at_iso,
                title=title,
                description=description,
                youtube_id=youtube_id,
            )
        return {
            "target": "youtube",
            "status": publish_status,
            "message": "YouTube publish submitted.",
            "youtube_id": youtube_id,
            "publish_at": publish_at_iso,
        }

    if target == "instagram":
        try:
            instagram_creds = get_instagram_credentials(user.get("id")) or {}
        except InstagramTokenStoreError as exc:
            raise PermanentRenderJobError("Connect Instagram first.") from exc
        if not instagram_creds or not generation._validate_instagram_connection(instagram_creds):
            raise PermanentRenderJobError("Connect Instagram first.")
        _set_job_progress(job["id"], stage="queueing", message="Queueing Instagram publish.", status="processing")
        plan_entries = generation._load_plan_entries(
            video_id,
            video_pk=payload.get("video_pk"),
            owner_user_id=job.get("user_id"),
            brand_id=payload.get("brand_id"),
        ) or []
        target_entry = plan_entries[0] if plan_entries else {}
        queue_id = enqueue_instagram_clip(
            user_id=user.get("id"),
            video_id=video_id,
            plan_index=str(target_entry.get("plan_index") or 1),
            clip_filename=clip_filename,
            caption_text=(target_entry.get("ig_caption") or target_entry.get("yt_description") or description or title),
            publish_at_iso=publish_at_iso or (datetime.utcnow().isoformat() + "Z"),
            instagram_business_account_id=instagram_creds.get("instagram_business_account_id"),
            instagram_username=instagram_creds.get("instagram_username"),
            youtube_video_id=video_id,
            youtube_short_id=target_entry.get("yt_video_id"),
            plan_title=target_entry.get("title") or target_entry.get("yt_title") or title,
            media_type="reel",
            force_requeue=False,
            caption_from_youtube_description=not bool(target_entry.get("ig_caption")),
        )
        return {
            "target": "instagram",
            "status": "scheduled" if publish_at_iso else "queued",
            "message": "Instagram publish queued.",
            "queue_id": queue_id,
            "publish_at": publish_at_iso,
            "media_type": "reel",
        }

    raise PermanentRenderJobError("Unsupported publish target.")


def _execute_instagram_comment_webhook_job(app, job: Dict[str, Any]) -> Dict[str, Any]:
    return process_instagram_comment_webhook_job(job.get("payload") or {})


def _process_next_job(
    app,
    worker_id: str,
    *,
    job_type: Optional[str] = None,
    customer_only: bool = False,
    discovery_only: bool = False,
    exclude_job_types: Optional[Tuple[str, ...]] = None,
) -> bool:
    if _worker_should_wait_before_claim(app):
        return False
    job = claim_next_job(
        worker_id,
        job_type=job_type,
        customer_only=customer_only,
        discovery_only=discovery_only,
        exclude_job_types=exclude_job_types,
    )
    if not job:
        return False
    if job.get("type") == JOB_TYPE_TRANSCRIPTION_LAB:
        from app.video_shorts.services.transcription_lab import customer_work_active

        if customer_work_active():
            requeue_job(job["id"], "Deferred while customer work is active")
            return True
    if job.get("type") == JOB_TYPE_RENDER_SHORT:
        _update_plan_status(job, "processing")
        render_timing.begin(job)
    try:
        if job.get("type") == JOB_TYPE_INGEST_YOUTUBE:
            result = _execute_ingest_youtube_job(app, job)
        elif job.get("type") == JOB_TYPE_AUTO_SUGGEST_RENDER:
            _set_job_progress(
                job["id"],
                stage="finding_clips",
                message="Finding the best clips.",
                status="processing",
            )
            result = generation.execute_auto_suggest_render_job(job.get("payload") or {})
        elif job.get("type") == JOB_TYPE_ADMIN_PROXY_TRANSCRIPT:
            result = _execute_admin_proxy_transcript_job(app, job)
        elif job.get("type") == JOB_TYPE_NICHE_CAPTION_ARCHIVE:
            result = _execute_niche_caption_archive_job(app, job)
        elif job.get("type") == JOB_TYPE_NICHE_SHORT_IDEAS:
            result = _execute_niche_short_ideas_job(app, job)
        elif job.get("type") == JOB_TYPE_NICHE_BUILD:
            result = _execute_niche_build_job(app, job)
        elif job.get("type") == JOB_TYPE_NICHE_JUDGE_TEST:
            with render_job_heartbeat(job["id"], worker_id):
                result = _execute_niche_judge_test_job(job)
        elif job.get("type") == JOB_TYPE_NICHE_AUDIT:
            with render_job_heartbeat(job["id"], worker_id):
                result = _execute_niche_audit_job(job)
        elif job.get("type") == JOB_TYPE_NORMALIZE_UPLOAD:
            result = _execute_normalize_upload_job(app, job)
        elif job.get("type") == JOB_TYPE_PREVIEW_FRAME:
            result = _execute_preview_frame_job(app, job)
        elif job.get("type") == JOB_TYPE_TRANSCRIBE_UPLOAD:
            result = _execute_transcribe_upload_job(app, job)
        elif job.get("type") == JOB_TYPE_TRANSCRIPTION_LAB:
            from app.video_shorts.services.transcription_lab import execute_run

            result = execute_run(job.get("payload") or {})
        elif job.get("type") == JOB_TYPE_PUBLISH_SHORT:
            result = _execute_publish_job(app, job)
        elif job.get("type") == JOB_TYPE_INSTAGRAM_COMMENT_WEBHOOK:
            result = _execute_instagram_comment_webhook_job(app, job)
        elif job.get("type") == JOB_TYPE_ENRICH_DISCOVERY_EMAILS:
            result = enrich_discovery_email_batch({**(job.get("payload") or {}), "job_id": job.get("id")})
        elif job.get("type") == JOB_TYPE_ENRICH_AUTOPILOT_DISCOVERY_EMAILS:
            result = enrich_autopilot_discovery_email_batch(job.get("payload") or {})
        elif job.get("type") == JOB_TYPE_PURGE_VIDEO:
            from app.video_shorts.services.video_deletion import execute_video_purge_job

            result = execute_video_purge_job(job.get("payload") or {})
        elif job.get("type") == JOB_TYPE_GENERATE_COVER:
            from app.video_shorts.services.clip_covers import generate_cover

            result = generate_cover(job.get("payload") or {})
        elif job.get("type") == JOB_TYPE_PREPARE_COVER_CANDIDATES:
            result = _execute_cover_candidate_precompute_job(job)
        else:
            with render_job_heartbeat(job["id"], worker_id):
                result = _execute_render_job(app, job)
        try:
            timing_json = render_timing.terminal_payload() if job.get("type") == JOB_TYPE_RENDER_SHORT else None
            _log_discovery_render_metrics(app, job, timing_json, status="done")
            mark_job_done(job["id"], result, timing_json=timing_json)
            if job.get("type") == JOB_TYPE_NICHE_BUILD:
                from app.video_shorts.services.brand_owned_niches import (
                    enqueue_pending_niche_build_after_completion,
                )

                niche_id = str((job.get("payload") or {}).get("niche_id") or "").strip()
                if niche_id:
                    enqueue_pending_niche_build_after_completion(niche_id)
            if job.get("type") == JOB_TYPE_RENDER_SHORT:
                render_timing.clear()
        except Exception:
            app.logger.exception("Failed to mark job done job_id=%s type=%s", job.get("id"), job.get("type"))
            raise
        if job.get("type") == JOB_TYPE_RENDER_SHORT:
            try:
                finalize_job_success(job["id"])
            except Exception:
                app.logger.exception("Render job finalize failed after done job_id=%s", job.get("id"))
            try:
                _enqueue_cover_candidate_precompute(job, result)
            except Exception:
                app.logger.warning(
                    "Cover candidate precompute enqueue failed render_job=%s",
                    job.get("id"), exc_info=True,
                )
            payload = job.get("payload") or {}
            if str(payload.get("job_origin") or "").strip() == GUEST_JOB_ORIGIN:
                source_video_id = str(payload.get("source_video_id") or "").strip()
                if source_video_id:
                    try:
                        purge_source_cache_for_video(source_video_id)
                        app.logger.info(
                            "guest source_cache purged after render job_id=%s video_id=%s",
                            job.get("id"),
                            source_video_id,
                        )
                    except Exception:
                        app.logger.warning(
                            "guest source_cache purge failed job_id=%s video_id=%s",
                            job.get("id"),
                            source_video_id,
                            exc_info=True,
                        )
            quick_session_id = str((job.get("payload") or {}).get("quick_session_id") or "").strip()
            if quick_session_id:
                _set_quick_session_state(
                    quick_session_id,
                    status=STATUS_DONE,
                    render_job_id=job.get("id"),
                    result=result,
                )
        elif job.get("type") == JOB_TYPE_PUBLISH_SHORT:
            quick_session_id = str((job.get("payload") or {}).get("quick_session_id") or "").strip()
            if quick_session_id:
                quick_session = get_session(quick_session_id, user_id=job.get("user_id")) or {}
                existing_result = quick_session.get("result") or {}
                _set_quick_session_state(
                    quick_session_id,
                    status=STATUS_DONE,
                    publish_job_id=job.get("id"),
                    result={**existing_result, "publish": result},
                )
        return True
    except PermanentRenderJobError as exc:
        _mark_job_terminal_failure(job, str(exc))
        return True
    except MediaSubprocessTimeoutError as exc:
        _mark_job_terminal_failure(job, _user_facing_timeout_message(job))
        return True
    except MediaSubprocessStartError as exc:
        app.logger.exception(
            "Media process could not start; failing without retry job_id=%s type=%s errno=%s",
            job.get("id"),
            job.get("type"),
            exc.errno,
        )
        _mark_job_terminal_failure(job, _user_facing_terminal_media_message(job, exc))
        return True
    except YoutubeQuotaCapExceeded as exc:
        deferred_until = next_quota_resume_at()
        mark_job_deferred(job["id"], str(exc), deferred_until)
        app.logger.info(
            "Niche job deferred for YouTube quota job_id=%s type=%s deferred_until=%s",
            job.get("id"), job.get("type"), deferred_until.isoformat(),
        )
        return True
    except Exception as exc:
        try:
            _alert_customer_ingest_bot_check(job, exc)
        except Exception:
            app.logger.exception(
                "Customer ingest bot-check alert failed job_id=%s",
                job.get("id"),
            )
        if job.get("type") == JOB_TYPE_RENDER_SHORT and _is_oom_killed_media_process(exc):
            if _discovery_oom_fallback_available(job):
                render_timing.set_metadata(discovery_retry_used=True)
                timing_accumulator = render_timing.retry_accumulator()
                _log_discovery_render_metrics(app, job, render_timing.terminal_payload(), status="oom_retry")
                fallback_payload = dict(job.get("payload") or {})
                fallback_payload["discovery_fill_fallback"] = True
                update_job_payload(job["id"], fallback_payload)
                _update_plan_status(job, "queued")
                requeue_job(
                    job["id"],
                    "Discovery Auto render was killed by the OS; retrying once with single-Fill fallback.",
                    timing_accumulator=timing_accumulator,
                )
                app.logger.warning(
                    "Discovery render OOM fallback queued job_id=%s retry_flag=true",
                    job.get("id"),
                )
                render_timing.clear()
                return True
            app.logger.exception(
                "Render job killed by the OS; failing without retry job_id=%s",
                job.get("id"),
            )
            _log_discovery_render_metrics(app, job, render_timing.terminal_payload(), status="oom_failed")
            _mark_job_terminal_failure(
                job,
                "Render process was killed by the OS (out of memory).",
                notify_admin=True,
            )
            return True
        if isinstance(exc, FileNotFoundError) or (isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC):
            app.logger.exception(
                "Job failed without retry job_id=%s type=%s error=%s",
                job.get("id"),
                job.get("type"),
                exc,
            )
            _mark_job_terminal_failure(job, _user_facing_terminal_media_message(job, exc))
            return True
        latest = get_job(job["id"]) or job
        if int(latest.get("attempts") or 0) >= int(latest.get("max_attempts") or 1):
            app.logger.exception(
                "Job failed after max attempts job_id=%s type=%s error=%s",
                latest.get("id"),
                latest.get("type"),
                exc,
            )
            _mark_job_terminal_failure(
                latest,
                _user_facing_terminal_media_message(latest, exc),
                notify_admin=True,
            )
        else:
            if latest.get("type") == JOB_TYPE_RENDER_SHORT:
                _update_plan_status(latest, "queued")
            timing_accumulator = render_timing.retry_accumulator() if latest.get("type") == JOB_TYPE_RENDER_SHORT else None
            requeue_job(job["id"], str(exc), timing_accumulator=timing_accumulator)
            if latest.get("type") == JOB_TYPE_RENDER_SHORT:
                render_timing.clear()
        return True


def process_next_job(
    app,
    worker_id: str,
    *,
    job_type: Optional[str] = None,
    customer_only: bool = False,
    discovery_only: bool = False,
    exclude_job_types: Optional[Tuple[str, ...]] = None,
) -> bool:
    with clean_job_context(app):
        return _process_next_job(
            app,
            worker_id,
            job_type=job_type,
            customer_only=customer_only,
            discovery_only=discovery_only,
            exclude_job_types=exclude_job_types,
        )


def _render_job_completion_from_assets(job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Recover a render only when this exact job wrote both lifecycle and asset rows."""
    payload = job.get("payload") or {}
    source_video_id = str(payload.get("source_video_id") or "").strip()
    brand_id = str(payload.get("brand_id") or "").strip()
    try:
        plan_index = int(payload.get("plan_index"))
    except (TypeError, ValueError):
        return None
    if not source_video_id or not brand_id or not job.get("user_id"):
        return None
    conn = get_db_readonly()
    try:
        rows = conn.execute(
            """
            SELECT gv.clip_filename,
                   gv.output_filename,
                   gv.raw_plan_entry_json,
                   gv.generation_status,
                   a.file_key,
                   a.size_bytes,
                   a.status
            FROM shorts_generated_videos gv
            LEFT JOIN shorts_storage_assets a
              ON a.file_key = gv.storage_file_key
             AND CAST(a.user_id AS VARCHAR) = CAST(gv.user_id AS VARCHAR)
             AND a.brand_id IS NOT DISTINCT FROM gv.brand_id
            WHERE CAST(gv.user_id AS VARCHAR) = ?
              AND gv.brand_id = ?
              AND CAST(gv.source_video_id AS VARCHAR) = ?
            ORDER BY gv.updated_at DESC
            """,
            [str(job["user_id"]), brand_id, source_video_id],
        ).fetchall()
    finally:
        conn.close()
    recovered_entry = None
    clip_filename = ""
    for row in rows:
        raw = row[2]
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                raw = {}
        raw = raw if isinstance(raw, dict) else {}
        try:
            raw_plan_index = int(raw.get("plan_index"))
        except (TypeError, ValueError):
            continue
        if raw_plan_index != plan_index or str(raw.get("render_job_id") or "") != str(job.get("id") or ""):
            continue
        if str(row[3] or "").strip().lower() not in {"created", "done"}:
            continue
        if not row[4] or int(row[5] or 0) <= 0 or str(row[6] or "active").lower() != "active":
            continue
        clip_filename = str(row[1] or row[0] or "").strip()
        if not clip_filename or not generation._short_exists(clip_filename):
            continue
        recovered_entry = raw
        break
    if not recovered_entry:
        return None

    entries = generation._load_plan_entries(
        source_video_id,
        video_pk=payload.get("video_pk"),
        owner_user_id=job.get("user_id"),
        brand_id=payload.get("brand_id"),
    ) or []
    target = next(
        (
            entry
            for entry in entries
            if str((entry or {}).get("plan_index") or "") == str(plan_index)
        ),
        None,
    )
    if target is None:
        return None
    target.update(recovered_entry)
    target["status"] = "created"
    target["render_job_id"] = str(job.get("id") or "")
    target.pop("render_error", None)
    generation._write_plan_entries(
        source_video_id,
        entries,
        video_pk=payload.get("video_pk"),
        owner_user_id=job.get("user_id"),
        brand_id=payload.get("brand_id"),
    )
    logger.warning(
        "Recovered completed render from lifecycle asset job_id=%s clip=%s",
        job.get("id"),
        clip_filename,
    )
    return {
        "success": True,
        "message": f"Recovered completed render for plan index {plan_index}.",
        "plan_index": plan_index,
        "clip_filename": clip_filename,
        "status": "created",
        "recovered_completed_asset": True,
    }


def recover_completed_render_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Finalize a previously failed job whose exact output was already persisted."""
    job = get_job(job_id)
    if not job or job.get("type") != JOB_TYPE_RENDER_SHORT:
        return None
    completion = _render_job_completion_from_assets(job)
    if not completion:
        return None
    mark_job_done(job_id, completion)
    finalize_job_success(job_id)
    return completion


def _render_job_completion_from_plan(job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    payload = job.get("payload") or {}
    source_video_id = str(payload.get("source_video_id") or "").strip()
    if not source_video_id:
        return None
    try:
        plan_index = int(payload.get("plan_index"))
    except Exception:
        return None
    try:
        from app.video_shorts.services.render_jobs import validate_render_job_scope
        validate_render_job_scope(job)
        entries = generation._load_plan_entries(
            source_video_id,
            video_pk=payload.get("video_pk"),
            owner_user_id=job.get("user_id"),
            brand_id=payload.get("brand_id"),
        ) or []
    except Exception:
        logger.exception("Could not load plan entries for stuck render recovery job_id=%s", job.get("id"))
        return None
    for entry in entries:
        try:
            entry_index = int((entry or {}).get("plan_index") or 0)
        except Exception:
            continue
        if entry_index != plan_index:
            continue
        if str(entry.get("render_job_id") or "") != str(job.get("id") or ""):
            return None
        status = str((entry or {}).get("status") or "").strip().lower()
        clip_filename = str((entry or {}).get("clip_filename") or (entry or {}).get("output_filename") or "").strip()
        if status != "created" or not clip_filename:
            return None
        try:
            if not generation._short_exists(clip_filename):
                return None
        except Exception:
            logger.exception("Could not verify short output for stuck render recovery job_id=%s clip=%s", job.get("id"), clip_filename)
            return None
        return {
            "success": True,
            "message": f"Recovered completed render for plan index {plan_index}.",
            "plan_index": plan_index,
            "clip_filename": clip_filename,
            "status": "created",
            "recovered_stuck_processing": True,
        }
    return None


def _active_render_mutation_scopes() -> set[tuple[str, str, str]]:
    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT user_id, payload_json
            FROM shorts_render_jobs
            WHERE type=? AND lower(status) IN ('processing', 'running', 'claimed', 'rendering')
            """,
            [JOB_TYPE_RENDER_SHORT],
        ).fetchall()
    finally:
        conn.close()
    scopes = set()
    for row in rows:
        payload = render_jobs._parse_json(row[1]) if row[1] else {}
        video_pk = payload.get("video_pk")
        plan_index = payload.get("plan_index")
        brand_id = payload.get("brand_id")
        if video_pk and plan_index and brand_id:
            scopes.add((str(row[0]), str(brand_id), youtube_scheduling.asset_key(video_pk=video_pk, plan_index=plan_index)))
    return scopes


def recover_orphaned_render_mutation_leases(app) -> int:
    released = youtube_scheduling.release_orphaned_rendering_leases(
        active_job_scopes=_active_render_mutation_scopes(),
        minimum_age_seconds=60,
    )
    for user_id, brand_id, key in released:
        app.logger.warning(
            "Released orphaned render mutation lease user_id=%s brand_id=%s asset_key=%s",
            user_id,
            brand_id,
            key,
        )
    return len(released)


def recover_stuck_render_jobs(app, *, stale_seconds: int = 15 * 60) -> Dict[str, int]:
    """Terminalize stale render jobs whose worker stopped making progress.

    If the plan entry already points at an existing rendered short, mark the job done.
    Otherwise release the stuck processing slot by requeueing while attempts remain, or
    failing once retries are exhausted.
    """
    cutoff = datetime.utcnow() - timedelta(seconds=max(60, int(stale_seconds or 0)))
    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT id
            FROM shorts_render_jobs
            WHERE type = ?
              AND lower(status) IN ('processing', 'running', 'claimed', 'rendering')
              AND COALESCE(updated_at, started_at, created_at) < ?
            ORDER BY COALESCE(updated_at, started_at, created_at) ASC
            """,
            [JOB_TYPE_RENDER_SHORT, cutoff],
        ).fetchall()
        conn.commit()
    finally:
        conn.close()
    recovered = 0
    requeued = 0
    failed = 0
    for row in rows:
        job_id = str(row[0] or "").strip()
        job = get_job(job_id)
        if not job or str(job.get("status") or "").strip().lower() not in {"processing", "running", "claimed", "rendering"}:
            continue
        if not render_jobs.job_heartbeat_is_stale(job, cutoff):
            continue
        if render_jobs.worker_pid_is_alive(job, socket.gethostname()) is True:
            continue
        completion = _render_job_completion_from_assets(job) or _render_job_completion_from_plan(job)
        if completion:
            try:
                mark_job_done(job_id, completion)
                finalize_job_success(job_id)
                recovered += 1
                app.logger.warning("Recovered stuck completed render job_id=%s result=%s", job_id, completion)
            except Exception:
                app.logger.exception("Failed to recover stuck completed render job_id=%s", job_id)
            continue
        if int(job.get("attempts") or 0) >= int(job.get("max_attempts") or 1):
            mark_job_failed(
                job_id,
                "Stuck render job recovered without completed output; retries exhausted.",
                notify_admin=True,
            )
            failed += 1
            app.logger.warning("Failed stuck render job without output job_id=%s", job_id)
        else:
            requeue_job(job_id, "Stuck render job recovered without completed output; requeued automatically.")
            requeued += 1
            app.logger.warning("Requeued stuck render job without output job_id=%s", job_id)
    return {"recovered": recovered, "requeued": requeued, "failed": failed}


def run_worker_loop() -> None:
    worker_id = _worker_id()
    mode = _worker_mode()
    app = create_app()
    worker_context = clean_job_context(app)
    worker_context.__enter__()
    context_active = True
    try:
        app.logger.info("Minti worker starting worker_id=%s mode=%s", worker_id, mode)
        if mode in {"all", "discovery"}:
            try:
                recovered = recover_processing_discovery_jobs_on_startup()
                if recovered.get("requeued") or recovered.get("failed"):
                    app.logger.warning("Recovered discovery processing jobs at startup: %s", recovered)
            except Exception:
                app.logger.exception("Discovery processing job recovery failed at startup")
            try:
                run_discovery_hourly_maintenance(app, force=True)
            except Exception:
                app.logger.exception("Discovery hourly maintenance failed at startup")
        while True:
            worker_context.__exit__(None, None, None)
            context_active = False
            worker_context = clean_job_context(app)
            worker_context.__enter__()
            context_active = True
            if mode in {"all", "discovery"}:
                try:
                    run_discovery_hourly_maintenance(app)
                except Exception:
                    app.logger.exception("Discovery hourly maintenance failed")
            requeue_dead_local_worker_jobs()
            try:
                recover_orphaned_render_mutation_leases(app)
            except Exception:
                app.logger.exception("Orphaned render mutation lease recovery failed")
            try:
                recovered_stuck = recover_stuck_render_jobs(app, stale_seconds=15 * 60)
                if any(recovered_stuck.values()):
                    app.logger.warning("Recovered stuck render jobs: %s", recovered_stuck)
            except Exception:
                app.logger.exception("Stuck render job recovery failed")
            requeue_timed_out_jobs(timeout_seconds=STALE_JOB_TIMEOUT_SECONDS)
            processed_any = False
            if mode in {"all", "customer"}:
                try:
                    if process_autopilot_billing_deadlines():
                        processed_any = True
                except Exception:
                    app.logger.exception("Autopilot billing deadline processing failed")
                try:
                    if process_due_scheduled_clip_customer_actions():
                        processed_any = True
                except Exception:
                    app.logger.exception("Scheduled clip customer-action email processing failed")
                try:
                    if process_due_scheduled_outreach_email():
                        processed_any = True
                except Exception:
                    app.logger.exception("Scheduled outreach email processing failed")
                try:
                    if process_due_signup_nurture_email():
                        processed_any = True
                except Exception:
                    app.logger.exception("Signup nurture email processing failed")
                try:
                    if generation.process_new_lead_autodownload():
                        processed_any = True
                except Exception:
                    app.logger.exception("New lead auto-download polling failed")
                try:
                    if generation.process_downloaded_lead_autoplan():
                        processed_any = True
                except Exception:
                    app.logger.exception("Downloaded lead auto-plan polling failed")
                try:
                    if generation.process_planned_lead_autogenerate():
                        processed_any = True
                except Exception:
                    app.logger.exception("Planned lead auto-generate polling failed")
                try:
                    if generation.process_awaiting_approval_lead_autoapprove():
                        processed_any = True
                except Exception:
                    app.logger.exception("Awaiting approval lead auto-approve polling failed")
                try:
                    if generation.process_approved_lead_autoschedule():
                        processed_any = True
                except Exception:
                    app.logger.exception("Approved lead auto-schedule polling failed")
                try:
                    if generation.process_due_youtube_publish_reconcile():
                        processed_any = True
                except Exception:
                    app.logger.exception("YouTube publish reconcile polling failed")
            if mode in {"all", "discovery"}:
                if mode == "discovery" and _discovery_worker_should_wait(
                    app,
                    include_customer_media_gate=False,
                ):
                    continue
                try:
                    if process_due_backlog_enrichment():
                        processed_any = True
                except Exception:
                    app.logger.exception("Discovery backlog email enrichment polling failed")
                try:
                    if process_due_discovery_automation_cycle():
                        processed_any = True
                except Exception:
                    app.logger.exception("Discovery automation polling failed")
                if mode == "discovery":
                    for light_job_type in (
                        JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
                        JOB_TYPE_ENRICH_AUTOPILOT_DISCOVERY_EMAILS,
                    ):
                        if process_next_job(
                            app,
                            worker_id,
                            job_type=light_job_type,
                            discovery_only=True,
                        ):
                            processed_any = True
                media_gate_blocked = mode == "discovery" and _discovery_worker_should_wait(app)
                if media_gate_blocked:
                    continue
                try:
                    while process_next_discovery_promote_request():
                        processed_any = True
                        if mode == "discovery" and _discovery_worker_should_wait(app):
                            break
                except Exception:
                    app.logger.exception("Discovery promote queue processing failed")
            for _ in range(max(1, int(WORKER_CONCURRENCY or 1))):
                if mode == "discovery" and _discovery_worker_should_wait(app, include_disk_gate=True):
                    break
                if process_next_job(
                    app,
                    worker_id,
                    customer_only=(mode == "customer"),
                    discovery_only=(mode == "discovery"),
                    exclude_job_types=(
                        JOB_TYPE_PUBLISH_SHORT,
                        JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
                        JOB_TYPE_ENRICH_AUTOPILOT_DISCOVERY_EMAILS,
                    ) if mode == "discovery" else (JOB_TYPE_PUBLISH_SHORT,),
                ):
                    processed_any = True
                else:
                    break
            if mode == "discovery" and not processed_any:
                try:
                    if process_next_discovery_frame_review():
                        processed_any = True
                except Exception:
                    app.logger.exception("Discovery frame review polling failed")
            if not processed_any:
                time.sleep(JOB_POLL_INTERVAL_SECONDS)
    finally:
        if context_active:
            worker_context.__exit__(None, None, None)


def main() -> None:
    run_worker_loop()


if __name__ == "__main__":
    main()
