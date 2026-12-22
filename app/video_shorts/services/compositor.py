from __future__ import annotations

import ctypes
import gc
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageSequence, features
from flask import current_app

from app.video_shorts.config import (
    ARABIC_FALLBACK_FONT_PATH,
    DESIGN_GEOMETRY,
    DEFAULT_SUB_FONT_SIZE,
    DEFAULT_SUBTITLE_BG_ALPHA,
    DEFAULT_SUBTITLE_BG_COLOR,
    DEFAULT_SUBTITLE_TEXT_ALPHA,
    DEFAULT_TITLE_BG_COLOR,
    DEFAULT_TITLE_BG_ALPHA,
    DEFAULT_TITLE_MARGIN,
    DEFAULT_VIDEO_OVERLAY_OFFSET,
    DESIGN_POSITION_LIMITS,
    caption_block_top,
    clamp_design_position,
    normalize_caption_anchor,
    FFMPEG_RENDER_THREADS,
    FFMPEG_RENDER_TIMEOUT,
    FFMPEG_SHORT_TIMEOUT,
    FFPROBE_TIMEOUT,
    FACE_AWARE_FILL_CAPTION_LOWER_THIRD_Y,
    FACE_AWARE_FILL_ZOOM_MAX,
    FACE_AWARE_FILL_ZOOM_MIN_FACE_FRAC,
    FACE_AWARE_MIN_FILL_SEC,
    STATIC_VISUAL_PRESETS,
    SUBTITLE_PRESETS,
    SUB_MARGIN_DEFAULT,
)
from app.video_shorts.services.arabic_text import contains_arabic_script
from app.video_shorts.services.caption_geometry import split_caption_line_offsets
from app.video_shorts.services.transcript_service import _build_word_highlight_overlay_video

from app.video_shorts.services.media_utils import (
    _normalize_source_cache_container,
    _resolve_ffmpeg,
    run_media_subprocess,
    scale_media_timeout,
)
from app.video_shorts.services.music import music_volume_expression, normalize_music_level
from app.video_shorts.services import render_timing
from app.video_shorts.services.clip_ranges import (
    effective_hook_ranges,
    hook_replay_enabled,
    resolve_clip_ranges,
)
from app.video_shorts.services.text_case import normalize_language, uppercase_text


def _merge_adjacent_layout_segments(segments: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    merged: list[Dict[str, Any]] = []
    for segment in segments:
        if (
            merged
            and str(merged[-1].get("mode") or "") == str(segment.get("mode") or "")
            and abs(float(merged[-1].get("end") or 0.0) - float(segment.get("start") or 0.0)) <= 1e-3
        ):
            merged[-1]["end"] = float(segment.get("end") or merged[-1]["end"])
            continue
        merged.append(dict(segment))
    return merged


def _coalesce_discovery_layout_segments(
    segments: list[Dict[str, Any]],
) -> list[Dict[str, Any]]:
    """Remove unstable Fill slivers without discarding a detected Fit or Split.

    Face-aware generation already applies the normal stability windows. This is a
    final discovery-worker guard for frame-alignment slivers or legacy plans. A
    short Fill may be absorbed by a stable neighbor, but a detected Fit or Split
    is never rewritten as Fill.
    """
    coalesced = _merge_adjacent_layout_segments([dict(segment) for segment in segments])
    for index, segment in enumerate(list(coalesced)):
        mode = str(segment.get("mode") or "").strip().lower()
        duration = float(segment.get("end") or 0.0) - float(segment.get("start") or 0.0)
        if mode != "fill" or duration >= float(FACE_AWARE_MIN_FILL_SEC):
            continue
        neighbors = [
            candidate
            for candidate in (
                coalesced[index - 1] if index > 0 else None,
                coalesced[index + 1] if index + 1 < len(coalesced) else None,
            )
            if candidate and str(candidate.get("mode") or "") in {"fit", "split"}
        ]
        if not neighbors:
            continue
        replacement = max(
            neighbors,
            key=lambda candidate: float(candidate.get("end") or 0.0) - float(candidate.get("start") or 0.0),
        )
        segment["mode"] = str(replacement.get("mode") or "fit")
        segment["zoom"] = float(replacement.get("zoom") or 1.0)
        if segment["mode"] == "split" and isinstance(replacement.get("split_crops"), dict):
            segment["split_crops"] = dict(replacement["split_crops"])
    return _merge_adjacent_layout_segments(coalesced)

SUBSCRIBE_OVERLAY_SCALE = DESIGN_GEOMETRY["subscribe_scale"]
SUBSCRIBE_OVERLAY_BOTTOM_OFFSET = DESIGN_GEOMETRY["subscribe_bottom"]
SUBSCRIBE_OVERLAY_PATH = Path(__file__).resolve().parents[1] / "static" / "subscribe.gif"
SUBTITLE_FONTS_DIR = Path(__file__).resolve().parents[1] / "static" / "fonts"
FACE_AWARE_FIT_FRAME_TOP = DESIGN_GEOMETRY["fit_top"]
FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN = 405
FACE_AWARE_FILL_CAPTION_GAP = 36.0
FACE_AWARE_FILL_FACE_SIDE_MARGIN = 0.15
FACE_AWARE_FILL_TRACK_EASE = 0.35
FACE_AWARE_LEGACY_DEFAULT_SUBTITLE_MARGINS = {270, 320, 405, 520}
FACE_AWARE_TOP_CAPTION_MAX_LINES = 2
FACE_AWARE_TOP_CAPTION_LINE_HEIGHT_MULTIPLIER = 1.15
FACE_AWARE_TOP_CAPTION_SUBSCRIBE_GAP_RATIO = 50.0 / 1920.0
FACE_AWARE_SHORTS_UI_TOP_RATIO = 0.8
FACE_AWARE_SUBSCRIBE_TARGET_WIDTH_RATIO = 380.0 / 1080.0
OUTREACH_SUBSCRIBE_BOTTOM_RATIO = 1500.0 / 1920.0
OUTREACH_BLUR_WIDTH = 270
OUTREACH_BLUR_HEIGHT = 480
OUTREACH_BLUR_SIGMA = 20
OUTREACH_BACKGROUND_DARKEN_OPACITY = 0.32
CLIP_EDGE_SNAP_WINDOW_SECONDS = 0.250
CLIP_EDGE_WORD_GUARD_SECONDS = 0.030
CLIP_EDGE_UNSELECTED_WORD_MARGIN_SECONDS = 0.080
CLIP_AUDIO_FADE_IN_SECONDS = 0.050
CLIP_AUDIO_FADE_OUT_SECONDS = 0.080
CLIP_EDGE_ENERGY_FRAME_SECONDS = 0.010
CLIP_EDGE_SILENCE_HOLD_SECONDS = 0.040
CLIP_EDGE_SILENCE_RATIO = 0.25
CLIP_EDGE_SHORT_TRANSCRIPT_GAP_SECONDS = 0.040
CLIP_EDGE_OUTER_RMS_SILENCE_RATIO = 0.60
CLIP_EDGE_HIGH_FREQUENCY_RATIO = 0.20
CLIP_EDGE_ANALYSIS_SAMPLE_RATE = 32000
CLIP_EDGE_HIGH_FREQUENCY_MIN_HZ = 4000.0
CLIP_EDGE_HIGH_FREQUENCY_MAX_HZ = 10000.0
CLIP_EDGE_END_SAFETY_SECONDS = 0.200
CLIP_EDGE_MAX_END_SEARCH_SECONDS = 0.400

CROP_TARGET_SIZE = 1080  # reference crop resolution before resizing for display
VIDEO_TARGET_WIDTH = DESIGN_GEOMETRY["width"]
_target_height = int(round(VIDEO_TARGET_WIDTH * 16 / 9))
VIDEO_TARGET_HEIGHT = _target_height + (_target_height % 2)
VIDEO_OVERLAY_WIDTH = 900
VIDEO_OVERLAY_TOP_OFFSET = DEFAULT_VIDEO_OVERLAY_OFFSET
PODCAST_LANDSCAPE_WIDTH = 1280
PODCAST_LANDSCAPE_HEIGHT = 720
ORIGINAL_LAYOUT_MAX_WIDTH = DESIGN_GEOMETRY["original_width"]
ORIGINAL_LAYOUT_MAX_HEIGHT = DESIGN_GEOMETRY["original_height"]
ORIGINAL_LAYOUT_HD_MAX_WIDTH = DESIGN_GEOMETRY["original_hd_width"]
ORIGINAL_LAYOUT_HD_MAX_HEIGHT = DESIGN_GEOMETRY["original_hd_height"]
VIDEO_DATE_BOTTOM_MARGIN = 250
DEFAULT_VIDEO_DATE_TOP = VIDEO_TARGET_HEIGHT - VIDEO_DATE_BOTTOM_MARGIN - 24
TITLE_WRAP_LENGTH = 35
TITLE_WRAP_SIDE_MARGIN = DESIGN_GEOMETRY["title_side_margin"]
TITLE_WRAP_MAX_LINES = DESIGN_GEOMETRY["title_max_lines"]
TITLE_WRAP_MIN_FONT_SIZE = DESIGN_GEOMETRY["title_min_font_size"]
TITLE_BOX_BORDER_WIDTH = DESIGN_GEOMETRY["title_box_border"]
STATIC_VISUAL_MAP = {entry["key"]: entry for entry in STATIC_VISUAL_PRESETS}
PILLOW_RAQM_AVAILABLE = bool(features.check("raqm"))


def _apply_low_memory_ffmpeg_settings(command: list[str]) -> list[str]:
    """Bound ffmpeg filter and encoder concurrency on memory-limited hosts."""
    command[1:1] = ["-filter_threads", "1", "-filter_complex_threads", "1"]
    # -threads is a per-file option. Bound every decoder as well as libx264;
    # otherwise a command with several image/video inputs still creates a large
    # decoder pool even though the output encoder is limited.
    for input_index in reversed(
        [index for index, argument in enumerate(command) if argument == "-i"]
    ):
        command[input_index:input_index] = ["-threads", str(FFMPEG_RENDER_THREADS)]
    output_index = len(command) - 1
    command[output_index:output_index] = ["-threads", str(FFMPEG_RENDER_THREADS)]
    return command


def _overlay_crop_bounds(image: Image.Image) -> Optional[tuple[int, int, int, int]]:
    bounds = image.getchannel("A").getbbox()
    if not bounds:
        return None
    return (
        max(0, ((bounds[0] - 2) // 2) * 2),
        max(0, ((bounds[1] - 2) // 2) * 2),
        min(image.width, ((bounds[2] + 3) // 2) * 2),
        min(image.height, ((bounds[3] + 3) // 2) * 2),
    )


def _render_overlay_shapes(
    shapes: Optional[list[Dict[str, Any]]],
    *,
    target_width: int,
    target_height: int,
    owner_user_id: Optional[str] = None,
    brand_id: Optional[str] = None,
) -> list[tuple[Path, int, int]]:
    if not shapes:
        return []
    scale_x = float(target_width) / 1080.0
    scale_y = float(target_height) / 1920.0
    overlays: list[tuple[Path, int, int]] = []
    for shape in list(shapes)[:5]:
        if not isinstance(shape, dict):
            continue
        try:
            coordinate_min = float(DESIGN_GEOMETRY["shape_coordinate_min"])
            coordinate_max = float(DESIGN_GEOMETRY["shape_coordinate_max"])
            size_max = float(DESIGN_GEOMETRY["shape_size_max"])
            x = max(coordinate_min, min(coordinate_max, float(shape.get("x", 0))))
            y = max(coordinate_min, min(coordinate_max, float(shape.get("y", 0))))
            w = max(1.0, min(size_max, float(shape.get("w", 1))))
            h = max(1.0, min(size_max, float(shape.get("h", 1))))
            alpha = max(0, min(100, int(round(float(shape.get("alpha", 100))))))
            radius = max(0.0, float(shape.get("radius", 0)))
        except Exception:
            continue
        left = int(round(x * scale_x))
        top = int(round(y * scale_y))
        right = int(round((x + w) * scale_x))
        bottom = int(round((y + h) * scale_y))
        canvas = Image.new("RGBA", (target_width, target_height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas, "RGBA")
        if str(shape.get("type") or "shape").strip().lower() == "image":
            managed_path = None
            try:
                local_override = str(shape.get("_image_path") or "").strip()
                if local_override:
                    image_path = Path(local_override)
                else:
                    if not owner_user_id:
                        raise ValueError("Overlay image owner is missing")
                    from app.video_shorts.services.overlay_assets import resolve_overlay_image_asset

                    image_path, managed_path = resolve_overlay_image_asset(
                        str(shape.get("asset_id") or ""),
                        owner_user_id=str(owner_user_id),
                        brand_id=brand_id,
                    )
                with Image.open(image_path) as source_image:
                    overlay_image = source_image.convert("RGBA").resize(
                        (max(1, right - left), max(1, bottom - top)),
                        Image.Resampling.LANCZOS,
                    )
                if alpha < 100:
                    alpha_channel = overlay_image.getchannel("A").point(
                        lambda value: int(round(value * alpha / 100.0))
                    )
                    overlay_image.putalpha(alpha_channel)
                canvas.alpha_composite(overlay_image, (left, top))
            except Exception as exc:
                current_app.logger.warning(
                    "Overlay image skipped asset_id=%s owner_user_id=%s brand_id=%s error=%s",
                    shape.get("asset_id"),
                    owner_user_id,
                    brand_id,
                    exc,
                )
            finally:
                if managed_path is not None:
                    managed_path.cleanup()
        else:
            color = str(shape.get("color") or "#000000").strip().lstrip("#")
            if not re.fullmatch(r"[0-9A-Fa-f]{6}", color):
                color = "000000"
            rgba = tuple(int(color[offset:offset + 2], 16) for offset in (0, 2, 4)) + (round(alpha * 255 / 100),)
            scaled_radius = int(round(radius * min(scale_x, scale_y)))
            draw.rounded_rectangle(
                [left, top, max(left + 1, right), max(top + 1, bottom)],
                radius=max(0, scaled_radius),
                fill=rgba,
            )
        bounds = _overlay_crop_bounds(canvas)
        if bounds:
            handle = tempfile.NamedTemporaryFile(prefix="minti-shapes-", suffix=".png", delete=False)
            handle.close()
            output = Path(handle.name)
            canvas.crop(bounds).save(output, format="PNG")
            overlays.append((output, bounds[0], bounds[1]))
    return overlays


def _even_dimension(value: float) -> int:
    safe = max(2, int(round(float(value or 0))))
    return safe if safe % 2 == 0 else safe - 1


def _original_layout_target_dimensions(source_width: Any, source_height: Any) -> tuple[int, int]:
    """Return an even source-aspect canvas for Original layout, capped at 720p/1080p."""
    try:
        width = float(source_width or 0)
        height = float(source_height or 0)
    except (TypeError, ValueError):
        width = 0
        height = 0
    if width <= 0 or height <= 0:
        return PODCAST_LANDSCAPE_WIDTH, PODCAST_LANDSCAPE_HEIGHT
    max_width = ORIGINAL_LAYOUT_HD_MAX_WIDTH if width >= ORIGINAL_LAYOUT_HD_MAX_WIDTH or height >= ORIGINAL_LAYOUT_HD_MAX_HEIGHT else ORIGINAL_LAYOUT_MAX_WIDTH
    max_height = ORIGINAL_LAYOUT_HD_MAX_HEIGHT if width >= ORIGINAL_LAYOUT_HD_MAX_WIDTH or height >= ORIGINAL_LAYOUT_HD_MAX_HEIGHT else ORIGINAL_LAYOUT_MAX_HEIGHT
    scale = min(float(max_width) / width, float(max_height) / height, 1.0)
    target_width = _even_dimension(width * scale)
    target_height = _even_dimension(height * scale)
    return max(2, target_width), max(2, target_height)


def _normalize_original_zoom_rect(raw_value: Any) -> Optional[Dict[str, float]]:
    if raw_value is None:
        return None
    if isinstance(raw_value, str):
        raw_text = raw_value.strip()
        if not raw_text:
            return None
        try:
            parsed = json.loads(raw_text)
        except Exception:
            return None
    elif isinstance(raw_value, dict):
        parsed = raw_value
    else:
        return None
    try:
        x = float(parsed.get("x"))
        y = float(parsed.get("y"))
        w = float(parsed.get("w"))
        h = float(parsed.get("h"))
    except Exception:
        return None
    if not all(math.isfinite(value) for value in (x, y, w, h)):
        return None
    w = max(0.4, min(1.0, w))
    h = max(0.4, min(1.0, h))
    x = max(0.0, min(1.0 - w, x))
    y = max(0.0, min(1.0 - h, y))
    if w >= 0.999 and h >= 0.999:
        return None
    return {"x": x, "y": y, "w": w, "h": h}


def _ffmpeg_escape(text: str) -> str:
    if not text:
        return ""
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("%", "\\%")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("'", "\\'")
        .replace("\"", "\\\"")
    )


def _ffmpeg_final_speed(stderr: str | None) -> str:
    matches = re.findall(r"speed=\s*([^\s]+)", stderr or "")
    return matches[-1] if matches else "unknown"


def _format_loadavg(loadavg: tuple[float, float, float] | None) -> str:
    if not loadavg:
        return "unknown"
    return ",".join(f"{value:.2f}" for value in loadavg)


def _normalize_keep_ranges_for_trim(keep_ranges: Optional[list[Dict[str, Any]]]) -> list[dict[str, Any]]:
    ranges: list[dict[str, Any]] = []
    hook: Optional[dict[str, Any]] = None
    for item in keep_ranges or []:
        if not isinstance(item, dict):
            continue
        try:
            start = float(item.get("start"))
            end = float(item.get("end"))
        except Exception:
            continue
        if start < 0 or end <= start:
            continue
        normalized: dict[str, Any] = {"start": round(start, 6), "end": round(end, 6)}
        try:
            first_index = int(item.get("start_word_index"))
            last_index = int(item.get("end_word_index"))
        except (TypeError, ValueError):
            first_index = last_index = -1
        if first_index >= 0 and last_index >= first_index:
            normalized["start_word_index"] = first_index
            normalized["end_word_index"] = last_index
        for key in ("audio_fade_in_seconds", "audio_fade_out_seconds"):
            try:
                normalized[key] = max(0.0, float(item[key]))
            except (KeyError, TypeError, ValueError):
                pass
        if item.get("audio_verified_pause_end") is True:
            normalized["audio_verified_pause_end"] = True
        if str(item.get("role") or "").strip().lower() == "hook":
            normalized["role"] = "hook"
            normalized["transition"] = (
                "none"
                if str(item.get("transition") or "").strip().lower() == "none"
                else "flash"
            )
            normalized["hook_replay"] = hook_replay_enabled(item)
            hook = normalized
        else:
            ranges.append(normalized)
    ranges.sort(key=lambda item: (item["start"], item["end"]))
    return effective_hook_ranges(([hook] if hook else []) + ranges)


def _log_multi_range_boundary_warning(message: str, *args: Any) -> None:
    try:
        current_app.logger.warning(message, *args)
    except Exception:
        pass


def _extract_mono_pcm_window(
    src_path: Path,
    *,
    window_start: float,
    duration: float,
    sample_rate: int = 16000,
) -> np.ndarray:
    """Read one mono PCM audio window for all multi-range boundary analysis."""
    if duration <= 0:
        return np.array([], dtype=np.float32)
    resolved_ffmpeg = _resolve_ffmpeg()
    cmd = [
        resolved_ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, window_start):.6f}",
        "-t",
        f"{duration:.6f}",
        "-i",
        str(src_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    result = run_media_subprocess(
        cmd,
        operation="multi_range_boundary_audio",
        context=f"src={src_path.name} start={window_start:.3f} duration={duration:.3f}",
        check=True,
        timeout=scale_media_timeout(FFMPEG_SHORT_TIMEOUT, duration_seconds=duration, multiplier=1.0, extra_seconds=30),
        capture_output=True,
        text=False,
    )
    return np.frombuffer(result.stdout or b"", dtype=np.int16).astype(np.float32) / 32768.0


def _lowest_energy_time_in_pcm_window(
    pcm: np.ndarray,
    *,
    window_start: float,
    search_start: float,
    search_end: float,
    sample_rate: int = 16000,
    frame_seconds: float = 0.01,
) -> Optional[float]:
    """Return the center time of the quietest 10ms frame inside a source-time window."""
    if pcm.size == 0 or search_end <= search_start:
        return None
    frame_size = max(1, int(round(sample_rate * frame_seconds)))
    first_sample = max(0, int(round((search_start - window_start) * sample_rate)))
    last_sample = min(int(pcm.size), int(round((search_end - window_start) * sample_rate)))
    if last_sample <= first_sample:
        return None
    best_rms: Optional[float] = None
    best_offset = first_sample
    for offset in range(first_sample, max(first_sample + 1, last_sample - frame_size + 1), frame_size):
        frame = pcm[offset : min(offset + frame_size, last_sample)]
        if frame.size == 0:
            continue
        rms = float(np.sqrt(np.mean(np.square(frame))))
        if best_rms is None or rms < best_rms:
            best_rms = rms
            best_offset = offset
    center_sample = best_offset + (frame_size / 2.0)
    return window_start + (center_sample / float(sample_rate))


def _rms_energy_frames(
    pcm: np.ndarray,
    *,
    window_start: float,
    search_start: float,
    search_end: float,
    sample_rate: int = 16000,
    frame_seconds: float = CLIP_EDGE_ENERGY_FRAME_SECONDS,
) -> list[tuple[float, float]]:
    """Return ``(frame_start, rms)`` values on the source timeline."""
    if pcm.size == 0 or search_end <= search_start:
        return []
    frame_size = max(1, int(round(sample_rate * frame_seconds)))
    first_sample = max(0, int(round((search_start - window_start) * sample_rate)))
    last_sample = min(int(pcm.size), int(round((search_end - window_start) * sample_rate)))
    frames: list[tuple[float, float]] = []
    for offset in range(first_sample, max(first_sample, last_sample - frame_size) + 1, frame_size):
        frame = pcm[offset : min(offset + frame_size, last_sample)]
        if frame.size < frame_size:
            break
        rms = float(np.sqrt(np.mean(np.square(frame))))
        frames.append((window_start + (offset / float(sample_rate)), rms))
    return frames


def _audio_energy_frames(
    pcm: np.ndarray,
    *,
    window_start: float,
    search_start: float,
    search_end: float,
    sample_rate: int = CLIP_EDGE_ANALYSIS_SAMPLE_RATE,
    frame_seconds: float = CLIP_EDGE_ENERGY_FRAME_SECONDS,
) -> list[tuple[float, float, float]]:
    """Return source time, broadband RMS, and 4-10 kHz energy per frame."""
    if pcm.size == 0 or search_end <= search_start:
        return []
    frame_size = max(1, int(round(sample_rate * frame_seconds)))
    first_sample = max(0, int(round((search_start - window_start) * sample_rate)))
    last_sample = min(int(pcm.size), int(round((search_end - window_start) * sample_rate)))
    frequencies = np.fft.rfftfreq(frame_size, d=1.0 / float(sample_rate))
    high_frequency_mask = (
        (frequencies >= CLIP_EDGE_HIGH_FREQUENCY_MIN_HZ)
        & (frequencies <= CLIP_EDGE_HIGH_FREQUENCY_MAX_HZ)
    )
    window = np.hanning(frame_size).astype(np.float32)
    frames: list[tuple[float, float, float]] = []
    for offset in range(first_sample, max(first_sample, last_sample - frame_size) + 1, frame_size):
        frame = pcm[offset : min(offset + frame_size, last_sample)]
        if frame.size < frame_size:
            break
        rms = float(np.sqrt(np.mean(np.square(frame))))
        spectrum = np.fft.rfft(frame * window)
        high_frequency_band = spectrum[high_frequency_mask]
        high_frequency_energy = (
            float(np.sqrt(np.mean(np.square(np.abs(high_frequency_band)))) / frame_size)
            if high_frequency_band.size
            else 0.0
        )
        frames.append(
            (
                window_start + (offset / float(sample_rate)),
                rms,
                high_frequency_energy,
            )
        )
    return frames


def _relative_silence_thresholds(
    frames: list[tuple[float, float, float]],
) -> tuple[float, float]:
    if not frames:
        return 0.0, 0.0
    rms_values = np.asarray([rms for _, rms, _ in frames], dtype=np.float32)
    high_values = np.asarray([high for _, _, high in frames], dtype=np.float32)
    return (
        max(1e-6, float(np.percentile(rms_values, 75)) * CLIP_EDGE_OUTER_RMS_SILENCE_RATIO),
        max(1e-8, float(np.percentile(high_values, 75)) * CLIP_EDGE_HIGH_FREQUENCY_RATIO),
    )


def _sustained_combined_silence_runs(
    frames: list[tuple[float, float, float]],
    *,
    rms_threshold: float,
    high_frequency_threshold: float,
) -> list[tuple[float, float]]:
    quiet_frames = [
        (time_value, max(rms / max(rms_threshold, 1e-12), high / max(high_frequency_threshold, 1e-12)))
        for time_value, rms, high in frames
    ]
    return _sustained_silence_runs(quiet_frames, threshold=1.0)


def _lowest_combined_energy_frame_time(
    frames: list[tuple[float, float, float]],
    *,
    rms_threshold: float,
    high_frequency_threshold: float,
    prefer_after: Optional[float] = None,
) -> Optional[float]:
    candidates = frames
    if prefer_after is not None:
        after = [
            item
            for item in frames
            if item[0] + CLIP_EDGE_ENERGY_FRAME_SECONDS >= prefer_after
        ]
        if after:
            candidates = after
    if not candidates:
        return None
    frame_start, _, _ = min(
        candidates,
        key=lambda item: (
            max(
                item[1] / max(rms_threshold, 1e-12),
                item[2] / max(high_frequency_threshold, 1e-12),
            ),
            item[0],
        ),
    )
    return frame_start + (CLIP_EDGE_ENERGY_FRAME_SECONDS / 2.0)


def _relative_silence_threshold(frames: list[tuple[float, float]]) -> float:
    """Derive a noise threshold from the local speech level, not absolute volume."""
    if not frames:
        return 0.0
    values = np.asarray([rms for _, rms in frames], dtype=np.float32)
    speech_level = float(np.percentile(values, 75))
    return max(1e-6, speech_level * CLIP_EDGE_SILENCE_RATIO)


def _sustained_silence_runs(
    frames: list[tuple[float, float]],
    *,
    threshold: float,
    frame_seconds: float = CLIP_EDGE_ENERGY_FRAME_SECONDS,
    hold_seconds: float = CLIP_EDGE_SILENCE_HOLD_SECONDS,
) -> list[tuple[float, float]]:
    """Find quiet runs that last long enough to be a real speech boundary."""
    required = max(1, int(math.ceil(hold_seconds / frame_seconds)))
    runs: list[tuple[float, float]] = []
    run_start: Optional[int] = None
    for index, (_, rms) in enumerate(frames + [(0.0, threshold + 1.0)]):
        if index < len(frames) and rms <= threshold:
            if run_start is None:
                run_start = index
            continue
        if run_start is not None and index - run_start >= required:
            start_time = frames[run_start][0]
            end_time = frames[index - 1][0] + frame_seconds
            runs.append((start_time, end_time))
        run_start = None
    return runs


def _lowest_energy_frame_time(frames: list[tuple[float, float]], *, prefer_after: Optional[float] = None) -> Optional[float]:
    candidates = frames
    if prefer_after is not None:
        after = [item for item in frames if item[0] + CLIP_EDGE_ENERGY_FRAME_SECONDS >= prefer_after]
        if after:
            candidates = after
    if not candidates:
        return None
    frame_start, _ = min(candidates, key=lambda item: (item[1], item[0]))
    return frame_start + (CLIP_EDGE_ENERGY_FRAME_SECONDS / 2.0)


def _cut_inside_short_gap_audio_pause(
    pcm: np.ndarray,
    *,
    window_start: float,
    search_start: float,
    search_end: float,
    transcript_boundary: float,
    sample_rate: int,
) -> Optional[tuple[float, float]]:
    """Return an end cut and fade wholly inside a real pause between speech."""
    frames = _audio_energy_frames(
        pcm,
        window_start=window_start,
        search_start=search_start,
        search_end=search_end,
        sample_rate=sample_rate,
    )
    if not frames:
        return None
    rms_threshold, high_frequency_threshold = _relative_silence_thresholds(frames)
    quiet_runs = _sustained_combined_silence_runs(
        frames,
        rms_threshold=rms_threshold,
        high_frequency_threshold=high_frequency_threshold,
    )
    if not quiet_runs:
        return None

    # A real inter-word pause has audible material on both sides. This avoids
    # treating a quiet phoneme or the edge of the analysis window as a pause.
    internal_runs: list[tuple[float, float]] = []
    for run_start, run_end in quiet_runs:
        has_speech_before = any(
            time_value < run_start
            and (rms > rms_threshold or high > high_frequency_threshold)
            for time_value, rms, high in frames
        )
        has_speech_after = any(
            time_value >= run_end
            and (rms > rms_threshold or high > high_frequency_threshold)
            for time_value, rms, high in frames
        )
        if has_speech_before and has_speech_after:
            internal_runs.append((run_start, min(run_end, search_end)))
    if not internal_runs:
        return None

    def run_score(run: tuple[float, float]) -> tuple[float, float, float]:
        values = [
            max(
                rms / max(rms_threshold, 1e-12),
                high / max(high_frequency_threshold, 1e-12),
            )
            for time_value, rms, high in frames
            if run[0] <= time_value < run[1]
        ]
        distance = (
            run[0] - transcript_boundary
            if transcript_boundary < run[0]
            else transcript_boundary - run[1]
            if transcript_boundary > run[1]
            else 0.0
        )
        return (distance, (sum(values) / len(values)) if values else float("inf"), run[0])

    pause_start, pause_end = min(internal_runs, key=run_score)
    pause_distance = (
        pause_start - transcript_boundary
        if transcript_boundary < pause_start
        else transcript_boundary - pause_end
        if transcript_boundary > pause_end
        else 0.0
    )
    # True Whisper word times may meet at a boundary even when the waveform
    # contains a tiny adjacent pause. Do not cross into a removed word to
    # chase a later pause; wide corrections are reserved for synthetic times.
    if pause_distance > CLIP_AUDIO_FADE_OUT_SECONDS:
        return None
    fade_duration = min(CLIP_AUDIO_FADE_OUT_SECONDS, max(0.0, pause_end - pause_start))
    if fade_duration <= 0:
        return None
    return pause_start + fade_duration, fade_duration


def _snap_keep_range_boundaries_to_audio(
    src_path: Path,
    ranges: list[dict[str, float]],
    *,
    transcript_words: Optional[list[Dict[str, Any]]] = None,
    sample_rate: int = 16000,
) -> list[dict[str, float]]:
    """Snap every cut to low energy without leaving its transcript-word gap."""
    if not ranges:
        return ranges

    def chronological_neighbors(left_index: int, right_index: int) -> bool:
        if left_index < 0 or right_index >= len(ranges):
            return False
        left = ranges[left_index]
        right = ranges[right_index]
        if left.get("role") == "hook" or right.get("role") == "hook":
            return False
        return float(left["end"]) <= float(right["start"])

    contexts = transcript_word_gap_contexts(ranges, transcript_words)
    windows: list[Tuple[str, int, float, float]] = []
    short_gap_searches: dict[int, tuple[float, float]] = {}
    for index in range(len(ranges)):
        context = contexts[index] if index < len(contexts) else {}
        if index > 0 or context:
            boundary = float(ranges[index]["start"])
            synthetic_boundary = context.get("first_timing_source") == "synthetic"
            if synthetic_boundary and context.get("first_start") is not None:
                boundary = float(context["first_start"])
            lower = max(0.0, boundary - (0.75 if synthetic_boundary else 0.20))
            upper = boundary + (0.15 if synthetic_boundary else 0.05)
            if context.get("previous_end") is not None and not synthetic_boundary:
                lower = max(lower, float(context["previous_end"]))
            if context.get("first_start") is not None and not synthetic_boundary:
                upper = min(upper, float(context["first_start"]))
            if upper < lower:
                upper = lower
            windows.append(("start", index, lower, upper))
        if index < len(ranges) - 1 or context:
            boundary = float(ranges[index]["end"])
            synthetic_boundary = context.get("last_timing_source") == "synthetic"
            if synthetic_boundary and context.get("last_end") is not None:
                boundary = float(context["last_end"])
            lower = max(0.0, boundary - (0.75 if synthetic_boundary else 0.05))
            upper = boundary + (0.15 if synthetic_boundary else 0.20)
            if context.get("last_end") is not None and not synthetic_boundary:
                lower = max(lower, float(context["last_end"]))
            if context.get("next_start") is not None and not synthetic_boundary:
                upper = min(upper, float(context["next_start"]))
            if upper < lower:
                lower = upper
            windows.append(("end", index, lower, upper))
            last_start = context.get("last_start")
            last_end = context.get("last_end")
            next_start = context.get("next_start")
            next_end = context.get("next_end")
            if None not in (last_start, last_end, next_start, next_end):
                transcript_gap = float(next_start) - float(last_end)
                if transcript_gap <= CLIP_EDGE_SHORT_TRANSCRIPT_GAP_SECONDS:
                    short_gap_searches[index] = (
                        (float(last_start) + float(last_end)) / 2.0,
                        float(next_end),
                    )
    if not windows:
        return ranges
    window_start = min(
        [item[2] for item in windows]
        + [search[0] for search in short_gap_searches.values()]
    )
    window_end = max(
        [item[3] for item in windows]
        + [search[1] for search in short_gap_searches.values()]
    )
    try:
        pcm = _extract_mono_pcm_window(
            src_path,
            window_start=window_start,
            duration=max(0.001, window_end - window_start),
            sample_rate=sample_rate,
        )
    except Exception as exc:
        _log_multi_range_boundary_warning(
            "Multi-range audio boundary analysis failed src=%s ranges=%s error=%s",
            src_path.name,
            len(ranges),
            exc,
        )
        return ranges
    adjusted = [dict(item) for item in ranges]
    adjustments: list[dict[str, Any]] = []
    for kind, index, search_start, search_end in windows:
        original = float(ranges[index][kind])
        context = contexts[index] if index < len(contexts) else {}
        synthetic_boundary = context.get(
            "first_timing_source" if kind == "start" else "last_timing_source"
        ) == "synthetic"
        synthetic_pause: Optional[tuple[float, float, float]] = None
        if synthetic_boundary:
            frames = _audio_energy_frames(
                pcm,
                window_start=window_start,
                search_start=search_start,
                search_end=search_end,
                sample_rate=sample_rate,
            )
            rms_threshold, high_frequency_threshold = _relative_silence_thresholds(frames)
            quiet_runs = _sustained_combined_silence_runs(
                frames,
                rms_threshold=rms_threshold,
                high_frequency_threshold=high_frequency_threshold,
            )
            if quiet_runs:
                substantial = [run for run in quiet_runs if run[1] - run[0] >= 0.080]
                candidates = substantial or quiet_runs
                boundary_value = float(
                    context.get("first_start" if kind == "start" else "last_end")
                    or original
                )
                pause_start, pause_end = min(
                    candidates,
                    key=lambda run: (
                        abs(run[1] - boundary_value),
                        -(run[1] - run[0]),
                    ),
                )
                synthetic_pause = (pause_start, pause_end, pause_end - pause_start)
        verified_pause: Optional[tuple[float, float]] = None
        if not synthetic_boundary and kind == "end" and index in short_gap_searches:
            pause_search_start, pause_search_end = short_gap_searches[index]
            verified_pause = _cut_inside_short_gap_audio_pause(
                pcm,
                window_start=window_start,
                search_start=pause_search_start,
                search_end=pause_search_end,
                transcript_boundary=float(contexts[index]["next_start"]),
                sample_rate=sample_rate,
            )
        if synthetic_pause is not None:
            pause_start, pause_end, pause_duration = synthetic_pause
            candidate = pause_start if kind == "start" else pause_end
            lower = search_start
            upper = search_end
            if kind == "start":
                adjusted[index]["audio_fade_in_seconds"] = round(
                    min(CLIP_AUDIO_FADE_IN_SECONDS, pause_duration), 6
                )
            else:
                adjusted[index]["audio_verified_pause_end"] = True
                adjusted[index]["audio_fade_out_seconds"] = round(
                    min(CLIP_AUDIO_FADE_OUT_SECONDS, pause_duration), 6
                )
        elif kind == "end":
            lower = max(float(ranges[index]["start"]) + 0.001, search_start)
            upper = search_end
            if chronological_neighbors(index, index + 1):
                upper = min(upper, float(ranges[index + 1]["start"]) - 0.001)
        else:
            lower = search_start
            if chronological_neighbors(index - 1, index):
                lower = max(lower, float(adjusted[index - 1]["end"]) + 0.001)
            upper = min(float(ranges[index]["end"]) - 0.001, search_end)
        if synthetic_pause is not None:
            # The sustained pause already supplied the boundary candidate.
            pass
        elif verified_pause is not None:
            candidate, pause_fade = verified_pause
            if chronological_neighbors(index, index + 1):
                candidate = min(candidate, float(ranges[index + 1]["start"]) - 0.001)
            lower = float(ranges[index]["start"]) + 0.001
            upper = max(lower, short_gap_searches[index][1])
            adjusted[index]["audio_verified_pause_end"] = True
            adjusted[index]["audio_fade_out_seconds"] = round(pause_fade, 6)
        elif upper <= lower:
            candidate = lower
        else:
            candidate = _lowest_energy_time_in_pcm_window(
                pcm,
                window_start=window_start,
                search_start=lower,
                search_end=upper,
                sample_rate=sample_rate,
            )
            if candidate is None:
                candidate = min(max(original, lower), upper)
        snapped = round(min(max(candidate, lower), upper), 6)
        if synthetic_pause is None and kind == "start" and context.get("first_start") is not None:
            adjusted[index]["audio_fade_in_seconds"] = round(
                min(CLIP_AUDIO_FADE_IN_SECONDS, max(0.0, float(context["first_start"]) - snapped)),
                6,
            )
        elif (
            synthetic_pause is None
            and kind == "end"
            and context.get("last_end") is not None
            and verified_pause is None
        ):
            adjusted[index]["audio_fade_out_seconds"] = round(
                min(CLIP_AUDIO_FADE_OUT_SECONDS, max(0.0, snapped - float(context["last_end"]))),
                6,
            )
        if abs(snapped - original) > 0.0005:
            adjusted[index][kind] = snapped
            adjustments.append({"range": index, "boundary": kind, "from": round(original, 6), "to": snapped})
    if adjustments:
        try:
            current_app.logger.info(
                "Multi-range audio boundary snap src=%s adjustments=%s",
                src_path.name,
                json.dumps(adjustments, ensure_ascii=False),
            )
        except Exception:
            pass
    return adjusted


def _normalize_transcript_words_for_boundary_snap(
    transcript_words: Optional[list[Dict[str, Any]]],
) -> list[dict[str, Any]]:
    words: list[dict[str, Any]] = []
    for item in transcript_words or []:
        if not isinstance(item, dict):
            continue
        try:
            start = float(item.get("start"))
            end = float(item.get("end"))
        except (TypeError, ValueError):
            continue
        if start < 0 or end < start:
            continue
        try:
            word_index = int(item.get("index"))
        except (TypeError, ValueError):
            word_index = len(words)
        timing_source = str(item.get("timing_source") or "whisper_word").strip().lower()
        words.append(
            {
                "start": start,
                "end": end,
                "index": word_index,
                "timing_source": timing_source if timing_source in {"whisper_word", "synthetic"} else "whisper_word",
            }
        )
    return sorted(words, key=lambda item: (item["start"], item["end"]))


def transcript_word_gap_contexts(
    ranges: list[dict[str, Any]],
    transcript_words: Optional[list[Dict[str, Any]]],
) -> list[dict[str, Optional[float]]]:
    """Return the transcript gap surrounding every kept range boundary.

    Explicit word indexes are authoritative. Legacy ranges fall back to the
    closest word edge within the normal snap window so older auto clips use
    the same boundary contract without guessing across a distant word.
    """
    words = _normalize_transcript_words_for_boundary_snap(transcript_words)
    if not ranges or not words:
        return []
    index_positions = {int(word["index"]): position for position, word in enumerate(words)}
    contexts: list[dict[str, Optional[float]]] = []
    for item in ranges:
        current_start = float(item["start"])
        current_end = float(item["end"])
        explicit_first = item.get("start_word_index")
        explicit_last = item.get("end_word_index")
        first_position = None
        last_position = None
        try:
            first_position = index_positions.get(int(explicit_first))
        except (TypeError, ValueError):
            pass
        try:
            last_position = index_positions.get(int(explicit_last))
        except (TypeError, ValueError):
            pass
        if first_position is None:
            candidate = min(range(len(words)), key=lambda index: abs(words[index]["start"] - current_start))
            if abs(words[candidate]["start"] - current_start) <= CLIP_EDGE_SNAP_WINDOW_SECONDS:
                first_position = candidate
        if last_position is None:
            candidate = min(range(len(words)), key=lambda index: abs(words[index]["end"] - current_end))
            if abs(words[candidate]["end"] - current_end) <= CLIP_EDGE_SNAP_WINDOW_SECONDS:
                last_position = candidate
        contexts.append(
            {
                "previous_end": words[first_position - 1]["end"] if first_position is not None and first_position > 0 else None,
                "previous_timing_source": words[first_position - 1]["timing_source"] if first_position is not None and first_position > 0 else None,
                "first_start": words[first_position]["start"] if first_position is not None else None,
                "first_timing_source": words[first_position]["timing_source"] if first_position is not None else None,
                "last_end": words[last_position]["end"] if last_position is not None else None,
                "last_start": words[last_position]["start"] if last_position is not None else None,
                "last_timing_source": words[last_position]["timing_source"] if last_position is not None else None,
                "next_start": (
                    words[last_position + 1]["start"]
                    if last_position is not None and last_position < len(words) - 1
                    else None
                ),
                "next_timing_source": (
                    words[last_position + 1]["timing_source"]
                    if last_position is not None and last_position < len(words) - 1
                    else None
                ),
                "next_end": (
                    words[last_position + 1]["end"]
                    if last_position is not None and last_position < len(words) - 1
                    else None
                ),
            }
        )
    return contexts


def _outer_word_boundary_context(
    ranges: list[dict[str, float]],
    transcript_words: Optional[list[Dict[str, Any]]],
) -> dict[str, Optional[float]]:
    """Find transcript neighbors around the selected outer words."""
    words = _normalize_transcript_words_for_boundary_snap(transcript_words)
    if not ranges or not words:
        return {}
    current_start = float(ranges[0]["start"])
    current_end = float(ranges[-1]["end"])
    explicit_first = ranges[0].get("start_word_index")
    explicit_last = ranges[-1].get("end_word_index")
    index_positions = {int(word["index"]): position for position, word in enumerate(words)}
    first_index = index_positions.get(int(explicit_first)) if explicit_first is not None else None
    last_index = index_positions.get(int(explicit_last)) if explicit_last is not None else None
    if first_index is None:
        first_index = min(range(len(words)), key=lambda index: abs(words[index]["start"] - current_start))
        if abs(words[first_index]["start"] - current_start) > CLIP_EDGE_SNAP_WINDOW_SECONDS:
            first_index = -1
    if last_index is None:
        last_index = min(range(len(words)), key=lambda index: abs(words[index]["end"] - current_end))
        if abs(words[last_index]["end"] - current_end) > CLIP_EDGE_SNAP_WINDOW_SECONDS:
            last_index = -1
    return {
        "previous_end": words[first_index - 1]["end"] if first_index > 0 else None,
        "first_start": words[first_index]["start"] if first_index >= 0 else None,
        "last_end": words[last_index]["end"] if last_index >= 0 else None,
        "next_start": words[last_index + 1]["start"] if 0 <= last_index < len(words) - 1 else None,
    }


def _guard_keep_ranges_from_unselected_words(
    ranges: list[dict[str, float]],
    transcript_words: Optional[list[Dict[str, Any]]],
    *,
    margin_seconds: float = CLIP_EDGE_UNSELECTED_WORD_MARGIN_SECONDS,
) -> list[dict[str, float]]:
    """Clamp every cut to the gap between its neighbouring transcript words."""
    adjusted = [dict(item) for item in ranges]
    contexts = transcript_word_gap_contexts(adjusted, transcript_words)
    if not adjusted or not contexts:
        return adjusted
    for item, context in zip(adjusted, contexts):
        synthetic_start = context.get("first_timing_source") == "synthetic"
        synthetic_end = context.get("last_timing_source") == "synthetic"
        start_lower = context.get("previous_end")
        start_upper = context.get("first_start")
        if start_lower is not None and not synthetic_start:
            item["start"] = max(float(item["start"]), float(start_lower))
        if start_upper is not None and not synthetic_start and (start_lower is None or float(start_lower) <= float(start_upper)):
            item["start"] = min(float(item["start"]), float(start_upper))
        end_lower = context.get("last_end")
        end_upper = context.get("next_start")
        if end_lower is not None and not synthetic_end:
            item["end"] = max(float(item["end"]), float(end_lower))
        if end_upper is not None and not synthetic_end and item.get("audio_verified_pause_end") is not True:
            item["end"] = min(float(item["end"]), float(end_upper))
        item["start"] = round(max(0.0, min(float(item["start"]), float(item["end"]) - 0.001)), 6)
        item["end"] = round(max(float(item["end"]), float(item["start"]) + 0.001), 6)
    return adjusted


def _snap_outer_keep_range_boundaries_to_audio(
    src_path: Path,
    ranges: list[dict[str, float]],
    transcript_words: Optional[list[Dict[str, Any]]],
    *,
    sample_rate: int = CLIP_EDGE_ANALYSIS_SAMPLE_RATE,
) -> tuple[list[dict[str, float]], dict[str, Optional[float]]]:
    """Place clip edges around speech using sustained, relative audio silence."""
    context = _outer_word_boundary_context(ranges, transcript_words)
    if not ranges or not context:
        return ranges, context
    current_start = float(ranges[0]["start"])
    current_end = float(ranges[-1]["end"])
    previous_end = context.get("previous_end")
    first_start = context.get("first_start")
    last_end = context.get("last_end")
    next_start = context.get("next_start")
    adjusted = [dict(item) for item in ranges]
    adjustments: list[dict[str, Any]] = []
    diagnostics: dict[str, Any] = {}

    def analyze(kind: str, search_start: float, search_end: float, word_boundary: float) -> None:
        original = current_start if kind == "start" else current_end
        if search_end <= search_start:
            return
        analysis_start = max(0.0, search_start - 0.15)
        analysis_end = search_end + 0.15
        try:
            pcm = _extract_mono_pcm_window(
                src_path,
                window_start=analysis_start,
                duration=max(0.001, analysis_end - analysis_start),
                sample_rate=sample_rate,
            )
        except Exception as exc:
            _log_multi_range_boundary_warning(
                "Clip outer audio boundary analysis failed src=%s boundary=%s error=%s",
                src_path.name,
                kind,
                exc,
            )
            return
        analysis_frames = _audio_energy_frames(
            pcm,
            window_start=analysis_start,
            search_start=analysis_start,
            search_end=analysis_end,
            sample_rate=sample_rate,
        )
        search_frames = [item for item in analysis_frames if search_start <= item[0] < search_end]
        rms_threshold, high_frequency_threshold = _relative_silence_thresholds(analysis_frames)
        quiet_runs = _sustained_combined_silence_runs(
            search_frames,
            rms_threshold=rms_threshold,
            high_frequency_threshold=high_frequency_threshold,
        )
        fallback = False
        if kind == "end":
            safety_floor = float(word_boundary) + CLIP_EDGE_END_SAFETY_SECONDS
            if next_start is not None and float(next_start) > float(word_boundary) + CLIP_EDGE_WORD_GUARD_SECONDS:
                safety_floor = min(safety_floor, float(next_start))
            eligible_quiet_runs = [run for run in quiet_runs if run[1] >= safety_floor]
            if eligible_quiet_runs:
                speech_edge = max(float(word_boundary), eligible_quiet_runs[0][0])
            else:
                fallback = True
                fallback_frames = [
                    item
                    for item in search_frames
                    if item[0] <= safety_floor + 0.050
                ]
                speech_edge = _lowest_combined_energy_frame_time(
                    fallback_frames or search_frames,
                    rms_threshold=rms_threshold,
                    high_frequency_threshold=high_frequency_threshold,
                    prefer_after=safety_floor,
                )
                if speech_edge is None:
                    return
                speech_edge = max(safety_floor, float(speech_edge))
            snapped = max(
                safety_floor,
                float(speech_edge) + CLIP_AUDIO_FADE_OUT_SECONDS,
            )
            snapped = max(snapped, float(word_boundary), adjusted[-1]["start"] + 0.001)
            adjusted[-1]["end"] = round(snapped, 6)
            fade_edge = snapped - CLIP_AUDIO_FADE_OUT_SECONDS
        else:
            if quiet_runs:
                # The quiet run nearest the selected speech gives the fade room.
                speech_edge = min(float(word_boundary), quiet_runs[-1][1])
            else:
                fallback = True
                candidate = _lowest_combined_energy_frame_time(
                    search_frames,
                    rms_threshold=rms_threshold,
                    high_frequency_threshold=high_frequency_threshold,
                )
                if candidate is None:
                    return
                speech_edge = min(float(word_boundary), float(candidate))
            snapped = max(search_start, float(speech_edge) - CLIP_AUDIO_FADE_IN_SECONDS)
            snapped = min(snapped, float(word_boundary), adjusted[0]["end"] - 0.001)
            adjusted[0]["start"] = round(max(0.0, snapped), 6)
            fade_edge = snapped + CLIP_AUDIO_FADE_IN_SECONDS
        diagnostics[kind] = {
            "search": [round(search_start, 6), round(search_end, 6)],
            "rms_threshold": round(rms_threshold, 8),
            "high_frequency_threshold": round(high_frequency_threshold, 10),
            "speech_edge": round(float(speech_edge), 6),
            "fade_edge": round(float(fade_edge), 6),
            "fallback_low_energy": fallback,
        }
        if abs(snapped - original) > 0.0005:
            adjustments.append({"boundary": kind, "from": round(original, 6), "to": round(snapped, 6)})

    if previous_end is not None and first_start is not None:
        start_search_start = max(0.0, float(first_start) - 0.400, float(previous_end) - 0.100)
        start_search_end = float(first_start) + 0.050
        analyze("start", start_search_start, start_search_end, float(first_start))
    if last_end is not None:
        end_search_start = max(0.0, float(last_end) - 0.050)
        end_search_end = float(last_end) + CLIP_EDGE_MAX_END_SEARCH_SECONDS
        if next_start is not None and float(next_start) > float(last_end) + CLIP_EDGE_WORD_GUARD_SECONDS:
            end_search_end = min(end_search_end, float(next_start) + 0.100)
        analyze("end", end_search_start, end_search_end, float(last_end))
    before_guards = [dict(item) for item in adjusted]
    adjusted = _guard_keep_ranges_from_unselected_words(adjusted, transcript_words)
    for index, (before, after) in enumerate(zip(before_guards, adjusted)):
        for boundary in ("start", "end"):
            if abs(float(before[boundary]) - float(after[boundary])) > 0.0005:
                adjustments.append(
                    {
                        "boundary": boundary,
                        "range_index": index,
                        "from": round(float(before[boundary]), 6),
                        "to": round(float(after[boundary]), 6),
                        "reason": "unselected_word_guard",
                    }
                )
    if adjustments:
        try:
            current_app.logger.info(
                "Clip outer audio boundary snap src=%s adjustments=%s context=%s diagnostics=%s",
                src_path.name,
                json.dumps(adjustments, ensure_ascii=False),
                json.dumps(context, ensure_ascii=False),
                json.dumps(diagnostics, ensure_ascii=False),
            )
        except Exception:
            pass
    return adjusted, context


def _audio_edge_fade_filter(
    duration: float,
    *,
    fade_in_seconds: Optional[float] = None,
    fade_out_seconds: Optional[float] = None,
) -> str:
    safe_duration = max(0.001, float(duration))
    fade_in = min(
        CLIP_AUDIO_FADE_IN_SECONDS if fade_in_seconds is None else max(0.0, float(fade_in_seconds)),
        safe_duration / 2.0,
    )
    fade_out = min(
        CLIP_AUDIO_FADE_OUT_SECONDS if fade_out_seconds is None else max(0.0, float(fade_out_seconds)),
        safe_duration / 2.0,
    )
    filters: list[str] = []
    if fade_in > 0.001:
        filters.append(f"afade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0.001:
        fade_out_start = max(fade_in, safe_duration - fade_out)
        filters.append(f"afade=t=out:st={fade_out_start:.6f}:d={fade_out:.3f}")
    return ",".join(filters) or "anull"


def _audio_range_join_fades(
    item: Dict[str, Any],
    *,
    index: int,
    range_count: int,
    range_duration: float,
) -> str:
    filters: list[str] = []
    if index > 0 and item.get("audio_fade_in_seconds") is not None:
        fade_in = min(max(0.0, float(item["audio_fade_in_seconds"])), range_duration / 2.0)
        if fade_in > 0.001:
            filters.append(f"afade=t=in:st=0:d={fade_in:.6f}")
    if index < range_count - 1 and item.get("audio_fade_out_seconds") is not None:
        fade_out = min(max(0.0, float(item["audio_fade_out_seconds"])), range_duration / 2.0)
        if fade_out > 0.001:
            filters.append(
                f"afade=t=out:st={max(0.0, range_duration - fade_out):.6f}:d={fade_out:.6f}"
            )
    return "".join(f",{audio_filter}" for audio_filter in filters)


def _trim_source_to_keep_ranges(
    src_path: Path,
    keep_ranges: list[Dict[str, Any]],
    out_path: Path,
    *,
    media_duration_seconds: Optional[float] = None,
    fallback_duration_seconds: Optional[float] = None,
    transcript_word_selection: bool = False,
) -> float:
    """Create one clip from multiple source ranges using a single ffmpeg process.

    The returned duration is the sum of kept range durations. Callers use the output
    file as a new zero-based timeline for captions, face-aware layout and compose.
    """
    ranges = _normalize_keep_ranges_for_trim(keep_ranges)
    if not ranges:
        return 0.0
    if not src_path.exists():
        raise FileNotFoundError(f"Source video not found: {src_path}")
    src_path, ranges, has_audio = resolve_keep_ranges_for_trim(
        src_path,
        ranges,
        media_duration_seconds=media_duration_seconds,
        fallback_duration_seconds=fallback_duration_seconds,
        transcript_word_selection=transcript_word_selection,
    )
    if len(ranges) <= 1:
        return max(0.0, ranges[0]["end"] - ranges[0]["start"])
    resolved_ffmpeg = _resolve_ffmpeg()
    source_fps = _probe_video_frame_rate(src_path) or 30.0
    if has_audio:
        for index, item in enumerate(ranges):
            if index >= len(keep_ranges) or not isinstance(keep_ranges[index], dict):
                continue
            keep_ranges[index]["start"] = item["start"]
            keep_ranges[index]["end"] = item["end"]
    first_start = min(float(item.get("start") or 0.0) for item in ranges)
    seek_offset = max(0.0, first_start - 2.0)
    cmd = [resolved_ffmpeg, "-y", "-stats_period", "1"]
    if seek_offset > 0:
        cmd.extend(["-ss", f"{seek_offset:.6f}", "-copyts"])
    cmd.extend(["-i", str(src_path)])
    total_duration = sum(max(0.001, float(item["end"]) - float(item["start"])) for item in ranges)
    video_sources = "".join(f"[trim_v_src_{index}]" for index in range(len(ranges)))
    filter_parts = [f"[0:v]split={len(ranges)}{video_sources}"]
    if has_audio:
        audio_sources = "".join(f"[trim_a_src_{index}]" for index in range(len(ranges)))
        filter_parts.append(f"[0:a]asplit={len(ranges)}{audio_sources}")
    concat_inputs: list[str] = []
    for index, item in enumerate(ranges):
        start = float(item["start"])
        end = float(item["end"])
        filter_parts.append(
            f"[trim_v_src_{index}]trim=start={start:.6f}:end={end:.6f},"
            f"setpts=PTS-STARTPTS,fps=fps={source_fps:.6f}:start_time=0,settb=AVTB[trim_v_{index}]"
        )
        concat_inputs.append(f"[trim_v_{index}]")
        if has_audio:
            range_duration = max(0.001, end - start)
            filter_parts.append(
                f"[trim_a_src_{index}]atrim=start={start:.6f}:end={end:.6f},"
                f"asetpts=PTS-STARTPTS,aresample=async=0:first_pts=0,"
                f"{_audio_edge_fade_filter(range_duration)}[trim_a_{index}]"
            )
            concat_inputs.append(f"[trim_a_{index}]")
    filter_parts.append(
        "".join(concat_inputs)
        + f"concat=n={len(ranges)}:v=1:a={1 if has_audio else 0}[v]"
        + ("[a]" if has_audio else "")
    )
    cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", "[v]"])
    if has_audio:
        cmd.extend(["-map", "[a]"])
    cmd.extend(["-t", f"{total_duration:.6f}"])
    cmd.extend(["-r", f"{source_fps:.6f}", "-vsync", "cfr"])
    cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-crf", "16"])
    if has_audio:
        cmd.extend(["-c:a", "aac"])
    cmd.extend(["-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(out_path)])
    current_app.logger.info("Multi-range trim ffmpeg command: %s", " ".join(cmd))
    load_start = os.getloadavg() if hasattr(os, "getloadavg") else None
    started = time.monotonic()
    result = run_media_subprocess(
        cmd,
        operation="multi_range_trim",
        context=f"src={src_path.name} output={out_path.name} ranges={len(ranges)}",
        output_paths=[out_path],
        check=True,
        timeout=scale_media_timeout(
            FFMPEG_RENDER_TIMEOUT,
            duration_seconds=total_duration,
            multiplier=2.0,
            extra_seconds=120,
        ),
        capture_output=True,
        text=True,
    )
    load_end = os.getloadavg() if hasattr(os, "getloadavg") else None
    current_app.logger.info(
        "Multi-range trim completed output=%s ranges=%s duration=%.3f elapsed_ms=%s ffmpeg_speed=%s load_start=%s load_end=%s",
        out_path.name,
        len(ranges),
        total_duration,
        int((time.monotonic() - started) * 1000),
        _ffmpeg_final_speed(result.stderr),
        _format_loadavg(load_start),
        _format_loadavg(load_end),
    )
    return total_duration


def resolve_keep_ranges_for_trim(
    src_path: Path,
    keep_ranges: list[Dict[str, Any]],
    *,
    media_duration_seconds: Optional[float] = None,
    fallback_duration_seconds: Optional[float] = None,
    transcript_word_selection: bool = False,
    transcript_words: Optional[list[Dict[str, Any]]] = None,
) -> tuple[Path, list[dict[str, float]], bool]:
    """Resolve the exact source ranges used by the multi-range ffmpeg trim."""
    ranges = _normalize_keep_ranges_for_trim(keep_ranges)
    if not src_path.exists():
        raise FileNotFoundError(f"Source video not found: {src_path}")
    normalized_src_path = _normalize_source_cache_container(src_path)
    has_audio = _has_audio_stream(normalized_src_path)
    if ranges and has_audio and transcript_words:
        ranges = _snap_keep_range_boundaries_to_audio(
            normalized_src_path,
            ranges,
            transcript_words=transcript_words,
            sample_rate=CLIP_EDGE_ANALYSIS_SAMPLE_RATE,
        )
    elif len(ranges) > 1 and has_audio:
        ranges = _snap_keep_range_boundaries_to_audio(normalized_src_path, ranges)
    elif ranges and transcript_words:
        ranges = _guard_keep_ranges_from_unselected_words(ranges, transcript_words)
    if ranges and transcript_words:
        # Multi-range snapping can move inner edges too.  Re-apply the hard
        # guard last so no audio heuristic can cross into an unselected word.
        ranges = _guard_keep_ranges_from_unselected_words(ranges, transcript_words)
    if ranges:
        normal_ranges = [item for item in ranges if item.get("role") != "hook"]
        bounds = normal_ranges or ranges
        resolution = resolve_clip_ranges(
            start=bounds[0]["start"],
            end=bounds[-1]["end"],
            keep_ranges=ranges,
            media_duration_seconds=media_duration_seconds,
            fallback_duration_seconds=fallback_duration_seconds,
            transcript_word_selection=transcript_word_selection,
        )
        if not resolution.ok:
            raise ValueError(resolution.error)
        ranges = resolution.ranges
    return normalized_src_path, ranges, has_audio


def _probe_video_frame_rate(source: Path) -> Optional[float]:
    ffprobe_cmd = [
        _resolve_ffprobe(),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=avg_frame_rate,r_frame_rate",
        "-of",
        "json",
        str(source),
    ]
    try:
        result = run_media_subprocess(
            ffprobe_cmd,
            operation="probe_video_frame_rate",
            context=f"source={source.name}",
            check=True,
            capture_output=True,
            text=True,
            timeout=FFPROBE_TIMEOUT,
        )
        data = json.loads(result.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return None
        stream = streams[0] or {}
        for key in ("avg_frame_rate", "r_frame_rate"):
            raw = str(stream.get(key) or "").strip()
            if not raw or raw == "0/0":
                continue
            if "/" in raw:
                numerator, denominator = raw.split("/", 1)
                value = float(numerator) / max(1.0, float(denominator))
            else:
                value = float(raw)
            if value > 0:
                return value
    except Exception as exc:
        current_app.logger.warning("FFprobe frame-rate check failed for %s: %s", source, exc)
    return None


def _ffmpeg_filter_expr(expr: str) -> str:
    return str(expr or "").replace("\\", "\\\\").replace(",", "\\,")


def _load_face_track_points(
    face_track_smooth_path: Optional[Path],
    *,
    clip_start: float,
    crop_w: float,
    crop_h: float,
) -> list[dict[str, float]]:
    if not face_track_smooth_path:
        return []
    path = Path(face_track_smooth_path)
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        current_app.logger.warning("Could not load face track smooth path=%s", path)
        return []
    if not isinstance(payload, list):
        return []
    sortable_rows: list[tuple[float, dict[str, Any]]] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        try:
            t_abs = float(row.get("t"))
        except Exception:
            continue
        sortable_rows.append((t_abs, row))
    points: list[dict[str, float]] = []
    last_face: Optional[tuple[float, float, float, float]] = None
    for t_abs, row in sorted(sortable_rows, key=lambda item: item[0]):
        found = bool(row.get("found", True))
        if found:
            try:
                cx = float(row.get("cx_ratio"))
                cy = float(row.get("cy_ratio"))
                w_ratio = float(row.get("w_ratio") or 0.0)
                h_ratio = float(row.get("h_ratio") or 0.0)
            except Exception:
                found = False
            else:
                if not (0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0):
                    found = False
                else:
                    last_face = (cx, cy, w_ratio, h_ratio)
        if not found:
            if last_face is None:
                continue
            cx, cy, w_ratio, h_ratio = last_face
        if last_face is None:
            continue
        points.append(
            {
                "t": max(0.0, t_abs - float(clip_start)),
                "cx": cx,
                "cy": cy,
                "w": max(0.0, min(1.0, w_ratio)),
                "h": max(0.0, min(1.0, h_ratio)),
                "detected_cx": row.get("detected_cx_ratio"),
                "detected_w": row.get("detected_w_ratio"),
                "cut": bool(row.get("cut")),
                "found": found,
            }
        )
    deduped: list[dict[str, float]] = []
    for point in sorted(points, key=lambda item: item["t"]):
        preserve_cut_boundary = bool(point.get("cut")) or bool(deduped and deduped[-1].get("cut"))
        if deduped and not preserve_cut_boundary and abs(deduped[-1]["t"] - point["t"]) < 1e-3:
            deduped[-1] = point
        else:
            deduped.append(point)
    return _stabilize_face_track_crop(
        deduped,
        crop_w=float(crop_w),
        crop_h=float(crop_h),
    )


def _stabilize_face_track_crop(
    face_track_points: list[dict[str, float]],
    *,
    crop_w: float,
    crop_h: float,
    side_margin: float = FACE_AWARE_FILL_FACE_SIDE_MARGIN,
    ease: float = FACE_AWARE_FILL_TRACK_EASE,
) -> list[dict[str, float]]:
    """Apply safe-zone/easing within shots and jump immediately at shot cuts."""
    safe_crop_w = max(0.01, min(1.0, float(crop_w)))
    safe_crop_h = max(0.01, min(1.0, float(crop_h)))
    safe_margin = max(0.0, min(0.45, float(side_margin)))
    safe_ease = max(0.01, min(1.0, float(ease)))
    max_x = max(0.0, 1.0 - safe_crop_w)
    max_y = max(0.0, 1.0 - safe_crop_h)
    current_x: Optional[float] = None
    current_y: Optional[float] = None
    gap_active = False
    stabilized: list[dict[str, float]] = []

    ordered_points = sorted(face_track_points or [], key=lambda item: float(item.get("t") or 0.0))
    for point_index, raw_point in enumerate(ordered_points):
        point = dict(raw_point)
        found = bool(point.get("found", True))
        try:
            cx = float(point.get("cx") or 0.0)
            cy = float(point.get("cy") or 0.0)
            face_w = max(0.0, min(1.0, float(point.get("w") or 0.0)))
            face_h = max(0.0, min(1.0, float(point.get("h") or 0.0)))
        except Exception:
            found = False
            cx = cy = face_w = face_h = 0.0

        if point.get("cut"):
            # A cut is a discontinuity, not motion. Seed the new shot from its first
            # confirmed face (the cut row normally carries it); never ease from the
            # previous shot or hold its crop while detection catches up.
            seed = point if found else next(
                (
                    candidate
                    for candidate in ordered_points[point_index + 1:]
                    if candidate.get("cut") or candidate.get("found", True)
                ),
                None,
            )
            if seed is not None and (seed is point or not seed.get("cut")):
                try:
                    seed_cx = float(seed.get("cx") or 0.0)
                    seed_cy = float(seed.get("cy") or 0.0)
                    seed_h = max(0.0, min(1.0, float(seed.get("h") or 0.0)))
                except Exception:
                    seed = None
                else:
                    current_x = max(0.0, min(max_x, seed_cx - (safe_crop_w / 2.0)))
                    centered_y = seed_cy - (safe_crop_h / 2.0)
                    face_top = seed_cy - (seed_h / 2.0)
                    current_y = max(0.0, min(max_y, min(centered_y, face_top)))
                    gap_active = False

        if current_x is None:
            if not found:
                continue
            current_x = max(0.0, min(max_x, cx - (safe_crop_w / 2.0)))
            current_y = max(0.0, min(max_y, cy - (safe_crop_h / 2.0)))
        elif point.get("cut"):
            # The crop was initialized from this shot's seed above. Preserve the
            # discontinuity on the cut point so the ffmpeg expression emits a jump.
            gap_active = not found
        elif not found:
            gap_active = True
            # Short dropouts were filled in the sampled track. Once a row is
            # explicitly missing, do not pin the crop indefinitely to stale x.
            neutral_x = max_x / 2.0
            current_x += (neutral_x - current_x) * safe_ease
            current_x = max(0.0, min(max_x, current_x))
        elif gap_active:
            # Resume on the last crop position. Subsequent detections ease toward the face.
            gap_active = False
        else:
            try:
                detected_cx = float(point.get("detected_cx"))
                detected_w = max(0.0, min(1.0, float(point.get("detected_w"))))
            except (TypeError, ValueError):
                detected_cx = cx
                detected_w = face_w
            face_left = detected_cx - (detected_w / 2.0)
            face_right = detected_cx + (detected_w / 2.0)
            safe_left = current_x + (safe_crop_w * safe_margin)
            safe_right = current_x + (safe_crop_w * (1.0 - safe_margin))
            target_x = current_x
            if face_left < safe_left:
                target_x = face_left - (safe_crop_w * safe_margin)
            elif face_right > safe_right:
                target_x = face_right - (safe_crop_w * (1.0 - safe_margin))
            target_x = max(0.0, min(max_x, target_x))
            current_x += (target_x - current_x) * safe_ease
            # Easing may lag, but a current detection must remain inside the crop
            # with the requested safe margin whenever the face is narrow enough.
            margin_width = safe_crop_w * safe_margin
            minimum_x = face_right + margin_width - safe_crop_w
            maximum_x = face_left - margin_width
            if minimum_x <= maximum_x:
                current_x = max(minimum_x, min(maximum_x, current_x))
            else:
                current_x = max(face_right - safe_crop_w, min(face_left, current_x))
            current_x = max(0.0, min(max_x, current_x))

            centered_y = cy - (safe_crop_h / 2.0)
            face_top = cy - (face_h / 2.0)
            current_y = min(centered_y, face_top)
            current_y = max(0.0, min(max_y, current_y))

        if found and current_x is not None:
            try:
                boundary_cx = float(point.get("detected_cx"))
                boundary_w = max(0.0, min(1.0, float(point.get("detected_w"))))
            except (TypeError, ValueError):
                boundary_cx = cx
                boundary_w = face_w
            boundary_left = boundary_cx - (boundary_w / 2.0)
            boundary_right = boundary_cx + (boundary_w / 2.0)
            margin_width = safe_crop_w * safe_margin
            minimum_x = boundary_right + margin_width - safe_crop_w
            maximum_x = boundary_left - margin_width
            if minimum_x <= maximum_x:
                current_x = max(minimum_x, min(maximum_x, current_x))
            else:
                current_x = max(boundary_right - safe_crop_w, min(boundary_left, current_x))
            current_x = max(0.0, min(max_x, current_x))

        point["found"] = found
        point["x"] = float(current_x)
        point["y"] = float(current_y or 0.0)
        stabilized.append(point)
    return stabilized


def _has_manual_reframe(
    *,
    user_reframed: bool,
    crop_x: float,
    crop_y: float,
    crop_w: float,
    crop_h: float,
) -> bool:
    """A lock only represents a manual reframe when the saved box is non-default."""
    eps = 1e-6
    is_default = (
        abs(float(crop_x)) < eps
        and abs(float(crop_y)) < eps
        and abs(float(crop_w) - 1.0) < eps
        and abs(float(crop_h) - 1.0) < eps
    )
    return bool(user_reframed and not is_default)


def _fill_crop_box_for_canvas(
    *,
    crop_x: float,
    crop_y: float,
    crop_w: float,
    crop_h: float,
    is_default_crop: bool,
    source_width: Optional[int],
    source_height: Optional[int],
    target_width: int,
    target_height: int,
) -> tuple[float, float, float, float]:
    """Return the effective source-ratio crop used to fill the output canvas."""
    if not is_default_crop:
        return crop_x, crop_y, crop_w, crop_h
    try:
        source_aspect = float(source_width) / float(source_height)
        target_aspect = float(target_width) / float(target_height)
    except (TypeError, ValueError, ZeroDivisionError):
        return crop_x, crop_y, crop_w, crop_h
    if source_aspect > target_aspect:
        fill_w = max(0.01, min(1.0, target_aspect / source_aspect))
        return (1.0 - fill_w) / 2.0, 0.0, fill_w, 1.0
    fill_h = max(0.01, min(1.0, source_aspect / target_aspect))
    return 0.0, (1.0 - fill_h) / 2.0, 1.0, fill_h


def _face_aware_fill_zoom_for_segment(
    face_track_points: list[dict[str, float]],
    *,
    segment_start: float,
    segment_end: float,
    crop_w: float,
    crop_h: float,
    min_face_frac: float = FACE_AWARE_FILL_ZOOM_MIN_FACE_FRAC,
    max_zoom: float = FACE_AWARE_FILL_ZOOM_MAX,
) -> float:
    """Zoom only unusually small faces, bounded by headroom and horizontal face margins."""
    try:
        safe_crop_w = max(0.01, min(1.0, float(crop_w)))
        safe_crop_h = max(0.01, min(1.0, float(crop_h)))
        safe_min_face_frac = max(0.01, min(1.0, float(min_face_frac)))
        safe_max_zoom = max(1.0, float(max_zoom))
    except Exception:
        return 1.0
    observations: list[tuple[float, float]] = []
    for point in face_track_points or []:
        if point.get("found") is False:
            continue
        try:
            t_val = float(point.get("t") or 0.0)
            h_val = float(point.get("h") or 0.0)
            w_val = float(point.get("w") or 0.0)
        except Exception:
            continue
        if float(segment_start) <= t_val <= float(segment_end) and h_val > 0:
            observations.append((h_val, max(0.0, w_val)))
    if not observations:
        return 1.0
    heights = sorted(item[0] for item in observations)
    mid = len(heights) // 2
    median_h = heights[mid] if len(heights) % 2 else (heights[mid - 1] + heights[mid]) / 2.0
    if median_h >= safe_min_face_frac:
        return 1.0
    zoom = min(safe_max_zoom, safe_min_face_frac / max(0.001, median_h))
    usable_width_ratio = 1.0 - (2.0 * FACE_AWARE_FILL_FACE_SIDE_MARGIN)
    for face_h, face_w in observations:
        zoom = min(zoom, safe_crop_h / max(0.001, face_h))
        if face_w > 0:
            zoom = min(zoom, (safe_crop_w * usable_width_ratio) / face_w)
    return round(max(1.0, zoom), 6)


def _piecewise_linear_ratio_expr(
    points: list[dict[str, float]],
    key: str,
    *,
    time_expr: str = "t",
) -> Optional[str]:
    cleaned: list[dict[str, float]] = []
    for point in sorted(points or [], key=lambda item: float(item.get("t") or 0.0)):
        try:
            t_val = float(point["t"])
            value = float(point[key])
        except Exception:
            continue
        normalized = {"t": t_val, key: value, "cut": bool(point.get("cut"))}
        preserve_cut_boundary = bool(normalized["cut"]) or bool(cleaned and cleaned[-1].get("cut"))
        if cleaned and not preserve_cut_boundary and abs(float(cleaned[-1]["t"]) - t_val) < 1e-6:
            cleaned[-1] = normalized
        else:
            cleaned.append(normalized)
    points = cleaned
    if not points:
        return None
    if len(points) == 1:
        return f"{points[0][key]:.6f}"
    t_var = str(time_expr or "t")

    def _linear_expr(linear_points: list[dict[str, float]]) -> str:
        if len(linear_points) == 1:
            return f"{float(linear_points[0][key]):.6f}"
        parts: list[str] = []
        first = linear_points[0]
        if float(first["t"]) > 0:
            parts.append(f"(lt({t_var},{float(first['t']):.6f})*{float(first[key]):.6f})")
        for index in range(0, len(linear_points) - 1):
            current = linear_points[index]
            nxt = linear_points[index + 1]
            t0 = float(current["t"])
            t1 = float(nxt["t"])
            v0 = float(current[key])
            v1 = float(nxt[key])
            if t1 - t0 < 1e-4:
                segment_expr = f"{v0:.6f}"
            else:
                segment_expr = f"({v0:.6f}+({v1 - v0:.6f})*({t_var}-{t0:.6f})/{t1 - t0:.6f})"
            if t1 - t0 >= 1e-4:
                parts.append(f"(gte({t_var},{t0:.6f})*lt({t_var},{t1:.6f})*{segment_expr})")
        last = linear_points[-1]
        parts.append(f"(gte({t_var},{float(last['t']):.6f})*{float(last[key]):.6f})")
        return "+".join(parts)

    shot_starts = [index for index, point in enumerate(points) if index > 0 and point.get("cut")]
    if shot_starts:
        chunks: list[list[dict[str, float]]] = []
        start_index = 0
        for cut_index in shot_starts:
            chunks.append(points[start_index:cut_index])
            start_index = cut_index
        chunks.append(points[start_index:])
        expression = _linear_expr(chunks[-1])
        for chunk, cut_index in reversed(list(zip(chunks[:-1], shot_starts))):
            cut_time = float(points[cut_index]["t"])
            expression = f"if(lt({t_var},{cut_time:.6f}),{_linear_expr(chunk)},{expression})"
        return expression

    return _linear_expr(points)


def _sanitize_text_for_overlay(text: str, max_len: int = 160) -> str:
    if not text:
        return ""
    t = (text or "").replace("\n", " ").replace("\r", " ").strip()
    t = t[:max_len]
    # remove only non-printable control chars, keep Unicode accents
    t = "".join(ch for ch in t if ord(ch) >= 32)
    return t


def _measure_text_width(font: ImageFont.FreeTypeFont, text: str) -> int:
    if not text:
        return 0
    try:
        return int(round(float(font.getlength(text))))
    except Exception:
        bbox = font.getbbox(text)
        return int(max(0, bbox[2] - bbox[0]))


def _measure_line_height(font: ImageFont.FreeTypeFont) -> int:
    try:
        ascent, descent = font.getmetrics()
        return int(max(1, ascent + descent))
    except Exception:
        bbox = font.getbbox("Ag")
        return int(max(1, bbox[3] - bbox[1]))


def _load_title_font(font_path: Optional[str], font_size: int) -> Optional[ImageFont.FreeTypeFont]:
    candidate = Path(str(font_path or "")).expanduser() if font_path else None
    if not candidate or not candidate.exists():
        return None
    try:
        kwargs: Dict[str, Any] = {}
        if PILLOW_RAQM_AVAILABLE and candidate == ARABIC_FALLBACK_FONT_PATH:
            kwargs["layout_engine"] = ImageFont.Layout.RAQM
        font = ImageFont.truetype(str(candidate), int(font_size), **kwargs)
        if candidate == ARABIC_FALLBACK_FONT_PATH:
            try:
                font.set_variation_by_name("Bold")
            except Exception:
                pass
        return font
    except Exception:
        current_app.logger.warning("Could not load title font for wrap measurement: %s", candidate)
        return None


def _title_font_path_for_text(text: Any, font_path: Optional[str]) -> str:
    if contains_arabic_script(text) and ARABIC_FALLBACK_FONT_PATH.exists():
        return str(ARABIC_FALLBACK_FONT_PATH)
    return str(font_path or "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


def _wrap_words_to_width(words: list[str], font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    if not words:
        return []
    lines: list[str] = []
    current_words: list[str] = []
    current_width = 0
    space_width = _measure_text_width(font, " ")
    for word in words:
        word_width = _measure_text_width(font, word)
        candidate_width = word_width if not current_words else current_width + space_width + word_width
        if current_words and candidate_width > max_width:
            lines.append(" ".join(current_words))
            current_words = [word]
            current_width = word_width
            continue
        current_words.append(word)
        current_width = candidate_width
    if current_words:
        lines.append(" ".join(current_words))
    return lines


def _balance_two_title_lines(
    words: list[str],
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    max_width: int,
) -> list[str]:
    """Choose the most even valid two-line split instead of leaving an orphan."""
    if len(lines) != 2 or len(words) < 3:
        return lines
    candidates: list[tuple[int, int, list[str]]] = []
    for split_at in range(1, len(words)):
        candidate = [" ".join(words[:split_at]), " ".join(words[split_at:])]
        widths = [_measure_text_width(font, line) for line in candidate]
        if max(widths) > max_width:
            continue
        word_imbalance = abs(split_at - (len(words) - split_at))
        width_imbalance = abs(widths[0] - widths[1])
        candidates.append((word_imbalance, width_imbalance, candidate))
    if not candidates:
        return lines
    return min(candidates, key=lambda item: (item[0], item[1]))[2]


def _title_side_margin(target_width: int) -> int:
    scale = max(1.0, float(target_width) / float(VIDEO_TARGET_WIDTH))
    return max(TITLE_WRAP_SIDE_MARGIN, int(round(TITLE_WRAP_SIDE_MARGIN * scale)))


def _title_layout_metrics(
    *,
    base_y: int,
    font_size: int,
    line_count: int,
    line_height: int,
    line_spacing: int,
) -> dict[str, int]:
    safe_lines = max(1, int(line_count))
    safe_line_height = max(1, int(line_height))
    safe_spacing = int(line_spacing)
    block_height = safe_line_height * safe_lines + safe_spacing * max(0, safe_lines - 1)
    block_height = max(safe_line_height, block_height)
    visual_y = _title_visual_y(base_y, font_size)
    # Title position is its top edge, independent of the number of lines.
    adjusted_y = visual_y
    return {
        "line_height": safe_line_height,
        "block_height": block_height,
        "draw_y": max(0, adjusted_y),
    }


def _fit_title_text(
    text: str,
    *,
    font_path: Optional[str],
    font_size: int,
    target_width: int,
    target_height: int,
    base_y: int,
    line_spacing: int,
    max_lines: int = TITLE_WRAP_MAX_LINES,
    min_font_size: int = TITLE_WRAP_MIN_FONT_SIZE,
) -> dict[str, Any]:
    if not text:
        return {
            "text": "",
            "font_size": int(font_size),
            "draw_y": _title_visual_y(base_y, font_size),
            "line_count": 0,
            "side_margin": _title_side_margin(target_width),
        }
    font_path = _title_font_path_for_text(text, font_path)
    words = text.split()
    if not words:
        return {
            "text": "",
            "font_size": int(font_size),
            "draw_y": _title_visual_y(base_y, font_size),
            "line_count": 0,
            "side_margin": _title_side_margin(target_width),
        }

    side_margin = _title_side_margin(target_width)
    max_text_width = max(
        120,
        int(target_width) - (2 * side_margin) - (2 * TITLE_BOX_BORDER_WIDTH),
    )
    chosen_lines = [" ".join(words)]
    chosen_font_size = max(int(font_size), int(min_font_size))
    chosen_layout = _title_layout_metrics(
        base_y=base_y,
        font_size=chosen_font_size,
        line_count=1,
        line_height=max(chosen_font_size, 1),
        line_spacing=line_spacing,
    )
    measured = False

    for candidate_font_size in range(int(font_size), int(min_font_size) - 1, -1):
        font = _load_title_font(font_path, candidate_font_size)
        if font is None:
            break
        measured = True
        lines = _wrap_words_to_width(words, font, max_text_width)
        lines = _balance_two_title_lines(words, lines, font, max_text_width)
        if len(lines) > max_lines:
            continue
        line_height = _measure_line_height(font)
        layout = _title_layout_metrics(
            base_y=base_y,
            font_size=candidate_font_size,
            line_count=len(lines),
            line_height=line_height,
            line_spacing=line_spacing,
        )
        chosen_lines = lines
        chosen_font_size = candidate_font_size
        chosen_layout = layout
        break

    if not measured:
        current_words: list[str] = []
        fallback_lines: list[str] = []
        for word in words:
            candidate_words = current_words + [word]
            candidate_line = " ".join(candidate_words)
            if len(candidate_line) > TITLE_WRAP_LENGTH and current_words:
                fallback_lines.append(" ".join(current_words))
                current_words = [word]
            else:
                current_words = candidate_words
        if current_words:
            fallback_lines.append(" ".join(current_words))
        chosen_lines = fallback_lines or chosen_lines
        chosen_font_size = int(font_size)
        chosen_layout = _title_layout_metrics(
            base_y=base_y,
            font_size=chosen_font_size,
            line_count=len(chosen_lines),
            line_height=max(chosen_font_size, 1),
            line_spacing=line_spacing,
        )

    block_height = int(chosen_layout.get("block_height") or max(1, chosen_font_size))
    draw_y = clamp_design_position(
        "title_margin",
        chosen_layout["draw_y"],
        target_height=target_height,
        element_height=block_height,
    )
    return {
        "text": "\n".join(chosen_lines),
        "font_size": chosen_font_size,
        "draw_y": draw_y,
        "block_height": block_height,
        "line_count": len(chosen_lines),
        "side_margin": side_margin,
    }


def _normalize_title_language(language: Any) -> str:
    return normalize_language(language)


def _apply_title_case(text: str, title_language: Optional[str], uppercase: bool) -> str:
    """Apply the shared, language-aware title casing used by every title engine."""
    value = str(text or "")
    if not uppercase:
        return value
    return uppercase_text(value, title_language)


def _hex_to_rgba(color: Optional[str], alpha: int = 255) -> tuple[int, int, int, int]:
    value = str(color or "").strip()
    if not value.startswith("#") or len(value) != 7:
        value = "#FFFFFF"
    try:
        red = int(value[1:3], 16)
        green = int(value[3:5], 16)
        blue = int(value[5:7], 16)
    except ValueError:
        red, green, blue = 255, 255, 255
    return (
        red,
        green,
        blue,
        max(0, min(255, int(alpha))),
    )


def _build_blurred_text_shadow(
    entries: List[Dict[str, Any]],
    *,
    canvas_width: int,
    canvas_height: int,
    font: ImageFont.FreeTypeFont,
    shadow_color: str,
    shadow_opacity: float,
    shadow_offset_x: int,
    shadow_offset_y: int,
    shadow_blur_radius: int,
) -> Optional[Image.Image]:
    if not entries:
        return None
    opacity = max(0.0, min(1.0, float(shadow_opacity or 0.0)))
    if opacity <= 0.0:
        return None
    if not str(shadow_color or "").strip():
        return None
    shadow_layer = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow_layer)
    shadow_fill = _hex_to_rgba(shadow_color, int(round(opacity * 255)))
    for entry in entries:
        shadow_draw.text(
            (
                int(entry["x"]) + int(shadow_offset_x),
                int(entry["y"]) + int(shadow_offset_y),
            ),
            str(entry["text"]),
            font=font,
            fill=shadow_fill,
            anchor="la",
        )
    if shadow_blur_radius > 0:
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(int(shadow_blur_radius)))
    return shadow_layer


def _resolve_title_shadow_style(subtitle_preset: Optional[str]) -> dict[str, Any]:
    preset = SUBTITLE_PRESETS.get(str(subtitle_preset or "").strip()) or {}
    try:
        shadow_opacity = max(0.0, min(1.0, float(preset.get("shadow_opacity", 0.0) or 0.0)))
    except Exception:
        shadow_opacity = 0.0
    try:
        shadow_offset_x = int(preset.get("shadow_offset_x", 0) or 0)
    except Exception:
        shadow_offset_x = 0
    try:
        shadow_offset_y = int(preset.get("shadow_offset_y", 0) or 0)
    except Exception:
        shadow_offset_y = 0
    try:
        shadow_blur_radius = max(0, int(preset.get("shadow_blur_radius", 0) or 0))
    except Exception:
        shadow_blur_radius = 0
    return {
        "shadow_color": str(preset.get("shadow_color") or "").strip(),
        "shadow_opacity": shadow_opacity,
        "shadow_offset_x": shadow_offset_x,
        "shadow_offset_y": shadow_offset_y,
        "shadow_blur_radius": shadow_blur_radius,
    }


def _relative_luminance(hex_color: Optional[str]) -> float:
    value = str(hex_color or "#FFFFFF").strip().lstrip("#")
    if len(value) != 6 or any(char not in "0123456789abcdefABCDEF" for char in value):
        value = "FFFFFF"
    channels = [int(value[index:index + 2], 16) / 255.0 for index in (0, 2, 4)]
    linear = [channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4 for channel in channels]
    return (0.2126 * linear[0]) + (0.7152 * linear[1]) + (0.0722 * linear[2])


def _resolve_title_text_effects(
    *,
    subtitle_preset: Optional[str],
    title_text_color: Optional[str],
    title_bg_alpha: Optional[int],
    title_outline_color: Optional[str],
    title_outline_width: int,
) -> dict[str, Any]:
    """Resolve title effects once for both browser measurement and Pillow output."""
    has_box = _normalize_alpha_percent(title_bg_alpha, DEFAULT_TITLE_BG_ALPHA) > 0
    light_text = _relative_luminance(title_text_color) > 0.5
    if has_box or not light_text:
        return {
            "outline_color": str(title_outline_color or "#000000"),
            "outline_width": 0,
            "shadow": {
                "shadow_color": "",
                "shadow_opacity": 0.0,
                "shadow_offset_x": 0,
                "shadow_offset_y": 0,
                "shadow_blur_radius": 0,
            },
        }
    return {
        "outline_color": str(title_outline_color or "#000000"),
        "outline_width": max(0, int(title_outline_width or 0)),
        "shadow": _resolve_title_shadow_style(subtitle_preset),
    }


def _title_overlay_layout(
    text: str,
    *,
    font_path: str,
    font_size: int,
    target_width: int,
    target_height: int,
    base_y: int,
    line_spacing: int,
    title_text_color: Optional[str],
    subtitle_preset: Optional[str],
    title_bg_color: Optional[str] = DEFAULT_TITLE_BG_COLOR,
    title_bg_alpha: Optional[int] = DEFAULT_TITLE_BG_ALPHA,
    uppercase: bool,
    video_top_limit: Optional[int],
    title_language: Optional[str] = None,
    title_outline_color: Optional[str] = "#000000",
    title_outline_width: int = 0,
    max_lines: int = TITLE_WRAP_MAX_LINES,
    min_font_size: int = TITLE_WRAP_MIN_FONT_SIZE,
) -> dict[str, Any]:
    """Measure title geometry without generating an image."""
    render_scale = max(0.01, float(target_width) / float(DESIGN_GEOMETRY["width"]))
    font_size = max(1, int(round(font_size * DESIGN_GEOMETRY["font_scale"])))
    min_font_size = min(font_size, max(1, int(round(float(min_font_size) * render_scale))))
    display_text = _apply_title_case(text, title_language, uppercase)
    effective_font_path = str(ARABIC_FALLBACK_FONT_PATH) if contains_arabic_script(display_text) else font_path
    font = _load_title_font(effective_font_path, font_size)
    if font is None:
        raise RuntimeError(f"Pillow title font could not be resolved: {effective_font_path}")

    words = display_text.split()
    if not words:
        raise RuntimeError("Pillow title render requested with empty text")

    side_margin = _title_side_margin(target_width)
    effects = _resolve_title_text_effects(
        subtitle_preset=subtitle_preset,
        title_text_color=title_text_color,
        title_bg_alpha=title_bg_alpha,
        title_outline_color=title_outline_color,
        title_outline_width=title_outline_width,
    )
    for key in ("shadow_offset_x", "shadow_offset_y", "shadow_blur_radius"):
        effects["shadow"][key] = int(round(float(effects["shadow"].get(key) or 0) * render_scale))
    safe_outline_width = effects["outline_width"]
    # Reserve the outline width in the wrapping calculation so strokes stay in bounds.
    max_text_width = max(120, int(target_width) - (2 * (side_margin + safe_outline_width)))
    safe_line_spacing = int(line_spacing)
    chosen_lines: list[str] = [" ".join(words)]
    chosen_font_size = max(int(font_size), int(min_font_size))
    chosen_font = font
    chosen_line_height = _measure_line_height(font)

    for candidate_font_size in range(int(font_size), int(min_font_size) - 1, -1):
        candidate_font = _load_title_font(effective_font_path, candidate_font_size)
        if candidate_font is None:
            continue
        candidate_lines = _wrap_words_to_width(words, candidate_font, max_text_width)
        candidate_lines = _balance_two_title_lines(
            words, candidate_lines, candidate_font, max_text_width
        )
        if len(candidate_lines) > max_lines:
            if candidate_font_size == int(min_font_size):
                chosen_lines = candidate_lines
                chosen_font_size = candidate_font_size
                chosen_font = candidate_font
                chosen_line_height = _measure_line_height(candidate_font)
            continue
        chosen_lines = candidate_lines
        chosen_font_size = candidate_font_size
        chosen_font = candidate_font
        chosen_line_height = _measure_line_height(candidate_font)
        break

    line_block_height = (
        chosen_line_height * len(chosen_lines)
        + safe_line_spacing * max(0, len(chosen_lines) - 1)
    )
    line_entries: List[Dict[str, Any]] = []
    for line_index, line in enumerate(chosen_lines):
        line_width = _measure_text_width(chosen_font, line)
        line_x = int(round((target_width - line_width) / 2.0))
        line_y = int(base_y) + line_index * (chosen_line_height + safe_line_spacing)
        line_entries.append(
            {
                "text": line,
                "x": line_x,
                "y": line_y,
            }
        )

    # The preview treats title_margin as the top of the padded visual box,
    # while Pillow's ``la`` anchor is a line origin. Measure and translate the
    # entries once so both paths use the preview's visual-box coordinate.
    visual_boxes = []
    for entry in line_entries:
        bbox = chosen_font.getbbox(
            str(entry["text"]), anchor="la", stroke_width=safe_outline_width,
        )
        visual_boxes.append((
            int(entry["x"]) + int(bbox[0]),
            int(entry["y"]) + int(bbox[1]),
            int(entry["x"]) + int(bbox[2]),
            int(entry["y"]) + int(bbox[3]),
        ))
    bg_pad_y = max(
        int(round(DESIGN_GEOMETRY["title_padding_min_y"] * render_scale)),
        int(round(float(chosen_font_size) * DESIGN_GEOMETRY["title_padding_y"])),
    )
    raw_visual_top = min(box[1] for box in visual_boxes) - bg_pad_y
    raw_visual_bottom = max(box[3] for box in visual_boxes) + bg_pad_y
    block_height = max(1, raw_visual_bottom - raw_visual_top)
    draw_y = clamp_design_position(
        "title_margin", base_y, target_height=target_height, element_height=block_height,
    )
    if video_top_limit is not None and draw_y + block_height > int(video_top_limit):
        draw_y = max(0, int(video_top_limit) - block_height)
    visual_delta_y = int(draw_y) - int(raw_visual_top)
    if visual_delta_y:
        for entry in line_entries:
            entry["y"] = int(entry["y"]) + visual_delta_y

    return dict(font=chosen_font, font_size=chosen_font_size, lines=chosen_lines,
                line_height=chosen_line_height, entries=line_entries, draw_y=draw_y,
                block_height=block_height, line_block_height=line_block_height,
                visual_box=[0, draw_y, target_width, draw_y + block_height],
                side_margin=side_margin,
                outline_width=safe_outline_width, max_text_width=max_text_width,
                outline_color=effects["outline_color"], shadow=effects["shadow"],
                text=display_text)


def _render_title_overlay(
    text: str,
    *,
    font_path: str,
    font_size: int,
    target_width: int,
    target_height: int,
    base_y: int,
    line_spacing: int,
    title_text_color: Optional[str],
    subtitle_preset: Optional[str],
    title_bg_color: Optional[str] = DEFAULT_TITLE_BG_COLOR,
    title_bg_alpha: Optional[int] = DEFAULT_TITLE_BG_ALPHA,
    uppercase: bool,
    video_top_limit: Optional[int],
    title_language: Optional[str] = None,
    title_outline_color: Optional[str] = "#000000",
    title_outline_width: int = 0,
    max_lines: int = TITLE_WRAP_MAX_LINES,
    min_font_size: int = TITLE_WRAP_MIN_FONT_SIZE,
    crop_to_bounds: bool = False,
) -> tuple[Path, dict[str, Any]]:
    layout = _title_overlay_layout(
        text, font_path=font_path, font_size=font_size, target_width=target_width,
        target_height=target_height, base_y=base_y, line_spacing=line_spacing,
        title_text_color=title_text_color, subtitle_preset=subtitle_preset,
        title_bg_color=title_bg_color, title_bg_alpha=title_bg_alpha,
        uppercase=uppercase, video_top_limit=video_top_limit,
        title_language=title_language, title_outline_color=title_outline_color,
        title_outline_width=title_outline_width, max_lines=max_lines, min_font_size=min_font_size,
    )
    chosen_font = layout["font"]
    chosen_font_size = layout["font_size"]
    chosen_lines = layout["lines"]
    line_entries = layout["entries"]
    draw_y = layout["draw_y"]
    block_height = layout["block_height"]
    side_margin = layout["side_margin"]
    safe_outline_width = layout["outline_width"]
    max_text_width = layout["max_text_width"]
    display_text = layout["text"]
    overlay = Image.new("RGBA", (int(target_width), int(target_height)), (0, 0, 0, 0))
    shadow_style = layout["shadow"]
    shadow_layer = _build_blurred_text_shadow(
        line_entries,
        canvas_width=int(target_width),
        canvas_height=int(target_height),
        font=chosen_font,
        shadow_color=shadow_style["shadow_color"],
        shadow_opacity=shadow_style["shadow_opacity"],
        shadow_offset_x=shadow_style["shadow_offset_x"],
        shadow_offset_y=shadow_style["shadow_offset_y"],
        shadow_blur_radius=shadow_style["shadow_blur_radius"],
    )
    if shadow_layer is not None:
        overlay = Image.alpha_composite(overlay, shadow_layer)

    draw = ImageDraw.Draw(overlay)
    bg_alpha = _normalize_alpha_percent(title_bg_alpha, DEFAULT_TITLE_BG_ALPHA)
    if bg_alpha > 0 and line_entries:
        render_scale = max(0.01, float(target_width) / float(DESIGN_GEOMETRY["width"]))
        bg_pad_x = max(int(round(DESIGN_GEOMETRY["title_padding_min_x"] * render_scale)), int(round(float(chosen_font_size) * DESIGN_GEOMETRY["title_padding_x"])))
        bg_pad_y = max(int(round(DESIGN_GEOMETRY["title_padding_min_y"] * render_scale)), int(round(float(chosen_font_size) * DESIGN_GEOMETRY["title_padding_y"])))
        bg_left = int(target_width)
        bg_top = int(target_height)
        bg_right = 0
        bg_bottom = 0
        for entry in line_entries:
            bbox = draw.textbbox(
                (int(entry["x"]), int(entry["y"])),
                str(entry["text"]),
                font=chosen_font,
                anchor="la",
                stroke_width=safe_outline_width,
            )
            bg_left = min(bg_left, int(bbox[0]))
            bg_top = min(bg_top, int(bbox[1]))
            bg_right = max(bg_right, int(bbox[2]))
            bg_bottom = max(bg_bottom, int(bbox[3]))
        if bg_right > bg_left and bg_bottom > bg_top:
            draw.rounded_rectangle(
                [
                    max(0, bg_left - bg_pad_x),
                    max(0, bg_top - bg_pad_y),
                    min(int(target_width), bg_right + bg_pad_x),
                    min(int(target_height), bg_bottom + bg_pad_y),
                ],
                radius=max(int(round(DESIGN_GEOMETRY["box_radius_min"] * render_scale)), int(round(float(chosen_font_size) * DESIGN_GEOMETRY["title_box_radius"]))),
                fill=_hex_to_rgba(title_bg_color or DEFAULT_TITLE_BG_COLOR, int(round(bg_alpha * 255 / 100.0))),
            )
    text_fill = _hex_to_rgba(title_text_color or "#FFFFFF", 255)
    outline_fill = _hex_to_rgba(layout["outline_color"], 255)
    for entry in line_entries:
        draw_args = {
            "font": chosen_font,
            "fill": text_fill,
            "anchor": "la",
        }
        if safe_outline_width > 0:
            draw_args.update(stroke_fill=outline_fill, stroke_width=safe_outline_width)
        draw.text((int(entry["x"]), int(entry["y"])), str(entry["text"]), **draw_args)

    handle = tempfile.NamedTemporaryFile(delete=False, suffix=".png", prefix="title_overlay_")
    handle.close()
    output_path = Path(handle.name)
    bounds = _overlay_crop_bounds(overlay) if crop_to_bounds else None
    (overlay.crop(bounds) if bounds else overlay).save(output_path)
    return output_path, {
        "text": display_text,
        "font_size": chosen_font_size,
        "line_count": len(chosen_lines),
        "side_margin": side_margin + safe_outline_width,
        "max_text_width": max_text_width,
        "draw_y": draw_y,
        "block_height": block_height,
        "shadow": shadow_style,
        "origin_x": bounds[0] if bounds else 0,
        "origin_y": bounds[1] if bounds else 0,
    }


def _escape_ass_path(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace("'", "\\'")


def _write_debug_textfile(text: str) -> Path:
    tmp_dir = Path(tempfile.gettempdir())
    txt_path = tmp_dir / f"title_debug_{secrets.token_hex(8)}.txt"
    txt_path.write_text(text, encoding="utf-8")
    return txt_path


def _hex_to_drawtext_color(hex_code: Optional[str], default: str = "#FFFF00") -> str:
    value = (hex_code or default).lstrip("#").upper()
    if len(value) != 6 or any(ch not in "0123456789ABCDEF" for ch in value):
        value = default.lstrip("#").upper()
    return f"0x{value}"


def _hex_to_ass_color(hex_code: Optional[str], default: str = "#FFFFFF") -> str:
    value = (hex_code or default).lstrip("#").upper()
    if len(value) != 6 or any(ch not in "0123456789ABCDEF" for ch in value):
        value = default.lstrip("#").upper()
    rr = value[0:2]
    gg = value[2:4]
    bb = value[4:6]
    return f"&H00{bb}{gg}{rr}"


def _hex_to_ass_color_with_alpha(
    hex_code: Optional[str],
    alpha_percent: Optional[int],
    default: str = "#FFFFFF",
    default_alpha: int = 100,
) -> str:
    value = (hex_code or default).lstrip("#").upper()
    if len(value) != 6 or any(ch not in "0123456789ABCDEF" for ch in value):
        value = default.lstrip("#").upper()
    opacity = _normalize_alpha_percent(alpha_percent, default_alpha)
    ass_alpha = max(0, min(255, round(255 * (1 - (opacity / 100)))))
    rr = value[0:2]
    gg = value[2:4]
    bb = value[4:6]
    return f"&H{ass_alpha:02X}{bb}{gg}{rr}"


def _normalize_alpha_percent(value: Optional[int], default: int = DEFAULT_TITLE_BG_ALPHA) -> int:
    try:
        alpha = int(float(value if value is not None else default))
    except Exception:
        alpha = int(default)
    return max(0, min(100, alpha))


def _overlay_y_expr(
    top_offset: int,
    subtitle_path: Optional[Path],
    subtitle_margin: Optional[int],
    subtitle_font_size: Optional[int],
    render_scale: float = 1.0,
) -> str:
    safe_bottom = int(round(220 * max(0.01, float(render_scale))))
    if subtitle_path:
        try:
            font_size = int(subtitle_font_size or 0)
        except (TypeError, ValueError):
            font_size = 0
        try:
            margin = int(subtitle_margin or 0)
        except (TypeError, ValueError):
            margin = 0
        safe_bottom = max(safe_bottom, margin + font_size * 2)
    expr = f"max(0,min({top_offset},H-h-{safe_bottom}))"
    return expr.replace(",", r"\,")


def _subtitle_force_style(
    *,
    target_width: int,
    target_height: int,
    subtitle_font_size: int,
    subtitle_margin: int,
    caption_anchor: str = "bottom",
    subtitle_font: str,
    subtitle_text_color: Optional[str],
    subtitle_text_alpha: Optional[int],
    subtitle_bg_color: Optional[str],
    subtitle_bg_alpha: Optional[int],
    subtitle_style: Optional[str] = None,
) -> str:
    clean_font = (subtitle_font or "DejaVu Sans").replace("'", "")
    normalized_subtitle_style = str(subtitle_style or "plain").strip().lower()
    render_scale = max(0.01, float(target_width) / float(DESIGN_GEOMETRY["width"]))
    alignment = {"top": 8, "center": 5, "bottom": 2}[normalize_caption_anchor(caption_anchor)]
    base = (
        f"PlayResX={int(target_width)},"
        f"PlayResY={int(target_height)},"
        f"Fontsize={subtitle_font_size},"
    )
    if normalized_subtitle_style == "karaoke":
        return base + f"MarginV={subtitle_margin}," + f"Alignment={alignment},"
    return (
        base
        + f"PrimaryColour={_hex_to_ass_color_with_alpha(subtitle_text_color, subtitle_text_alpha, '#FFFFFF', DEFAULT_SUBTITLE_TEXT_ALPHA)},"
        + f"BackColour={_hex_to_ass_color_with_alpha(subtitle_bg_color, subtitle_bg_alpha, DEFAULT_SUBTITLE_BG_COLOR, DEFAULT_SUBTITLE_BG_ALPHA)},"
        + "BorderStyle=4,"
        + f"Outline={max(1, int(round(render_scale)))},"
        + "Shadow=0,"
        + f"MarginV={subtitle_margin},"
        + f"Alignment={alignment},"
        + f"FontName={clean_font}"
    )


def _anchored_ass_from_srt(
    subtitle_path: Path,
    *,
    target_width: int,
    target_height: int,
    caption_position: int,
    caption_anchor: str,
) -> Optional[Path]:
    """Convert SRT cues to ASS so an arbitrary top/center anchor can use \pos."""
    if Path(subtitle_path).suffix.lower() == ".ass":
        return None
    try:
        raw = Path(subtitle_path).read_text(encoding="utf-8-sig")
    except Exception:
        return None
    anchor = normalize_caption_anchor(caption_anchor)
    alignment = {"top": 8, "center": 5, "bottom": 2}[anchor]
    y = int(caption_position) if anchor in {"top", "center"} else int(target_height) - int(caption_position)
    events = []
    for block in re.split(r"\r?\n\s*\r?\n", raw.strip()):
        lines = [line.strip("\ufeff") for line in block.splitlines() if line.strip()]
        timing_index = next((idx for idx, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            continue
        start_raw, end_raw = [part.strip().replace(",", ".") for part in lines[timing_index].split("-->", 1)]
        def ass_time(value: str) -> str:
            hours, minutes, seconds = value.split(":")
            return f"{int(hours)}:{int(minutes):02d}:{float(seconds):05.2f}"
        try:
            start_value, end_value = ass_time(start_raw), ass_time(end_raw)
        except Exception:
            continue
        text_value = r"\N".join(lines[timing_index + 1:]).replace("{", r"\{").replace("}", r"\}")
        events.append(f"Dialogue: 0,{start_value},{end_value},Default,,0,0,0,,{{\\an{alignment}\\pos({int(target_width)//2},{y})}}{text_value}")
    if not events:
        return None
    content = [
        "[Script Info]", "ScriptType: v4.00+", "WrapStyle: 2", "ScaledBorderAndShadow: yes",
        f"PlayResX: {int(target_width)}", f"PlayResY: {int(target_height)}", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,DejaVu Sans,45,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,4,1,0,{alignment},40,40,0,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text", *events,
    ]
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=".ass")
    path = Path(handle.name)
    handle.write("\n".join(content).encode("utf-8"))
    handle.close()
    return path


def _face_aware_fit_position_metrics(
    *,
    target_width: int = VIDEO_TARGET_WIDTH,
    target_height: int = VIDEO_TARGET_HEIGHT,
    subtitle_font_size: int = DEFAULT_SUB_FONT_SIZE,
) -> Dict[str, float]:
    design_scale = max(0.01, float(target_height) / float(DESIGN_GEOMETRY["height"]))
    fit_gap = float(DESIGN_GEOMETRY["fit_caption_gap"]) * design_scale
    safe_gap = 30.0 * design_scale
    frame_height = float(target_width) * 9.0 / 16.0
    frame_top = min(
        max(0.0, float(FACE_AWARE_FIT_FRAME_TOP) * design_scale),
        max(0.0, float(target_height) - frame_height),
    )
    frame_bottom = frame_top + frame_height
    caption_block_height = max(24.0, float(subtitle_font_size or DEFAULT_SUB_FONT_SIZE) * 2.0)
    caption_top = min(float(target_height) - caption_block_height - safe_gap, frame_bottom + fit_gap)
    caption_margin_v = max(0.0, float(target_height) - caption_top - caption_block_height)
    subscribe_y = min(float(target_height) - safe_gap, caption_top + caption_block_height + fit_gap)
    return {
        "frame_top": frame_top,
        "frame_bottom": frame_bottom,
        "title_bottom": max(0.0, frame_top - fit_gap),
        "caption_top": caption_top,
        "caption_margin_v": caption_margin_v,
        "subscribe_y": subscribe_y,
    }


def _face_aware_top_caption_subscribe_metrics(
    *,
    target_height: int,
    subtitle_font_size: int,
    subtitle_top: int,
) -> Dict[str, float]:
    """Reserve two caption lines, then fit subscribe above the Shorts UI zone."""
    caption_top = float(subtitle_top)
    max_caption_height = (
        float(subtitle_font_size)
        * FACE_AWARE_TOP_CAPTION_MAX_LINES
        * FACE_AWARE_TOP_CAPTION_LINE_HEIGHT_MULTIPLIER
    )
    gap = float(target_height) * FACE_AWARE_TOP_CAPTION_SUBSCRIBE_GAP_RATIO
    subscribe_top = caption_top + max_caption_height + gap
    ui_top = float(target_height) * FACE_AWARE_SHORTS_UI_TOP_RATIO
    return {
        "caption_top": caption_top,
        "max_caption_height": max_caption_height,
        "subscribe_gap": gap,
        "subscribe_top": min(subscribe_top, ui_top - 1.0),
        "subscribe_max_height": max(1.0, ui_top - subscribe_top),
        "ui_top": ui_top,
    }


def _overlay_visible_alpha_geometry(path: Path) -> Optional[Dict[str, int]]:
    """Return the union of visible pixels across an image overlay's frames."""
    try:
        with Image.open(path) as image:
            canvas_width, canvas_height = image.size
            union_bbox = None
            primary_bbox = None
            for frame in ImageSequence.Iterator(image):
                bbox = frame.convert("RGBA").getchannel("A").getbbox()
                if not bbox:
                    continue
                if primary_bbox is None:
                    primary_bbox = bbox
                if union_bbox is None:
                    union_bbox = bbox
                else:
                    union_bbox = (
                        min(union_bbox[0], bbox[0]),
                        min(union_bbox[1], bbox[1]),
                        max(union_bbox[2], bbox[2]),
                        max(union_bbox[3], bbox[3]),
                    )
            if not union_bbox or not primary_bbox:
                return None
            return {
                "canvas_width": int(canvas_width),
                "canvas_height": int(canvas_height),
                "left": int(union_bbox[0]),
                "top": int(union_bbox[1]),
                "width": max(1, int(union_bbox[2] - union_bbox[0])),
                "height": max(1, int(union_bbox[3] - union_bbox[1])),
                "primary_top": int(primary_bbox[1]),
                "primary_width": max(1, int(primary_bbox[2] - primary_bbox[0])),
                "primary_height": max(1, int(primary_bbox[3] - primary_bbox[1])),
            }
    except Exception:
        return None


def _overlay_canvas_dimensions(path: Path) -> Optional[Tuple[int, int]]:
    try:
        with Image.open(path) as image:
            return int(image.width), int(image.height)
    except Exception:
        pass
    try:
        cmd = [
            _resolve_ffprobe(),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(path),
        ]
        result = run_media_subprocess(
            cmd,
            operation="probe_overlay_dimensions",
            context=f"path={path.name}",
            check=True,
            capture_output=True,
            text=True,
            timeout=FFPROBE_TIMEOUT,
        )
        width, height = result.stdout.strip().split("x", 1)
        return int(width), int(height)
    except Exception:
        return None


def _face_aware_split_position_metrics(
    *,
    target_height: int = VIDEO_TARGET_HEIGHT,
    subtitle_font_size: int = DEFAULT_SUB_FONT_SIZE,
) -> Dict[str, float]:
    caption_block_height = _face_aware_caption_block_height(subtitle_font_size)
    caption_top = _face_aware_split_caption_top(
        block_height=caption_block_height,
        target_height=target_height,
    )
    return {
        "caption_top": caption_top,
        "caption_margin_v": max(0.0, float(target_height) - caption_top - caption_block_height),
        "caption_block_height": caption_block_height,
    }


def _face_aware_caption_block_height(subtitle_font_size: Optional[int]) -> float:
    return max(24.0, float(subtitle_font_size or DEFAULT_SUB_FONT_SIZE) * 2.0)


def _face_aware_split_caption_top(
    *,
    block_height: float,
    target_height: int,
    desired_top: Optional[float] = None,
) -> float:
    """Keep a split caption outside the divider gap, growing upward by default."""
    canvas_height = max(1.0, float(target_height))
    safe_height = max(1.0, min(float(block_height), canvas_height))
    max_top = max(0.0, canvas_height - safe_height)
    divider_y = canvas_height * float(DESIGN_GEOMETRY["split_ratio"])
    gap = canvas_height * float(DESIGN_GEOMETRY["split_caption_gap_ratio"])
    upper_bottom = divider_y - gap
    lower_top = divider_y + gap
    above_top = max(0.0, min(max_top, upper_bottom - safe_height))
    if desired_top is None:
        return above_top

    desired = max(0.0, min(max_top, float(desired_top)))
    desired_bottom = desired + safe_height
    if desired_bottom <= upper_bottom or desired >= lower_top:
        return desired
    below_top = max(0.0, min(max_top, lower_top))
    return above_top if abs(desired - above_top) <= abs(below_top - desired) else below_top


def _face_aware_event_caption_block(metrics: Optional[Dict[str, Any]], *, fallback_top: float, fallback_height: float) -> Dict[str, float]:
    metrics = metrics if isinstance(metrics, dict) else {}
    layout = metrics.get("layout") if isinstance(metrics.get("layout"), dict) else {}
    try:
        # The painted alpha bbox changes as the active word changes (different
        # glyph ascenders, pill bounds, and outline pixels).  Placement must use
        # the chunk's precomputed visual box so every highlight state remains
        # on the exact same baseline and cannot resemble an entry animation.
        top = float(layout.get("visual_top"))
        height = float(layout.get("visual_height"))
        if height > 0.0:
            return {"top": top, "height": height, "center_y": top + (height / 2.0)}
    except (TypeError, ValueError):
        pass
    bbox = metrics.get("block_bbox")
    try:
        if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
            top = float(bbox[1])
            bottom = float(bbox[3])
            if bottom > top:
                return {
                    "top": top,
                    "height": bottom - top,
                    "center_y": (top + bottom) / 2.0,
                }
    except Exception:
        pass
    try:
        center_y = float(metrics.get("block_center_y"))
        height = max(1.0, float(metrics.get("block_height") or fallback_height))
        return {"top": center_y - (height / 2.0), "height": height, "center_y": center_y}
    except Exception:
        height = max(1.0, float(fallback_height or _face_aware_caption_block_height(None)))
        top = float(fallback_top or 0.0)
        return {"top": top, "height": height, "center_y": top + (height / 2.0)}


def _face_aware_caption_top_for_block(
    segment: Dict[str, Any],
    *,
    block_height: float,
    target_width: int,
    target_height: int,
    subtitle_margin: Optional[int],
    subtitle_margin_custom: Optional[bool] = None,
    caption_anchor: str = "bottom",
) -> float:
    mode = str(segment.get("mode") or "fill").strip().lower()
    safe_block_height = max(1.0, float(block_height or _face_aware_caption_block_height(None)))
    custom_position = not _is_face_aware_default_subtitle_margin(
        subtitle_margin,
        subtitle_margin_custom=subtitle_margin_custom,
    )
    if mode == "split":
        return _face_aware_split_caption_top(
            block_height=safe_block_height,
            target_height=target_height,
        )
    if mode == "fill" and custom_position:
        return caption_block_top(
            subtitle_margin,
            caption_anchor,
            safe_block_height,
            target_height,
        )
    # Auto-layout's caption_top is the exact visual-box top shown in the
    # editor. Recomputing it here from the rendered glyph height changes that
    # top into an implicit center/bottom placement whenever the measured text
    # height differs from the preview's planning height.
    if bool(segment.get("auto_layout")):
        try:
            preview_top = float(segment.get("caption_top"))
        except (TypeError, ValueError):
            preview_top = None
        if preview_top is not None:
            return max(0.0, min(float(target_height) - safe_block_height, preview_top))
    if mode == "fit" and custom_position and not bool(segment.get("auto_layout")):
        return caption_block_top(
            subtitle_margin,
            caption_anchor,
            safe_block_height,
            target_height,
        )
    if mode == "fit":
        metrics = _face_aware_fit_position_metrics(
            target_width=target_width,
            target_height=target_height,
            subtitle_font_size=int(max(1, round(safe_block_height / 2.0))),
        )
        fit_gap = float(DESIGN_GEOMETRY["fit_caption_gap"]) * (float(target_height) / float(DESIGN_GEOMETRY["height"]))
        caption_top = float(metrics["frame_bottom"]) + fit_gap
        try:
            overlay_top = float(segment.get("bottom_overlay_top"))
        except (TypeError, ValueError):
            overlay_top = None
        if overlay_top is not None:
            caption_top = min(caption_top, overlay_top - fit_gap - safe_block_height)
        return max(0.0, min(float(target_height) - safe_block_height, caption_top))
    return _face_aware_fill_caption_top(
        face_bottom=segment.get("caption_face_bottom"),
        block_height=safe_block_height,
        target_height=target_height,
        bottom_overlay_top=segment.get("bottom_overlay_top"),
    )


def _face_aware_fill_caption_top(
    *,
    face_bottom: Optional[float],
    block_height: float,
    target_height: int,
    bottom_overlay_top: Optional[float] = None,
) -> float:
    """Place a Fill caption in the lower third without covering bottom overlays."""
    safe_height = max(1.0, float(block_height))
    canvas_height = max(1.0, float(target_height))
    design_scale = canvas_height / float(DESIGN_GEOMETRY["height"])
    lower_third_top = canvas_height * float(FACE_AWARE_FILL_CAPTION_LOWER_THIRD_Y)
    desired_top = lower_third_top
    try:
        if face_bottom is not None:
            desired_top = max(
                desired_top,
                float(face_bottom) + (FACE_AWARE_FILL_CAPTION_GAP * design_scale),
            )
    except (TypeError, ValueError):
        pass
    max_top = max(0.0, canvas_height - safe_height)
    try:
        if bottom_overlay_top is not None:
            max_top = min(
                max_top,
                max(
                    0.0,
                    float(bottom_overlay_top)
                    - (FACE_AWARE_FILL_CAPTION_GAP * design_scale)
                    - safe_height,
                ),
            )
    except (TypeError, ValueError):
        pass
    return max(0.0, min(desired_top, max_top))


def _face_aware_bottom_overlay_top(
    *,
    overlay_shapes: Optional[list[Dict[str, Any]]],
    subscribe_overlay_enabled: bool,
    subscribe_overlay_path: Optional[Path],
    target_width: int,
    target_height: int,
) -> Optional[float]:
    """Return the first y occupied by a lower-screen logo/shape or Subscribe asset."""
    lower_third_top = float(target_height) * float(FACE_AWARE_FILL_CAPTION_LOWER_THIRD_Y)
    candidates: List[float] = []
    scale_y = float(target_height) / 1920.0
    for shape in overlay_shapes or []:
        if not isinstance(shape, dict):
            continue
        try:
            top = float(shape.get("y", 0.0)) * scale_y
            height = max(1.0, float(shape.get("h", 1.0)) * scale_y)
            alpha = float(shape.get("alpha", 100.0))
        except (TypeError, ValueError):
            continue
        if alpha > 0 and top + (height / 2.0) >= lower_third_top:
            candidates.append(max(0.0, top))
    path = Path(subscribe_overlay_path) if subscribe_overlay_path else None
    if subscribe_overlay_enabled and path and path.exists():
        render_scale = max(0.01, float(target_width) / float(DESIGN_GEOMETRY["width"]))
        asset_scale = float(SUBSCRIBE_OVERLAY_SCALE) * render_scale
        bottom = max(0.0, float(SUBSCRIBE_OVERLAY_BOTTOM_OFFSET) * render_scale)
        geometry = _overlay_visible_alpha_geometry(path)
        if geometry:
            subscribe_top = (
                float(target_height)
                - bottom
                - (float(geometry["canvas_height"]) * asset_scale)
                + (float(geometry["top"]) * asset_scale)
            )
            candidates.append(max(0.0, subscribe_top))
        else:
            dimensions = _overlay_canvas_dimensions(path)
            if dimensions:
                candidates.append(max(0.0, float(target_height) - bottom - (float(dimensions[1]) * asset_scale)))
    return min(candidates) if candidates else None


def _is_face_aware_default_subtitle_margin(
    subtitle_margin: Optional[int],
    *,
    subtitle_margin_custom: Optional[bool] = None,
) -> bool:
    if subtitle_margin_custom is not None:
        if isinstance(subtitle_margin_custom, str):
            is_custom = subtitle_margin_custom.strip().lower() in {"1", "true", "yes", "on", "t"}
        else:
            is_custom = bool(subtitle_margin_custom)
        return not is_custom
    try:
        margin = int(round(float(subtitle_margin)))
    except Exception:
        return True
    return margin in FACE_AWARE_LEGACY_DEFAULT_SUBTITLE_MARGINS


def _face_aware_fill_subtitle_margin(
    subtitle_margin: Optional[int],
    *,
    subtitle_margin_custom: Optional[bool] = None,
    target_height: int = VIDEO_TARGET_HEIGHT,
) -> int:
    if _is_face_aware_default_subtitle_margin(subtitle_margin, subtitle_margin_custom=subtitle_margin_custom):
        return int(round(FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN * (float(target_height) / float(DESIGN_GEOMETRY["height"]))))
    try:
        return int(round(float(subtitle_margin)))
    except Exception:
        return int(round(FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN * (float(target_height) / float(DESIGN_GEOMETRY["height"]))))


def _face_aware_fill_caption_metrics_for_segment(
    segment: Dict[str, Any],
    *,
    face_track_points: List[Dict[str, float]],
    crop_h: float,
    target_height: int,
    subtitle_font_size: int,
    subtitle_margin: Optional[int],
    subtitle_margin_custom: Optional[bool] = None,
    bottom_overlay_top: Optional[float] = None,
) -> Dict[str, Optional[float]]:
    caption_block_height = _face_aware_caption_block_height(subtitle_font_size)
    try:
        seg_start = float(segment.get("start") or 0.0)
        seg_end = float(segment.get("end") or 0.0)
    except Exception:
        seg_start = 0.0
        seg_end = 0.0
    try:
        segment_zoom = max(1.0, min(float(FACE_AWARE_FILL_ZOOM_MAX), float(segment.get("zoom") or 1.0)))
    except Exception:
        segment_zoom = 1.0
    segment_crop_h = max(0.01, min(1.0, float(crop_h or 1.0) / segment_zoom))
    face_bottom_values: List[float] = []
    for point in face_track_points or []:
        try:
            point_t = float(point.get("t") or 0.0)
            cy = float(point.get("cy") or 0.0)
            face_h = float(point.get("h") or 0.0)
        except Exception:
            continue
        if not (seg_start <= point_t <= seg_end) or face_h <= 0:
            continue
        segment_crop_y = max(0.0, min(max(0.0, 1.0 - segment_crop_h), cy - (segment_crop_h / 2.0)))
        face_bottom = ((cy + (face_h / 2.0) - segment_crop_y) / segment_crop_h) * float(target_height)
        face_bottom_values.append(face_bottom)
    if not face_bottom_values:
        caption_top = _face_aware_fill_caption_top(
            face_bottom=None,
            block_height=caption_block_height,
            target_height=target_height,
            bottom_overlay_top=bottom_overlay_top,
        )
        margin = max(0.0, float(target_height) - caption_top - caption_block_height)
        return {
            "median_face_bottom": None,
            "caption_top": caption_top,
            "caption_margin_v": float(margin),
            "caption_block_height": caption_block_height,
            "subscribe_y": caption_top + caption_block_height + (DESIGN_GEOMETRY["fit_caption_gap"] * (float(target_height) / float(DESIGN_GEOMETRY["height"]))),
        }
    face_bottom_values.sort()
    mid = len(face_bottom_values) // 2
    median_face_bottom = (
        face_bottom_values[mid]
        if len(face_bottom_values) % 2
        else (face_bottom_values[mid - 1] + face_bottom_values[mid]) / 2.0
    )
    design_scale = float(target_height) / float(DESIGN_GEOMETRY["height"])
    caption_top = _face_aware_fill_caption_top(
        face_bottom=median_face_bottom,
        block_height=caption_block_height,
        target_height=target_height,
        bottom_overlay_top=bottom_overlay_top,
    )
    caption_margin_v = max(0.0, float(target_height) - caption_top - caption_block_height)
    return {
        "median_face_bottom": median_face_bottom,
        "caption_top": caption_top,
        "caption_margin_v": caption_margin_v,
        "caption_block_height": caption_block_height,
        "subscribe_y": caption_top + caption_block_height + (DESIGN_GEOMETRY["fit_caption_gap"] * design_scale),
    }


def _face_aware_segment_for_time(layout_segments: List[Dict[str, Any]], event_start: float) -> Dict[str, Any]:
    for index, segment in enumerate(layout_segments or []):
        try:
            start = float(segment.get("start") or 0.0)
            end = float(segment.get("end") or 0.0)
        except Exception:
            continue
        if start <= float(event_start) < end:
            return {**segment, "_index": index}
    return {"mode": "fill", "_index": 0}


def _frame_aligned_layout_segments(
    layout_segments: List[Dict[str, Any]],
    *,
    output_fps: float,
    duration: float,
) -> List[Dict[str, Any]]:
    """Give video and overlays one canonical output-frame layout timeline.

    Each independently decoded layout segment is normalized to an exact frame
    count before concat. Without this, decoder/fps rounding shortens individual
    segments while caption expressions keep their nominal timestamps, so their
    switch drifts later as the clip progresses.
    """
    fps = max(1.0, float(output_fps or 1.0))
    duration_frame = max(1, int(round(max(0.0, float(duration)) * fps)))
    aligned: List[Dict[str, Any]] = []
    prior_end_frame = 0
    for index, segment in enumerate(layout_segments or []):
        source_start = float(segment.get("start") or 0.0)
        source_end = float(segment.get("end") or source_start)
        start_frame = prior_end_frame if index else max(0, int(round(source_start * fps)))
        end_frame = (
            duration_frame
            if index == len(layout_segments) - 1
            else max(start_frame + 1, int(round(source_end * fps)))
        )
        aligned.append({
            **segment,
            "start": start_frame / fps,
            "end": end_frame / fps,
            "_source_start": source_start,
            "_source_end": source_end,
            "_output_start_frame": start_frame,
            "_output_end_frame": end_frame,
            "_output_frame_count": end_frame - start_frame,
        })
        prior_end_frame = end_frame
    return aligned


def _map_layout_segments_to_source_ranges(
    layout_segments: List[Dict[str, Any]],
    source_ranges: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Split output-layout segments at edits and map them to source timestamps.

    This lets each face-aware segment decode independently. Feeding a
    multi-range concat into an N-way split makes ffmpeg retain later branches
    until concat consumes them, which can exceed the host's physical RAM.
    """
    mapped: List[Dict[str, Any]] = []
    output_cursor = 0.0
    for source_range in source_ranges:
        source_start = float(source_range["start"])
        source_end = float(source_range["end"])
        range_duration = max(0.0, source_end - source_start)
        output_end = output_cursor + range_duration
        for segment in layout_segments:
            segment_start = float(segment.get("start") or 0.0)
            segment_end = float(segment.get("end") or segment_start)
            intersection_start = max(segment_start, output_cursor)
            intersection_end = min(segment_end, output_end)
            if intersection_end - intersection_start <= 1e-6:
                continue
            mapped.append(
                {
                    **segment,
                    "start": intersection_start,
                    "end": intersection_end,
                    "_input_source_start": source_start + (intersection_start - output_cursor),
                    "_input_source_end": source_start + (intersection_end - output_cursor),
                }
            )
        output_cursor = output_end
    mapped.sort(key=lambda item: float(item["start"]))
    return mapped


def _face_aware_segment_output_stage(segment: Dict[str, Any], *, output_fps: float) -> str:
    frame_count = max(1, int(segment.get("_output_frame_count") or 1))
    return (
        f"fps={float(output_fps):.6f},trim=end_frame={frame_count},"
        "setpts=PTS-STARTPTS,setsar=1,format=yuv420p,settb=AVTB"
    )


def _face_aware_event_slices(
    layout_segments: List[Dict[str, Any]],
    start: float,
    end: float,
) -> List[Tuple[float, float, Dict[str, Any]]]:
    """Split one caption event wherever the automatic layout mode changes."""
    safe_start = float(start)
    safe_end = float(end)
    if safe_end <= safe_start:
        return []
    boundaries = sorted({
        float(segment.get("start") or 0.0)
        for segment in layout_segments or []
        if safe_start < float(segment.get("start") or 0.0) < safe_end
    } | {
        float(segment.get("end") or 0.0)
        for segment in layout_segments or []
        if safe_start < float(segment.get("end") or 0.0) < safe_end
    })
    points = [safe_start, *boundaries, safe_end]
    return [
        (slice_start, slice_end, _face_aware_segment_for_time(layout_segments, slice_start))
        for slice_start, slice_end in zip(points, points[1:])
        if slice_end - slice_start > 1e-6
    ]


def _face_aware_style_suffix_for_time(layout_segments: List[Dict[str, Any]], event_start: float) -> str:
    segment = _face_aware_segment_for_time(layout_segments, event_start)
    mode = str(segment.get("mode") or "fill").strip().lower()
    if mode == "fit":
        return "Fit"
    if mode == "split":
        return "Split"
    return str(segment.get("caption_style_suffix") or f"Fill{int(segment.get('_index') or 0)}")


def _ass_time_to_seconds(value: str) -> float:
    match = re.match(r"\s*(\d+):(\d{2}):(\d{2})(?:[.,](\d+))?", str(value or ""))
    if not match:
        return 0.0
    hrs, mins, secs = [int(match.group(idx)) for idx in range(1, 4)]
    frac = match.group(4) or "0"
    return hrs * 3600 + mins * 60 + secs + (float(f"0.{frac}") if frac else 0.0)


def _format_face_aware_ass_time(seconds: float) -> str:
    total_cs = max(0, int(round(float(seconds or 0.0) * 100)))
    hrs = total_cs // 360000
    total_cs -= hrs * 360000
    mins = total_cs // 6000
    total_cs -= mins * 6000
    secs = total_cs // 100
    cs = total_cs - secs * 100
    return f"{hrs}:{mins:02d}:{secs:02d}.{cs:02d}"


def _face_aware_ass_style_line(
    style_name: str,
    *,
    subtitle_font_size: int,
    subtitle_margin: int,
    subtitle_font: str,
    subtitle_text_color: Optional[str],
    subtitle_text_alpha: Optional[int],
    subtitle_bg_color: Optional[str],
    subtitle_bg_alpha: Optional[int],
    subtitle_style: Optional[str],
) -> str:
    clean_font = (subtitle_font or "DejaVu Sans").replace("'", "")
    normalized_subtitle_style = str(subtitle_style or "plain").strip().lower()
    primary = _hex_to_ass_color_with_alpha(subtitle_text_color, subtitle_text_alpha, "#FFFFFF", DEFAULT_SUBTITLE_TEXT_ALPHA)
    if normalized_subtitle_style == "karaoke":
        bg_alpha = _normalize_alpha_percent(subtitle_bg_alpha, 0)
        if bg_alpha > 0:
            back = _hex_to_ass_color_with_alpha(subtitle_bg_color, bg_alpha, DEFAULT_SUBTITLE_BG_COLOR, DEFAULT_SUBTITLE_BG_ALPHA)
            border_style = "4"
        else:
            back = _hex_to_ass_color_with_alpha("#000000", 0, "#000000", 0)
            border_style = "1"
        outline = "0"
    else:
        back = _hex_to_ass_color_with_alpha(subtitle_bg_color, subtitle_bg_alpha, DEFAULT_SUBTITLE_BG_COLOR, DEFAULT_SUBTITLE_BG_ALPHA)
        border_style = "4"
        outline = "1"
    return (
        f"Style: {style_name},"
        f"{clean_font},"
        f"{int(subtitle_font_size)},"
        f"{primary},"
        f"{primary},"
        "&H00000000,"
        f"{back},"
        f"0,0,0,0,100,100,0,0,{border_style},{outline},0,2,40,40,{int(round(subtitle_margin))},1"
    )


def _parse_srt_timestamp(value: str) -> float:
    value = str(value or "").strip().replace(",", ".")
    parts = value.split(":")
    if len(parts) != 3:
        return 0.0
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])


def _build_face_aware_subtitle_path(
    subtitle_path: Path,
    *,
    layout_segments: List[Dict[str, Any]],
    target_width: int,
    target_height: int,
    subtitle_font_size: int,
    fit_margin: int,
    subtitle_font: str,
    subtitle_text_color: Optional[str],
    subtitle_text_alpha: Optional[int],
    subtitle_bg_color: Optional[str],
    subtitle_bg_alpha: Optional[int],
    subtitle_style: Optional[str],
    subtitle_margin: Optional[int] = None,
    subtitle_margin_custom: Optional[bool] = None,
    caption_anchor: str = "bottom",
) -> Optional[Path]:
    if not layout_segments or not subtitle_path or not Path(subtitle_path).exists():
        return None
    source = Path(subtitle_path)
    text = source.read_text(encoding="utf-8", errors="ignore")
    if source.suffix.lower() == ".srt":
        fill_styles = []
        for idx, segment in enumerate(layout_segments or []):
            if str(segment.get("mode") or "fill").strip().lower() == "fit":
                continue
            suffix = str(segment.get("caption_style_suffix") or f"Fill{idx}")
            margin = int(round(float(segment.get("caption_margin_v") or FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN)))
            fill_styles.append((suffix, margin))
        if not fill_styles:
            fill_styles = [("Fill0", FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN)]
        split_margin = int(round(_face_aware_split_position_metrics(
            target_height=target_height,
            subtitle_font_size=subtitle_font_size,
        )["caption_margin_v"]))
        events: List[Tuple[float, float, str]] = []
        for block in re.split(r"\n\s*\n", text.strip()):
            lines = [line.strip("\ufeff") for line in block.splitlines() if line.strip()]
            if len(lines) >= 2 and "-->" in lines[0]:
                timing_index = 0
            elif len(lines) >= 3 and "-->" in lines[1]:
                timing_index = 1
            else:
                continue
            start_raw, end_raw = [part.strip() for part in lines[timing_index].split("-->", 1)]
            body = "\\N".join(lines[timing_index + 1:]).replace("{", "\\{").replace("}", "\\}")
            if body:
                events.append((_parse_srt_timestamp(start_raw), _parse_srt_timestamp(end_raw), body))
        if not events:
            return None
        ass_lines = [
            "[Script Info]",
            "ScriptType: v4.00+",
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            f"PlayResX: {int(target_width)}",
            f"PlayResY: {int(target_height)}",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
            "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
            *[
                _face_aware_ass_style_line(
                    f"FillStyle{suffix}",
                    subtitle_font_size=subtitle_font_size,
                    subtitle_margin=margin,
                    subtitle_font=subtitle_font,
                    subtitle_text_color=subtitle_text_color,
                    subtitle_text_alpha=subtitle_text_alpha,
                    subtitle_bg_color=subtitle_bg_color,
                    subtitle_bg_alpha=subtitle_bg_alpha,
                    subtitle_style=subtitle_style,
                )
                for suffix, margin in fill_styles
            ],
            _face_aware_ass_style_line(
                "FitStyle",
                subtitle_font_size=subtitle_font_size,
                subtitle_margin=fit_margin,
                subtitle_font=subtitle_font,
                subtitle_text_color=subtitle_text_color,
                subtitle_text_alpha=subtitle_text_alpha,
                subtitle_bg_color=subtitle_bg_color,
                subtitle_bg_alpha=subtitle_bg_alpha,
                subtitle_style=subtitle_style,
            ),
            _face_aware_ass_style_line(
                "SplitStyle",
                subtitle_font_size=subtitle_font_size,
                subtitle_margin=split_margin,
                subtitle_font=subtitle_font,
                subtitle_text_color=subtitle_text_color,
                subtitle_text_alpha=subtitle_text_alpha,
                subtitle_bg_color=subtitle_bg_color,
                subtitle_bg_alpha=subtitle_bg_alpha,
                subtitle_style=subtitle_style,
            ),
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
        for start, end, body in events:
            for slice_start, slice_end, segment in _face_aware_event_slices(layout_segments, start, end):
                suffix = _face_aware_style_suffix_for_time(layout_segments, slice_start)
                style = f"{suffix}Style" if suffix in {"Fit", "Split"} else f"FillStyle{suffix}"
                rendered_body = body
                if suffix == "Split":
                    rendered_body = (
                        rf"{{\an5\pos({int(target_width) // 2},{int(round(float(target_height) * DESIGN_GEOMETRY['split_ratio']))})}}"
                        + rendered_body
                    )
                ass_lines.append(
                    f"Dialogue: 0,{_format_face_aware_ass_time(slice_start)},{_format_face_aware_ass_time(slice_end)},{style},,0,0,0,,{rendered_body}"
                )
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".face-aware.ass")
        tmp_path = Path(tmp.name)
        tmp.write("\n".join(ass_lines).encode("utf-8"))
        tmp.close()
        return tmp_path

    if source.suffix.lower() != ".ass":
        return None
    lines = text.splitlines()
    output: List[str] = []
    in_styles = False
    style_lines: List[str] = []
    style_name_index = 0
    style_margin_index: Optional[int] = None
    for line in lines:
        stripped = line.strip()
        if stripped == "[V4+ Styles]":
            in_styles = True
            output.append(line)
            continue
        if in_styles and stripped.startswith("[") and stripped != "[V4+ Styles]":
            for style_line in style_lines:
                values = style_line.split(":", 1)[1].split(",")
                if not values:
                    continue
                base_name = values[style_name_index].strip() or "Default"
                suffix_margins = [
                    (
                        str(segment.get("caption_style_suffix") or f"Fill{idx}"),
                        int(round(float(segment.get("caption_margin_v") or FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN))),
                    )
                    for idx, segment in enumerate(layout_segments or [])
                    if str(segment.get("mode") or "fill").strip().lower() == "fill"
                ] or [("Fill0", FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN)]
                suffix_margins.append(("Fit", fit_margin))
                suffix_margins.append(("Split", int(round(_face_aware_split_position_metrics(
                    target_height=target_height,
                    subtitle_font_size=subtitle_font_size,
                )["caption_margin_v"]))))
                for suffix, margin in suffix_margins:
                    new_values = list(values)
                    new_values[style_name_index] = f"{base_name}{suffix}"
                    if style_margin_index is not None and style_margin_index < len(new_values):
                        new_values[style_margin_index] = str(int(round(margin)))
                    output.append("Style: " + ",".join(new_values))
            in_styles = False
            output.append(line)
            continue
        if in_styles and line.startswith("Format:"):
            style_format = [part.strip() for part in line.split(":", 1)[1].split(",")]
            style_name_index = style_format.index("Name") if "Name" in style_format else 0
            style_margin_index = style_format.index("MarginV") if "MarginV" in style_format else None
            output.append(line)
            continue
        if in_styles and line.startswith("Style:"):
            style_lines.append(line)
            continue
        if line.startswith("Dialogue:"):
            parts = line.split(":", 1)[1].split(",", 9)
            if len(parts) >= 10:
                event_start = _ass_time_to_seconds(parts[1])
                event_end = _ass_time_to_seconds(parts[2])
                base_style = parts[3].strip() or "Default"
                base_body = parts[9]
                for slice_start, slice_end, segment in _face_aware_event_slices(
                    layout_segments, event_start, event_end,
                ):
                    slice_parts = list(parts)
                    suffix = _face_aware_style_suffix_for_time(layout_segments, slice_start)
                    slice_parts[1] = _format_face_aware_ass_time(slice_start)
                    slice_parts[2] = _format_face_aware_ass_time(slice_end)
                    slice_parts[3] = f"{base_style}{suffix}"
                    slice_parts[9] = base_body
                    if suffix == "Split":
                        slice_parts[9] = (
                            rf"{{\an5\pos({int(target_width) // 2},{int(round(float(target_height) * DESIGN_GEOMETRY['split_ratio']))})}}"
                            + slice_parts[9]
                        )
                    output.append("Dialogue: " + ",".join(slice_parts))
                continue
        output.append(line)
    if in_styles:
        for style_line in style_lines:
            values = style_line.split(":", 1)[1].split(",")
            if not values:
                continue
            base_name = values[style_name_index].strip() or "Default"
            suffix_margins = [
                (
                    str(segment.get("caption_style_suffix") or f"Fill{idx}"),
                    int(round(float(segment.get("caption_margin_v") or FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN))),
                )
                for idx, segment in enumerate(layout_segments or [])
                if str(segment.get("mode") or "fill").strip().lower() == "fill"
            ] or [("Fill0", FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN)]
            suffix_margins.append(("Fit", fit_margin))
            suffix_margins.append(("Split", int(round(_face_aware_split_position_metrics(
                target_height=target_height,
                subtitle_font_size=subtitle_font_size,
            )["caption_margin_v"]))))
            for suffix, margin in suffix_margins:
                new_values = list(values)
                new_values[style_name_index] = f"{base_name}{suffix}"
                if style_margin_index is not None and style_margin_index < len(new_values):
                    new_values[style_margin_index] = str(int(round(margin)))
                output.append("Style: " + ",".join(new_values))
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".face-aware.ass")
    tmp_path = Path(tmp.name)
    tmp.write("\n".join(output).encode("utf-8"))
    tmp.close()
    return tmp_path


def _normalize_subtitle_overlay_specs(
    subtitle_overlay_specs: Optional[list[Dict[str, Any]]],
) -> list[Dict[str, Any]]:
    normalized: list[Dict[str, Any]] = []
    for spec in subtitle_overlay_specs or []:
        if not isinstance(spec, dict):
            continue
        raw_path = spec.get("path")
        if not raw_path:
            continue
        path = Path(raw_path)
        if not path.exists():
            continue
        try:
            start = max(0.0, float(spec.get("start") or 0.0))
            end = max(start + 0.01, float(spec.get("end") or 0.0))
        except Exception:
            continue
        normalized.append({
            "path": path,
            "start": start,
            "end": end,
            # These fields identify the exact raster state and its fixed chunk
            # geometry.  Dropping them here forces placement to reconstruct a
            # chunk from time and can select the previous chunk at a boundary.
            "metrics": spec.get("metrics") or {},
            "chunk_index": spec.get("chunk_index"),
            "chunk_key": spec.get("chunk_key"),
        })
    return normalized


def _normalize_subtitle_overlay_events(
    subtitle_overlay_events: Optional[list[Dict[str, Any]]],
) -> list[Dict[str, Any]]:
    normalized: list[Dict[str, Any]] = []
    for event in subtitle_overlay_events or []:
        if not isinstance(event, dict):
            continue
        try:
            start = max(0.0, float(event.get("start") or 0.0))
            end = max(start + 0.01, float(event.get("end") or 0.0))
        except Exception:
            continue
        normalized.append({
            "start": start,
            "end": end,
            "metrics": event.get("metrics") or {},
            "chunk_index": event.get("chunk_index"),
            "chunk_key": event.get("chunk_key"),
        })
    normalized.sort(key=lambda item: item["start"])
    return normalized


def _piecewise_constant_expr(
    intervals: list[tuple[float, float, Any]],
    *,
    duration: float,
    default_expr: Any = 0.0,
) -> str:
    """Build a flat ffmpeg expression for per-time constant values.

    A deeply nested if(..., y, next) chain hits ffmpeg's expression
    parser limit for long karaoke overlays. A sum of non-overlapping
    half-open gte(t,start)*lt(t,end)*(value-default) terms preserves the same
    piecewise constants without parser recursion.  The half-open condition is
    deliberately identical to the overlay enable expression so a layout cut
    cannot expose the neutral raster position for one boundary frame.
    """
    def _expr(value: Any) -> str:
        try:
            return f"{round(float(value), 2):.2f}"
        except Exception:
            return str(value or "0").strip() or "0"

    default_value = _expr(default_expr)
    cleaned: list[tuple[float, float, str]] = []
    for raw_start, raw_end, raw_value in sorted(intervals, key=lambda item: (item[0], item[1])):
        try:
            start = max(0.0, float(raw_start))
            end = min(float(duration), float(raw_end))
            value_expr = _expr(raw_value)
        except Exception:
            continue
        if end <= start:
            continue
        if cleaned and cleaned[-1][2] == value_expr and start <= cleaned[-1][1] + 0.05:
            prev_start, _prev_end, prev_value = cleaned[-1]
            cleaned[-1] = (prev_start, end, prev_value)
        else:
            cleaned.append((start, end, value_expr))
    if not cleaned:
        return default_value
    if len(cleaned) == 1 and cleaned[0][0] <= 0.01 and cleaned[0][1] >= float(duration) - 0.01:
        return cleaned[0][2]
    parts = [default_value]
    for start, end, value_expr in cleaned:
        parts.append(
            f"(gte(t,{start:.6f})*lt(t,{end:.6f})*"
            f"(({value_expr})-({default_value})))"
        )
    return "+".join(parts)


def _piecewise_constant_overlay_y_expr(
    intervals: list[tuple[float, float, float]],
    *,
    duration: float,
    default_y: float = 0.0,
) -> str:
    return _piecewise_constant_expr(intervals, duration=duration, default_expr=default_y)


def _overlay_position_enable_expr(
    intervals: list[tuple[float, float, Any]],
    *,
    duration: float,
) -> str:
    """Enable a raster caption only while its position timeline is valid."""
    cleaned: list[tuple[float, float]] = []
    for raw_start, raw_end, _raw_value in sorted(intervals, key=lambda item: (item[0], item[1])):
        try:
            start = max(0.0, float(raw_start))
            end = min(float(duration), float(raw_end))
        except (TypeError, ValueError):
            continue
        if end <= start:
            continue
        if cleaned and start <= cleaned[-1][1] + 1e-6:
            cleaned[-1] = (cleaned[-1][0], max(cleaned[-1][1], end))
        else:
            cleaned.append((start, end))
    if not cleaned:
        return "0"
    if len(cleaned) == 1 and cleaned[0][0] <= 1e-6 and cleaned[0][1] >= float(duration) - 1e-6:
        return "1"
    return "+".join(f"between(t,{start:.6f},{end:.6f})" for start, end in cleaned)


def _half_open_enable_expr(
    intervals: list[tuple[float, float, Any]],
    *,
    duration: float,
    frame_midpoint: float = 0.0,
) -> str:
    """Enable the new layout on the exact switch frame (old interval is half-open)."""
    pieces: list[str] = []
    for raw_start, raw_end, _value in intervals:
        start = max(0.0, float(raw_start))
        end = min(float(duration), float(raw_end))
        if end <= start:
            continue
        compare_start = max(0.0, start - max(0.0, float(frame_midpoint)))
        compare_end = max(compare_start, end - max(0.0, float(frame_midpoint)))
        pieces.append(f"gte(t,{compare_start:.6f})*lt(t,{compare_end:.6f})")
    return "+".join(pieces) or "0"


def _caption_event_chunks(events: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Collapse word highlight events into consecutive caption chunks."""
    chunks: list[Dict[str, Any]] = []
    for event in events:
        identity = (event.get("chunk_index"), event.get("chunk_key"))
        if chunks and chunks[-1]["identity"] == identity and float(event["start"]) <= chunks[-1]["end"] + 0.35:
            chunks[-1]["end"] = max(chunks[-1]["end"], float(event["end"]))
            continue
        chunks.append({
            "identity": identity,
            "start": float(event["start"]),
            "end": float(event["end"]),
            "metrics": event.get("metrics") or {},
        })
    return chunks


def _append_dynamic_caption_filters(
    filter_parts: list[str],
    *,
    final_label: str,
    source_label: str,
    overlay_events: list[Dict[str, Any]],
    layout_segments: list[Dict[str, Any]],
    origin: tuple[int, int],
    overlay_size: tuple[int, int],
    target_width: int,
    target_height: int,
    duration: float,
    subtitle_font_size: int,
    subtitle_margin: int,
    subtitle_margin_custom: bool,
    caption_anchor: str,
    output_fps: float = 30.0,
) -> str:
    """Place one neutral caption MOV by chunk/layout without re-rasterizing it."""
    chunks = _caption_event_chunks(overlay_events)
    fallback_height = _face_aware_caption_block_height(subtitle_font_size)
    fallback_top = float(target_height) - float(_face_aware_fill_subtitle_margin(
        subtitle_margin,
        subtitle_margin_custom=subtitle_margin_custom,
        target_height=target_height,
    )) - fallback_height
    normal_intervals: list[tuple[float, float, float]] = []
    split_branches: list[Dict[str, Any]] = []
    origin_x, origin_y = int(origin[0]), int(origin[1])
    overlay_width, overlay_height = int(overlay_size[0]), int(overlay_size[1])

    for chunk_index, chunk in enumerate(chunks):
        metrics = chunk["metrics"]
        block = _face_aware_event_caption_block(
            metrics,
            fallback_top=fallback_top,
            fallback_height=fallback_height,
        )
        split_slices: list[tuple[float, float, Any]] = []
        for slice_start, slice_end, segment in _face_aware_event_slices(
            layout_segments, chunk["start"], chunk["end"],
        ):
            if str(segment.get("mode") or "").strip().lower() == "split":
                split_slices.append((slice_start, slice_end, 1.0))
            else:
                desired_top = _face_aware_caption_top_for_block(
                    segment,
                    block_height=block["height"],
                    target_width=target_width,
                    target_height=target_height,
                    subtitle_margin=subtitle_margin,
                    subtitle_margin_custom=subtitle_margin_custom,
                    caption_anchor=caption_anchor,
                )
                normal_intervals.append((slice_start, slice_end, desired_top - block["top"]))
        if not split_slices:
            continue
        raw_boxes = metrics.get("line_glyph_boxes") if isinstance(metrics, dict) else None
        offsets = split_caption_line_offsets(raw_boxes or [], frame_height=target_height)
        if not offsets:
            continue
        boxes = [tuple(float(value) for value in box) for box in raw_boxes]
        boundaries = [float(origin_y)]
        for line_index in range(len(boxes) - 1):
            boundaries.append((boxes[line_index][3] + boxes[line_index + 1][1]) / 2.0)
        boundaries.append(float(origin_y + overlay_height))
        for line_index, offset in enumerate(offsets):
            crop_top = max(0, min(overlay_height, int(round(boundaries[line_index] - origin_y))))
            crop_bottom = max(crop_top, min(overlay_height, int(round(boundaries[line_index + 1] - origin_y))))
            if crop_bottom <= crop_top:
                continue
            split_branches.append({
                "chunk_index": chunk_index,
                "line_index": line_index,
                "crop_top": crop_top,
                "crop_height": crop_bottom - crop_top,
                "y": origin_y + crop_top + int(round(offset)),
                "intervals": split_slices,
            })

    normal_branches: list[Dict[str, Any]] = []
    normal_branch_by_y: dict[float, Dict[str, Any]] = {}
    for start, end, y_offset in normal_intervals:
        rounded_y = round(float(y_offset), 2)
        branch = normal_branch_by_y.get(rounded_y)
        if branch is None:
            branch = {"y": rounded_y, "intervals": []}
            normal_branch_by_y[rounded_y] = branch
            normal_branches.append(branch)
        branch["intervals"].append((start, end, rounded_y))

    branch_count = len(normal_branches) + len(split_branches)
    if branch_count <= 0:
        return final_label
    labels = [f"[caption_branch_{index}]" for index in range(branch_count)]
    if branch_count == 1:
        labels[0] = source_label
    else:
        filter_parts.append(f"{source_label}split={branch_count}{''.join(labels)}")
    branch_cursor = 0
    current_label = final_label
    for normal_index, branch in enumerate(normal_branches):
        source = labels[branch_cursor]
        branch_cursor += 1
        enable = _half_open_enable_expr(
            branch["intervals"],
            duration=duration,
            frame_midpoint=0.5 / max(1.0, float(output_fps)),
        ).replace(",", r"\,")
        output = f"[caption_normal_out_{normal_index}]"
        filter_parts.append(
            f"{current_label}{source}overlay={origin_x}:{origin_y + branch['y']:.2f}:format=yuv420:"
            f"shortest=0:eof_action=pass:enable='{enable}'{output}"
        )
        current_label = output
    for index, branch in enumerate(split_branches):
        source = labels[branch_cursor]
        branch_cursor += 1
        cropped = f"[caption_line_{index}]"
        output = f"[caption_split_out_{index}]"
        filter_parts.append(
            f"{source}crop={overlay_width}:{branch['crop_height']}:0:{branch['crop_top']},"
            f"setpts=PTS-STARTPTS{cropped}"
        )
        enable = _half_open_enable_expr(
            branch["intervals"],
            duration=duration,
            frame_midpoint=0.5 / max(1.0, float(output_fps)),
        ).replace(",", r"\,")
        filter_parts.append(
            f"{current_label}{cropped}overlay={origin_x}:{branch['y']}:format=yuv420:"
            f"shortest=0:eof_action=pass:enable='{enable}'{output}"
        )
        current_label = output
    return current_label


def _face_aware_subtitle_overlay_specs(
    overlay_specs: list[Dict[str, Any]],
    *,
    overlay_events: list[Dict[str, Any]],
    layout_segments: list[Dict[str, Any]],
    target_width: int,
    target_height: int,
    subtitle_font_size: int,
    subtitle_margin: Optional[int],
    subtitle_margin_custom: Optional[bool],
    caption_anchor: str,
) -> list[Dict[str, Any]]:
    adjusted: list[Dict[str, Any]] = []
    split_overlay_cache: Dict[str, Path] = {}
    fallback_height = _face_aware_caption_block_height(subtitle_font_size)
    for spec in overlay_specs:
        start = float(spec.get("start") or 0.0)
        end = float(spec.get("end") or start)
        legacy_event = next(
            (
                item for item in overlay_events
                if float(item.get("start") or 0.0) <= start + 1e-3
                and float(item.get("end") or 0.0) >= start - 1e-3
            ),
            None,
        )
        # The raster spec is the timeline authority.  Looking up a separate
        # event by an inclusive timestamp can select the previous event at a
        # bridged boundary, making a new chunk use the previous chunk's Y until
        # its second word.  Specs already carry the matching geometry.
        event = spec
        chunk_index = spec.get("chunk_index")
        chunk_key = spec.get("chunk_key")
        block = _face_aware_event_caption_block(
            spec.get("metrics") or {},
            fallback_top=float(_face_aware_segment_for_time(layout_segments, start).get("caption_top") or 0.0),
            fallback_height=fallback_height,
        )
        legacy_block = _face_aware_event_caption_block(
            (legacy_event or {}).get("metrics") or {},
            fallback_top=float(_face_aware_segment_for_time(layout_segments, start).get("caption_top") or 0.0),
            fallback_height=fallback_height,
        )
        for slice_start, slice_end, segment in _face_aware_event_slices(layout_segments, start, end):
            if str(segment.get("mode") or "").strip().lower() == "split":
                source_path = Path(spec["path"])
                cache_key = str(source_path)
                split_path = split_overlay_cache.get(cache_key)
                if split_path is None:
                    split_path = _split_caption_overlay_frame(
                        source_path,
                        metrics=(event or {}).get("metrics") or {},
                        target_height=target_height,
                        sequence=len(split_overlay_cache),
                    )
                    split_overlay_cache[cache_key] = split_path
                adjusted.append({
                    **spec,
                    "path": split_path,
                    "start": slice_start,
                    "end": slice_end,
                    "y_offset": 0.0,
                    "raster_chunk_index": chunk_index,
                    "position_chunk_index": chunk_index,
                    "position_chunk_key": chunk_key,
                    "legacy_position_chunk_index": (legacy_event or {}).get("chunk_index"),
                    "legacy_position_y": 0,
                })
                continue
            desired_top = _face_aware_caption_top_for_block(
                segment,
                block_height=block["height"],
                target_width=target_width,
                target_height=target_height,
                subtitle_margin=subtitle_margin,
                subtitle_margin_custom=subtitle_margin_custom,
                caption_anchor=caption_anchor,
            )
            legacy_desired_top = _face_aware_caption_top_for_block(
                segment,
                block_height=legacy_block["height"],
                target_width=target_width,
                target_height=target_height,
                subtitle_margin=subtitle_margin,
                subtitle_margin_custom=subtitle_margin_custom,
                caption_anchor=caption_anchor,
            )
            adjusted.append({
                **spec,
                "start": slice_start,
                "end": slice_end,
                "y_offset": desired_top - block["top"],
                "raster_chunk_index": chunk_index,
                "position_chunk_index": chunk_index,
                "position_chunk_key": chunk_key,
                "legacy_position_chunk_index": (legacy_event or {}).get("chunk_index"),
                "legacy_position_y": int(round(legacy_desired_top - legacy_block["top"])),
            })
    return adjusted


def _caption_frame_timeline(
    specs: list[Dict[str, Any]],
    *,
    output_fps: float,
    duration: float,
) -> list[Dict[str, Any]]:
    """Quantize raster and placement together into one frame timeline."""
    fps = max(1.0, float(output_fps or 1.0))
    final_frame = max(1, int(math.ceil(max(0.0, float(duration or 0.0)) * fps - 1e-9)))
    timeline: list[Dict[str, Any]] = []
    for spec in specs:
        start_frame = max(0, min(final_frame, int(math.ceil(float(spec["start"]) * fps - 1e-9))))
        end_frame = max(start_frame, min(final_frame, int(math.ceil(float(spec["end"]) * fps - 1e-9))))
        if end_frame <= start_frame:
            continue
        chunk_index = spec.get("chunk_index")
        position_chunk_index = spec.get("position_chunk_index", chunk_index)
        timeline.append({
            **spec,
            "start_frame": start_frame,
            "end_frame": end_frame,
            "start": start_frame / fps,
            "end": end_frame / fps,
            "raster_chunk_index": spec.get("raster_chunk_index", chunk_index),
            "position_chunk_index": position_chunk_index,
            "position_y": int(round(float(spec.get("y_offset") or 0.0))),
        })
    return timeline


def _split_caption_overlay_frame(
    path: Path,
    *,
    metrics: Dict[str, Any],
    target_height: int,
    sequence: int = 0,
) -> Path:
    """Move measured raster caption lines independently around the divider."""
    raw_boxes = metrics.get("line_glyph_boxes") if isinstance(metrics, dict) else None
    offsets = split_caption_line_offsets(raw_boxes or [], frame_height=target_height)
    if not offsets:
        return path
    boxes = [tuple(float(value) for value in box) for box in raw_boxes]
    with Image.open(path) as source_image:
        source = source_image.convert("RGBA")
    output = Image.new("RGBA", source.size, (0, 0, 0, 0))
    boundaries = [0]
    for index in range(len(boxes) - 1):
        boundaries.append(int(round((boxes[index][3] + boxes[index + 1][1]) / 2.0)))
    boundaries.append(source.height)
    for index, offset in enumerate(offsets):
        crop_top = max(0, min(source.height, boundaries[index]))
        crop_bottom = max(crop_top, min(source.height, boundaries[index + 1]))
        if crop_bottom <= crop_top:
            continue
        line_region = source.crop((0, crop_top, source.width, crop_bottom))
        output.alpha_composite(line_region, (0, int(round(crop_top + offset))))
    output_path = path.with_name(f"{path.stem}.split-{sequence}{path.suffix}")
    output.save(output_path)
    return output_path


def _bake_caption_overlay_frame(
    path: Path,
    *,
    y_offset: float,
    target_width: int,
    target_height: int,
    output_dir: Path,
    sequence: int,
) -> Path:
    """Bake one whole-frame caption Y offset into a transparent raster."""
    with Image.open(path) as source_image:
        source = source_image.convert("RGBA")
    if source.size != (int(target_width), int(target_height)):
        raise ValueError(
            f"caption frame must preserve the render canvas; got={source.size} "
            f"expected={(int(target_width), int(target_height))}"
        )
    output = Image.new("RGBA", source.size, (0, 0, 0, 0))
    output.alpha_composite(source, (0, int(round(float(y_offset or 0.0)))))
    output_path = output_dir / f"caption_positioned_{sequence:04d}.png"
    output.save(output_path)
    return output_path


def _build_compact_positioned_caption_overlay(
    overlay_specs: list[Dict[str, Any]],
    *,
    overlay_events: list[Dict[str, Any]],
    layout_segments: list[Dict[str, Any]],
    target_width: int,
    target_height: int,
    duration: float,
    subtitle_font_size: int,
    subtitle_margin: int,
    subtitle_margin_custom: bool,
    caption_anchor: str,
    output_fps: float = 30.0,
) -> tuple[Path, tuple[int, int], Path, int]:
    """Bake all layout placement into frames, then encode one overlay video."""
    positioned_specs = _face_aware_subtitle_overlay_specs(
        overlay_specs,
        overlay_events=overlay_events,
        layout_segments=layout_segments,
        target_width=target_width,
        target_height=target_height,
        subtitle_font_size=subtitle_font_size,
        subtitle_margin=subtitle_margin,
        subtitle_margin_custom=subtitle_margin_custom,
        caption_anchor=caption_anchor,
    )
    if not positioned_specs:
        raise ValueError("positioned caption overlay specs required")
    positioned_specs = _caption_frame_timeline(
        positioned_specs,
        output_fps=output_fps,
        duration=duration,
    )
    if not positioned_specs:
        raise ValueError("positioned caption frame timeline required")
    fixed_mismatches = [
        item for item in positioned_specs
        if item.get("raster_chunk_index") != item.get("position_chunk_index")
    ]
    if fixed_mismatches:
        raise ValueError(f"caption raster/position frame mismatch: {fixed_mismatches[:3]}")
    legacy_mismatch_frames = [
        {
            "frame": frame,
            "time": round(frame / max(1.0, float(output_fps)), 6),
            "raster_chunk": item.get("raster_chunk_index"),
            "position_chunk": item.get("legacy_position_chunk_index"),
            "y": item.get("legacy_position_y"),
            "fixed_position_chunk": item.get("position_chunk_index"),
            "fixed_y": item.get("position_y"),
            "line_count": len(
                (((item.get("metrics") or {}).get("layout") or {}).get("lines") or [])
            ),
        }
        for item in positioned_specs
        if item.get("legacy_position_chunk_index") != item.get("raster_chunk_index")
        for frame in range(int(item["start_frame"]), int(item["end_frame"]))
    ]
    if legacy_mismatch_frames:
        current_app.logger.info(
            "Caption legacy raster/position mismatch frames=%s",
            json.dumps(legacy_mismatch_frames, separators=(",", ":")),
        )
    temp_dir = Path(tempfile.mkdtemp(prefix="positioned_caption_overlay_"))
    baked_specs: list[Dict[str, Any]] = []
    try:
        positioned_bounds: Optional[tuple[int, int, int, int]] = None
        frame_offsets: list[tuple[Dict[str, Any], int]] = []
        for spec in positioned_specs:
            y_offset = int(round(float(spec.get("y_offset") or 0.0)))
            with Image.open(spec["path"]) as frame:
                frame_bounds = frame.getchannel("A").getbbox()
            frame_offsets.append((spec, y_offset))
            if not frame_bounds:
                continue
            shifted_bounds = (
                int(frame_bounds[0]),
                int(frame_bounds[1]) + y_offset,
                int(frame_bounds[2]),
                int(frame_bounds[3]) + y_offset,
            )
            positioned_bounds = shifted_bounds if positioned_bounds is None else (
                min(positioned_bounds[0], shifted_bounds[0]),
                min(positioned_bounds[1], shifted_bounds[1]),
                max(positioned_bounds[2], shifted_bounds[2]),
                max(positioned_bounds[3], shifted_bounds[3]),
            )
        if positioned_bounds:
            band_left = max(0, ((positioned_bounds[0] - 2) // 2) * 2)
            band_top = max(0, ((positioned_bounds[1] - 2) // 2) * 2)
            band_right = min(int(target_width), ((positioned_bounds[2] + 3) // 2) * 2)
            band_bottom = min(int(target_height), ((positioned_bounds[3] + 3) // 2) * 2)
        else:
            band_left, band_top, band_right, band_bottom = 0, 0, 2, 2
        band_width = max(2, band_right - band_left)
        band_height = max(2, band_bottom - band_top)
        for index, (spec, y_offset) in enumerate(frame_offsets):
            with Image.open(spec["path"]) as source_image:
                source = source_image.convert("RGBA")
            if source.size != (int(target_width), int(target_height)):
                raise ValueError(
                    f"caption frame must preserve the render canvas; got={source.size} "
                    f"expected={(int(target_width), int(target_height))}"
                )
            compact_frame = Image.new("RGBA", (band_width, band_height), (0, 0, 0, 0))
            compact_frame.alpha_composite(
                source,
                (int(-band_left), int(y_offset - band_top)),
            )
            baked_path = temp_dir / f"caption_positioned_{index:04d}.png"
            compact_frame.save(baked_path)
            baked_specs.append({**spec, "path": baked_path, "y_offset": 0.0})
        overlay_path, compact_origin = _build_word_highlight_overlay_video(
            temp_dir=temp_dir,
            overlay_specs=baked_specs,
            clip_duration=duration,
            canvas_width=band_width,
            canvas_height=band_height,
            output_fps=output_fps,
        )
        origin = (band_left + compact_origin[0], band_top + compact_origin[1])
        return overlay_path, origin, temp_dir, len(baked_specs)
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def _build_compact_caption_overlay(
    overlay_specs: list[Dict[str, Any]],
    *,
    target_width: int,
    target_height: int,
    duration: float,
) -> tuple[Path, tuple[int, int], Path, int]:
    """Encode full-canvas caption frames into one compact overlay video."""
    if not overlay_specs:
        raise ValueError("caption overlay specs required")
    temp_dir = Path(tempfile.mkdtemp(prefix="compact_caption_overlay_"))
    try:
        overlay_path, origin = _build_word_highlight_overlay_video(
            temp_dir=temp_dir,
            overlay_specs=overlay_specs,
            clip_duration=duration,
            canvas_width=target_width,
            canvas_height=target_height,
        )
        return overlay_path, origin, temp_dir, len(overlay_specs)
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def _compact_caption_overlay_filter(
    base_label: str,
    *,
    source_label: str,
    origin: tuple[int, int],
    output_label: str = "[caption_out]",
) -> str:
    """Return the O(1) final filter for one pre-positioned caption video."""
    return (
        f"{base_label}{source_label}overlay={int(origin[0])}:{int(origin[1])}:"
        f"format=yuv420:shortest=0:eof_action=pass{output_label}"
    )


def _append_timed_subtitle_overlay_filters(
    filter_parts: list[str],
    final_label: str,
    *,
    start_input_index: int,
    overlay_specs: list[Dict[str, Any]],
    label_prefix: str,
) -> tuple[str, int]:
    next_input_index = start_input_index
    current_label = final_label
    for spec_index, spec in enumerate(overlay_specs):
        src_label = f"[{label_prefix}_src_{spec_index}]"
        out_label = f"[{label_prefix}_out_{spec_index}]"
        start = float(spec["start"])
        end = float(spec["end"])
        try:
            y_offset = float(spec.get("y_offset") or 0.0)
        except (TypeError, ValueError):
            y_offset = 0.0
        filter_parts.append(f"[{next_input_index}:v]format=rgba{src_label}")
        filter_parts.append(
            f"{current_label}{src_label}overlay=0:{y_offset:.2f}:enable='between(t,{start:.6f},{end:.6f})'{out_label}"
        )
        current_label = out_label
        next_input_index += 1
    return current_label, next_input_index


def _pick_font():
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for c in candidates:
        if Path(c).exists():
            return c
    return None


def _build_static_visual_clip(
    key: str,
    duration: float,
    font_path: str = None,
    image_path: Optional[Path] = None,
) -> Path:
    if image_path is None:
        visual = STATIC_VISUAL_MAP.get(key)
        if not visual:
            raise ValueError(f"Unknown static visual key: {key}")
        image_path = visual.get("image_path")
    if not image_path or not Path(image_path).exists():
        raise FileNotFoundError(f"Static visual image not found for {key}")
    resolved_ffmpeg = _resolve_ffmpeg()
    target_duration = max(1.0, float(duration or 0.0))
    tmp_dir = Path(tempfile.gettempdir())
    safe_key = (key or "static").replace(":", "_")
    out_path = tmp_dir / f"static_visual_{safe_key}_{secrets.token_hex(6)}.mp4"
    # Sadece kaynak oranını bozmadan çift piksele yuvarla; asıl kırpma user crop'unda yapılacak
    vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-loop",
        "1",
        "-i",
        str(image_path),
        "-t",
        str(target_duration),
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "ultrafast",
        "-crf",
        "23",
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    current_app.logger.info("Building static visual clip %s -> %s", key, out_path)
    current_app.logger.debug("Static ffmpeg command: %s", " ".join(cmd))
    run_media_subprocess(
        cmd,
        operation="build_static_visual_clip",
        context=f"key={key} output={out_path.name}",
        output_paths=[out_path],
        check=True,
        timeout=FFMPEG_SHORT_TIMEOUT,
        capture_output=True,
        text=True,
    )
    if not out_path.exists():
        raise FileNotFoundError(f"Static clip not produced for {key}")
    size = out_path.stat().st_size
    current_app.logger.info("Static clip %s ready (%d bytes)", out_path, size)
    _log_video_dimensions("static visual output", out_path)
    return out_path


def _resolve_ffprobe() -> str:
    ffmpeg_path = Path(_resolve_ffmpeg())
    candidate = ffmpeg_path.with_name("ffprobe")
    if candidate.exists():
        return str(candidate)
    return "ffprobe"


def _has_audio_stream(source: Path) -> bool:
    ffprobe_cmd = [
        _resolve_ffprobe(),
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
        str(source),
    ]
    try:
        result = run_media_subprocess(
            ffprobe_cmd,
            operation="has_audio_stream",
            context=f"source={source.name}",
            check=False,
            capture_output=True,
            text=True,
            timeout=FFPROBE_TIMEOUT,
        )
        return bool(result.stdout.strip())
    except Exception as exc:
        current_app.logger.warning("FFprobe audio check failed for %s: %s", source, exc)
        return False


def _has_video_stream(source: Path) -> bool:
    ffprobe_cmd = [
        _resolve_ffprobe(),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
        str(source),
    ]
    try:
        result = run_media_subprocess(
            ffprobe_cmd,
            operation="has_video_stream",
            context=f"source={source.name}",
            check=False,
            capture_output=True,
            text=True,
            timeout=FFPROBE_TIMEOUT,
        )
        return bool(result.stdout.strip())
    except Exception as exc:
        current_app.logger.warning("FFprobe video check failed for %s: %s", source, exc)
        return False


def _probe_video_dimensions(path: Path) -> Tuple[int, int]:
    cmd = [
        _resolve_ffprobe(),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=p=0:s=x",
        str(path),
    ]
    result = run_media_subprocess(
        cmd,
        operation="probe_video_dimensions",
        context=f"path={path.name}",
        check=True,
        capture_output=True,
        text=True,
        timeout=FFPROBE_TIMEOUT,
    )
    dims = result.stdout.strip()
    if "x" in dims:
        width, height = dims.split("x")
        clean_width, clean_height = int(width), int(height)
        render_timing.record_source_resolution(clean_width, clean_height)
        return clean_width, clean_height
    raise RuntimeError(f"ffprobe returned unexpected dimensions: {dims}")


def _probe_media_duration_seconds(path: Path) -> Optional[float]:
    cmd = [
        _resolve_ffprobe(),
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        result = run_media_subprocess(
            cmd,
            operation="probe_media_duration",
            context=f"path={path.name}",
            check=True,
            capture_output=True,
            text=True,
            timeout=FFPROBE_TIMEOUT,
        )
        raw = (result.stdout or "").strip()
        if not raw:
            return None
        value = float(raw)
        if value > 0:
            return value
    except Exception as exc:
        current_app.logger.debug("Duration probe failed for %s: %s", path, exc)
    return None


def _log_video_dimensions(label: str, path: Path) -> None:
    try:
        width, height = _probe_video_dimensions(path)
        current_app.logger.debug("%s dimensions %dx%d", label, width, height)
    except Exception as exc:
        current_app.logger.debug("Failed to probe %s dimensions (%s): %s", label, path, exc)

def _compose_with_background(
    bg_path: Path,
    clip_path: Path,
    title: str,
    subtitle: str,
    out_path: Path,
    font_path: str = None,
    title_font_name: str = None,
    subtitle_path: Path = None,
    subtitle_font: str = "DejaVu Sans",
    title_font_size: int = 30,
    title_margin: int = DEFAULT_TITLE_MARGIN,
    title_line_spacing: int = -4,
    title_engine: str = "pillow",
    title_uppercase: bool = False,
    title_language: Optional[str] = None,
    title_bg_color: Optional[str] = None,
    title_bg_alpha: Optional[int] = DEFAULT_TITLE_BG_ALPHA,
    title_text_color: Optional[str] = None,
    subtitle_font_size: int = DEFAULT_SUB_FONT_SIZE,
    subtitle_margin: int = SUB_MARGIN_DEFAULT,
    caption_anchor: str = "bottom",
    subtitle_margin_custom: Optional[bool] = None,
    subtitle_text_color: Optional[str] = None,
    subtitle_bg_color: Optional[str] = None,
    subtitle_bg_alpha: Optional[int] = DEFAULT_SUBTITLE_BG_ALPHA,
    subtitle_text_alpha: Optional[int] = DEFAULT_SUBTITLE_TEXT_ALPHA,
    subtitle_style: Optional[str] = "plain",
    subtitle_preset: Optional[str] = None,
):
    if not bg_path.exists():
        raise FileNotFoundError(f"Background image not found: {bg_path}")
    resolved_ffmpeg = _resolve_ffmpeg()

    # Başlık metni, kısalt ve satırları biraz daha kısa tut
    title_txt = _apply_title_case(
        _sanitize_text_for_overlay(title or "", 140),
        title_language,
        bool(title_uppercase),
    )
    title_layout = _fit_title_text(
        title_txt,
        font_path=font_path or "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        font_size=title_font_size,
        target_width=VIDEO_TARGET_WIDTH,
        target_height=VIDEO_TARGET_HEIGHT,
        base_y=max(80, min(title_margin, 250)),
        line_spacing=5,
    )
    title_txt = title_layout["text"]

    overlay_y_expr = _overlay_y_expr(
        VIDEO_OVERLAY_TOP_OFFSET,
        subtitle_path,
        subtitle_margin,
        subtitle_font_size,
    )

    filter_parts = [
        # Soldan 100, sağdan 320, üstten ve alttan 80 piksel kes, sonra 710 px genişliğe ölçekle
        "[1:v]crop=in_w-420:in_h-160:100:80,scale=710:-2,setpts=PTS-STARTPTS[vid]",
        f"[0:v][vid]overlay=(main_w-overlay_w)/2:{overlay_y_expr}:shortest=1[ov]",
    ]
    final_label = "[ov]"

    title_overlay_path = None
    title_overlay_meta = None
    if title_txt:
        test_font_file = _title_font_path_for_text(title_txt, font_path)
        title_overlay_path, title_overlay_meta = _render_title_overlay(
            title_txt,
            font_path=test_font_file,
            font_size=title_font_size,
            target_width=VIDEO_TARGET_WIDTH,
            target_height=VIDEO_TARGET_HEIGHT,
            base_y=title_margin,
            line_spacing=title_line_spacing,
            title_text_color=title_text_color,
            subtitle_preset=subtitle_preset,
            title_bg_color=title_bg_color,
            title_bg_alpha=title_bg_alpha,
            uppercase=bool(title_uppercase),
            title_language=title_language,
            video_top_limit=None,
            crop_to_bounds=True,
        )
        filter_parts.append("[2:v]format=yuva420p[title_src]")

    if subtitle_path:
        style = _subtitle_force_style(
            target_width=VIDEO_TARGET_WIDTH,
            target_height=VIDEO_TARGET_HEIGHT,
            subtitle_font_size=subtitle_font_size,
            subtitle_margin=subtitle_margin,
            caption_anchor=caption_anchor,
            subtitle_font=subtitle_font,
            subtitle_text_color=subtitle_text_color,
            subtitle_text_alpha=subtitle_text_alpha,
            subtitle_bg_color=subtitle_bg_color,
            subtitle_bg_alpha=subtitle_bg_alpha,
            subtitle_style=subtitle_style,
        )
        filter_parts.append(
            f"{final_label}subtitles='{_escape_ass_path(subtitle_path)}':fontsdir='{_escape_ass_path(SUBTITLE_FONTS_DIR)}':force_style='{style}'[subout]"
        )
        final_label = "[subout]"

    if title_overlay_path and title_overlay_meta:
        filter_parts.append(
            f"{final_label}[title_src]overlay={title_overlay_meta['origin_x']}:{title_overlay_meta['origin_y']}:"
            "format=yuv420:shortest=1[ov_title]"
        )
        final_label = "[ov_title]"

    filter_complex = ";".join(filter_parts)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp_out_path = out_path.with_name(f"{out_path.stem}.compose-{secrets.token_hex(4)}{out_path.suffix}")
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-loop",
        "1",
        "-i",
        str(bg_path),
        "-i",
        str(clip_path),
    ]
    if title_overlay_path:
        cmd.extend(["-loop", "1", "-i", str(title_overlay_path)])
    cmd.extend([
        "-filter_complex",
        filter_complex,
        "-map",
        final_label,
        "-map",
        "1:a?",
        "-shortest",
        "-preset",
        "ultrafast",
        "-crf",
        "23",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(out_path),
    ])
    try:
        run_media_subprocess(
            cmd,
            operation="compose_with_background",
            context=f"output={out_path.name}",
            output_paths=[out_path],
            check=True,
            timeout=FFMPEG_RENDER_TIMEOUT,
        )
    finally:
        if title_overlay_path:
            title_overlay_path.unlink(missing_ok=True)




def _out_of_order_leading_hook_index(ranges: Sequence[Dict[str, Any]]) -> Optional[int]:
    if len(ranges) <= 1:
        return None
    first = ranges[0]
    if str(first.get("role") or "").strip().lower() != "hook":
        return None
    if float(first["start"]) <= min(float(item["start"]) for item in ranges[1:]) + 0.001:
        return None
    return 0


def _compose_trimmed_with_background(
    bg_path: Path,
    src_path: Path,
    start: float,
    end: float,
    title: str,
    subtitle: str,
    out_path: Path,
    font_path: str = None,
    title_font_name: str = None,
    subtitle_path: Path = None,
    subtitle_overlay_video_path: Optional[Path] = None,
    subtitle_overlay_origin: tuple[int, int] = (0, 0),
    subtitle_overlay_specs: Optional[list[Dict[str, Any]]] = None,
    subtitle_overlay_events: Optional[list[Dict[str, Any]]] = None,
    subtitle_font: str = "DejaVu Sans",
    title_font_size: int = 30,
    title_margin: int = DEFAULT_TITLE_MARGIN,
    title_line_spacing: int = -4,
    title_engine: str = "pillow",
    title_uppercase: bool = False,
    title_language: Optional[str] = None,
    title_bg_color: Optional[str] = None,
    title_bg_alpha: Optional[int] = DEFAULT_TITLE_BG_ALPHA,
    title_text_color: Optional[str] = None,
    title_outline_color: Optional[str] = "#000000",
    title_outline_width: int = 0,
    subtitle_font_size: int = DEFAULT_SUB_FONT_SIZE,
    subtitle_margin: int = SUB_MARGIN_DEFAULT,
    caption_anchor: str = "bottom",
    subtitle_margin_custom: Optional[bool] = None,
    subtitle_text_color: Optional[str] = None,
    subtitle_bg_color: Optional[str] = None,
    subtitle_bg_alpha: Optional[int] = DEFAULT_SUBTITLE_BG_ALPHA,
    subtitle_text_alpha: Optional[int] = DEFAULT_SUBTITLE_TEXT_ALPHA,
    subtitle_style: Optional[str] = "plain",
    subtitle_preset: Optional[str] = None,
    video_date_text: Optional[str] = None,
    video_date_top: Optional[int] = None,
    subscribe_overlay_enabled: bool = False,
    subscribe_overlay_path: Optional[Path] = None,
    show_title: bool = True,
    title_display_seconds: Optional[float] = None,
    show_subtitle: bool = True,
    crop_settings: Optional[Dict[str, float]] = None,
    video_override_source: Optional[Path] = None,
    audio_override_source: Optional[Path] = None,
    podcast_background_image_source: Optional[Path] = None,
    podcast_overlay_video_sources: Optional[list[Path]] = None,
    video_overlay_offset: Optional[int] = None,
    crop_aspect: Optional[str] = None,
    music_only: bool = False,
    face_track_smooth_path: Optional[Path] = None,
    overlay_shapes: Optional[list[Dict[str, Any]]] = None,
    overlay_owner_user_id: Optional[str] = None,
    overlay_brand_id: Optional[str] = None,
    music_path: Optional[Path] = None,
    music_level: int = 50,
    music_start_seconds: float = 0.0,
    music_duck: bool = True,
    music_fade_out: bool = True,
    music_speech_ranges: Optional[list[Dict[str, float]]] = None,
    outreach_layout: bool = False,
    source_keep_ranges: Optional[list[Dict[str, Any]]] = None,
    low_memory_demo: bool = False,
    discovery_fill_fallback: bool = False,
    render_target_width: Optional[int] = None,
    render_target_height: Optional[int] = None,
    high_quality_encode: bool = False,
):
    """Single-pass trim + compose to reduce processing time."""
    if not bg_path.exists():
        raise FileNotFoundError(f"Background image not found: {bg_path}")
    if not src_path.exists():
        raise FileNotFoundError(f"Source video not found: {src_path}")
    resolved_ffmpeg = _resolve_ffmpeg()
    podcast_mode = bool(audio_override_source and Path(audio_override_source).exists())
    normalized_title_engine = "pillow"
    direct_keep_ranges = _normalize_keep_ranges_for_trim(source_keep_ranges)
    if len(direct_keep_ranges) > 1:
        duration = max(
            sum(max(0.0, item["end"] - item["start"]) for item in direct_keep_ranges),
            1.0,
        )
    else:
        duration = max(end - start, 1.0)
    try:
        normalized_title_display_seconds = max(1.0, min(30.0, float(title_display_seconds)))
    except (TypeError, ValueError):
        normalized_title_display_seconds = None
    if normalized_title_display_seconds is not None and duration <= normalized_title_display_seconds:
        normalized_title_display_seconds = None

    def _title_source_filter(input_label: str, output_label: str) -> str:
        filters = "format=yuva420p"
        if normalized_title_display_seconds is not None:
            filters += (
                f",fade=t=out:st={normalized_title_display_seconds:.3f}:"
                "d=0.300:alpha=1"
            )
        return f"{input_label}{filters}{output_label}"
    if music_only and video_override_source:
        override_duration = _probe_media_duration_seconds(video_override_source)
        if override_duration:
            duration = max(1.0, override_duration)
            current_app.logger.info(
                "Music-only duration override applied: %.3fs (source=%s)",
                duration,
                video_override_source,
            )
    if podcast_mode and audio_override_source:
        audio_duration = _probe_media_duration_seconds(audio_override_source)
        if audio_duration:
            duration = max(1.0, float(audio_duration))

    # Fast path for long-form podcast exports: render directly from selected image + audio.
    if podcast_mode and podcast_background_image_source and Path(podcast_background_image_source).exists():
        overlay_aspect = (crop_aspect or "landscape").lower()
        try:
            safe_title_margin = int(title_margin if title_margin is not None else DEFAULT_TITLE_MARGIN)
        except (TypeError, ValueError):
            safe_title_margin = 40
        try:
            safe_title_font_size = int(title_font_size if title_font_size is not None else 30)
        except (TypeError, ValueError):
            safe_title_font_size = 30
        try:
            safe_title_line_spacing = int(title_line_spacing if title_line_spacing is not None else -4)
        except (TypeError, ValueError):
            safe_title_line_spacing = -4
        try:
            safe_subtitle_font_size = int(subtitle_font_size if subtitle_font_size is not None else DEFAULT_SUB_FONT_SIZE)
        except (TypeError, ValueError):
            safe_subtitle_font_size = DEFAULT_SUB_FONT_SIZE
        try:
            safe_subtitle_margin = int(subtitle_margin if subtitle_margin is not None else SUB_MARGIN_DEFAULT)
        except (TypeError, ValueError):
            safe_subtitle_margin = 60
        normalized_title_engine = "pillow"
        if overlay_aspect == "portrait":
            target_width = VIDEO_TARGET_WIDTH
            target_height = VIDEO_TARGET_HEIGHT
        else:
            target_width = PODCAST_LANDSCAPE_WIDTH
            target_height = PODCAST_LANDSCAPE_HEIGHT
        render_timing.record_output_resolution(target_width, target_height)
        title_txt = _sanitize_text_for_overlay(title or "", 140)
        title_overlay_path = None
        effective_subtitle_path = subtitle_path if show_subtitle else None
        effective_subtitle_overlay_path = (
            Path(subtitle_overlay_video_path)
            if show_subtitle and subtitle_overlay_video_path and Path(subtitle_overlay_video_path).exists()
            else None
        )
        effective_subtitle_overlay_specs = (
            _normalize_subtitle_overlay_specs(subtitle_overlay_specs)
            if show_subtitle
            else []
        )
        podcast_caption_temp_dir: Optional[Path] = None
        if effective_subtitle_overlay_specs:
            if effective_subtitle_overlay_path:
                effective_subtitle_overlay_specs = []
            else:
                (
                    effective_subtitle_overlay_path,
                    subtitle_overlay_origin,
                    podcast_caption_temp_dir,
                    caption_frame_count,
                ) = _build_compact_caption_overlay(
                    effective_subtitle_overlay_specs,
                    target_width=target_width,
                    target_height=target_height,
                    duration=duration,
                )
                effective_subtitle_overlay_specs = []
                current_app.logger.info(
                    "Compact podcast caption overlay frames=%s input_count=1 origin=%s",
                    caption_frame_count,
                    subtitle_overlay_origin,
                )
        final_label = "[base]"
        filter_parts = [
            f"[0:v]scale={target_width}:{target_height}:force_original_aspect_ratio=increase,"
            f"crop={target_width}:{target_height},setsar=1[base]"
        ]
        overlay_sources = [Path(p) for p in (podcast_overlay_video_sources or []) if p and Path(p).exists()][:2]
        if overlay_sources:
            if len(overlay_sources) == 1:
                ov_w = int(target_width * 0.62)
                ov_h = int(round(ov_w * 9 / 16))
                max_h = int(target_height * 0.62)
                if ov_h > max_h and max_h > 0:
                    ov_h = max_h
                    ov_w = int(round(ov_h * 16 / 9))
                ov_w += ov_w % 2
                ov_h += ov_h % 2
                filter_parts.append(
                    f"[2:v]scale={ov_w}:{ov_h}:force_original_aspect_ratio=decrease,"
                    f"pad={ov_w}:{ov_h}:(ow-iw)/2:(oh-ih)/2:color=black@0,setsar=1[pod_ov0]"
                )
                filter_parts.append(
                    f"{final_label}[pod_ov0]overlay=(W-w)/2:(H-h)/2:shortest=1[pod_ov_out]"
                )
                final_label = "[pod_ov_out]"
            else:
                ov_w = 520
                ov_h = 520
                gap = max(20, int((target_width - (ov_w * 2)) / 3))
                filter_parts.append(
                    f"[2:v]scale={ov_w}:{ov_h}:force_original_aspect_ratio=decrease,"
                    f"pad={ov_w}:{ov_h}:(ow-iw)/2:(oh-ih)/2:color=black@0,setsar=1[pod_ov0]"
                )
                filter_parts.append(
                    f"[3:v]scale={ov_w}:{ov_h}:force_original_aspect_ratio=decrease,"
                    f"pad={ov_w}:{ov_h}:(ow-iw)/2:(oh-ih)/2:color=black@0,setsar=1[pod_ov1]"
                )
                left_x = int((target_width - (ov_w * 2 + gap)) / 2)
                right_x = left_x + ov_w + gap
                filter_parts.append(
                    f"{final_label}[pod_ov0]overlay={left_x}:(H-h)/2:shortest=1[pod_ov_tmp]"
                )
                filter_parts.append(
                    f"[pod_ov_tmp][pod_ov1]overlay={right_x}:(H-h)/2:shortest=1[pod_ov_out]"
                )
                final_label = "[pod_ov_out]"
        next_video_input_index = 2 + len(overlay_sources)
        pending_podcast_title_overlay: Optional[tuple[int, int]] = None
        if show_title and title_txt:
            test_font_file = _title_font_path_for_text(title_txt, font_path)
            if normalized_title_engine == "pillow":
                title_overlay_path, title_overlay_meta = _render_title_overlay(
                    title_txt,
                    font_path=test_font_file,
                    font_size=safe_title_font_size,
                    target_width=target_width,
                    target_height=target_height,
                    base_y=safe_title_margin,
                    line_spacing=safe_title_line_spacing,
                    title_text_color=title_text_color,
                    subtitle_preset=subtitle_preset,
                    title_bg_color=title_bg_color,
                    title_bg_alpha=title_bg_alpha,
                    uppercase=bool(title_uppercase),
                    title_language=title_language,
                    title_outline_color=title_outline_color,
                    title_outline_width=title_outline_width,
                    video_top_limit=None,
                    crop_to_bounds=True,
                )
                current_app.logger.info(
                    "Pillow title overlay (podcast fast-path) text_width=%s margin=%s font_size=%s lines=%s draw_y=%s",
                    title_overlay_meta["max_text_width"],
                    title_overlay_meta["side_margin"],
                    title_overlay_meta["font_size"],
                    title_overlay_meta["line_count"],
                    title_overlay_meta["draw_y"],
                )
                title_input_index = next_video_input_index
                filter_parts.append(f"[{title_input_index}:v]format=yuva420p[pod_title_src]")
                pending_podcast_title_overlay = (
                    int(title_overlay_meta["origin_x"]),
                    int(title_overlay_meta["origin_y"]),
                )
                next_video_input_index += 1
        if effective_subtitle_path:
            style = _subtitle_force_style(
                target_width=target_width,
                target_height=target_height,
                subtitle_font_size=safe_subtitle_font_size,
                subtitle_margin=safe_subtitle_margin,
                subtitle_font=subtitle_font,
                subtitle_text_color=subtitle_text_color,
                subtitle_text_alpha=subtitle_text_alpha,
                subtitle_bg_color=subtitle_bg_color,
                subtitle_bg_alpha=subtitle_bg_alpha,
                subtitle_style=subtitle_style,
            )
            filter_parts.append(
                f"{final_label}subtitles='{_escape_ass_path(effective_subtitle_path)}':fontsdir='{_escape_ass_path(SUBTITLE_FONTS_DIR)}':force_style='{style}'[subout]"
            )
            final_label = "[subout]"
        if effective_subtitle_overlay_specs:
            final_label, next_video_input_index = _append_timed_subtitle_overlay_filters(
                filter_parts,
                final_label,
                start_input_index=next_video_input_index,
                overlay_specs=effective_subtitle_overlay_specs,
                label_prefix="pod_caption",
            )
        elif effective_subtitle_overlay_path:
            filter_parts.append(f"[{next_video_input_index}:v]format=yuva420p[pod_caption_src]")
            filter_parts.append(
                f"{final_label}[pod_caption_src]overlay={subtitle_overlay_origin[0]}:{subtitle_overlay_origin[1]}:format=yuv420:shortest=0:eof_action=pass[pod_caption_out]"
            )
            final_label = "[pod_caption_out]"
            next_video_input_index += 1
        if pending_podcast_title_overlay:
            title_x, title_y = pending_podcast_title_overlay
            filter_parts.append(
                f"{final_label}[pod_title_src]overlay={title_x}:{title_y}:"
                "format=yuv420:shortest=1[pod_title_out]"
            )
            final_label = "[pod_title_out]"
        if video_date_text:
            date_txt = _sanitize_text_for_overlay(video_date_text, 160)
            if date_txt:
                date_font_file = font_path or "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
                date_textfile = _write_debug_textfile(date_txt)
                try:
                    date_top = int(video_date_top if video_date_top is not None else DEFAULT_VIDEO_DATE_TOP)
                except (TypeError, ValueError):
                    date_top = DEFAULT_VIDEO_DATE_TOP
                date_top = clamp_design_position(
                    "video_date_top",
                    date_top,
                    target_height=target_height,
                    element_height=DESIGN_POSITION_LIMITS["video_date_top"]["fallback_element_height"],
                )
                filter_parts.append(
                    f"{final_label}drawtext="
                    f"fontfile='{_escape_ass_path(Path(date_font_file))}':"
                    f"textfile='{_escape_ass_path(date_textfile)}':"
                    "x=(w-text_w)/2:"
                    f"y={date_top}:"
                    "fontsize=24:"
                    "fontcolor=white:"
                    "box=1:"
                    "boxcolor=black@0.6:"
                    "boxborderw=18:"
                    "[ov_date]"
                )
                final_label = "[ov_date]"
        overlay_asset_path = subscribe_overlay_path if subscribe_overlay_path and Path(subscribe_overlay_path).exists() else None
        overlay_enabled = subscribe_overlay_enabled and bool(overlay_asset_path)
        if overlay_enabled:
            subscribe_input_index = next_video_input_index
            filter_parts.append(f"[{subscribe_input_index}:v]scale=iw*{SUBSCRIBE_OVERLAY_SCALE}:ih*{SUBSCRIBE_OVERLAY_SCALE},format=rgba[ov_sub_src]")
            filter_parts.append(
                f"{final_label}[ov_sub_src]overlay=(W-w)/2:H-h-{SUBSCRIBE_OVERLAY_BOTTOM_OFFSET}:shortest=1[ov_sub]"
            )
            final_label = "[ov_sub]"
        filter_complex = ";".join(filter_parts)
        cmd = [
            resolved_ffmpeg,
            "-y",
            "-loop",
            "1",
            "-i",
            str(podcast_background_image_source),
            "-stream_loop",
            "-1",
            "-i",
            str(audio_override_source),
        ]
        for source in overlay_sources:
            cmd.extend(["-stream_loop", "-1", "-i", str(source)])
        if title_overlay_path:
            cmd.extend(["-loop", "1", "-i", str(title_overlay_path)])
        if effective_subtitle_overlay_specs:
            for spec in effective_subtitle_overlay_specs:
                cmd.extend(["-loop", "1", "-i", str(spec["path"])])
        elif effective_subtitle_overlay_path:
            cmd.extend(["-stream_loop", "-1", "-i", str(effective_subtitle_overlay_path)])
        if overlay_enabled:
            cmd.extend(["-stream_loop", "-1", "-i", str(overlay_asset_path)])
        cmd.extend(
            [
                "-t",
                f"{max(1.0, float(duration)):.3f}",
                "-filter_complex",
                filter_complex,
                "-map",
                final_label,
                "-map",
                "1:a",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "23",
                "-c:a",
                "aac",
                "-shortest",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
        )
        base_ffmpeg_timeout = int(FFMPEG_RENDER_TIMEOUT)
        fast_path_timeout = scale_media_timeout(
            base_ffmpeg_timeout,
            duration_seconds=duration,
            multiplier=2.0,
            extra_seconds=120,
        )
        current_app.logger.info(
            "Podcast fast-path ffmpeg command (timeout=%ss): %s",
            fast_path_timeout,
            " ".join(cmd),
        )
        try:
            run_media_subprocess(
                cmd,
                operation="podcast_fast_path_render",
                context=f"output={out_path.name}",
                output_paths=[out_path],
                check=True,
                timeout=fast_path_timeout,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as err:
            current_app.logger.error("Podcast fast-path failed stdout=%s stderr=%s", err.stdout, err.stderr)
            raise RuntimeError(
                f"FFmpeg podcast fast-path failed: {err.stderr.strip() or err.stdout.strip()}"
            ) from err
        finally:
            if title_overlay_path and Path(title_overlay_path).exists():
                try:
                    Path(title_overlay_path).unlink()
                except Exception:
                    pass
            if podcast_caption_temp_dir:
                shutil.rmtree(podcast_caption_temp_dir, ignore_errors=True)
        return


    # Step 1: trim source with pts reset
    trimmed = out_path.parent / f"{out_path.stem}_trimmed_{secrets.token_hex(4)}.mp4"
    merged_override = None
    merged_audio_override = None
    direct_audio_source: Optional[Path] = None
    direct_audio_ss = 0.0
    direct_audio_duration = 0.0
    has_audio = _has_audio_stream(src_path)
    has_video = _has_video_stream(src_path)
    clip_video_source: Optional[Path] = None
    direct_visual_override = (
        Path(video_override_source)
        if video_override_source
        and Path(video_override_source).exists()
        and _has_video_stream(Path(video_override_source))
        and has_video
        and not audio_override_source
        and not podcast_mode
        else None
    )
    direct_source_timeline = bool(
        has_video
        and (not video_override_source or direct_visual_override)
        and not audio_override_source
        and not podcast_mode
    )
    direct_source_ranges = direct_keep_ranges or [
        {"start": max(0.0, float(start)), "end": max(float(start), float(end))}
    ]
    direct_source_seek = min(float(item["start"]) for item in direct_source_ranges)
    direct_source_input_duration = max(
        0.001,
        max(float(item["end"]) for item in direct_source_ranges) - direct_source_seek,
    )

    if direct_source_timeline:
        clip_video_source = src_path
        current_app.logger.info(
            "Direct single-pass source timeline enabled source=%s ranges=%s seek=%.3f duration=%.3f",
            src_path.name,
            len(direct_source_ranges),
            direct_source_seek,
            duration,
        )

    # Audio-only fast path:
    # If source is audio-only and we already have a visual override video, skip
    # intermediate trim/merge mp4 generation and compose directly in one pass.
    if (not has_video) and has_audio and video_override_source and Path(video_override_source).exists() and _has_video_stream(Path(video_override_source)):
        clip_video_source = Path(video_override_source)
        direct_audio_source = src_path
        direct_audio_ss = max(0.0, float(start))
        direct_audio_duration = max(1.0, float(duration))
        current_app.logger.info(
            "Audio-only fast compose enabled: visual=%s audio=%s start=%.3f duration=%.3f",
            clip_video_source,
            src_path,
            direct_audio_ss,
            direct_audio_duration,
        )

    if clip_video_source is None and has_video:
        trim_filter_parts = ["[0:v]setpts=PTS-STARTPTS[v]"]
        if has_audio:
            trim_filter_parts.append("[0:a]asetpts=PTS-STARTPTS,aresample=async=1:first_pts=0[a]")
        trim_filter = ";".join(trim_filter_parts)
        trim_cmd = [
            resolved_ffmpeg,
            "-y",
            "-stats_period",
            "1",
            "-ss",
            str(start),
            "-i",
            str(src_path),
            "-t",
            str(duration),
            "-avoid_negative_ts",
            "make_zero",
            "-fflags",
            "+genpts",
            "-reset_timestamps",
            "1",
            "-filter_complex",
            trim_filter,
            "-map",
            "[v]",
        ]
        if has_audio:
            trim_cmd.extend(["-map", "[a]"])
    elif clip_video_source is None:
        # Audio-only sources (mp3/m4a/...) need a synthetic video stream.
        # Build a timed clip from background image + trimmed audio.
        trim_cmd = [
            resolved_ffmpeg,
            "-y",
            "-stats_period",
            "1",
            "-loop",
            "1",
            "-i",
            str(bg_path),
            "-ss",
            str(start),
            "-t",
            str(duration),
        ]
        if has_audio:
            trim_cmd.extend(["-i", str(src_path)])
            audio_filter = "[1:a]asetpts=PTS-STARTPTS,aresample=async=1:first_pts=0[a]"
        else:
            trim_cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
            audio_filter = "[1:a]asetpts=PTS-STARTPTS[a]"
        trim_cmd.extend(
            [
                "-filter_complex",
                "[0:v]scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,setsar=1,setpts=PTS-STARTPTS[v];"
                + audio_filter,
                "-map",
                "[v]",
                "-map",
                "[a]",
                "-shortest",
            ]
        )
    if clip_video_source is None:
        trim_cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "23",
            ]
        )
        if has_audio:
            trim_cmd.extend(["-c:a", "aac"])
        trim_cmd.extend(
            [
                str(trimmed),
            ]
        )
        current_app.logger.debug("Trim ffmpeg command: %s", " ".join(trim_cmd))
        try:
            trim_load_start = os.getloadavg() if hasattr(os, "getloadavg") else None
            trim_started = time.monotonic()
            trim_result = run_media_subprocess(
                trim_cmd,
                operation="trim_clip",
                context=f"src={src_path.name} output={trimmed.name}",
                output_paths=[trimmed],
                check=True,
                timeout=scale_media_timeout(
                    FFMPEG_RENDER_TIMEOUT,
                    duration_seconds=duration,
                    multiplier=2.0,
                    extra_seconds=120,
                ),
                capture_output=True,
                text=True,
            )
            trim_elapsed_ms = int((time.monotonic() - trim_started) * 1000)
            trim_load_end = os.getloadavg() if hasattr(os, "getloadavg") else None
            current_app.logger.info(
                "Trim pass completed output=%s duration=%.3f elapsed_ms=%s ffmpeg_speed=%s load_start=%s load_end=%s",
                trimmed.name,
                duration,
                trim_elapsed_ms,
                _ffmpeg_final_speed(trim_result.stderr),
                _format_loadavg(trim_load_start),
                _format_loadavg(trim_load_end),
            )
            current_app.logger.debug("Trim stdout: %s", trim_result.stdout)
            current_app.logger.debug("Trim stderr: %s", trim_result.stderr)
            _log_video_dimensions("trimmed clip", trimmed)
        except subprocess.CalledProcessError as err:
            current_app.logger.error(
                "Trim failed stdout=%s stderr=%s",
                err.stdout,
                err.stderr,
            )
            if trimmed.exists():
                try:
                    trimmed.unlink()
                except Exception:
                    pass
            raise RuntimeError(
                f"FFmpeg trim failed: {err.stderr.strip() or err.stdout.strip()}"
            ) from err
        current_app.logger.info("Trimmed clip written: %s (exists=%s)", trimmed, trimmed.exists())

        clip_video_source = trimmed
    if clip_video_source is not None and video_override_source and clip_video_source == trimmed:
        merged_override = trimmed.parent / f"{video_override_source.stem}_with_audio_{secrets.token_hex(6)}.mp4"
        target_duration = max(1.0, float(duration))
        override_has_audio = _has_audio_stream(video_override_source)
        trimmed_has_audio = _has_audio_stream(trimmed)
        merge_cmd = [
            resolved_ffmpeg,
            "-y",
            "-stream_loop",
            "-1",
            "-i",
            str(video_override_source),
            "-i",
            str(trimmed),
            "-t",
            f"{target_duration:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-movflags",
            "+faststart",
        ]
        if trimmed_has_audio and override_has_audio:
            if music_only:
                merge_cmd.extend(
                    [
                        "-map",
                        "0:v",
                        "-map",
                        "0:a",
                        "-c:a",
                        "aac",
                    ]
                )
                current_app.logger.info(
                    "Using music-only audio from override source (speech muted)"
                )
            else:
                merge_cmd.extend(
                    [
                        "-filter_complex",
                        "[1:a]aresample=async=1:first_pts=0[a_main];"
                        "[0:a]aresample=async=1:first_pts=0[a_bg];"
                        "[a_main][a_bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a_mix]",
                        "-map",
                        "0:v",
                        "-map",
                        "[a_mix]",
                        "-c:a",
                        "aac",
                    ]
                )
                current_app.logger.info(
                    "Merging override audio with source audio (job visual + original clip)"
                )
        elif trimmed_has_audio:
            merge_cmd.extend(
                [
                    "-map",
                    "0:v",
                    "-map",
                    "1:a",
                    "-c:a",
                    "aac",
                ]
            )
        elif override_has_audio:
            merge_cmd.extend(
                [
                    "-map",
                    "0:v",
                    "-map",
                    "0:a",
                    "-c:a",
                    "aac",
                ]
            )
        else:
            merge_cmd.extend(
                [
                    "-map",
                    "0:v",
                ]
            )
        merge_cmd.append(str(merged_override))
        current_app.logger.debug("Merge visual override command: %s", " ".join(merge_cmd))
        try:
            merge_result = run_media_subprocess(
                merge_cmd,
                operation="merge_visual_override",
                context=f"output={merged_override.name}",
                output_paths=[merged_override],
                check=True,
                timeout=scale_media_timeout(
                    FFMPEG_RENDER_TIMEOUT,
                    duration_seconds=target_duration,
                    multiplier=2.0,
                    extra_seconds=120,
                ),
                capture_output=True,
                text=True,
            )
            current_app.logger.debug("Merge stdout: %s", merge_result.stdout)
            current_app.logger.debug("Merge stderr: %s", merge_result.stderr)
        except subprocess.CalledProcessError as err:
            current_app.logger.error(
                "Merge static visual failed stdout=%s stderr=%s",
                err.stdout,
                err.stderr,
            )
            if merged_override and merged_override.exists():
                try:
                    merged_override.unlink()
                except Exception:
                    pass
            raise RuntimeError(
                f"FFmpeg merge failed: {err.stderr.strip() or err.stdout.strip()}"
            ) from err
        if not merged_override.exists():
            raise FileNotFoundError(f"Merged static file was not created: {merged_override}")
        clip_video_source = merged_override
        _log_video_dimensions("static override source", merged_override)

    if clip_video_source is None:
        raise RuntimeError("Clip video source could not be prepared.")

    if audio_override_source and audio_override_source.exists() and direct_audio_source is None:
        if _has_audio_stream(audio_override_source):
            merged_audio_override = trimmed.parent / f"{out_path.stem}_audio_override_{secrets.token_hex(6)}.mp4"
            audio_merge_cmd = [
                resolved_ffmpeg,
                "-y",
                "-i",
                str(clip_video_source),
                "-stream_loop",
                "-1",
                "-i",
                str(audio_override_source),
                "-t",
                f"{max(1.0, float(duration)):.3f}",
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "23",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(merged_audio_override),
            ]
            current_app.logger.info(
                "Applying audio override source to composed clip video source: %s",
                audio_override_source,
            )
            try:
                run_media_subprocess(
                    audio_merge_cmd,
                    operation="merge_audio_override",
                    context=f"output={merged_audio_override.name}",
                    output_paths=[merged_audio_override],
                    check=True,
                    timeout=scale_media_timeout(
                        FFMPEG_RENDER_TIMEOUT,
                        duration_seconds=duration,
                        multiplier=2.0,
                        extra_seconds=120,
                    ),
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as err:
                current_app.logger.error(
                    "Audio override merge failed stdout=%s stderr=%s",
                    err.stdout,
                    err.stderr,
                )
                if merged_audio_override and merged_audio_override.exists():
                    try:
                        merged_audio_override.unlink()
                    except Exception:
                        pass
                raise RuntimeError(
                    f"FFmpeg audio override merge failed: {err.stderr.strip() or err.stdout.strip()}"
                ) from err
            if merged_audio_override.exists():
                clip_video_source = merged_audio_override

    layout_video_source = direct_visual_override or clip_video_source
    source_fps = _probe_video_frame_rate(layout_video_source) or 30.0
    output_fps = max(1.0, min(float(source_fps), 60.0))
    _log_video_dimensions("clip_scaled source", layout_video_source)
    try:
        layout_source_width, layout_source_height = _probe_video_dimensions(layout_video_source)
    except Exception:
        layout_source_width, layout_source_height = None, None
    overlay_aspect = (crop_aspect or "landscape").lower()
    original_layout_mode = overlay_aspect == "original" and not podcast_mode
    # Shorts layout behavior:
    # - non-podcast: always render on 9:16 canvas and place overlay inside it.
    # - podcast: allow true horizontal canvas when landscape is selected.
    if original_layout_mode:
        source_width, source_height = layout_source_width, layout_source_height
        target_width, target_height = _original_layout_target_dimensions(source_width, source_height)
        current_app.logger.info(
            "Original layout target source=%sx%s output=%sx%s",
            source_width,
            source_height,
            target_width,
            target_height,
        )
    elif podcast_mode and overlay_aspect != "portrait":
        target_width = PODCAST_LANDSCAPE_WIDTH
        target_height = PODCAST_LANDSCAPE_HEIGHT
    else:
        try:
            target_width = max(2, int(render_target_width or VIDEO_TARGET_WIDTH))
            target_height = max(2, int(render_target_height or VIDEO_TARGET_HEIGHT))
        except (TypeError, ValueError):
            target_width = VIDEO_TARGET_WIDTH
            target_height = VIDEO_TARGET_HEIGHT
    render_timing.record_output_resolution(target_width, target_height)
    overlay_width = min(VIDEO_OVERLAY_WIDTH, target_width)
    if original_layout_mode:
        overlay_width = target_width
        overlay_height = target_height
    elif overlay_aspect == "portrait":
        overlay_width = target_width
        overlay_height = target_height
    else:
        overlay_height = int(round(overlay_width * 9 / 16))
        overlay_height += overlay_height % 2
    if podcast_mode:
        # In podcast mode, selected visual should fill the full 16:9 canvas instead of sitting on the shorts background.
        overlay_width = target_width
        overlay_height = target_height
    overlay_top_offset = VIDEO_OVERLAY_TOP_OFFSET if video_overlay_offset is None else video_overlay_offset
    try:
        overlay_top_offset = int(overlay_top_offset)
    except Exception:
        overlay_top_offset = VIDEO_OVERLAY_TOP_OFFSET
    render_scale = max(0.01, float(target_width) / float(DESIGN_GEOMETRY["width"]))
    overlay_top_offset = max(0, min(int(round(1200 * render_scale)), overlay_top_offset))
    overlay_asset_path = subscribe_overlay_path if subscribe_overlay_path and Path(subscribe_overlay_path).exists() else None
    bottom_overlay_top = _face_aware_bottom_overlay_top(
        overlay_shapes=overlay_shapes,
        subscribe_overlay_enabled=subscribe_overlay_enabled,
        subscribe_overlay_path=overlay_asset_path,
        target_width=target_width,
        target_height=target_height,
    )

    # Step 2: overlay trimmed onto background
    title_txt = _sanitize_text_for_overlay(title or "", 140)
    effective_subtitle_path = subtitle_path if show_subtitle else None
    effective_subtitle_overlay_path = (
        Path(subtitle_overlay_video_path)
        if show_subtitle and subtitle_overlay_video_path and Path(subtitle_overlay_video_path).exists()
        else None
    )
    effective_subtitle_overlay_specs = (
        _normalize_subtitle_overlay_specs(subtitle_overlay_specs)
        if show_subtitle
        else []
    )
    caption_overlay_temp_dirs: list[Path] = []
    caption_overlay_position_baked = False
    effective_subtitle_overlay_events = (
        _normalize_subtitle_overlay_events(subtitle_overlay_events)
        if show_subtitle
        else []
    )
    try:
        safe_title_line_spacing_main = int(title_line_spacing if title_line_spacing is not None else -4)
    except (TypeError, ValueError):
        safe_title_line_spacing_main = -4

    # Normalize crop ratios (x/y default to 0, width/height defaults to 1)
    crop_settings = crop_settings or {}
    def _normalize(value: Any, default: float) -> float:
        try:
            val = float(value)
        except Exception:
            val = default
        return max(0.0, min(1.0, val))

    def _normalize_crop_box(prefix: str) -> tuple[float, float, float, float]:
        box_x = _normalize(crop_settings.get(f"{prefix}x_ratio"), 0.0)
        box_y = _normalize(crop_settings.get(f"{prefix}y_ratio"), 0.0)
        box_w = max(0.01, min(1.0 - box_x, _normalize(crop_settings.get(f"{prefix}w_ratio"), 1.0)))
        box_h = max(0.01, min(1.0 - box_y, _normalize(crop_settings.get(f"{prefix}h_ratio"), 1.0)))
        return box_x, box_y, box_w, box_h

    crop_x = _normalize(crop_settings.get("crop_x_ratio"), 0.0)
    crop_y = _normalize(crop_settings.get("crop_y_ratio"), 0.0)
    crop_w = max(0.01, min(1.0 - crop_x, _normalize(crop_settings.get("crop_w_ratio"), 1.0)))
    crop_h = max(0.01, min(1.0 - crop_y, _normalize(crop_settings.get("crop_h_ratio"), 1.0)))
    split_enabled = bool(crop_settings.get("split_enabled"))
    crop_locked = bool(crop_settings.get("crop_locked"))
    user_reframed = bool(crop_settings.get("user_reframed"))
    has_crop2 = all(
        crop_settings.get(key) is not None
        for key in ("crop2_x_ratio", "crop2_y_ratio", "crop2_w_ratio", "crop2_h_ratio")
    )
    raw_layout_segments = crop_settings.get("layout_segments")

    def _fmt(v: float) -> str:
        return f"{v:.6f}"

    def _is_default_crop() -> bool:
        eps = 1e-6
        return (
            abs(crop_x) < eps
            and abs(crop_y) < eps
            and abs(crop_w - 1.0) < eps
            and abs(crop_h - 1.0) < eps
        )

    is_default_crop = _is_default_crop()
    split_stack_enabled = bool(
        split_enabled
        and overlay_aspect == "portrait"
        and has_crop2
        and not podcast_mode
        and not original_layout_mode
    )
    layout_segments: List[Dict[str, Any]] = []
    if isinstance(raw_layout_segments, list) and not original_layout_mode and not split_stack_enabled and not podcast_mode and not video_override_source:
        for segment in raw_layout_segments:
            if not isinstance(segment, dict):
                continue
            try:
                seg_start = max(0.0, float(segment.get("start") or 0.0))
                seg_end = min(float(duration), max(seg_start, float(segment.get("end") or 0.0)))
            except Exception:
                continue
            mode = str(segment.get("mode") or "").strip().lower()
            if mode not in {"fill", "fit", "split"} or seg_end - seg_start <= 1e-3:
                continue
            normalized_segment = {"start": seg_start, "end": seg_end, "mode": mode, "auto_layout": True}
            if mode == "fill":
                try:
                    normalized_segment["zoom"] = max(1.0, min(float(FACE_AWARE_FILL_ZOOM_MAX), float(segment.get("zoom") or 1.0)))
                except Exception:
                    normalized_segment["zoom"] = 1.0
            elif mode == "split":
                normalized_segment["zoom"] = 1.0
                split_crops = segment.get("split_crops") if isinstance(segment.get("split_crops"), dict) else {}
                clean_crops: Dict[str, Dict[str, float]] = {}
                for key in ("top", "bottom"):
                    rect = split_crops.get(key) if isinstance(split_crops, dict) else None
                    if not isinstance(rect, dict):
                        continue
                    try:
                        rect_x = max(0.0, min(1.0, float(rect.get("x") or 0.0)))
                        rect_y = max(0.0, min(1.0, float(rect.get("y") or 0.0)))
                        rect_w = max(0.01, min(1.0 - rect_x, float(rect.get("w") or 1.0)))
                        rect_h = max(0.01, min(1.0 - rect_y, float(rect.get("h") or 1.0)))
                    except Exception:
                        continue
                    clean_crops[key] = {"x": rect_x, "y": rect_y, "w": rect_w, "h": rect_h}
                if set(clean_crops) == {"top", "bottom"}:
                    normalized_segment["split_crops"] = clean_crops
                else:
                    normalized_segment["mode"] = "fit"
                    normalized_segment["zoom"] = 1.0
            else:
                normalized_segment["zoom"] = 1.0
            layout_segments.append(normalized_segment)
        layout_segments.sort(key=lambda item: item["start"])
        layout_segments = [
            segment for segment in layout_segments
            if segment["end"] - segment["start"] > 1e-3
        ]
        if len(layout_segments) > 1:
            layout_segments[0]["start"] = 0.0
            layout_segments[-1]["end"] = float(duration)
        elif len(layout_segments) == 1:
            layout_segments[0]["start"] = 0.0
            layout_segments[0]["end"] = float(duration)
    if low_memory_demo and not discovery_fill_fallback and len(layout_segments) > 1:
        original_count = len(layout_segments)
        layout_segments = _coalesce_discovery_layout_segments(layout_segments)
        if len(layout_segments) != original_count:
            current_app.logger.info(
                "Discovery demo layout coalesced segments_before=%s segments_after=%s",
                original_count,
                len(layout_segments),
            )
    if low_memory_demo and discovery_fill_fallback and layout_segments:
        current_app.logger.info(
            "Discovery demo OOM fallback layout collapsed segments=%s mode=fill retry_flag=true",
            len(layout_segments),
        )
        layout_segments = [
            {"start": 0.0, "end": float(duration), "mode": "fill", "zoom": 1.0, "auto_layout": True}
        ]
    elif direct_source_timeline and len(direct_source_ranges) > 1 and len(layout_segments) > 1:
        mapped_layout_segments = _map_layout_segments_to_source_ranges(
            layout_segments,
            direct_source_ranges,
        )
        if mapped_layout_segments:
            current_app.logger.info(
                "Mapped face-aware layout to isolated edited source inputs segments=%s mapped=%s ranges=%s",
                len(layout_segments),
                len(mapped_layout_segments),
                len(direct_source_ranges),
            )
            layout_segments = mapped_layout_segments
    if layout_segments:
        layout_segments = _frame_aligned_layout_segments(
            layout_segments,
            output_fps=output_fps,
            duration=duration,
        )
    if low_memory_demo:
        render_timing.set_metadata(
            layout_segment_count=len(layout_segments),
            discovery_retry_used=bool(discovery_fill_fallback),
        )
        current_app.logger.info(
            "Discovery demo render layout segments=%s retry_flag=%s",
            len(layout_segments),
            bool(discovery_fill_fallback),
        )
    face_aware_layout_active = len(layout_segments) >= 1
    manual_split_caption_placement = bool(split_stack_enabled)
    manual_fill_caption_placement = bool(
        not face_aware_layout_active
        and overlay_aspect == "portrait"
        and not split_stack_enabled
        and not podcast_mode
        and not original_layout_mode
        and not video_override_source
        and _is_face_aware_default_subtitle_margin(
            subtitle_margin,
            subtitle_margin_custom=subtitle_margin_custom,
        )
    )
    caption_layout_segments = layout_segments
    if manual_split_caption_placement:
        caption_layout_segments = [
            {"start": 0.0, "end": float(duration), "mode": "split", "auto_layout": False}
        ]
    elif manual_fill_caption_placement:
        caption_layout_segments = [
            {"start": 0.0, "end": float(duration), "mode": "fill", "auto_layout": False}
        ]
    manual_reframe = _has_manual_reframe(
        user_reframed=user_reframed,
        crop_x=crop_x,
        crop_y=crop_y,
        crop_w=crop_w,
        crop_h=crop_h,
    )
    fill_crop_x, fill_crop_y, fill_crop_w, fill_crop_h = _fill_crop_box_for_canvas(
        crop_x=crop_x,
        crop_y=crop_y,
        crop_w=crop_w,
        crop_h=crop_h,
        is_default_crop=is_default_crop,
        source_width=layout_source_width,
        source_height=layout_source_height,
        target_width=target_width,
        target_height=target_height,
    )
    isolated_face_segments = bool(
        face_aware_layout_active
        and len(layout_segments) > 1
        and not direct_visual_override
        and not direct_audio_source
        and not music_only
        and source_fps <= 60.01
    )
    face_aware_segment_caption_placement = bool(
        face_aware_layout_active or manual_fill_caption_placement or manual_split_caption_placement
    )
    if not face_aware_segment_caption_placement:
        if effective_subtitle_overlay_specs and not effective_subtitle_overlay_path:
            (
                effective_subtitle_overlay_path,
                subtitle_overlay_origin,
                compact_temp_dir,
                caption_frame_count,
            ) = _build_compact_caption_overlay(
                effective_subtitle_overlay_specs,
                target_width=target_width,
                target_height=target_height,
                duration=duration,
            )
            caption_overlay_temp_dirs.append(compact_temp_dir)
            current_app.logger.info(
                "Compact caption overlay frames=%s input_count=1 origin=%s",
                caption_frame_count,
                subtitle_overlay_origin,
            )
        # The final graph always receives one compact caption video, never the
        # individual raster frames.
        effective_subtitle_overlay_specs = []
    face_aware_fit_metrics = _face_aware_fit_position_metrics(
        target_width=target_width,
        target_height=target_height,
        subtitle_font_size=subtitle_font_size,
    )
    face_aware_fit_frame_height = max(
        2,
        int(round(face_aware_fit_metrics["frame_bottom"] - face_aware_fit_metrics["frame_top"])),
    )
    face_aware_fit_frame_height -= face_aware_fit_frame_height % 2
    face_aware_split_metrics = _face_aware_split_position_metrics(
        target_height=target_height,
        subtitle_font_size=subtitle_font_size,
    )
    if is_default_crop:
        scale_stage = (
            f"scale={overlay_width}:{overlay_height}:force_original_aspect_ratio=increase,"
            f"crop={overlay_width}:{overlay_height},"
        )
    else:
        scale_stage = f"scale={overlay_width}:{overlay_height},"
    face_aware_fill_scale_stage = (
        f"scale={target_width}:{target_height}:force_original_aspect_ratio=increase,"
        f"crop={target_width}:{target_height},"
    )
    face_aware_has_fit_segment = any(
        str(segment.get("mode") or "").strip().lower() == "fit"
        for segment in layout_segments
    )
    needs_background_stream = (not original_layout_mode) and (split_stack_enabled or (not face_aware_layout_active) or face_aware_has_fit_segment)
    clip_input_label = "[1:v]"
    direct_timeline_audio_label: Optional[str] = None
    filter_parts: list[str] = []
    if direct_source_timeline:
        timeline_source_has_audio = bool(
            has_audio and not (direct_visual_override and music_only)
        )
        relative_ranges = [
            {
                "start": max(0.0, float(item["start"]) - direct_source_seek),
                "end": max(0.0, float(item["end"]) - direct_source_seek),
                **{
                    key: item[key]
                    for key in ("audio_fade_in_seconds", "audio_fade_out_seconds", "role", "transition")
                    if key in item
                },
            }
            for item in direct_source_ranges
        ]
        isolated_hook_index = _out_of_order_leading_hook_index(relative_ranges)
        if isolated_hook_index is not None:
            # A later source moment copied to output position zero makes ffmpeg's
            # split+concat graph retain the earlier normal frames until the hook
            # branch is consumed. Decode that out-of-order hook independently so
            # the chronological normal branches remain streaming and bounded.
            isolated_hook_index = 0
        if len(relative_ranges) == 1:
            item = relative_ranges[0]
            if not direct_visual_override and not isolated_face_segments:
                filter_parts.append(
                    f"[1:v]trim=start={item['start']:.6f}:end={item['end']:.6f},"
                    "setpts=PTS-STARTPTS,settb=AVTB[clip_direct_v]"
                )
            if timeline_source_has_audio:
                filter_parts.append(
                    f"[1:a]atrim=start={item['start']:.6f}:end={item['end']:.6f},"
                    "asetpts=PTS-STARTPTS,aresample=async=1:first_pts=0[clip_source_a]"
                )
                direct_timeline_audio_label = "[clip_source_a]"
        else:
            shared_range_indexes = [
                index for index in range(len(relative_ranges))
                if index != isolated_hook_index
            ]
            if not direct_visual_override and not isolated_face_segments:
                if len(shared_range_indexes) > 1:
                    video_split_labels = "".join(
                        f"[clip_range_v_src_{index}]" for index in shared_range_indexes
                    )
                    filter_parts.append(f"[1:v]split={len(shared_range_indexes)}{video_split_labels}")
            if timeline_source_has_audio:
                if len(shared_range_indexes) > 1:
                    audio_split_labels = "".join(
                        f"[clip_range_a_src_{index}]" for index in shared_range_indexes
                    )
                    filter_parts.append(f"[1:a]asplit={len(shared_range_indexes)}{audio_split_labels}")
            video_concat_inputs: list[str] = []
            audio_concat_inputs: list[str] = []
            for index, item in enumerate(relative_ranges):
                isolated_hook = index == isolated_hook_index
                if not direct_visual_override and not isolated_face_segments:
                    video_source_label = (
                        "[isolated_hook_source:v]"
                        if isolated_hook
                        else (
                            f"[clip_range_v_src_{index}]"
                            if len(shared_range_indexes) > 1
                            else "[1:v]"
                        )
                    )
                    video_trim_start = 0.0 if isolated_hook else float(item["start"])
                    video_trim_end = (
                        max(0.001, float(item["end"]) - float(item["start"]))
                        if isolated_hook
                        else float(item["end"])
                    )
                    filter_parts.append(
                        f"{video_source_label}trim=start={video_trim_start:.6f}:end={video_trim_end:.6f},"
                        f"setpts=PTS-STARTPTS,settb=AVTB[clip_range_v_{index}]"
                    )
                    video_concat_inputs.append(f"[clip_range_v_{index}]")
                if timeline_source_has_audio:
                    range_duration = max(0.001, float(item["end"]) - float(item["start"]))
                    audio_source_label = (
                        "[isolated_hook_source:a]"
                        if isolated_hook
                        else (
                            f"[clip_range_a_src_{index}]"
                            if len(shared_range_indexes) > 1
                            else "[1:a]"
                        )
                    )
                    audio_trim_start = 0.0 if isolated_hook else float(item["start"])
                    audio_trim_end = range_duration if isolated_hook else float(item["end"])
                    join_fades = _audio_range_join_fades(
                        item,
                        index=index,
                        range_count=len(relative_ranges),
                        range_duration=range_duration,
                    )
                    filter_parts.append(
                        f"{audio_source_label}atrim=start={audio_trim_start:.6f}:end={audio_trim_end:.6f},"
                        f"asetpts=PTS-STARTPTS,aresample=async=0:first_pts=0{join_fades}[clip_range_a_{index}]"
                    )
                    audio_concat_inputs.append(f"[clip_range_a_{index}]")
            if not direct_visual_override and timeline_source_has_audio and not isolated_face_segments:
                concat_inputs = "".join(
                    video_label + audio_label
                    for video_label, audio_label in zip(video_concat_inputs, audio_concat_inputs)
                )
                filter_parts.append(
                    concat_inputs
                    + f"concat=n={len(relative_ranges)}:v=1:a=1[clip_direct_v][clip_source_a]"
                )
                direct_timeline_audio_label = "[clip_source_a]"
            elif not direct_visual_override and not isolated_face_segments:
                filter_parts.append(
                    "".join(video_concat_inputs)
                    + f"concat=n={len(relative_ranges)}:v=1:a=0[clip_direct_v]"
                )
            elif timeline_source_has_audio:
                filter_parts.append(
                    "".join(audio_concat_inputs)
                    + f"concat=n={len(relative_ranges)}:v=0:a=1[clip_source_a]"
                )
                direct_timeline_audio_label = "[clip_source_a]"
        if direct_visual_override:
            filter_parts.append(
                f"[2:v]trim=duration={duration:.6f},setpts=PTS-STARTPTS,settb=AVTB[clip_direct_v]"
            )
            override_has_audio = _has_audio_stream(direct_visual_override)
            if override_has_audio:
                filter_parts.append(
                    f"[2:a]atrim=duration={duration:.6f},asetpts=PTS-STARTPTS,"
                    "aresample=async=1:first_pts=0[clip_override_a]"
                )
                if music_only or not direct_timeline_audio_label:
                    direct_timeline_audio_label = "[clip_override_a]"
                else:
                    filter_parts.append(
                        f"{direct_timeline_audio_label}[clip_override_a]"
                        "amix=inputs=2:duration=first:dropout_transition=0:normalize=0[clip_base_a]"
                    )
                    direct_timeline_audio_label = "[clip_base_a]"
        clip_input_label = "[clip_direct_v]"
        hook_range = next((item for item in direct_source_ranges if item.get("role") == "hook"), None)
        hook_transition = str((hook_range or {}).get("transition") or "flash").strip().lower()
        if hook_range and len(direct_source_ranges) > 1 and hook_transition != "none":
            hook_cut = max(0.0, float(hook_range["end"]) - float(hook_range["start"]))
            flash_out_start = max(0.0, hook_cut - 0.1)
            flash_end = min(duration, hook_cut + 0.1)
            filter_parts.append(
                f"color=c=white:s=16x16:d={duration:.6f},format=rgba,"
                "geq=r='255':g='255':b='255':"
                f"a='255*if(between(T\\,{flash_out_start:.6f}\\,{hook_cut:.6f})\\,"
                f"(T-{flash_out_start:.6f})/0.1\\,if(between(T\\,{hook_cut:.6f}\\,{flash_end:.6f})\\,"
                f"({flash_end:.6f}-T)/0.1\\,0))'[clip_hook_flash_src]"
            )
            filter_parts.append(
                f"[clip_hook_flash_src]{clip_input_label}scale2ref=w=iw:h=ih"
                "[clip_hook_flash][clip_hook_flash_base]"
            )
            filter_parts.append(
                "[clip_hook_flash_base][clip_hook_flash]"
                "overlay=eof_action=pass:shortest=0[clip_hook_flash_v]"
            )
            clip_input_label = "[clip_hook_flash_v]"
    clip_source_fps = source_fps
    if clip_source_fps > 60.01:
        filter_parts.append(f"{clip_input_label}fps=60[clip_fps_limited]")
        clip_input_label = "[clip_fps_limited]"
        current_app.logger.info(
            "Clip frame rate limited source=%s source_fps=%.3f output_fps=60",
            layout_video_source.name,
            clip_source_fps,
        )
    if needs_background_stream and outreach_layout:
        outreach_source_label = (
            "[1:v]"
            if isolated_face_segments and direct_source_timeline and not direct_visual_override
            else clip_input_label
        )
        if isolated_face_segments:
            outreach_bg_label = outreach_source_label
        else:
            outreach_bg_label = "[outreach_bg_src]"
            filter_parts.append(
                f"{outreach_source_label}split=2[outreach_bg_src][outreach_clip_src]"
            )
            clip_input_label = "[outreach_clip_src]"
        filter_parts.append(
            f"{outreach_bg_label}scale={OUTREACH_BLUR_WIDTH}:{OUTREACH_BLUR_HEIGHT}:"
            "force_original_aspect_ratio=increase,"
            f"crop={OUTREACH_BLUR_WIDTH}:{OUTREACH_BLUR_HEIGHT},"
            f"gblur=sigma={OUTREACH_BLUR_SIGMA}:steps=2,"
            f"scale={target_width}:{target_height}:flags=bilinear,"
            f"drawbox=x=0:y=0:w=iw:h=ih:color=black@{OUTREACH_BACKGROUND_DARKEN_OPACITY}:t=fill,"
            "setsar=1[bg]"
        )
    elif needs_background_stream:
        filter_parts.append(f"[0:v]scale={target_width}:{target_height},setsar=1[bg]")
    if split_stack_enabled:
        crop2_x, crop2_y, crop2_w, crop2_h = _normalize_crop_box("crop2_")
        split_tile_width = target_width
        split_tile_height = max(2, int(target_height * DESIGN_GEOMETRY["split_ratio"]))
        split_tile_height -= split_tile_height % 2
        split_seam_y = int(target_height * DESIGN_GEOMETRY["split_ratio"])
        split_divider_thickness = max(1, int(round(DESIGN_GEOMETRY["split_divider"] * render_scale)))
        split_divider_outline_thickness = max(1, int(round(DESIGN_GEOMETRY["split_outline"] * render_scale)))
        filter_parts.extend(
            [
                f"{clip_input_label}split=2[split_top_src][split_bottom_src]",
                (
                    f"[split_top_src]crop=iw*{_fmt(crop_w)}:ih*{_fmt(crop_h)}:iw*{_fmt(crop_x)}:ih*{_fmt(crop_y)},"
                    f"scale={split_tile_width}:{split_tile_height},"
                    "setsar=1,"
                    "setpts=PTS-STARTPTS[top]"
                ),
                (
                    f"[split_bottom_src]crop=iw*{_fmt(crop2_w)}:ih*{_fmt(crop2_h)}:iw*{_fmt(crop2_x)}:ih*{_fmt(crop2_y)},"
                    f"scale={split_tile_width}:{split_tile_height},"
                    "setsar=1,"
                    "setpts=PTS-STARTPTS[bottom]"
                ),
                "[top][bottom]vstack=inputs=2[clip_stack]",
                (
                    f"[clip_stack]drawbox=x=0:y={split_seam_y}-{split_divider_thickness}/2:"
                    f"w={target_width}:h={split_divider_thickness}:color=white@1.0:t=fill[clip_stack_div_base]"
                ),
                (
                    f"[clip_stack_div_base]drawbox=x=0:y={split_seam_y}-{split_divider_thickness}/2-{split_divider_outline_thickness}:"
                    f"w={target_width}:h={split_divider_outline_thickness}:color=black@1.0:t=fill[clip_stack_div_top]"
                ),
                (
                    f"[clip_stack_div_top]drawbox=x=0:y={split_seam_y}+{split_divider_thickness}/2:"
                    f"w={target_width}:h={split_divider_outline_thickness}:color=black@1.0:t=fill[clip_stack_div]"
                ),
                "[bg][clip_stack_div]overlay=(W-w)/2:0:shortest=1[ov]",
            ]
        )
    else:
        face_track_points = []
        if (
            not manual_reframe
            and (face_aware_layout_active or not is_default_crop)
            and face_track_smooth_path
            and not podcast_mode
            and not video_override_source
        ):
            face_track_points = _load_face_track_points(
                face_track_smooth_path,
                clip_start=start,
                crop_w=fill_crop_w if face_aware_layout_active else crop_w,
                crop_h=fill_crop_h if face_aware_layout_active else crop_h,
            )
        elif manual_reframe and face_track_smooth_path and not split_stack_enabled:
            current_app.logger.info(
                "Face-track skipped: manual_reframe user_reframed=%s crop_locked=%s crop_x=%.6f crop_y=%.6f crop_w=%.6f crop_h=%.6f",
                user_reframed,
                crop_locked,
                crop_x,
                crop_y,
                crop_w,
                crop_h,
            )
        dynamic_crop_enabled = len(face_track_points) >= 2
        if original_layout_mode:
            original_zoom_rect = _normalize_original_zoom_rect(crop_settings.get("original_zoom_rect"))
            if original_zoom_rect:
                crop_expr = (
                    f"crop=iw*{_fmt(original_zoom_rect['w'])}:ih*{_fmt(original_zoom_rect['h'])}:"
                    f"iw*{_fmt(original_zoom_rect['x'])}:ih*{_fmt(original_zoom_rect['y'])},"
                )
                current_app.logger.info("Original layout zoom crop rect=%s", original_zoom_rect)
            else:
                crop_expr = ""
            filter_parts.append(
                f"{clip_input_label}{crop_expr}scale={target_width}:{target_height},setsar=1,setpts=PTS-STARTPTS[ov]"
            )
        elif face_aware_layout_active:
            for idx, segment in enumerate(layout_segments):
                if str(segment.get("mode") or "fill").strip().lower() != "fill":
                    continue
                metrics = _face_aware_fill_caption_metrics_for_segment(
                    segment,
                    face_track_points=face_track_points,
                    crop_h=fill_crop_h,
                    target_height=target_height,
                    subtitle_font_size=subtitle_font_size,
                    subtitle_margin=subtitle_margin,
                    subtitle_margin_custom=subtitle_margin_custom,
                    bottom_overlay_top=bottom_overlay_top,
                )
                segment["bottom_overlay_top"] = bottom_overlay_top
                segment["caption_style_suffix"] = f"Fill{idx}"
                segment["caption_margin_v"] = float(metrics["caption_margin_v"] or FACE_AWARE_FILL_FALLBACK_SUBTITLE_MARGIN)
                segment["caption_top"] = float(metrics["caption_top"] or 0.0)
                segment["caption_block_height"] = float(metrics["caption_block_height"] or _face_aware_caption_block_height(subtitle_font_size))
                segment["caption_face_bottom"] = metrics["median_face_bottom"]
                segment["subscribe_y"] = float(metrics["subscribe_y"] or 0.0)
            caption_block_height = _face_aware_caption_block_height(subtitle_font_size)
            for segment in layout_segments:
                segment["bottom_overlay_top"] = bottom_overlay_top
                caption_top = _face_aware_caption_top_for_block(
                    segment,
                    block_height=caption_block_height,
                    target_width=target_width,
                    target_height=target_height,
                    subtitle_margin=subtitle_margin,
                    subtitle_margin_custom=subtitle_margin_custom,
                    caption_anchor=caption_anchor,
                )
                segment["caption_top"] = float(caption_top)
                segment["caption_block_height"] = float(caption_block_height)
                segment["caption_margin_v"] = max(
                    0.0,
                    float(target_height) - float(caption_top) - float(caption_block_height),
                )
                segment["subscribe_y"] = float(
                    caption_top + caption_block_height + (DESIGN_GEOMETRY["fit_caption_gap"] * render_scale)
                )

        if manual_fill_caption_placement:
            segment = caption_layout_segments[0]
            segment["bottom_overlay_top"] = bottom_overlay_top
            metrics = _face_aware_fill_caption_metrics_for_segment(
                segment,
                face_track_points=face_track_points,
                crop_h=fill_crop_h,
                target_height=target_height,
                subtitle_font_size=subtitle_font_size,
                subtitle_margin=subtitle_margin,
                subtitle_margin_custom=subtitle_margin_custom,
                bottom_overlay_top=bottom_overlay_top,
            )
            segment["caption_style_suffix"] = "Fill0"
            segment["caption_top"] = float(metrics["caption_top"] or 0.0)
            segment["caption_block_height"] = float(metrics["caption_block_height"] or _face_aware_caption_block_height(subtitle_font_size))
            segment["caption_face_bottom"] = metrics["median_face_bottom"]
            segment["caption_margin_v"] = float(metrics["caption_margin_v"] or 0.0)
            segment["subscribe_y"] = float(metrics["subscribe_y"] or 0.0)
        if dynamic_crop_enabled:
            x_ratio_expr = _piecewise_linear_ratio_expr(face_track_points, "x") or _fmt(crop_x)
            y_ratio_expr = _piecewise_linear_ratio_expr(face_track_points, "y") or _fmt(crop_y)
            crop_x_expr = f"iw*({_ffmpeg_filter_expr(x_ratio_expr)})"
            crop_y_expr = f"ih*({_ffmpeg_filter_expr(y_ratio_expr)})"
            current_app.logger.info(
                "Dynamic face-track crop enabled path=%s points=%s crop_w=%.6f crop_h=%.6f x_expr=%s y_expr=%s",
                face_track_smooth_path,
                len(face_track_points),
                fill_crop_w if face_aware_layout_active else crop_w,
                fill_crop_h if face_aware_layout_active else crop_h,
                crop_x_expr,
                crop_y_expr,
            )
        else:
            crop_x_expr = f"iw*{_fmt(crop_x)}"
            crop_y_expr = f"ih*{_fmt(crop_y)}"
            if face_track_smooth_path and not split_stack_enabled:
                current_app.logger.info(
                    "Dynamic face-track crop fallback static path=%s points=%s default_crop=%s podcast=%s",
                    face_track_smooth_path,
                    len(face_track_points),
                    is_default_crop,
                    podcast_mode,
                )
        if (not original_layout_mode) and face_aware_layout_active:
            if len(layout_segments) > 1 and not isolated_face_segments:
                source_labels = "".join(f"[layout_src_{idx}]" for idx in range(len(layout_segments)))
                filter_parts.append(f"{clip_input_label}split={len(layout_segments)}{source_labels}")
            fit_indices = [idx for idx, segment in enumerate(layout_segments) if segment["mode"] == "fit"]
            fit_bg_labels = {}
            if fit_indices:
                if len(fit_indices) == 1:
                    fit_bg_labels[fit_indices[0]] = "[layout_bg_0]"
                    filter_parts.append("[bg]trim=duration=999999,setpts=PTS-STARTPTS,settb=AVTB[layout_bg_0]")
                else:
                    split_labels = "".join(f"[layout_bg_src_{idx}]" for idx in fit_indices)
                    filter_parts.append(f"[bg]split={len(fit_indices)}{split_labels}")
                    for idx in fit_indices:
                        fit_bg_labels[idx] = f"[layout_bg_{idx}]"
                        filter_parts.append(
                            f"[layout_bg_src_{idx}]trim=duration=999999,setpts=PTS-STARTPTS,settb=AVTB{fit_bg_labels[idx]}"
                        )
            segment_outputs: List[str] = []
            for idx, segment in enumerate(layout_segments):
                seg_start = float(segment["start"])
                seg_end = float(segment["end"])
                seg_duration = max(0.001, seg_end - seg_start)
                source_seg_start = float(segment.get("_source_start", seg_start))
                source_seg_end = float(segment.get("_source_end", seg_end))
                source_seg_duration = max(0.001, source_seg_end - source_seg_start)
                source_trim_duration = source_seg_duration + (0.100 if isolated_face_segments else 0.0)
                face_aware_segment_output_stage = _face_aware_segment_output_stage(
                    segment,
                    output_fps=output_fps,
                )
                seg_trim = f"[layout_trim_{idx}]"
                seg_out = f"[layout_out_{idx}]"
                layout_src = (
                    f"[face_segment_input_{idx}]" if isolated_face_segments
                    else f"[layout_src_{idx}]" if len(layout_segments) > 1 else clip_input_label
                )
                filter_parts.append(
                    f"{layout_src}trim=start={0.0 if isolated_face_segments else source_seg_start:.6f}:"
                    f"end={source_trim_duration if isolated_face_segments else source_seg_end:.6f},"
                    f"setpts=PTS-STARTPTS,settb=AVTB{seg_trim}"
                )
                if segment["mode"] == "fit":
                    fit_scaled = f"[layout_fit_{idx}]"
                    fit_bg = f"[layout_bg_trim_{idx}]"
                    filter_parts.append(
                        f"{seg_trim}scale={target_width}:-2,"
                        f"setsar=1,settb=AVTB{fit_scaled}"
                    )
                    fit_bg_duration = seg_duration + (0.100 if isolated_face_segments else 0.0)
                    filter_parts.append(
                        f"{fit_bg_labels[idx]}trim=duration={fit_bg_duration:.6f},"
                        f"setpts=PTS-STARTPTS,settb=AVTB{fit_bg}"
                    )
                    fit_overlay_y = (
                        f"{_fmt(face_aware_fit_metrics['frame_top'])}"
                        f"+({face_aware_fit_frame_height}-h)/2"
                    )
                    filter_parts.append(
                        f"{fit_bg}{fit_scaled}overlay=(W-w)/2:{fit_overlay_y}:shortest=1,"
                        f"{face_aware_segment_output_stage}{seg_out}"
                    )
                elif segment["mode"] == "split":
                    split_crops = segment.get("split_crops") if isinstance(segment.get("split_crops"), dict) else {}
                    top_rect = split_crops.get("top") if isinstance(split_crops, dict) else {}
                    bottom_rect = split_crops.get("bottom") if isinstance(split_crops, dict) else {}
                    split_tile_width = target_width
                    split_tile_height = max(2, int(target_height * DESIGN_GEOMETRY["split_ratio"]))
                    split_tile_height -= split_tile_height % 2
                    split_seam_y = int(target_height * DESIGN_GEOMETRY["split_ratio"])
                    split_divider_thickness = max(1, int(round(DESIGN_GEOMETRY["split_divider"] * render_scale)))
                    split_divider_outline_thickness = max(1, int(round(DESIGN_GEOMETRY["split_outline"] * render_scale)))
                    split_top_src = f"[layout_split_top_src_{idx}]"
                    split_bottom_src = f"[layout_split_bottom_src_{idx}]"
                    split_top = f"[layout_split_top_{idx}]"
                    split_bottom = f"[layout_split_bottom_{idx}]"
                    split_stack = f"[layout_split_stack_{idx}]"
                    split_div_base = f"[layout_split_div_base_{idx}]"
                    split_div_top = f"[layout_split_div_top_{idx}]"
                    filter_parts.append(f"{seg_trim}split=2{split_top_src}{split_bottom_src}")
                    filter_parts.append(
                        f"{split_top_src}crop=iw*{_fmt(float(top_rect.get('w') or 1.0))}:"
                        f"ih*{_fmt(float(top_rect.get('h') or 1.0))}:"
                        f"iw*{_fmt(float(top_rect.get('x') or 0.0))}:"
                        f"ih*{_fmt(float(top_rect.get('y') or 0.0))},"
                        f"scale={split_tile_width}:{split_tile_height},setsar=1,settb=AVTB{split_top}"
                    )
                    filter_parts.append(
                        f"{split_bottom_src}crop=iw*{_fmt(float(bottom_rect.get('w') or 1.0))}:"
                        f"ih*{_fmt(float(bottom_rect.get('h') or 1.0))}:"
                        f"iw*{_fmt(float(bottom_rect.get('x') or 0.0))}:"
                        f"ih*{_fmt(float(bottom_rect.get('y') or 0.0))},"
                        f"scale={split_tile_width}:{split_tile_height},setsar=1,settb=AVTB{split_bottom}"
                    )
                    filter_parts.append(f"{split_top}{split_bottom}vstack=inputs=2{split_stack}")
                    filter_parts.append(
                        f"{split_stack}drawbox=x=0:y={split_seam_y}-{split_divider_thickness}/2:"
                        f"w={target_width}:h={split_divider_thickness}:color=white@1.0:t=fill{split_div_base}"
                    )
                    filter_parts.append(
                        f"{split_div_base}drawbox=x=0:y={split_seam_y}-{split_divider_thickness}/2-{split_divider_outline_thickness}:"
                        f"w={target_width}:h={split_divider_outline_thickness}:color=black@1.0:t=fill{split_div_top}"
                    )
                    filter_parts.append(
                        f"{split_div_top}drawbox=x=0:y={split_seam_y}+{split_divider_thickness}/2:"
                        f"w={target_width}:h={split_divider_outline_thickness}:color=black@1.0:t=fill,"
                        f"{face_aware_segment_output_stage}{seg_out}"
                    )
                else:
                    try:
                        segment_zoom = max(1.0, min(float(FACE_AWARE_FILL_ZOOM_MAX), float(segment.get("zoom") or 1.0)))
                    except Exception:
                        segment_zoom = 1.0
                    if segment_zoom > 1.0001:
                        seg_crop_w = max(0.01, min(1.0, fill_crop_w / segment_zoom))
                        seg_crop_h = max(0.01, min(1.0, fill_crop_h / segment_zoom))
                        if dynamic_crop_enabled:
                            segment_track_points = _stabilize_face_track_crop(
                                face_track_points,
                                crop_w=seg_crop_w,
                                crop_h=seg_crop_h,
                            )
                            segment_time_expr = f"(t+{seg_start:.6f})"
                            seg_x_expr = _piecewise_linear_ratio_expr(
                                segment_track_points,
                                "x",
                                time_expr=segment_time_expr,
                            ) or _fmt(fill_crop_x + (fill_crop_w - seg_crop_w) / 2.0)
                            seg_crop_x_expr_raw = seg_x_expr
                            seg_y_expr = _piecewise_linear_ratio_expr(
                                segment_track_points,
                                "y",
                                time_expr=segment_time_expr,
                            ) or _fmt(fill_crop_y + (fill_crop_h - seg_crop_h) / 2.0)
                            seg_crop_y_expr_raw = seg_y_expr
                        else:
                            seg_crop_x_expr_raw = f"{_fmt(fill_crop_x + (fill_crop_w - seg_crop_w) / 2.0)}"
                            seg_crop_y_expr_raw = f"{_fmt(fill_crop_y + (fill_crop_h - seg_crop_h) / 2.0)}"
                        seg_crop_x_expr = f"iw*({_ffmpeg_filter_expr(seg_crop_x_expr_raw)})"
                        seg_crop_y_expr = f"ih*({_ffmpeg_filter_expr(seg_crop_y_expr_raw)})"
                        seg_crop_w_for_filter = seg_crop_w
                        seg_crop_h_for_filter = seg_crop_h
                    elif dynamic_crop_enabled:
                        segment_time_expr = f"(t+{seg_start:.6f})"
                        seg_x_expr = _piecewise_linear_ratio_expr(
                            face_track_points,
                            "x",
                            time_expr=segment_time_expr,
                        ) or _fmt(fill_crop_x)
                        seg_y_expr = _piecewise_linear_ratio_expr(
                            face_track_points,
                            "y",
                            time_expr=segment_time_expr,
                        ) or _fmt(fill_crop_y)
                        seg_crop_x_expr = f"iw*({_ffmpeg_filter_expr(seg_x_expr)})"
                        seg_crop_y_expr = f"ih*({_ffmpeg_filter_expr(seg_y_expr)})"
                        seg_crop_w_for_filter = fill_crop_w
                        seg_crop_h_for_filter = fill_crop_h
                    else:
                        seg_crop_x_expr = f"iw*{_fmt(fill_crop_x)}"
                        seg_crop_y_expr = f"ih*{_fmt(fill_crop_y)}"
                        seg_crop_w_for_filter = fill_crop_w
                        seg_crop_h_for_filter = fill_crop_h
                    filter_parts.append(
                        f"{seg_trim}crop=iw*{_fmt(seg_crop_w_for_filter)}:ih*{_fmt(seg_crop_h_for_filter)}:{seg_crop_x_expr}:{seg_crop_y_expr},"
                        f"{face_aware_fill_scale_stage}{face_aware_segment_output_stage}{seg_out}"
                    )
                segment_outputs.append(seg_out)
            if len(segment_outputs) == 1:
                filter_parts.append(f"{segment_outputs[0]}null[ov]")
            else:
                filter_parts.append(
                    "".join(segment_outputs) + f"concat=n={len(segment_outputs)}:v=1:a=0[ov]"
                )
            current_app.logger.info(
                "face_aware_layout compositor_segments=%s fill_caption_metrics=%s split_crops=%s duration=%.3f",
                [
                    (
                        round(float(seg["start"]), 3),
                        round(float(seg["end"]), 3),
                        seg["mode"],
                        round(float(seg.get("zoom") or 1.0), 3),
                    )
                    for seg in layout_segments
                ],
                [
                    {
                        "start": round(float(seg.get("start") or 0.0), 3),
                        "end": round(float(seg.get("end") or 0.0), 3),
                        "zoom": round(float(seg.get("zoom") or 1.0), 3),
                        "face_bottom": (
                            round(float(seg["caption_face_bottom"]), 2)
                            if seg.get("caption_face_bottom") is not None
                            else None
                        ),
                        "caption_top": round(float(seg.get("caption_top") or 0.0), 2),
                        "caption_margin_v": round(float(seg.get("caption_margin_v") or 0.0), 2),
                        "subscribe_y": round(float(seg.get("subscribe_y") or 0.0), 2),
                    }
                    for seg in layout_segments
                    if str(seg.get("mode") or "fill").strip().lower() == "fill"
                ],
                [
                    {
                        "start": round(float(seg.get("start") or 0.0), 3),
                        "end": round(float(seg.get("end") or 0.0), 3),
                        "face_count": 2,
                        "crops": seg.get("split_crops"),
                    }
                    for seg in layout_segments
                    if str(seg.get("mode") or "").strip().lower() == "split"
                ],
                duration,
            )
        elif not original_layout_mode:
            crop_filter = (
                f"{clip_input_label}crop=iw*{_fmt(crop_w)}:ih*{_fmt(crop_h)}:{crop_x_expr}:{crop_y_expr},"
                f"{scale_stage}"
                "setsar=1,"
                "setpts=PTS-STARTPTS[clip_scaled]"
            )
            current_app.logger.debug(
                "clip_scaled target dims=%dx%d default_crop=%s",
                overlay_width,
                overlay_height,
                is_default_crop,
            )
            overlay_y_expr = "0" if podcast_mode else _overlay_y_expr(
                overlay_top_offset,
                effective_subtitle_path,
                subtitle_margin,
                subtitle_font_size,
                render_scale,
            )
            filter_parts.extend(
                [
                    crop_filter,
                    f"[bg][clip_scaled]overlay=(W-w)/2:{overlay_y_expr}:shortest=1[ov]",
                ]
            )
    final_label = "[ov]"
    overlay_enabled = subscribe_overlay_enabled and bool(overlay_asset_path)
    base_filter_len = len(filter_parts)
    base_final_label = final_label
    title_overlay_path: Optional[Path] = None
    title_overlay_paths: List[Path] = []
    title_overlay_positions: Dict[Path, tuple[int, int]] = {}
    next_video_input_index = 3 if (direct_audio_source or direct_visual_override) else 2
    shape_overlay_specs = _render_overlay_shapes(
        overlay_shapes,
        target_width=target_width,
        target_height=target_height,
        owner_user_id=overlay_owner_user_id,
        brand_id=overlay_brand_id,
    )
    for shape_index, (_, shape_x, shape_y) in enumerate(shape_overlay_specs):
        shape_input_index = next_video_input_index
        next_video_input_index += 1
        shape_source_label = f"[shape_overlay_src_{shape_index}]"
        shape_output_label = f"[shape_overlay_out_{shape_index}]"
        filter_parts.append(f"[{shape_input_index}:v]format=yuva420p{shape_source_label}")
        filter_parts.append(
            f"{final_label}{shape_source_label}overlay={shape_x}:{shape_y}:format=yuv420:shortest=1{shape_output_label}"
        )
        final_label = shape_output_label
    pending_title_overlays: list[Dict[str, Any]] = []
    if show_title and title_txt:
        test_font_file = _title_font_path_for_text(title_txt, font_path)
        if normalized_title_engine == "pillow":
            try:
                requested_video_top = int(
                    video_overlay_offset
                    if video_overlay_offset is not None
                    else round(VIDEO_OVERLAY_TOP_OFFSET * render_scale)
                )
            except (TypeError, ValueError):
                requested_video_top = int(round(VIDEO_OVERLAY_TOP_OFFSET * render_scale))
            scaled_default_title_margin = int(round(DEFAULT_TITLE_MARGIN * render_scale))
            title_margin_custom = int(title_margin if title_margin is not None else scaled_default_title_margin) != scaled_default_title_margin
            video_top_limit = None
            if not title_margin_custom and str(crop_aspect or "landscape").strip().lower() != "portrait":
                video_top_limit = max(0, min(target_height, requested_video_top))
            title_overlay_path, title_overlay_meta = _render_title_overlay(
                title_txt,
                font_path=test_font_file,
                font_size=title_font_size,
                target_width=target_width,
                target_height=target_height,
                base_y=title_margin,
                line_spacing=safe_title_line_spacing_main,
                title_text_color=title_text_color,
                subtitle_preset=subtitle_preset,
                title_bg_color=title_bg_color,
                title_bg_alpha=title_bg_alpha,
                uppercase=bool(title_uppercase),
                title_language=title_language,
                title_outline_color=title_outline_color,
                title_outline_width=title_outline_width,
                video_top_limit=video_top_limit,
                crop_to_bounds=True,
            )
            title_overlay_positions[title_overlay_path] = (
                title_overlay_meta["origin_x"], title_overlay_meta["origin_y"],
            )
            current_app.logger.info(
                "Pillow title overlay text_width=%s margin=%s font_size=%s lines=%s draw_y=%s shadow=%s",
                title_overlay_meta["max_text_width"],
                title_overlay_meta["side_margin"],
                title_overlay_meta["font_size"],
                title_overlay_meta["line_count"],
                title_overlay_meta["draw_y"],
                title_overlay_meta["shadow"],
            )
            if face_aware_layout_active and not title_margin_custom:
                title_visible_until = (
                    normalized_title_display_seconds + 0.3
                    if normalized_title_display_seconds is not None else duration
                )
                fill_segment_indices = [
                    idx for idx, segment in enumerate(layout_segments)
                    if str(segment.get("mode") or "fill") != "fit"
                    and float(segment.get("start") or 0.0) < title_visible_until
                ]
                fit_segment_indices = [
                    idx for idx, segment in enumerate(layout_segments)
                    if str(segment.get("mode") or "fill") == "fit"
                    and float(segment.get("start") or 0.0) < title_visible_until
                ]
                fill_source_by_index: Dict[int, str] = {}
                fit_source_by_index: Dict[int, str] = {}
                if fill_segment_indices:
                    title_overlay_paths.append(title_overlay_path)
                    fill_title_input_index = next_video_input_index
                    next_video_input_index += 1
                    filter_parts.append(
                        _title_source_filter(f"[{fill_title_input_index}:v]", "[title_fill_src]")
                    )
                    if len(fill_segment_indices) > 1:
                        fill_split_labels = "".join(f"[title_fill_src_{idx}]" for idx in fill_segment_indices)
                        filter_parts.append(f"[title_fill_src]split={len(fill_segment_indices)}{fill_split_labels}")
                        fill_source_by_index = {idx: f"[title_fill_src_{idx}]" for idx in fill_segment_indices}
                    else:
                        fill_source_by_index[fill_segment_indices[0]] = "[title_fill_src]"
                if fit_segment_indices:
                    fit_title_overlay_path, fit_title_overlay_meta = _render_title_overlay(
                        title_txt,
                        font_path=test_font_file,
                        font_size=title_font_size,
                        target_width=target_width,
                        target_height=target_height,
                        base_y=int(round(face_aware_fit_metrics["title_bottom"])),
                        line_spacing=safe_title_line_spacing_main,
                        title_text_color=title_text_color,
                        subtitle_preset=subtitle_preset,
                        title_bg_color=title_bg_color,
                        title_bg_alpha=title_bg_alpha,
                        uppercase=bool(title_uppercase),
                        title_language=title_language,
                        title_outline_color=title_outline_color,
                        title_outline_width=title_outline_width,
                        video_top_limit=int(round(face_aware_fit_metrics["title_bottom"])),
                        crop_to_bounds=True,
                    )
                    title_overlay_paths.append(fit_title_overlay_path)
                    title_overlay_positions[fit_title_overlay_path] = (
                        fit_title_overlay_meta["origin_x"], fit_title_overlay_meta["origin_y"],
                    )
                    current_app.logger.info(
                        "Pillow title overlay fit text_width=%s margin=%s font_size=%s lines=%s draw_y=%s title_bottom=%.2f shadow=%s",
                        fit_title_overlay_meta["max_text_width"],
                        fit_title_overlay_meta["side_margin"],
                        fit_title_overlay_meta["font_size"],
                        fit_title_overlay_meta["line_count"],
                        fit_title_overlay_meta["draw_y"],
                        face_aware_fit_metrics["title_bottom"],
                        fit_title_overlay_meta["shadow"],
                    )
                    fit_title_input_index = next_video_input_index
                    next_video_input_index += 1
                    filter_parts.append(
                        _title_source_filter(f"[{fit_title_input_index}:v]", "[title_fit_src]")
                    )
                    if len(fit_segment_indices) > 1:
                        fit_split_labels = "".join(f"[title_fit_src_{idx}]" for idx in fit_segment_indices)
                        filter_parts.append(f"[title_fit_src]split={len(fit_segment_indices)}{fit_split_labels}")
                        fit_source_by_index = {idx: f"[title_fit_src_{idx}]" for idx in fit_segment_indices}
                    else:
                        fit_source_by_index[fit_segment_indices[0]] = "[title_fit_src]"
                for idx, segment in enumerate(layout_segments):
                    seg_start = float(segment.get("start") or 0.0)
                    seg_end = float(segment.get("end") or duration)
                    source_label = (
                        fit_source_by_index.get(idx)
                        if str(segment.get("mode") or "fill") == "fit"
                        else fill_source_by_index.get(idx)
                    )
                    if not source_label:
                        continue
                    enable_expr = f"between(t\\,{seg_start:.6f}\\,{seg_end:.6f})"
                    title_path = fit_title_overlay_path if str(segment.get("mode") or "fill") == "fit" else title_overlay_path
                    title_x, title_y = title_overlay_positions[title_path]
                    pending_title_overlays.append({
                        "source_label": source_label,
                        "x": title_x,
                        "y": title_y,
                        "enable": enable_expr,
                    })
            else:
                title_overlay_paths.append(title_overlay_path)
                title_input_index = next_video_input_index
                filter_parts.append(
                    _title_source_filter(f"[{title_input_index}:v]", "[title_src]")
                )
                title_x, title_y = title_overlay_positions[title_overlay_path]
                pending_title_overlays.append({
                    "source_label": "[title_src]",
                    "x": title_x,
                    "y": title_y,
                    "enable": None,
                })
                next_video_input_index += 1
    face_aware_subtitle_path: Optional[Path] = None
    anchored_subtitle_path: Optional[Path] = None
    if effective_subtitle_path:
        subtitle_path_for_filter = effective_subtitle_path
        subtitle_margin_for_filter = subtitle_margin
        if normalize_caption_anchor(caption_anchor) != "bottom":
            anchored_subtitle_path = _anchored_ass_from_srt(
                effective_subtitle_path,
                target_width=target_width,
                target_height=target_height,
                caption_position=subtitle_margin,
                caption_anchor=caption_anchor,
            )
            if anchored_subtitle_path:
                subtitle_path_for_filter = anchored_subtitle_path
        if face_aware_segment_caption_placement:
            try:
                face_aware_subtitle_path = _build_face_aware_subtitle_path(
                    effective_subtitle_path,
                    layout_segments=caption_layout_segments,
                    target_width=target_width,
                    target_height=target_height,
                    subtitle_font_size=subtitle_font_size,
                    fit_margin=int(round(face_aware_fit_metrics["caption_margin_v"])),
                    subtitle_font=subtitle_font,
                    subtitle_text_color=subtitle_text_color,
                    subtitle_text_alpha=subtitle_text_alpha,
                    subtitle_bg_color=subtitle_bg_color,
                    subtitle_bg_alpha=subtitle_bg_alpha,
                    subtitle_style=subtitle_style,
                    subtitle_margin=subtitle_margin,
                    subtitle_margin_custom=subtitle_margin_custom,
                    caption_anchor=caption_anchor,
                )
            except Exception as exc:
                current_app.logger.warning("Face-aware subtitle style split skipped: %s", exc)
                face_aware_subtitle_path = None
            if face_aware_subtitle_path:
                subtitle_path_for_filter = face_aware_subtitle_path
                subtitle_margin_for_filter = 0
        style = _subtitle_force_style(
            target_width=target_width,
            target_height=target_height,
            subtitle_font_size=subtitle_font_size,
            subtitle_margin=subtitle_margin_for_filter,
            caption_anchor=caption_anchor,
            subtitle_font=subtitle_font,
            subtitle_text_color=subtitle_text_color,
            subtitle_text_alpha=subtitle_text_alpha,
            subtitle_bg_color=subtitle_bg_color,
            subtitle_bg_alpha=subtitle_bg_alpha,
            subtitle_style=subtitle_style,
        )
        if face_aware_subtitle_path:
            filter_parts.append(
                f"{final_label}subtitles='{_escape_ass_path(subtitle_path_for_filter)}':fontsdir='{_escape_ass_path(SUBTITLE_FONTS_DIR)}'[subout]"
            )
        else:
            filter_parts.append(
                f"{final_label}subtitles='{_escape_ass_path(subtitle_path_for_filter)}':fontsdir='{_escape_ass_path(SUBTITLE_FONTS_DIR)}':force_style='{style}'[subout]"
            )
        final_label = "[subout]"
    if effective_subtitle_overlay_specs and not effective_subtitle_overlay_path:
        compact_overlay_path, compact_origin, compact_temp_dir, positioned_count = (
            _build_compact_positioned_caption_overlay(
                effective_subtitle_overlay_specs,
                overlay_events=effective_subtitle_overlay_events,
                layout_segments=caption_layout_segments,
                target_width=target_width,
                target_height=target_height,
                duration=duration,
                subtitle_font_size=subtitle_font_size,
                subtitle_margin=subtitle_margin,
                subtitle_margin_custom=subtitle_margin_custom,
                caption_anchor=caption_anchor,
                output_fps=output_fps,
            )
        )
        caption_overlay_temp_dirs.append(compact_temp_dir)
        effective_subtitle_overlay_path = compact_overlay_path
        effective_subtitle_overlay_specs = []
        subtitle_overlay_origin = compact_origin
        caption_overlay_position_baked = True
        current_app.logger.info(
            "Compact positioned caption overlay frames=%s input_count=1 origin=%s",
            positioned_count,
            compact_origin,
        )
    # Specs remain useful as geometry metadata, but the final graph must receive
    # exactly one pre-encoded caption input.
    if effective_subtitle_overlay_path:
        effective_subtitle_overlay_specs = []
        filter_parts.append(f"[{next_video_input_index}:v]format=yuva420p[caption_src]")
        caption_overlay_y_expr = "0"
        caption_overlay_enable_expr: Optional[str] = None
        if face_aware_segment_caption_placement and not caption_overlay_position_baked:
            overlay_dimensions = _overlay_canvas_dimensions(Path(effective_subtitle_overlay_path))
            if effective_subtitle_overlay_events and overlay_dimensions:
                final_label = _append_dynamic_caption_filters(
                    filter_parts,
                    final_label=final_label,
                    source_label="[caption_src]",
                    overlay_events=effective_subtitle_overlay_events,
                    layout_segments=caption_layout_segments,
                    origin=(int(subtitle_overlay_origin[0]), int(subtitle_overlay_origin[1])),
                    overlay_size=overlay_dimensions,
                    target_width=target_width,
                    target_height=target_height,
                    duration=duration,
                    subtitle_font_size=subtitle_font_size,
                    subtitle_margin=subtitle_margin,
                    subtitle_margin_custom=subtitle_margin_custom,
                    caption_anchor=caption_anchor,
                    output_fps=output_fps,
                )
                next_video_input_index += 1
                current_app.logger.info(
                    "Dynamic caption geometry chunks=%s input_count=1",
                    len(_caption_event_chunks(effective_subtitle_overlay_events)),
                )
                effective_subtitle_overlay_path = Path(effective_subtitle_overlay_path)
                caption_overlay_y_expr = None
            else:
                caption_overlay_y_expr = "0"
        else:
            caption_overlay_y_expr = "0"
        if caption_overlay_y_expr is None:
            pass
        elif face_aware_segment_caption_placement and not caption_overlay_position_baked:
            caption_overlay_y_expr = "0"
            if effective_subtitle_overlay_events:
                fallback_height = _face_aware_caption_block_height(subtitle_font_size)
                fallback_top = float(target_height) - float(_face_aware_fill_subtitle_margin(
                    subtitle_margin,
                    subtitle_margin_custom=subtitle_margin_custom,
                    target_height=target_height,
                )) - fallback_height
                caption_y_intervals: list[tuple[float, float, float]] = []
                for event in effective_subtitle_overlay_events:
                    event_start = float(event["start"])
                    event_end = min(float(duration), float(event["end"]))
                    if event_end <= event_start:
                        continue
                    block = _face_aware_event_caption_block(
                        event.get("metrics") or {},
                        fallback_top=fallback_top,
                        fallback_height=fallback_height,
                    )
                    for slice_start, slice_end, event_segment in _face_aware_event_slices(
                        caption_layout_segments, event_start, event_end,
                    ):
                        desired_top = _face_aware_caption_top_for_block(
                            event_segment,
                            block_height=block["height"],
                            target_width=target_width,
                            target_height=target_height,
                            subtitle_margin=subtitle_margin,
                            subtitle_margin_custom=subtitle_margin_custom,
                            caption_anchor=caption_anchor,
                        )
                        segment_caption_y = desired_top - block["top"]
                        caption_y_intervals.append((slice_start, slice_end, segment_caption_y))
                caption_overlay_y_expr = _piecewise_constant_overlay_y_expr(caption_y_intervals, duration=duration)
            else:
                caption_block_height = _face_aware_caption_block_height(subtitle_font_size)
                base_caption_top = float(subtitle_overlay_origin[1])
                caption_y_intervals: list[tuple[float, float, float]] = []
                for segment in caption_layout_segments:
                    seg_start = float(segment.get("start") or 0.0)
                    seg_end = float(segment.get("end") or duration)
                    desired_top = _face_aware_caption_top_for_block(
                        segment,
                        block_height=caption_block_height,
                        target_width=target_width,
                        target_height=target_height,
                        subtitle_margin=subtitle_margin,
                        subtitle_margin_custom=subtitle_margin_custom,
                        caption_anchor=caption_anchor,
                    )
                    segment_caption_y = desired_top - base_caption_top
                    caption_y_intervals.append((seg_start, seg_end, segment_caption_y))
                caption_overlay_y_expr = _piecewise_constant_overlay_y_expr(caption_y_intervals, duration=duration)
            caption_overlay_enable_expr = _overlay_position_enable_expr(
                caption_y_intervals,
                duration=duration,
            )
            caption_overlay_y_expr = caption_overlay_y_expr.replace(",", r"\,")
        if caption_overlay_y_expr is not None:
            caption_x, caption_y = subtitle_overlay_origin
            caption_position_y = f"{caption_y}+({caption_overlay_y_expr})" if caption_overlay_y_expr != "0" else str(caption_y)
            if caption_overlay_enable_expr is not None:
                escaped_caption_enable_expr = caption_overlay_enable_expr.replace(",", r"\,")
                caption_enable_filter = f":enable='{escaped_caption_enable_expr}'"
            else:
                caption_enable_filter = ""
            if caption_overlay_position_baked:
                filter_parts.append(
                    _compact_caption_overlay_filter(
                        final_label,
                        source_label="[caption_src]",
                        origin=(int(caption_x), int(caption_y)),
                    )
                )
            else:
                filter_parts.append(
                    f"{final_label}[caption_src]overlay={caption_x}:{caption_position_y}:format=yuv420:shortest=0:eof_action=pass"
                    f"{caption_enable_filter}[caption_out]"
                )
            final_label = "[caption_out]"
            next_video_input_index += 1
    for title_overlay_idx, title_overlay in enumerate(pending_title_overlays):
        title_output_label = f"[ov_title_debug_{title_overlay_idx}]"
        title_enable = (
            f":enable='{title_overlay['enable']}'"
            if title_overlay.get("enable")
            else ""
        )
        filter_parts.append(
            f"{final_label}{title_overlay['source_label']}overlay={title_overlay['x']}:{title_overlay['y']}:"
            f"format=yuv420:shortest=0:eof_action=pass{title_enable}{title_output_label}"
        )
        final_label = title_output_label
    current_app.logger.info("video_date_text=%r", video_date_text)
    if video_date_text:
        date_txt = _sanitize_text_for_overlay(video_date_text, 160)
        if date_txt:
            date_font_file = font_path or "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            date_font_size = max(1, int(round(24 * render_scale)))
            try:
                date_top = int(video_date_top if video_date_top is not None else DEFAULT_VIDEO_DATE_TOP)
            except (TypeError, ValueError):
                date_top = DEFAULT_VIDEO_DATE_TOP
            date_top = clamp_design_position(
                "video_date_top",
                date_top,
                target_height=target_height,
                element_height=int(round(DESIGN_POSITION_LIMITS["video_date_top"]["fallback_element_height"] * render_scale)),
            )
            date_y_expr = str(date_top)
            date_box_color = "black@0.6"
            date_textfile = _write_debug_textfile(date_txt)
            date_drawtext = (
                f"{final_label}drawtext="
                f"fontfile='{_escape_ass_path(Path(date_font_file))}':"
                f"textfile='{_escape_ass_path(date_textfile)}':"
                "x=(w-text_w)/2:"
                f"y={date_y_expr}:"
                f"fontsize={date_font_size}:"
                "fontcolor=white:"
                "box=1:"
                f"boxcolor={date_box_color}:"
                f"boxborderw={max(1, int(round(18 * render_scale)))}:"
                "[ov_date]"
            )
            filter_parts.append(date_drawtext)
            final_label = "[ov_date]"
    if overlay_enabled:
        subscribe_input_index = next_video_input_index
        overlay_src_label = "[ov_sub_src]"
        overlay_out_label = "[ov_sub]"
        subscribe_render_scale = float(SUBSCRIBE_OVERLAY_SCALE) * render_scale
        subscribe_bottom_offset = max(0, int(round(float(SUBSCRIBE_OVERLAY_BOTTOM_OFFSET) * render_scale)))
        subscribe_scale_filter = f"scale=iw*{subscribe_render_scale}:ih*{subscribe_render_scale}"
        top_caption_subscribe_metrics = None
        if face_aware_layout_active and not face_aware_segment_caption_placement and normalize_caption_anchor(caption_anchor) == "top":
            top_caption_subscribe_metrics = _face_aware_top_caption_subscribe_metrics(
                target_height=target_height,
                subtitle_font_size=subtitle_font_size,
                subtitle_top=subtitle_margin,
            )
            visible_geometry = _overlay_visible_alpha_geometry(Path(overlay_asset_path))
            if visible_geometry:
                target_visible_width = float(target_width) * FACE_AWARE_SUBSCRIBE_TARGET_WIDTH_RATIO
                primary_width = float(visible_geometry["primary_width"])
                primary_height = float(visible_geometry["primary_height"])
                effective_scale = min(
                    subscribe_render_scale,
                    target_visible_width / primary_width,
                )
                max_visible_height = float(top_caption_subscribe_metrics["subscribe_max_height"])
                effective_scale = min(effective_scale, max_visible_height / primary_height)
                canvas_height = int(visible_geometry["canvas_height"])
                scaled_canvas_height = max(2, int(math.floor(canvas_height * effective_scale)))
                scaled_canvas_height -= scaled_canvas_height % 2
                effective_scale = float(scaled_canvas_height) / float(canvas_height)
                if outreach_layout:
                    min_subscribe_top = (
                        float(top_caption_subscribe_metrics["caption_top"])
                        + float(top_caption_subscribe_metrics["max_caption_height"])
                        + float(top_caption_subscribe_metrics["subscribe_gap"])
                    )
                    primary_scaled_height = primary_height * effective_scale
                    target_subscribe_top = (
                        float(target_height) * OUTREACH_SUBSCRIBE_BOTTOM_RATIO
                        - primary_scaled_height
                    )
                    max_subscribe_top = (
                        float(top_caption_subscribe_metrics["ui_top"])
                        - primary_scaled_height
                    )
                    top_caption_subscribe_metrics["subscribe_top"] = min(
                        max_subscribe_top,
                        max(min_subscribe_top, target_subscribe_top),
                    )
                visible_canvas_height = max(
                    2,
                    int(math.floor(top_caption_subscribe_metrics["ui_top"] - top_caption_subscribe_metrics["subscribe_top"])),
                )
                visible_canvas_height -= visible_canvas_height % 2
                subscribe_scale_filter = (
                    f"scale=-2:{scaled_canvas_height},"
                    f"crop=iw:min(ih\\,{visible_canvas_height}):0:0"
                )
                top_caption_subscribe_metrics["subscribe_top"] -= (
                    float(visible_geometry["primary_top"]) * effective_scale
                )
            else:
                subscribe_scale_filter = (
                    "scale=-2:"
                    f"min(ih*{subscribe_render_scale}\\,{int(top_caption_subscribe_metrics['subscribe_max_height'])})"
                )
        subscribe_crop = None
        if not top_caption_subscribe_metrics:
            visible_geometry = _overlay_visible_alpha_geometry(Path(overlay_asset_path))
            if visible_geometry:
                canvas_width = visible_geometry["canvas_width"]
                canvas_height = visible_geometry["canvas_height"]
                crop_left = max(0, ((visible_geometry["left"] - 2) // 2) * 2)
                crop_top = max(0, ((visible_geometry["top"] - 2) // 2) * 2)
                crop_width = min(canvas_width - crop_left, visible_geometry["width"] + visible_geometry["left"] - crop_left + 2)
                crop_height = min(canvas_height - crop_top, visible_geometry["height"] + visible_geometry["top"] - crop_top + 2)
                if crop_width < canvas_width or crop_height < canvas_height:
                    subscribe_scale_filter += (
                        f",crop=iw*{crop_width / canvas_width:.8f}:ih*{crop_height / canvas_height:.8f}:"
                        f"iw*{crop_left / canvas_width:.8f}:ih*{crop_top / canvas_height:.8f}"
                    )
                    subscribe_crop = (canvas_width, canvas_height, crop_left, crop_top, crop_width, crop_height)
        filter_parts.append(
            f"[{subscribe_input_index}:v]{subscribe_scale_filter},format=yuva420p{overlay_src_label}"
        )
        subscribe_y_expr = f"H-h-{subscribe_bottom_offset}"
        if top_caption_subscribe_metrics:
            subscribe_y_expr = f"{top_caption_subscribe_metrics['subscribe_top']:.2f}"
        elif face_aware_segment_caption_placement:
            default_subscribe_top = float(target_height) - float(subscribe_bottom_offset)
            try:
                overlay_dimensions = _overlay_canvas_dimensions(Path(overlay_asset_path))
                if not overlay_dimensions:
                    raise RuntimeError("overlay dimensions unavailable")
                _, overlay_source_height = overlay_dimensions
                default_subscribe_top -= float(overlay_source_height) * subscribe_render_scale
            except Exception as exc:
                current_app.logger.warning(
                    "Face-aware subscribe placement probe failed path=%s: %s",
                    overlay_asset_path,
                    exc,
                )
            subscribe_y_intervals: list[tuple[float, float, str]] = []
            for segment in caption_layout_segments:
                seg_start = float(segment.get("start") or 0.0)
                seg_end = float(segment.get("end") or duration)
                segment_subscribe_top = max(
                    default_subscribe_top,
                    float(segment.get("subscribe_y") or 0.0),
                )
                segment["subscribe_top"] = float(segment_subscribe_top)
                subscribe_y_intervals.append((seg_start, seg_end, f"{segment_subscribe_top:.2f}"))
            subscribe_y_expr = _piecewise_constant_expr(
                subscribe_y_intervals,
                duration=duration,
                default_expr=subscribe_y_expr,
            )
            subscribe_y_expr = subscribe_y_expr.replace(",", r"\,")
        subscribe_x_expr = "(W-w)/2"
        if subscribe_crop:
            canvas_width, canvas_height, crop_left, crop_top, crop_width, crop_height = subscribe_crop
            subscribe_x_expr = f"(W-w*{canvas_width / crop_width:.8f})/2+w*{crop_left / crop_width:.8f}"
            if subscribe_y_expr == f"H-h-{subscribe_bottom_offset}":
                subscribe_y_expr = (
                    f"H-h*{canvas_height / crop_height:.8f}-{subscribe_bottom_offset}"
                    f"+h*{crop_top / crop_height:.8f}"
                )
            else:
                subscribe_y_expr = f"({subscribe_y_expr})+h*{crop_top / crop_height:.8f}"
        filter_parts.append(
            f"{final_label}{overlay_src_label}overlay={subscribe_x_expr}:{subscribe_y_expr}:format=yuv420:shortest=1{overlay_out_label}"
        )
        final_label = overlay_out_label
    if face_aware_layout_active:
        resolved_layout_segments = [
            {
                "start": round(float(segment.get("start") or 0.0), 6),
                "end": round(float(segment.get("end") or duration), 6),
                "mode": str(segment.get("mode") or "fill"),
                "caption_top": round(float(segment.get("caption_top") or 0.0), 3),
                "caption_block_height": round(float(segment.get("caption_block_height") or 0.0), 3),
                "bottom_overlay_top": (
                    round(float(segment["bottom_overlay_top"]), 3)
                    if segment.get("bottom_overlay_top") is not None
                    else None
                ),
                "subscribe_top": (
                    round(float(segment["subscribe_top"]), 3)
                    if segment.get("subscribe_top") is not None
                    else None
                ),
            }
            for segment in layout_segments
        ]
        crop_settings["resolved_layout_segments"] = resolved_layout_segments
        current_app.logger.info(
            "face_aware_caption_placement auto=%s subtitle_margin=%s subtitle_margin_custom=%s segments=%s",
            face_aware_segment_caption_placement,
            subtitle_margin,
            subtitle_margin_custom,
            resolved_layout_segments,
        )
    music_enabled = bool(
        music_path
        and Path(music_path).exists()
        and normalize_music_level(music_level) > 0
        and not music_only
        and not podcast_mode
    )
    music_input_index = next_video_input_index + (1 if overlay_enabled else 0)
    music_audio_map = None
    if music_enabled:
        volume_expr = music_volume_expression(
            music_level,
            music_speech_ranges or [],
            duck=bool(music_duck),
        ).replace(",", r"\,")
        music_filters = (
            f"[{music_input_index}:a]atrim=start={max(0.0, float(music_start_seconds or 0.0)):.3f}:"
            f"duration={duration:.3f},asetpts=PTS-STARTPTS,aresample=async=1:first_pts=0,"
            f"volume='{volume_expr}':eval=frame"
        )
        music_filters += "[music_bg]"
        filter_parts.append(music_filters)
        voice_input_index = 2 if direct_audio_source is not None else 1
        voice_source = direct_audio_source is not None or _has_audio_stream(clip_video_source)
        if voice_source:
            if direct_timeline_audio_label:
                filter_parts.append(
                    f"{direct_timeline_audio_label}aresample=async=1:first_pts=0[voice_main]"
                )
            else:
                filter_parts.append(
                    f"[{voice_input_index}:a]aresample=async=1:first_pts=0[voice_main]"
                )
            filter_parts.append(
                "[voice_main][music_bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a_music_mix]"
            )
            music_audio_map = "[a_music_mix]"
        else:
            music_audio_map = "[music_bg]"
    edge_audio_map: Optional[str] = None
    if not podcast_mode:
        edge_audio_source = music_audio_map or direct_timeline_audio_label
        if not edge_audio_source and direct_audio_source is not None and _has_audio_stream(direct_audio_source):
            edge_audio_source = "[2:a]"
        if not edge_audio_source and clip_video_source and _has_audio_stream(clip_video_source):
            edge_audio_source = "[1:a]"
        if edge_audio_source:
            hook_range = next((item for item in direct_source_ranges if item.get("role") == "hook"), None)
            hook_transition = str((hook_range or {}).get("transition") or "flash").strip().lower()
            if hook_range and len(direct_source_ranges) > 1 and hook_transition != "none":
                hook_cut = max(0.0, float(hook_range["end"]) - float(hook_range["start"]))
                whoosh_delay_ms = max(0, int(round((hook_cut - 0.15) * 1000)))
                filter_parts.append(
                    f"{edge_audio_source}asetpts=N/SR/TB,afifo[hook_audio_base]"
                )
                filter_parts.append(
                    "anoisesrc=color=pink:amplitude=0.12:duration=0.300:sample_rate=48000,"
                    "highpass=f=350,lowpass=f=6500,afade=t=in:st=0:d=0.060,"
                    f"afade=t=out:st=0.180:d=0.120,adelay={whoosh_delay_ms}|{whoosh_delay_ms}[hook_whoosh]"
                )
                filter_parts.append(
                    "[hook_audio_base][hook_whoosh]amix=inputs=2:duration=longest:"
                    f"dropout_transition=0:normalize=0,apad=whole_dur={duration:.6f},"
                    f"atrim=duration={duration:.6f},asetpts=PTS-STARTPTS[hook_audio_mix]"
                )
                edge_audio_source = "[hook_audio_mix]"
            edge_fade_in = direct_source_ranges[0].get("audio_fade_in_seconds") if direct_source_ranges else None
            edge_fade_out = direct_source_ranges[-1].get("audio_fade_out_seconds") if direct_source_ranges else None
            filter_parts.append(
                f"{edge_audio_source}{_audio_edge_fade_filter(duration, fade_in_seconds=edge_fade_in, fade_out_seconds=edge_fade_out)}[clip_edge_faded_a]"
            )
            edge_audio_map = "[clip_edge_faded_a]"
    filter_complex = ";".join(filter_parts)

    if low_memory_demo:
        # Caption/face-layout preparation creates many large temporary images.
        # Release that transient heap before ffmpeg joins the process tree.
        gc.collect()
        try:
            ctypes.CDLL(None).malloc_trim(0)
        except (AttributeError, OSError):
            pass

    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp_out_path = out_path.with_name(f"{out_path.stem}.compose-{secrets.token_hex(4)}{out_path.suffix}")
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-stats_period",
        "1",
        "-framerate",
        f"{output_fps:.6f}",
        "-loop",
        "1",
        "-i",
        str(bg_path),
    ]
    if direct_audio_source is not None:
        # In audio-only fast path, selected visual can be shorter than target clip.
        # Loop it so output duration is driven by requested audio segment.
        cmd.extend(["-stream_loop", "-1", "-i", str(clip_video_source)])
    elif direct_source_timeline:
        cmd.extend(
            [
                "-ss",
                f"{direct_source_seek:.6f}",
                "-t",
                f"{direct_source_input_duration + 0.250:.6f}",
                "-i",
                str(clip_video_source),
            ]
        )
        if direct_visual_override:
            cmd.extend(["-stream_loop", "-1", "-i", str(direct_visual_override)])
    else:
        cmd.extend(["-i", str(clip_video_source)])
    audio_map = edge_audio_map or direct_timeline_audio_label or "1:a?"
    if direct_audio_source is not None:
        cmd.extend(
            [
                "-ss",
                f"{direct_audio_ss:.3f}",
                "-t",
                f"{direct_audio_duration:.3f}",
                "-i",
                str(direct_audio_source),
            ]
        )
        audio_map = edge_audio_map or "2:a"
    for shape_path, _, _ in shape_overlay_specs:
        cmd.extend(["-framerate", f"{output_fps:.6f}", "-loop", "1", "-i", str(shape_path)])
    for overlay_path in title_overlay_paths:
        cmd.extend(["-framerate", f"{output_fps:.6f}", "-loop", "1"])
        if normalized_title_display_seconds is not None:
            cmd.extend(["-t", f"{min(duration, normalized_title_display_seconds + 0.3):.3f}"])
        cmd.extend(["-i", str(overlay_path)])
    if effective_subtitle_overlay_specs:
        for spec in effective_subtitle_overlay_specs:
            cmd.extend(["-loop", "1", "-i", str(spec["path"])])
    elif effective_subtitle_overlay_path:
        cmd.extend(["-i", str(effective_subtitle_overlay_path)])
    if overlay_enabled:
        cmd.extend(["-stream_loop", "-1", "-i", str(overlay_asset_path)])
    if music_enabled:
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])
        audio_map = edge_audio_map or music_audio_map or audio_map
    if isolated_face_segments:
        next_input_index = sum(argument == "-i" for argument in cmd)
        for idx, segment in enumerate(layout_segments):
            mapped_source_start = segment.get("_input_source_start")
            mapped_source_end = segment.get("_input_source_end")
            segment_start = float(segment.get("_source_start", segment["start"]))
            segment_duration = float(segment.get("_source_end", segment["end"])) - segment_start
            if mapped_source_start is not None and mapped_source_end is not None:
                source_seek = float(mapped_source_start)
                segment_duration = max(0.001, float(mapped_source_end) - source_seek)
            else:
                source_seek = (direct_source_seek if direct_source_timeline else 0.0) + segment_start
            cmd.extend([
                "-threads", "1", "-ss", f"{source_seek:.6f}",
                "-t", f"{segment_duration + 0.100:.6f}", "-i", str(clip_video_source),
            ])
            filter_complex = filter_complex.replace(
                f"[face_segment_input_{idx}]", f"[{next_input_index + idx}:v]",
            )
        current_app.logger.info(
            "Face-aware segments use isolated source inputs count=%s", len(layout_segments),
        )
    if direct_source_timeline and isolated_hook_index is not None:
        hook_source_range = direct_source_ranges[isolated_hook_index]
        hook_source_duration = max(
            0.001,
            float(hook_source_range["end"]) - float(hook_source_range["start"]),
        )
        hook_input_index = sum(argument == "-i" for argument in cmd)
        cmd.extend([
            "-threads", "1",
            "-ss", f"{float(hook_source_range['start']):.6f}",
            "-t", f"{hook_source_duration + 0.100:.6f}",
            "-i", str(clip_video_source),
        ])
        filter_complex = filter_complex.replace(
            "[isolated_hook_source:v]", f"[{hook_input_index}:v]",
        ).replace(
            "[isolated_hook_source:a]", f"[{hook_input_index}:a]",
        )
        current_app.logger.info(
            "Out-of-order hook uses isolated source input index=%s start=%.3f duration=%.3f",
            hook_input_index,
            float(hook_source_range["start"]),
            hook_source_duration,
        )
    video_encode_args = ["-preset", "ultrafast", "-crf", "23", "-c:v", "libx264"]
    if high_quality_encode:
        maxrate = "14M" if output_fps > 30.01 else "10M"
        bufsize = "28M" if output_fps > 30.01 else "20M"
        video_encode_args = [
            "-preset", "ultrafast", "-crf", "19", "-maxrate", maxrate,
            "-bufsize", bufsize, "-c:v", "libx264",
        ]
    output_duration_args = (
        ["-t", f"{duration:.6f}"]
        if direct_source_timeline and len(direct_source_ranges) > 1
        else ["-shortest"]
    )
    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            final_label,
            "-map",
            audio_map,
            "-c:a",
            "aac",
            *output_duration_args,
            "-r",
            f"{output_fps:.6f}",
            "-vsync",
            "cfr",
            *video_encode_args,
            "-movflags",
            "+faststart",
            str(temp_out_path),
        ]
    )
    if music_only:
        cmd = [
            resolved_ffmpeg,
            "-y",
            "-stats_period",
            "1",
            "-framerate",
            f"{output_fps:.6f}",
            "-loop",
            "1",
            "-i",
            str(bg_path),
        ]
        if direct_audio_source is not None:
            cmd.extend(["-stream_loop", "-1", "-i", str(clip_video_source)])
        elif direct_source_timeline:
            cmd.extend(
                [
                    "-ss",
                    f"{direct_source_seek:.6f}",
                    "-t",
                    f"{direct_source_input_duration + 0.250:.6f}",
                    "-i",
                    str(clip_video_source),
                ]
            )
            if direct_visual_override:
                cmd.extend(["-stream_loop", "-1", "-i", str(direct_visual_override)])
        else:
            cmd.extend(["-i", str(clip_video_source)])
        audio_map_music_only = edge_audio_map or direct_timeline_audio_label or "1:a?"
        if direct_audio_source is not None:
            cmd.extend(
                [
                    "-ss",
                    f"{direct_audio_ss:.3f}",
                    "-t",
                    f"{direct_audio_duration:.3f}",
                    "-i",
                    str(direct_audio_source),
                ]
            )
            audio_map_music_only = edge_audio_map or "2:a"
        for shape_path, _, _ in shape_overlay_specs:
            cmd.extend(["-framerate", f"{output_fps:.6f}", "-loop", "1", "-i", str(shape_path)])
        for overlay_path in title_overlay_paths:
            cmd.extend(["-framerate", f"{output_fps:.6f}", "-loop", "1"])
            if normalized_title_display_seconds is not None:
                cmd.extend(["-t", f"{min(duration, normalized_title_display_seconds + 0.3):.3f}"])
            cmd.extend(["-i", str(overlay_path)])
        if effective_subtitle_overlay_specs:
            for spec in effective_subtitle_overlay_specs:
                cmd.extend(["-loop", "1", "-i", str(spec["path"])])
        elif effective_subtitle_overlay_path:
            cmd.extend(["-i", str(effective_subtitle_overlay_path)])
        if overlay_enabled:
            cmd.extend(["-stream_loop", "-1", "-i", str(overlay_asset_path)])
        output_duration_args = (
            ["-t", f"{duration:.6f}"]
            if direct_source_timeline and len(direct_source_ranges) > 1
            else ["-shortest"]
        )
        cmd.extend(
            [
                "-filter_complex",
                filter_complex,
                "-map",
                final_label,
                "-map",
                audio_map_music_only,
                "-c:a",
                "aac",
                *output_duration_args,
                "-r",
                f"{output_fps:.6f}",
                "-vsync",
                "cfr",
                *video_encode_args,
                "-movflags",
                "+faststart",
                str(temp_out_path),
            ]
        )
    # A single unconstrained libx264 process can exceed 2 GB on the 4 GB
    # production host. Keep both filter and encoder concurrency bounded for
    # every render path, including customer, face-aware, music-only and 1080p.
    _apply_low_memory_ffmpeg_settings(cmd)
    current_app.logger.info(
        "Low-memory ffmpeg settings enabled threads=%s filter_threads=1",
        FFMPEG_RENDER_THREADS,
    )
    current_app.logger.info("Compose ffmpeg command: %s", " ".join(cmd))
    current_app.logger.debug("Compose ffmpeg command (debug): %s", " ".join(cmd))
    try:
        compose_load_start = os.getloadavg() if hasattr(os, "getloadavg") else None
        compose_started = time.monotonic()
        result = run_media_subprocess(
            cmd,
            operation="compose_trimmed_with_background",
            context=f"output={out_path.name} temp={temp_out_path.name}",
            output_paths=[temp_out_path],
            check=True,
            timeout=scale_media_timeout(
                FFMPEG_RENDER_TIMEOUT,
                duration_seconds=duration,
                multiplier=2.0,
                extra_seconds=120,
            ),
            capture_output=True,
            text=True,
        )
        compose_elapsed_ms = int((time.monotonic() - compose_started) * 1000)
        compose_load_end = os.getloadavg() if hasattr(os, "getloadavg") else None
        current_app.logger.info(
            "Compose pass completed output=%s duration=%.3f elapsed_ms=%s ffmpeg_speed=%s load_start=%s load_end=%s",
            temp_out_path.name,
            duration,
            compose_elapsed_ms,
            _ffmpeg_final_speed(result.stderr),
            _format_loadavg(compose_load_start),
            _format_loadavg(compose_load_end),
        )
        current_app.logger.debug("Compose stdout: %s", result.stdout)
        current_app.logger.debug("Compose stderr: %s", result.stderr)
        if not temp_out_path.exists() or temp_out_path.stat().st_size <= 0:
            raise RuntimeError(f"FFmpeg compose output missing: {temp_out_path}")
        shutil.move(str(temp_out_path), str(out_path))
    except subprocess.CalledProcessError as err:
        current_app.logger.error("Compose failed stdout=%s stderr=%s", err.stdout, err.stderr)
        raise RuntimeError(
            f"FFmpeg compose failed (key={bg_path.name}): {err.stderr.strip() or err.stdout.strip()}"
        ) from err
    finally:
        for temp_path in (trimmed, merged_override, merged_audio_override, temp_out_path, face_aware_subtitle_path, anchored_subtitle_path, *(shape_path for shape_path, _, _ in shape_overlay_specs), *title_overlay_paths):
            if temp_path and temp_path.exists():
                try:
                    temp_path.unlink()
                except Exception:
                    pass
        for temp_dir in caption_overlay_temp_dirs:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _cut_clip(
    src: Path,
    start: float,
    end: float,
    out_path: Path,
    subtitle_path: Path = None,
    subtitle_font: str = "DejaVu Sans",
    subtitle_font_size: int = DEFAULT_SUB_FONT_SIZE,
    subtitle_margin: int = SUB_MARGIN_DEFAULT,
    subtitle_text_color: Optional[str] = None,
    subtitle_bg_color: Optional[str] = None,
    subtitle_bg_alpha: Optional[int] = DEFAULT_SUBTITLE_BG_ALPHA,
    subtitle_text_alpha: Optional[int] = DEFAULT_SUBTITLE_TEXT_ALPHA,
    subtitle_style: Optional[str] = "plain",
    source_keep_ranges: Optional[list[Dict[str, Any]]] = None,
):
    keep_ranges = _normalize_keep_ranges_for_trim(source_keep_ranges)
    if len(keep_ranges) > 1:
        duration = max(
            sum(max(0.0, item["end"] - item["start"]) for item in keep_ranges),
            1.0,
        )
    else:
        keep_ranges = []
        duration = max(end - start, 1.0)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_ffmpeg = _resolve_ffmpeg()
    has_audio = _has_audio_stream(src)
    seek_start = min(float(item["start"]) for item in keep_ranges) if keep_ranges else max(0.0, float(start))
    input_duration = (
        max(0.001, max(float(item["end"]) for item in keep_ranges) - seek_start)
        if keep_ranges
        else duration
    )
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-ss",
        f"{seek_start:.6f}",
        "-t",
        f"{input_duration + 0.250:.6f}",
        "-i",
        str(src),
    ]
    video_map = "0:v"
    audio_map = "0:a?"
    filter_parts: list[str] = []
    if keep_ranges:
        relative_ranges = [
            {
                "start": max(0.0, item["start"] - seek_start),
                "end": max(0.0, item["end"] - seek_start),
            }
            for item in keep_ranges
        ]
        video_split_labels = "".join(
            f"[cut_range_v_src_{index}]" for index in range(len(relative_ranges))
        )
        filter_parts.append(f"[0:v]split={len(relative_ranges)}{video_split_labels}")
        if has_audio:
            audio_split_labels = "".join(
                f"[cut_range_a_src_{index}]" for index in range(len(relative_ranges))
            )
            filter_parts.append(f"[0:a]asplit={len(relative_ranges)}{audio_split_labels}")
        concat_inputs: list[str] = []
        for index, item in enumerate(relative_ranges):
            filter_parts.append(
                f"[cut_range_v_src_{index}]trim=start={item['start']:.6f}:end={item['end']:.6f},"
                f"setpts=PTS-STARTPTS,settb=AVTB[cut_range_v_{index}]"
            )
            concat_inputs.append(f"[cut_range_v_{index}]")
            if has_audio:
                filter_parts.append(
                    f"[cut_range_a_src_{index}]atrim=start={item['start']:.6f}:end={item['end']:.6f},"
                    f"asetpts=PTS-STARTPTS,aresample=async=0:first_pts=0[cut_range_a_{index}]"
                )
                concat_inputs.append(f"[cut_range_a_{index}]")
        if has_audio:
            filter_parts.append(
                "".join(concat_inputs)
                + f"concat=n={len(relative_ranges)}:v=1:a=1[cut_v][cut_a_raw]"
            )
            cut_audio_source = "[cut_a_raw]"
            hook_range = next((item for item in keep_ranges if item.get("role") == "hook"), None)
            if hook_range and len(keep_ranges) > 1 and hook_range.get("transition") != "none":
                hook_cut = max(0.0, float(hook_range["end"]) - float(hook_range["start"]))
                whoosh_delay_ms = max(0, int(round((hook_cut - 0.15) * 1000)))
                filter_parts.append(
                    f"{cut_audio_source}asetpts=N/SR/TB,afifo[cut_hook_audio_base]"
                )
                filter_parts.append(
                    "anoisesrc=color=pink:amplitude=0.12:duration=0.300:sample_rate=48000,"
                    "highpass=f=350,lowpass=f=6500,afade=t=in:st=0:d=0.060,"
                    f"afade=t=out:st=0.180:d=0.120,adelay={whoosh_delay_ms}|{whoosh_delay_ms}[cut_hook_whoosh]"
                )
                filter_parts.append(
                    "[cut_hook_audio_base][cut_hook_whoosh]amix=inputs=2:duration=longest:"
                    f"dropout_transition=0:normalize=0,apad=whole_dur={duration:.6f},"
                    f"atrim=duration={duration:.6f},asetpts=PTS-STARTPTS[cut_hook_audio]"
                )
                cut_audio_source = "[cut_hook_audio]"
            filter_parts.append(
                f"{cut_audio_source}{_audio_edge_fade_filter(duration)}[cut_a]"
            )
            audio_map = "[cut_a]"
        else:
            filter_parts.append(
                "".join(concat_inputs)
                + f"concat=n={len(relative_ranges)}:v=1:a=0[cut_v]"
            )
        video_map = "[cut_v]"
        hook_range = next((item for item in keep_ranges if item.get("role") == "hook"), None)
        if hook_range and len(keep_ranges) > 1 and hook_range.get("transition") != "none":
            hook_cut = max(0.0, float(hook_range["end"]) - float(hook_range["start"]))
            flash_start = max(0.0, hook_cut - 0.1)
            flash_end = min(duration, hook_cut + 0.1)
            filter_parts.append(
                f"color=c=white:s=16x16:d={duration:.6f},format=rgba,"
                "geq=r='255':g='255':b='255':"
                f"a='255*if(between(T\\,{flash_start:.6f}\\,{hook_cut:.6f})\\,"
                f"(T-{flash_start:.6f})/0.1\\,if(between(T\\,{hook_cut:.6f}\\,{flash_end:.6f})\\,"
                f"({flash_end:.6f}-T)/0.1\\,0))'[cut_hook_flash_src]"
            )
            filter_parts.append(
                f"[cut_hook_flash_src]{video_map}scale2ref=w=iw:h=ih"
                "[cut_hook_flash][cut_hook_flash_base]"
            )
            filter_parts.append(
                "[cut_hook_flash_base][cut_hook_flash]"
                "overlay=eof_action=pass:shortest=0[cut_hook_flash_v]"
            )
            video_map = "[cut_hook_flash_v]"
    elif has_audio:
        filter_parts.append(f"[0:a]{_audio_edge_fade_filter(duration)}[cut_a]")
        audio_map = "[cut_a]"
    if subtitle_path:
        try:
            source_width, source_height = _probe_video_dimensions(src)
        except Exception:
            source_width, source_height = VIDEO_TARGET_WIDTH, VIDEO_TARGET_HEIGHT
        style = _subtitle_force_style(
            target_width=source_width,
            target_height=source_height,
            subtitle_font_size=subtitle_font_size,
            subtitle_margin=subtitle_margin,
            subtitle_font=subtitle_font,
            subtitle_text_color=subtitle_text_color,
            subtitle_text_alpha=subtitle_text_alpha,
            subtitle_bg_color=subtitle_bg_color,
            subtitle_bg_alpha=subtitle_bg_alpha,
            subtitle_style=subtitle_style,
        )
        subtitle_filter = f"subtitles='{_escape_ass_path(subtitle_path)}':fontsdir='{_escape_ass_path(SUBTITLE_FONTS_DIR)}':force_style='{style}'"
        if filter_parts:
            filter_parts.append(f"{video_map}{subtitle_filter}[cut_sub]")
            video_map = "[cut_sub]"
        else:
            cmd.extend(["-vf", subtitle_filter])
    if filter_parts:
        cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", video_map, "-map", audio_map])
    cmd.extend(
        [
            "-t",
            f"{duration:.6f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    )
    run_media_subprocess(
        cmd,
        operation="cut_clip",
        context=f"src={src.name} output={out_path.name}",
        output_paths=[out_path],
        check=True,
        timeout=scale_media_timeout(
            FFMPEG_RENDER_TIMEOUT,
            duration_seconds=duration,
            multiplier=2.0,
            extra_seconds=120,
        ),
    )
