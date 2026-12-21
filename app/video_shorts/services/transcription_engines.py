from __future__ import annotations

from typing import Any

from app.video_shorts.config import WORD_TIMING_ENGINE


USER_TRANSCRIPTION_ENGINES = ("whisper1", "groq_v3", "groq_turbo", "assemblyai", "deepinfra_v3")
DISCOVERY_DEMO_ORIGIN = "discovery_demo"


def normalize_transcription_engine(value: Any, *, allow_null: bool = False) -> str | None:
    normalized = str(value or "").strip().lower()
    if not normalized and allow_null:
        return None
    if normalized not in USER_TRANSCRIPTION_ENGINES:
        raise ValueError(f"Unsupported transcription engine: {normalized or value}")
    return normalized


def global_transcription_engine() -> str:
    normalized = str(WORD_TIMING_ENGINE or "whisper1").strip().lower()
    return normalized if normalized in USER_TRANSCRIPTION_ENGINES else "whisper1"


def resolve_transcription_engine(
    conn: Any,
    owner_user_id: Any,
    *,
    job_origin: str = "",
) -> str:
    """Resolve a generate/Autopilot engine without applying overrides to demos."""
    if str(job_origin or "").strip().lower() == DISCOVERY_DEMO_ORIGIN:
        return global_transcription_engine()
    owner = str(owner_user_id or "").strip()
    if not owner:
        return global_transcription_engine()
    try:
        row = conn.execute(
            "SELECT transcription_engine FROM shorts_users WHERE CAST(id AS VARCHAR) = ? LIMIT 1",
            [owner],
        ).fetchone()
    except Exception:
        return global_transcription_engine()
    override = normalize_transcription_engine(row[0], allow_null=True) if row else None
    return override or global_transcription_engine()
