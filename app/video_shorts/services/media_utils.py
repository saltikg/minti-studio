import json
import errno
import logging
import os
import shutil
import subprocess
import tempfile
import time
import fcntl
import hashlib
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

from app.video_shorts.config import (
    FFMPEG_BIN,
    FFMPEG_SHORT_TIMEOUT,
    S3_BUCKET_NAME,
    SOURCE_CACHE_DIR,
    SOURCE_CACHE_MAX_GB,
    SHORTS_DIR,
    VIDEOS_DIR,
)
from app.video_shorts.services.storage import get_media_storage, put_file_for_owner
from app.video_shorts.services import render_timing


logger = logging.getLogger(__name__)
SOURCE_FASTSTART_TIMEOUT_SECONDS = 120
_FASTSTART_COMPATIBLE_SUFFIXES = {".mp4", ".mov", ".m4v"}
_SOURCE_SUFFIXES = (".mp4", ".mov", ".mkv", ".webm", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac")
_SOURCE_CACHE_LOW_FREE_PERCENT = 15.0
_SOURCE_CACHE_LOW_FREE_TARGET_BYTES = 2 * 1024**3
_SOURCE_CACHE_ACTIVE_LEASES: dict[Path, list[Path]] = {}
_SOURCE_CACHE_LEASE_LOCK = threading.Lock()


class MediaSubprocessTimeoutError(RuntimeError):
    def __init__(
        self,
        *,
        binary: str,
        timeout_seconds: int,
        operation: str = "",
        context: str = "",
    ) -> None:
        self.binary = binary
        self.timeout_seconds = int(timeout_seconds)
        self.operation = str(operation or "").strip()
        self.context = str(context or "").strip()
        details = [f"{binary} timed out after {self.timeout_seconds}s"]
        if self.operation:
            details.append(f"operation={self.operation}")
        if self.context:
            details.append(f"context={self.context}")
        super().__init__("; ".join(details))


class MediaSubprocessStartError(RuntimeError):
    def __init__(
        self,
        *,
        binary: str,
        errno_value: int,
        operation: str = "",
        context: str = "",
    ) -> None:
        self.binary = binary
        self.errno = int(errno_value)
        self.operation = str(operation or "").strip()
        self.context = str(context or "").strip()
        details = [f"{binary} could not be started: {os.strerror(self.errno)}"]
        if self.operation:
            details.append(f"operation={self.operation}")
        if self.context:
            details.append(f"context={self.context}")
        super().__init__("; ".join(details))


_NON_TRANSIENT_PROCESS_START_ERRNOS = {
    errno.E2BIG,
    errno.EACCES,
    errno.ENOEXEC,
    errno.ENAMETOOLONG,
    errno.ENOTDIR,
}


def _prepare_ffmpeg_filter_scripts(cmd, *, operation: str, log: logging.Logger):
    prepared_cmd = list(cmd)
    if not prepared_cmd or Path(str(prepared_cmd[0])).name != "ffmpeg":
        return prepared_cmd, []
    script_paths: list[Path] = []
    rewritten_cmd: list[str] = []
    index = 0
    option_replacements = {
        "-filter_complex": "-filter_complex_script",
        "-vf": "-filter_script:v",
        "-filter:v": "-filter_script:v",
    }
    try:
        while index < len(prepared_cmd):
            argument = str(prepared_cmd[index])
            replacement = option_replacements.get(argument)
            if replacement and index + 1 < len(prepared_cmd):
                filter_graph = str(prepared_cmd[index + 1])
                handle = tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    delete=False,
                    suffix=".fffilter",
                    prefix="minti_ffmpeg_",
                )
                try:
                    handle.write(filter_graph)
                finally:
                    handle.close()
                script_path = Path(handle.name)
                script_paths.append(script_path)
                rewritten_cmd.extend([replacement, str(script_path)])
                log.info(
                    "ffmpeg_filter_script operation=%s option=%s chars=%s",
                    operation,
                    argument,
                    len(filter_graph),
                )
                index += 2
                continue
            rewritten_cmd.append(argument)
            index += 1
    except Exception:
        for script_path in script_paths:
            script_path.unlink(missing_ok=True)
        raise
    return rewritten_cmd, script_paths


def _cleanup_ffmpeg_filter_scripts(script_paths: Iterable[Path]) -> None:
    for script_path in script_paths:
        try:
            script_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Failed to remove ffmpeg filter script path=%s", script_path)


def _raise_non_transient_process_start_error(
    exc: OSError,
    *,
    binary: str,
    operation: str,
    context: str,
) -> None:
    if getattr(exc, "errno", None) not in _NON_TRANSIENT_PROCESS_START_ERRNOS:
        return
    raise MediaSubprocessStartError(
        binary=binary,
        errno_value=exc.errno,
        operation=operation,
        context=context,
    ) from exc


def scale_media_timeout(
    base_timeout: int,
    *,
    duration_seconds: Optional[float] = None,
    multiplier: float = 2.0,
    extra_seconds: int = 0,
) -> int:
    timeout = max(1, int(base_timeout))
    if duration_seconds is None:
        return timeout
    try:
        scaled = int(max(1.0, float(duration_seconds)) * float(multiplier)) + int(extra_seconds)
    except (TypeError, ValueError):
        return timeout
    return max(timeout, scaled)


def _cleanup_partial_outputs(paths: Optional[Iterable[os.PathLike | str]]) -> None:
    for raw_path in paths or []:
        if not raw_path:
            continue
        try:
            path = Path(raw_path)
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        except Exception:
            pass


def run_media_subprocess(
    cmd,
    *,
    timeout: int,
    operation: str,
    context: str = "",
    output_paths: Optional[Iterable[os.PathLike | str]] = None,
    log: Optional[logging.Logger] = None,
    **kwargs,
):
    active_logger = log or logger
    binary = Path(str(cmd[0])).name if cmd else "subprocess"
    encode_operations = {
        "multi_range_trim",
        "podcast_fast_path_render",
        "trim_clip",
        "merge_visual_override",
        "merge_audio_override",
        "compose_trimmed_with_background",
        "cut_clip",
    }
    encode_started = time.monotonic() if operation in encode_operations else None
    if encode_started is not None:
        render_timing.record_encode_command(cmd)
    prepared_cmd, filter_script_paths = _prepare_ffmpeg_filter_scripts(
        cmd,
        operation=operation,
        log=active_logger,
    )
    try:
        return subprocess.run(prepared_cmd, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired as exc:
        _cleanup_partial_outputs(output_paths)
        active_logger.error(
            "Media subprocess timeout binary=%s timeout=%ss operation=%s context=%s",
            binary,
            timeout,
            operation,
            context or "-",
        )
        raise MediaSubprocessTimeoutError(
            binary=binary,
            timeout_seconds=timeout,
            operation=operation,
            context=context,
        ) from exc
    except OSError as exc:
        _cleanup_partial_outputs(output_paths)
        _raise_non_transient_process_start_error(
            exc,
            binary=binary,
            operation=operation,
            context=context,
        )
        raise
    finally:
        _cleanup_ffmpeg_filter_scripts(filter_script_paths)
        if encode_started is not None:
            render_timing.record_elapsed("encode", encode_started)


def run_ffmpeg_subprocess_with_progress(
    cmd,
    *,
    timeout: int,
    operation: str,
    duration_seconds: Optional[float] = None,
    context: str = "",
    output_paths: Optional[Iterable[os.PathLike | str]] = None,
    log: Optional[logging.Logger] = None,
    progress_callback: Optional[Callable[[int], None]] = None,
):
    active_logger = log or logger
    binary = Path(str(cmd[0])).name if cmd else "subprocess"
    process = None
    start_time = time.time()
    last_progress = -1
    prepared_cmd, filter_script_paths = _prepare_ffmpeg_filter_scripts(
        cmd,
        operation=operation,
        log=active_logger,
    )
    try:
        process = subprocess.Popen(
            prepared_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        progress_fields: dict[str, str] = {}
        while True:
            if process.poll() is not None:
                break
            if timeout and (time.time() - start_time) > timeout:
                raise subprocess.TimeoutExpired(cmd, timeout)
            if process.stdout is None:
                time.sleep(0.1)
                continue
            line = process.stdout.readline()
            if line:
                stdout_lines.append(line)
                stripped = line.strip()
                if "=" in stripped:
                    key, value = stripped.split("=", 1)
                    progress_fields[key.strip()] = value.strip()
                    if key.strip() == "progress":
                        out_time_ms_raw = progress_fields.get("out_time_ms") or "0"
                        try:
                            out_time_ms = int(out_time_ms_raw)
                        except (TypeError, ValueError):
                            out_time_ms = 0
                        if duration_seconds and duration_seconds > 0:
                            computed = int(round(max(0.0, min(100.0, (out_time_ms / 1_000_000.0) / float(duration_seconds) * 100.0))))
                            if progress_callback and computed > last_progress:
                                last_progress = computed
                                progress_callback(computed)
                        progress_fields = {}
                continue
            time.sleep(0.1)
        stdout_rest, stderr_rest = process.communicate(timeout=5)
        if stdout_rest:
            stdout_lines.append(stdout_rest)
        if stderr_rest:
            stderr_lines.append(stderr_rest)
        if process.returncode:
            raise subprocess.CalledProcessError(
                process.returncode,
                prepared_cmd,
                output="".join(stdout_lines),
                stderr="".join(stderr_lines),
            )
        if progress_callback and last_progress < 100:
            progress_callback(100)
        return subprocess.CompletedProcess(
            prepared_cmd,
            process.returncode,
            stdout="".join(stdout_lines),
            stderr="".join(stderr_lines),
        )
    except subprocess.TimeoutExpired as exc:
        if process is not None:
            try:
                process.kill()
            except Exception:
                pass
            try:
                process.communicate(timeout=5)
            except Exception:
                pass
        _cleanup_partial_outputs(output_paths)
        active_logger.error(
            "Media subprocess timeout binary=%s timeout=%ss operation=%s context=%s",
            binary,
            timeout,
            operation,
            context or "-",
        )
        raise MediaSubprocessTimeoutError(
            binary=binary,
            timeout_seconds=timeout,
            operation=operation,
            context=context,
        ) from exc
    except OSError as exc:
        _cleanup_partial_outputs(output_paths)
        _raise_non_transient_process_start_error(
            exc,
            binary=binary,
            operation=operation,
            context=context,
        )
        raise
    finally:
        _cleanup_ffmpeg_filter_scripts(filter_script_paths)


def _format_time_label(seconds: float):
    try:
        total = float(seconds)
        if total < 0:
            total = 0
        minutes = int(total // 60)
        secs = int(total - minutes * 60)
        ms = int(round((total - int(total)) * 1000))
        return f"{minutes}:{secs:02d}.{ms:03d}"
    except Exception:
        return None


def _find_source_video(video_id: str, *, video_pk=None):
    from app.video_shorts.services import tenant_media
    for location in tenant_media.source_locations(video_id, video_pk=video_pk):
        if location["local_path"].is_file():
            return location["local_path"]
    return None


def _safe_cache_token(value: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in str(value or ""))
    return safe.strip("._") or "source"


def _source_cache_dirs() -> tuple[Path, Path, Path]:
    root = SOURCE_CACHE_DIR.resolve()
    locks = root / ".locks"
    leases = root / ".leases"
    root.mkdir(parents=True, exist_ok=True)
    locks.mkdir(parents=True, exist_ok=True)
    leases.mkdir(parents=True, exist_ok=True)
    return root, locks, leases


def _source_cache_key_id(key: str) -> str:
    return hashlib.sha256(str(key or "").strip().lstrip("/").encode("utf-8")).hexdigest()


def _source_cache_lock_path(key: str) -> Path:
    _, locks, _ = _source_cache_dirs()
    return locks / f"{_source_cache_key_id(key)}.lock"


def _source_cache_identity(video_id: str, key: str, size: int, etag: str) -> Path:
    root, _, _ = _source_cache_dirs()
    suffix = Path(key).suffix.lower() or ".bin"
    clean_video_id = _safe_cache_token(video_id)
    clean_etag = _safe_cache_token(etag.strip('"') or "noetag")
    return root / f"{clean_video_id}.{int(size)}.{clean_etag}{suffix}"


def _source_cache_normalized_path(path: Path) -> Path:
    return path.with_name(f"{path.stem}.normalized.mp4")


def _probe_container_format(path: Path) -> str:
    try:
        result = run_media_subprocess(
            [
                _resolve_ffprobe(),
                "-v",
                "error",
                "-show_entries",
                "format=format_name",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            operation="source_cache_probe_format",
            context=f"path={path.name}",
            check=True,
            timeout=FFMPEG_SHORT_TIMEOUT,
            capture_output=True,
            text=True,
        )
        return str(result.stdout or "").strip().lower()
    except Exception:
        logger.warning("source_cache format probe failed path=%s", path, exc_info=True)
        return ""


def _is_mp4_container(format_name: str) -> bool:
    formats = {item.strip().lower() for item in str(format_name or "").split(",") if item.strip()}
    return bool(formats & {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"})


def _normalize_source_cache_container(path: Path) -> Path:
    """Return an MP4-remuxed cache file when the downloaded source is TS/non-MP4."""
    format_name = _probe_container_format(path)
    if not format_name or _is_mp4_container(format_name):
        return path
    normalized = _source_cache_normalized_path(path)
    if normalized.exists() and normalized.is_file() and normalized.stat().st_size > 0:
        os.utime(normalized, None)
        logger.info(
            "source_cache normalized HIT path=%s normalized=%s format=%s",
            path.name,
            normalized.name,
            format_name,
        )
        return normalized
    part_path = normalized.with_name(f"{normalized.name}.part")
    try:
        part_path.unlink(missing_ok=True)
    except Exception:
        pass
    logger.info(
        "source_cache normalizing container path=%s normalized=%s format=%s",
        path.name,
        normalized.name,
        format_name,
    )
    try:
        run_media_subprocess(
            [
                _resolve_ffmpeg(),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(path),
                "-map",
                "0",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(part_path),
            ],
            operation="source_cache_remux_mp4",
            context=f"path={path.name} format={format_name}",
            output_paths=[part_path],
            check=True,
            timeout=scale_media_timeout(SOURCE_FASTSTART_TIMEOUT_SECONDS * 4),
            capture_output=True,
            text=True,
        )
        part_path.replace(normalized)
        os.utime(normalized, None)
        return normalized
    except Exception:
        try:
            part_path.unlink(missing_ok=True)
        except Exception:
            pass
        logger.warning(
            "source_cache normalization failed; using original path=%s format=%s",
            path.name,
            format_name,
            exc_info=True,
        )
        return path


def _source_cache_candidates(video_id: str) -> list[Path]:
    root, _, _ = _source_cache_dirs()
    clean_video_id = _safe_cache_token(video_id)
    return [p for p in root.glob(f"{clean_video_id}.*") if p.is_file() and not p.name.endswith(".part")]


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _active_source_cache_paths() -> set[Path]:
    root, _, leases = _source_cache_dirs()
    active: set[Path] = set()
    for lease in leases.glob("*.lease"):
        try:
            payload = json.loads(lease.read_text() or "{}")
            pid = int(payload.get("pid") or 0)
            path = Path(str(payload.get("path") or "")).resolve()
        except Exception:
            try:
                lease.unlink(missing_ok=True)
            except Exception:
                pass
            continue
        if not _pid_is_alive(pid):
            try:
                lease.unlink(missing_ok=True)
            except Exception:
                pass
            continue
        try:
            path.relative_to(root)
        except Exception:
            continue
        active.add(path)
    return active


def _acquire_source_cache_lease(path: Path) -> None:
    _, _, leases = _source_cache_dirs()
    lease = leases / f"{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex}.lease"
    payload = {"pid": os.getpid(), "path": str(path.resolve()), "created_at": time.time()}
    lease.write_text(json.dumps(payload, sort_keys=True))
    with _SOURCE_CACHE_LEASE_LOCK:
        _SOURCE_CACHE_ACTIVE_LEASES.setdefault(path.resolve(), []).append(lease)


def _release_source_cache_lease(path: Path) -> bool:
    resolved = Path(path).resolve()
    with _SOURCE_CACHE_LEASE_LOCK:
        leases = _SOURCE_CACHE_ACTIVE_LEASES.get(resolved) or []
        lease = leases.pop() if leases else None
        if leases:
            _SOURCE_CACHE_ACTIVE_LEASES[resolved] = leases
        else:
            _SOURCE_CACHE_ACTIVE_LEASES.pop(resolved, None)
    if lease:
        try:
            lease.unlink(missing_ok=True)
        except Exception:
            pass
        return True
    return False


def _is_source_cache_path(path: Path | str | None) -> bool:
    if not path:
        return False
    try:
        Path(path).resolve().relative_to(SOURCE_CACHE_DIR.resolve())
        return True
    except Exception:
        return False


def _source_cache_bytes() -> int:
    root, _, _ = _source_cache_dirs()
    total = 0
    for item in root.iterdir():
        if item.is_file() and not item.name.endswith(".part"):
            try:
                total += item.stat().st_size
            except Exception:
                pass
    return total


def evict_source_cache(*, keep: Optional[Path] = None, dry_run: bool = False) -> Dict[str, Any]:
    """Evict least-recently-used source files down to the configured limits.

    Cross-process leases are the source of truth for files held by processing
    jobs. A scheduled eviction therefore has the same safety guarantees as an
    eviction triggered while resolving a source on demand.
    """
    root, _, _ = _source_cache_dirs()
    configured_max_bytes = max(1, int(SOURCE_CACHE_MAX_GB or 8)) * 1024**3
    free_percent: Optional[float] = None
    low_free_space = False
    try:
        disk = shutil.disk_usage("/")
        if disk.total > 0:
            free_percent = (float(disk.free) / float(disk.total)) * 100.0
            low_free_space = free_percent < _SOURCE_CACHE_LOW_FREE_PERCENT
    except Exception:
        logger.warning("source_cache could not read root free space", exc_info=True)
    max_bytes = (
        min(configured_max_bytes, _SOURCE_CACHE_LOW_FREE_TARGET_BYTES)
        if low_free_space
        else configured_max_bytes
    )
    keep_path = keep.resolve() if keep else None
    active = _active_source_cache_paths()

    candidates = []
    for item in root.iterdir():
        if not item.is_file() or item.name.endswith(".part"):
            continue
        resolved = item.resolve()
        if keep_path and resolved == keep_path:
            continue
        if resolved in active:
            continue
        try:
            stat = item.stat()
        except Exception:
            continue
        candidates.append((stat.st_atime, stat.st_mtime, item, stat.st_size))
    candidates.sort(key=lambda row: (row[0], row[1]))

    total_before = _source_cache_bytes()
    total = total_before
    removed: list[str] = []
    bytes_freed = 0
    for _, _, item, size in candidates:
        if total <= max_bytes:
            break
        if dry_run:
            removed.append(str(item))
            bytes_freed += size
            total -= size
            continue
        try:
            item.unlink()
            removed.append(str(item))
            bytes_freed += size
            total -= size
        except Exception:
            logger.warning("source_cache eviction failed path=%s", item, exc_info=True)
            continue
    result = {
        "dry_run": bool(dry_run),
        "configured_max_bytes": configured_max_bytes,
        "max_bytes": max_bytes,
        "free_percent": round(free_percent, 2) if free_percent is not None else None,
        "low_free_space": low_free_space,
        "total_before": total_before,
        "total_after": total,
        "bytes_freed": bytes_freed,
        "removed": removed,
        "active_leases": sorted(str(path) for path in active),
    }
    if removed:
        logger.info(
            "source_cache eviction dry_run=%s removed=%s bytes_freed=%s total_after=%s active_leases=%s",
            dry_run,
            len(removed),
            bytes_freed,
            total,
            len(active),
        )
    return result


def _evict_source_cache(*, keep: Optional[Path] = None) -> None:
    evict_source_cache(keep=keep, dry_run=False)


def purge_source_cache_for_video(video_id: str) -> None:
    for candidate in _source_cache_candidates(video_id):
        try:
            candidate.unlink(missing_ok=True)
        except Exception:
            logger.warning("source_cache purge failed video_id=%s path=%s", video_id, candidate)


def _head_s3_source(storage, key: str) -> tuple[int, str]:
    response = storage.client.head_object(Bucket=storage.bucket_name, Key=key)
    return int(response.get("ContentLength") or 0), str(response.get("ETag") or "").strip()


def resolve_s3_source_video_cached(
    video_id: str,
    source_key: str,
    storage=None,
    *,
    log_missing: bool = True,
) -> Optional[Path]:
    clean_video_id = str(video_id or "").strip()
    clean_key = str(source_key or "").strip().lstrip("/")
    if not clean_video_id or not clean_key:
        return None
    storage = storage or get_media_storage()
    if getattr(storage, "backend_name", "local") != "s3" or not getattr(storage, "client", None):
        return None
    lock_path = _source_cache_lock_path(clean_key)
    with lock_path.open("a+") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            try:
                size, etag = _head_s3_source(storage, clean_key)
            except Exception:
                render_timing.record_source_cache_hit(False)
                if log_missing:
                    logger.warning("source_cache MISS video_id=%s bytes=0 key=%s reason=head_failed", clean_video_id, clean_key)
                return None
            target = _source_cache_identity(clean_video_id, clean_key, size, etag)
            normalized_target = _source_cache_normalized_path(target)
            active = _active_source_cache_paths()
            for stale in _source_cache_candidates(clean_video_id):
                if stale.resolve() not in {target.resolve(), normalized_target.resolve()}:
                    if stale.resolve() in active:
                        continue
                    try:
                        stale.unlink(missing_ok=True)
                    except Exception:
                        pass
            if target.exists() and target.is_file():
                try:
                    if int(target.stat().st_size) == int(size):
                        resolved_target = _normalize_source_cache_container(target)
                        os.utime(resolved_target, None)
                        _acquire_source_cache_lease(resolved_target)
                        logger.info(
                            "source_cache HIT video_id=%s bytes=%s key=%s resolved=%s",
                            clean_video_id,
                            size,
                            clean_key,
                            resolved_target.name,
                        )
                        render_timing.record_source_cache_hit(True)
                        _evict_source_cache(keep=target)
                        return resolved_target
                except Exception:
                    pass
                try:
                    target.unlink(missing_ok=True)
                except Exception:
                    pass
            part_path = target.with_name(f"{target.name}.part")
            try:
                part_path.unlink(missing_ok=True)
            except Exception:
                pass
            storage.client.download_file(storage.bucket_name, clean_key, str(part_path))
            render_timing.record_source_cache_hit(False)
            downloaded_size = part_path.stat().st_size
            if int(downloaded_size) != int(size):
                try:
                    part_path.unlink(missing_ok=True)
                except Exception:
                    pass
                logger.warning(
                    "source_cache MISS video_id=%s bytes=%s key=%s reason=size_mismatch downloaded=%s",
                    clean_video_id,
                    size,
                    clean_key,
                    downloaded_size,
                )
                return None
            part_path.replace(target)
            os.utime(target, None)
            resolved_target = _normalize_source_cache_container(target)
            _acquire_source_cache_lease(resolved_target)
            logger.info(
                "source_cache MISS video_id=%s bytes=%s key=%s resolved=%s",
                clean_video_id,
                size,
                clean_key,
                resolved_target.name,
            )
            _evict_source_cache(keep=target)
            return resolved_target
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _resolve_source_video(video_id: str, *, video_pk=None):
    with render_timing.stage("download"):
        from app.video_shorts.services import tenant_media
        storage = get_media_storage()
        for location in tenant_media.source_locations(video_id, video_pk=video_pk):
            if location["local_path"].is_file():
                render_timing.record_source_cache_hit(True)
                return location["local_path"], False
            if storage.backend_name == "s3":
                cached = resolve_s3_source_video_cached(video_id, location["storage_key"], storage=storage, log_missing=False)
                if cached and cached.exists():
                    return cached, True
        return None, False


def _cleanup_resolved_source_video(path: Path | None, is_temp: bool) -> None:
    if not is_temp or not path:
        return
    if _is_source_cache_path(path):
        _release_source_cache_lease(path)
        return
    try:
        path.unlink()
    except Exception:
        pass


def _resolve_ffmpeg():
    candidates = []
    if FFMPEG_BIN:
        candidates.append(FFMPEG_BIN)
    candidates.append("ffmpeg")
    candidates.append("/usr/bin/ffmpeg")
    for cand in candidates:
        cand = cand or ""
        resolved = shutil.which(cand) or cand
        if Path(resolved).is_file():
            return str(Path(resolved))
    raise FileNotFoundError(f"ffmpeg not found (FFMPEG_BIN={FFMPEG_BIN})")


def _resolve_ffprobe() -> str:
    ffmpeg_path = Path(_resolve_ffmpeg())
    candidate = ffmpeg_path.with_name("ffprobe")
    if candidate.is_file():
        return str(candidate)
    resolved = shutil.which("ffprobe")
    if resolved:
        return resolved
    fallback = Path("/usr/bin/ffprobe")
    if fallback.is_file():
        return str(fallback)
    raise FileNotFoundError("ffprobe not found")


def _probe_video_stream_info(path: Path, *, log: logging.Logger | None = None) -> dict[str, float | int | str | None]:
    active_logger = log or logger
    result = run_media_subprocess(
        [
            _resolve_ffprobe(),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height:format=duration",
            "-of",
            "json",
            str(path),
        ],
        operation="source_probe_video_stream",
        context=f"path={path.name}",
        timeout=max(SOURCE_FASTSTART_TIMEOUT_SECONDS, FFMPEG_SHORT_TIMEOUT),
        capture_output=True,
        text=True,
        check=True,
        log=active_logger,
    )
    payload = json.loads(result.stdout or "{}")
    stream = ((payload.get("streams") or [None])[0]) or {}
    format_info = payload.get("format") or {}
    duration_raw = format_info.get("duration")
    try:
        duration_seconds = float(duration_raw) if duration_raw is not None else None
    except (TypeError, ValueError):
        duration_seconds = None
    width = stream.get("width")
    height = stream.get("height")
    codec_name = str(stream.get("codec_name") or "").strip().lower()
    return {
        "codec_name": codec_name or None,
        "width": int(width) if width is not None else None,
        "height": int(height) if height is not None else None,
        "duration_seconds": duration_seconds,
    }


def _top_level_atom_offsets(path: Path) -> dict[str, int]:
    offsets: dict[str, int] = {}
    try:
        total_size = int(path.stat().st_size)
    except Exception:
        return offsets
    try:
        with path.open("rb") as handle:
            offset = 0
            while offset + 8 <= total_size:
                header = handle.read(8)
                if len(header) < 8:
                    break
                size = int.from_bytes(header[:4], "big", signed=False)
                atom_type = header[4:8].decode("latin-1", errors="ignore")
                header_size = 8
                if size == 1:
                    extended = handle.read(8)
                    if len(extended) < 8:
                        break
                    size = int.from_bytes(extended, "big", signed=False)
                    header_size = 16
                elif size == 0:
                    size = total_size - offset
                if size < header_size:
                    break
                if atom_type not in offsets:
                    offsets[atom_type] = offset
                offset += size
                if offset >= total_size:
                    break
                handle.seek(offset)
    except Exception:
        return {}
    return offsets


def source_video_needs_faststart(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix not in _FASTSTART_COMPATIBLE_SUFFIXES:
        return False
    atoms = _top_level_atom_offsets(path)
    moov_offset = atoms.get("moov")
    mdat_offset = atoms.get("mdat")
    if moov_offset is None or mdat_offset is None:
        return False
    return moov_offset > mdat_offset


def _source_video_remux_reason(path: Path) -> str | None:
    suffix = path.suffix.lower()
    if suffix not in _FASTSTART_COMPATIBLE_SUFFIXES:
        return None
    atoms = _top_level_atom_offsets(path)
    if not atoms:
        return None
    if "moof" in atoms:
        return "fragmented"
    moov_offset = atoms.get("moov")
    mdat_offset = atoms.get("mdat")
    if moov_offset is None:
        return "moov-missing"
    if mdat_offset is None:
        return None
    if moov_offset > mdat_offset:
        return "moov-behind-mdat"
    return None


def source_video_needs_remux(path: Path) -> bool:
    return _source_video_remux_reason(path) is not None


def _resolve_s3_source_video_key(video_id: str, preferred_suffix: str | None = None):
    from app.video_shorts.services import tenant_media
    storage = get_media_storage()
    if storage.backend_name != "s3":
        return None, None
    for location in tenant_media.source_locations(video_id):
        if storage.exists(location["storage_key"]):
            return storage, location["storage_key"]
    return None, None


def remux_s3_source_video_if_needed(
    video_id: str,
    source_key: str,
    local_path: Path,
    *,
    target_key: str | None = None,
    log: logging.Logger | None = None,
    owner_user_id: object = None,
) -> str | None:
    active_logger = log or logger
    suffix = local_path.suffix.lower()
    if suffix not in _FASTSTART_COMPATIBLE_SUFFIXES:
        return None
    try:
        reason = _source_video_remux_reason(local_path)
    except Exception:
        active_logger.exception("source remux detection failed video_id=%s path=%s", video_id, local_path)
        return None
    if not reason:
        active_logger.info(
            "normalize skip video_id=%s key=%s path=%s reason=already_streamable",
            video_id,
            source_key,
            local_path,
        )
        return None

    storage, resolved_source_key = (get_media_storage(), source_key) if source_key else _resolve_s3_source_video_key(video_id, suffix)
    if not storage:
        primary_storage = get_media_storage()
        if getattr(primary_storage, "backend_name", "local") == "s3":
            storage = primary_storage
        elif S3_BUCKET_NAME:
            try:
                storage = get_media_storage("s3")
            except Exception:
                logger.exception("source video explicit s3 storage init failed video_id=%s", video_id)
                return None
    upload_key = str(target_key or "").strip() or str(source_key or "").strip() or str(resolved_source_key or "").strip()
    if not storage or not upload_key:
        active_logger.warning(
            "normalize fallback video_id=%s key=%s path=%s reason=%s error=%s",
            video_id,
            source_key,
            local_path,
            reason,
            "s3-key-unresolved",
        )
        return None

    temp_output = local_path.with_name(f"{local_path.stem}.remux.{os.getpid()}{local_path.suffix}")
    resolved_ffmpeg = _resolve_ffmpeg()
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-i",
        str(local_path),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(temp_output),
    ]
    try:
        active_logger.info(
            "normalize start video_id=%s key=%s target_key=%s path=%s reason=%s timeout=%ss",
            video_id,
            source_key,
            upload_key,
            local_path,
            reason,
            SOURCE_FASTSTART_TIMEOUT_SECONDS,
        )
        run_media_subprocess(
            cmd,
            operation="source_remux_for_streaming",
            context=f"video_id={video_id} key={source_key} target_key={upload_key} reason={reason}",
            output_paths=[temp_output],
            log=active_logger,
            check=True,
            timeout=max(SOURCE_FASTSTART_TIMEOUT_SECONDS, FFMPEG_SHORT_TIMEOUT),
            capture_output=True,
            text=True,
        )
        if not temp_output.exists() or temp_output.stat().st_size <= 0:
            raise RuntimeError("remux output missing or empty")
        put_file_for_owner(temp_output, upload_key, owner_user_id=owner_user_id)
        active_logger.info(
            "normalize done video_id=%s key=%s path=%s reason=%s new_key=%s",
            video_id,
            source_key,
            local_path,
            reason,
            upload_key,
        )
        return upload_key
    except Exception as exc:
        active_logger.warning(
            "normalize fallback video_id=%s key=%s target_key=%s path=%s reason=%s error=%s",
            video_id,
            source_key,
            upload_key,
            local_path,
            reason,
            exc,
        )
        try:
            temp_output.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    finally:
        try:
            temp_output.unlink(missing_ok=True)
        except Exception:
            pass


def normalize_s3_source_video_for_upload(
    video_id: str,
    source_key: str,
    local_path: Path,
    *,
    target_key: str | None = None,
    log: logging.Logger | None = None,
    progress_callback: Optional[Callable[[int], None]] = None,
    owner_user_id: object = None,
) -> str | None:
    active_logger = log or logger
    suffix = local_path.suffix.lower()
    upload_key = str(target_key or "").strip() or str(source_key or "").strip()
    if not upload_key:
        active_logger.warning(
            "normalize fallback video_id=%s key=%s path=%s reason=missing-upload-key",
            video_id,
            source_key,
            local_path,
        )
        return None
    try:
        probe = _probe_video_stream_info(local_path, log=active_logger)
    except Exception as exc:
        active_logger.warning(
            "normalize probe fallback video_id=%s key=%s path=%s error=%s",
            video_id,
            source_key,
            local_path,
            exc,
        )
        return remux_s3_source_video_if_needed(
            video_id,
            source_key,
            local_path,
            target_key=upload_key,
            log=active_logger,
            owner_user_id=owner_user_id,
        )

    width = int(probe.get("width") or 0)
    height = int(probe.get("height") or 0)
    codec_name = str(probe.get("codec_name") or "").strip().lower()
    duration_seconds = probe.get("duration_seconds")
    try:
        source_size_bytes = int(local_path.stat().st_size)
    except Exception:
        source_size_bytes = 0
    active_logger.info(
        "normalize probe video_id=%s key=%s path=%s codec=%s width=%s height=%s size_bytes=%s duration_seconds=%s",
        video_id,
        source_key,
        local_path,
        codec_name or "unknown",
        width or 0,
        height or 0,
        source_size_bytes,
        duration_seconds,
    )

    if codec_name == "h264":
        active_logger.info(
            "normalize transcode skip video_id=%s key=%s path=%s codec=%s width=%s height=%s reason=h264_copy_or_streamable",
            video_id,
            source_key,
            local_path,
            codec_name,
            width or 0,
            height or 0,
        )
        return remux_s3_source_video_if_needed(
            video_id,
            source_key,
            local_path,
            target_key=upload_key,
            log=active_logger,
            owner_user_id=owner_user_id,
        )

    if height <= 1080:
        active_logger.info(
            "normalize transcode skip video_id=%s key=%s path=%s codec=%s width=%s height=%s reason=height_lte_1080",
            video_id,
            source_key,
            local_path,
            codec_name or "unknown",
            width or 0,
            height or 0,
        )
        return remux_s3_source_video_if_needed(
            video_id,
            source_key,
            local_path,
            target_key=upload_key,
            log=active_logger,
            owner_user_id=owner_user_id,
        )

    if suffix not in _FASTSTART_COMPATIBLE_SUFFIXES:
        active_logger.warning(
            "normalize transcode fallback video_id=%s key=%s path=%s codec=%s width=%s height=%s reason=unsupported_suffix",
            video_id,
            source_key,
            local_path,
            codec_name or "unknown",
            width or 0,
            height or 0,
        )
        return remux_s3_source_video_if_needed(
            video_id,
            source_key,
            local_path,
            target_key=upload_key,
            log=active_logger,
            owner_user_id=owner_user_id,
        )

    storage = get_media_storage() if source_key else _resolve_s3_source_video_key(video_id, suffix)[0]
    if not storage:
        primary_storage = get_media_storage()
        if getattr(primary_storage, "backend_name", "local") == "s3":
            storage = primary_storage
        elif S3_BUCKET_NAME:
            try:
                storage = get_media_storage("s3")
            except Exception:
                active_logger.exception("source video explicit s3 storage init failed video_id=%s", video_id)
                return remux_s3_source_video_if_needed(
                    video_id,
                    source_key,
                    local_path,
                    target_key=upload_key,
                    log=active_logger,
                    owner_user_id=owner_user_id,
                )
    if not storage:
        active_logger.warning(
            "normalize transcode fallback video_id=%s key=%s path=%s reason=s3-unavailable",
            video_id,
            source_key,
            local_path,
        )
        return remux_s3_source_video_if_needed(
            video_id,
            source_key,
            local_path,
            target_key=upload_key,
            log=active_logger,
            owner_user_id=owner_user_id,
        )

    temp_output = local_path.with_name(f"{local_path.stem}.1080p.{os.getpid()}{suffix}")
    transcode_started_at = time.time()
    timeout_seconds = scale_media_timeout(
        max(SOURCE_FASTSTART_TIMEOUT_SECONDS * 4, FFMPEG_SHORT_TIMEOUT),
        duration_seconds=duration_seconds,
        multiplier=4.0,
        extra_seconds=300,
    )
    cmd = [
        _resolve_ffmpeg(),
        "-y",
        "-i",
        str(local_path),
        "-progress",
        "pipe:1",
        "-nostats",
        "-vf",
        "scale=-2:1080",
        "-c:v",
        "libx264",
        "-crf",
        "23",
        "-preset",
        "fast",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(temp_output),
    ]
    try:
        active_logger.info(
            "normalize transcode start video_id=%s key=%s target_key=%s path=%s width=%s height=%s size_bytes=%s timeout=%ss cmd=%s",
            video_id,
            source_key,
            upload_key,
            local_path,
            width or 0,
            height or 0,
            source_size_bytes,
            timeout_seconds,
            " ".join(cmd),
        )
        run_ffmpeg_subprocess_with_progress(
            cmd,
            operation="source_transcode_to_1080p",
            context=f"video_id={video_id} key={source_key} target_key={upload_key}",
            duration_seconds=duration_seconds,
            output_paths=[temp_output],
            log=active_logger,
            timeout=timeout_seconds,
            progress_callback=progress_callback,
        )
        if not temp_output.exists() or temp_output.stat().st_size <= 0:
            raise RuntimeError("1080p transcode output missing or empty")
        output_size_bytes = int(temp_output.stat().st_size)
        put_file_for_owner(temp_output, upload_key, owner_user_id=owner_user_id)
        active_logger.info(
            "normalize transcode success video_id=%s key=%s target_key=%s output_size_bytes=%s transcode_seconds=%s",
            video_id,
            source_key,
            upload_key,
            output_size_bytes,
            round(time.time() - transcode_started_at, 2),
        )
        return upload_key
    except Exception as exc:
        active_logger.warning(
            "normalize transcode fallback video_id=%s key=%s target_key=%s path=%s width=%s height=%s error=%s",
            video_id,
            source_key,
            upload_key,
            local_path,
            width or 0,
            height or 0,
            exc,
        )
        return remux_s3_source_video_if_needed(
            video_id,
            source_key,
            local_path,
            target_key=upload_key,
            log=active_logger,
            owner_user_id=owner_user_id,
        )
    finally:
        try:
            temp_output.unlink(missing_ok=True)
        except Exception:
            pass


def normalize_source_video_for_streaming(path: Path, *, log: logging.Logger | None = None) -> Path:
    active_logger = log or logger
    suffix = path.suffix.lower()
    if suffix not in _FASTSTART_COMPATIBLE_SUFFIXES:
        return path
    try:
        if not source_video_needs_remux(path):
            active_logger.info("source faststart skip path=%s reason=already_streamable", path)
            return path
    except Exception:
        active_logger.exception("source faststart detection failed path=%s", path)
        return path

    temp_output = path.with_name(f"{path.stem}.faststart.{os.getpid()}{path.suffix}")
    resolved_ffmpeg = _resolve_ffmpeg()
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-i",
        str(path),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(temp_output),
    ]
    try:
        active_logger.info(
            "source faststart normalize start path=%s timeout=%ss",
            path,
            SOURCE_FASTSTART_TIMEOUT_SECONDS,
        )
        run_media_subprocess(
            cmd,
            operation="faststart_normalize",
            context=f"path={path}",
            output_paths=[temp_output],
            log=active_logger,
            check=True,
            timeout=max(SOURCE_FASTSTART_TIMEOUT_SECONDS, FFMPEG_SHORT_TIMEOUT),
            capture_output=True,
            text=True,
        )
        if not temp_output.exists() or temp_output.stat().st_size <= 0:
            raise RuntimeError("faststart output missing or empty")
        temp_output.replace(path)
        active_logger.info("source faststart normalize success path=%s", path)
        return path
    except Exception as exc:
        active_logger.warning("source faststart normalize fallback path=%s error=%s", path, exc)
        try:
            temp_output.unlink(missing_ok=True)
        except Exception:
            pass
        return path


def _extract_audio_segment(src: Path, start: float, end: float) -> Path:
    """Cut a small audio-only snippet for refinement."""
    resolved_ffmpeg = _resolve_ffmpeg()
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
    tmp_path = Path(tmp.name)
    tmp.close()
    duration = max(end - start, 0.3)
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-ss",
        str(max(0.0, start)),
        "-i",
        str(src),
        "-t",
        str(duration),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "64k",
        str(tmp_path),
    ]
    run_media_subprocess(
        cmd,
        operation="extract_audio_segment",
        context=f"src={src.name} start={start:.3f} end={end:.3f}",
        output_paths=[tmp_path],
        check=True,
        timeout=scale_media_timeout(
            FFMPEG_SHORT_TIMEOUT,
            duration_seconds=duration,
            multiplier=4.0,
            extra_seconds=60,
        ),
    )
    return tmp_path
