from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional


RANGE_END_OVERSHOOT_TOLERANCE_SECONDS = 1.5
UNKNOWN_MEDIA_DURATION_FALLBACK_SECONDS = 1.0
RANGE_END_ERROR = "Selection goes past the end of the video."


def _as_float(value: Any) -> Optional[float]:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed else None


def hook_replay_enabled(item: dict[str, Any]) -> bool:
    """Missing values are ON so existing saved clips keep their old behavior."""
    value = item.get("hook_replay", True)
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return value is not False and value != 0


def effective_hook_ranges(
    keep_ranges: Optional[Iterable[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Return output-order ranges, removing a non-replaying hook from the body."""
    ranges = [dict(item) for item in (keep_ranges or []) if isinstance(item, dict)]
    hook = next(
        (item for item in ranges if str(item.get("role") or "").strip().lower() == "hook"),
        None,
    )
    if not hook or hook_replay_enabled(hook):
        return ranges

    hook_start = _as_float(hook.get("start"))
    hook_end = _as_float(hook.get("end"))
    if hook_start is None or hook_end is None or hook_end <= hook_start:
        return ranges
    try:
        hook_first = int(hook.get("start_word_index"))
        hook_last = int(hook.get("end_word_index"))
    except (TypeError, ValueError):
        hook_first = hook_last = -1

    output = [dict(hook)]
    for item in ranges:
        if item is hook or str(item.get("role") or "").strip().lower() == "hook":
            continue
        start = _as_float(item.get("start"))
        end = _as_float(item.get("end"))
        if start is None or end is None or end <= start:
            continue
        try:
            first = int(item.get("start_word_index"))
            last = int(item.get("end_word_index"))
        except (TypeError, ValueError):
            first = last = -1

        if hook_first >= 0 and hook_last >= hook_first and first >= 0 and last >= first:
            if last < hook_first or first > hook_last:
                output.append(dict(item))
                continue
            if first < hook_first and hook_start > start:
                left = dict(item)
                left["end"] = min(end, hook_start)
                left["end_word_index"] = min(last, hook_first - 1)
                if left["end"] > start and left["end_word_index"] >= first:
                    output.append(left)
            if last > hook_last and hook_end < end:
                right = dict(item)
                right["start"] = max(start, hook_end)
                right["start_word_index"] = max(first, hook_last + 1)
                if end > right["start"] and last >= right["start_word_index"]:
                    output.append(right)
            continue

        if end <= hook_start or start >= hook_end:
            output.append(dict(item))
            continue
        if start < hook_start:
            left = dict(item)
            left["end"] = min(end, hook_start)
            if left["end"] > start:
                output.append(left)
        if end > hook_end:
            right = dict(item)
            right["start"] = max(start, hook_end)
            if end > right["start"]:
                output.append(right)
    return output


def effective_media_end(
    media_duration_seconds: Any,
    fallback_duration_seconds: Any,
) -> Optional[float]:
    media_duration = _as_float(media_duration_seconds)
    if media_duration is not None and media_duration > 0:
        return media_duration
    fallback_duration = _as_float(fallback_duration_seconds)
    if fallback_duration is not None and fallback_duration > 0:
        return fallback_duration + UNKNOWN_MEDIA_DURATION_FALLBACK_SECONDS
    return None


@dataclass(frozen=True)
class ClipRangeResolution:
    ok: bool
    start: float
    end: float
    ranges: list[dict[str, Any]]
    error: str = ""
    clamped: bool = False


@dataclass(frozen=True)
class ClipTiming:
    start: float
    end: float
    duration: float


def clip_timing(
    *,
    start: Any = None,
    end: Any = None,
    keep_ranges: Optional[Iterable[dict[str, Any]]] = None,
) -> Optional[ClipTiming]:
    """Return the displayed/rendered timing contract for a clip."""
    parsed_ranges: list[tuple[float, float]] = []
    normal_ranges: list[tuple[float, float]] = []
    for item in effective_hook_ranges(keep_ranges):
        if not isinstance(item, dict):
            continue
        range_start = _as_float(item.get("start"))
        range_end = _as_float(item.get("end"))
        if range_start is None or range_end is None or range_end <= range_start:
            continue
        parsed = (max(0.0, range_start), max(0.0, range_end))
        parsed_ranges.append(parsed)
        if str(item.get("role") or "").strip().lower() != "hook":
            normal_ranges.append(parsed)
    if parsed_ranges:
        parsed_ranges.sort(key=lambda item: (item[0], item[1]))
        bounds = sorted(normal_ranges or parsed_ranges, key=lambda item: (item[0], item[1]))
        return ClipTiming(
            start=bounds[0][0],
            end=bounds[-1][1],
            duration=sum(range_end - range_start for range_start, range_end in parsed_ranges),
        )
    parsed_start = _as_float(start)
    parsed_end = _as_float(end)
    if parsed_start is None or parsed_end is None or parsed_end <= parsed_start:
        return None
    return ClipTiming(parsed_start, parsed_end, parsed_end - parsed_start)


def resolve_clip_ranges(
    *,
    start: Any,
    end: Any,
    keep_ranges: Optional[Iterable[dict[str, Any]]] = None,
    media_duration_seconds: Any = None,
    fallback_duration_seconds: Any = None,
    transcript_word_selection: bool = False,
    overshoot_tolerance_seconds: float = RANGE_END_OVERSHOOT_TOLERANCE_SECONDS,
) -> ClipRangeResolution:
    """Normalize and clamp clip ranges against the exact playable media end.

    Transcript-word selections are always accepted and trimmed because speech
    timestamps can drift beyond the source. Manually supplied times retain a
    bounded tolerance so obviously invalid input still gets a useful error.
    """
    parsed_start = _as_float(start)
    parsed_end = _as_float(end)
    if parsed_start is None or parsed_end is None or parsed_end <= parsed_start:
        return ClipRangeResolution(False, 0.0, 0.0, [], "End time must be greater than Start.")

    raw_ranges: list[dict[str, Any]] = []
    for item in keep_ranges or []:
        if not isinstance(item, dict):
            continue
        range_start = _as_float(item.get("start"))
        range_end = _as_float(item.get("end"))
        if range_start is None or range_end is None or range_end <= range_start:
            continue
        parsed = {"start": range_start, "end": range_end}
        try:
            first_index = int(item.get("start_word_index"))
            last_index = int(item.get("end_word_index"))
        except (TypeError, ValueError):
            first_index = last_index = -1
        if first_index >= 0 and last_index >= first_index:
            parsed["start_word_index"] = first_index
            parsed["end_word_index"] = last_index
        for key in ("audio_fade_in_seconds", "audio_fade_out_seconds"):
            try:
                parsed[key] = max(0.0, float(item[key]))
            except (KeyError, TypeError, ValueError):
                pass
        if item.get("audio_verified_pause_end") is True:
            parsed["audio_verified_pause_end"] = True
        if str(item.get("role") or "").strip().lower() == "hook":
            parsed["role"] = "hook"
            parsed["transition"] = "none" if str(item.get("transition") or "").strip().lower() == "none" else "flash"
            parsed["hook_replay"] = hook_replay_enabled(item)
        raw_ranges.append(parsed)
    if not raw_ranges:
        raw_ranges = [{"start": parsed_start, "end": parsed_end}]

    media_end = effective_media_end(media_duration_seconds, fallback_duration_seconds)
    max_requested_end = max(item["end"] for item in raw_ranges)
    if media_end is not None:
        overshoot = max_requested_end - media_end
        if overshoot > max(0.0, float(overshoot_tolerance_seconds)) and not transcript_word_selection:
            return ClipRangeResolution(False, 0.0, 0.0, [], RANGE_END_ERROR)

    resolved: list[dict[str, Any]] = []
    clamped = False
    for item in raw_ranges:
        range_start = max(0.0, item["start"])
        range_end = max(0.0, item["end"])
        if range_start != item["start"] or range_end != item["end"]:
            clamped = True
        if media_end is not None:
            bounded_start = min(media_end, range_start)
            bounded_end = min(media_end, range_end)
            clamped = clamped or bounded_start != range_start or bounded_end != range_end
            range_start, range_end = bounded_start, bounded_end
        if range_end <= range_start:
            clamped = True
            continue
        parsed = {"start": round(range_start, 6), "end": round(range_end, 6)}
        if "start_word_index" in item and "end_word_index" in item:
            parsed["start_word_index"] = item["start_word_index"]
            parsed["end_word_index"] = item["end_word_index"]
        for key in ("audio_fade_in_seconds", "audio_fade_out_seconds"):
            if key in item:
                parsed[key] = item[key]
        if item.get("audio_verified_pause_end") is True:
            parsed["audio_verified_pause_end"] = True
        if item.get("role") == "hook":
            parsed["role"] = "hook"
            parsed["transition"] = item.get("transition", "flash")
            parsed["hook_replay"] = hook_replay_enabled(item)
        resolved.append(parsed)

    if not resolved:
        message = RANGE_END_ERROR if media_end is not None else "The selected clip has no usable duration."
        return ClipRangeResolution(False, 0.0, 0.0, [], message, clamped)

    normal_ranges = [item for item in resolved if item.get("role") != "hook"]
    bounds = normal_ranges or resolved
    return ClipRangeResolution(
        True,
        bounds[0]["start"],
        bounds[-1]["end"],
        resolved,
        clamped=clamped,
    )
