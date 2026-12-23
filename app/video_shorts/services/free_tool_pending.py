from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from flask import has_request_context, session


PENDING_FREE_TOOL_SESSION_KEY = "pending_free_tool_video"
PENDING_FREE_TOOL_TTL_HOURS = 24


def _as_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_free_tool_locale(value: Any) -> str:
    return "tr" if str(value or "").strip().lower() == "tr" else "en"


def free_tool_landing_path(locale: Any) -> str:
    return "/tr/araclar/youtube-shorts" if normalize_free_tool_locale(locale) == "tr" else "/tools/youtube-to-shorts"


def store_pending_free_tool_video(
    video_url: str,
    *,
    locale: Any = "en",
    expires_at: Any = None,
) -> dict[str, str]:
    clean_url = str(video_url or "").strip()
    if not clean_url or not has_request_context():
        return {}
    expiry = _as_utc(expires_at) or (datetime.now(timezone.utc) + timedelta(hours=PENDING_FREE_TOOL_TTL_HOURS))
    pending = {
        "video_url": clean_url,
        "locale": normalize_free_tool_locale(locale),
        "expires_at": expiry.isoformat(),
    }
    session[PENDING_FREE_TOOL_SESSION_KEY] = pending
    session.modified = True
    return pending


def pending_free_tool_video() -> dict[str, str]:
    if not has_request_context():
        return {}
    value = session.get(PENDING_FREE_TOOL_SESSION_KEY)
    if not isinstance(value, dict):
        return {}
    expiry = _as_utc(value.get("expires_at"))
    if not expiry or expiry <= datetime.now(timezone.utc):
        clear_pending_free_tool_video()
        return {}
    video_url = str(value.get("video_url") or "").strip()
    if not video_url:
        clear_pending_free_tool_video()
        return {}
    return {
        "video_url": video_url,
        "locale": normalize_free_tool_locale(value.get("locale")),
        "expires_at": expiry.isoformat(),
    }


def pending_free_tool_landing_path() -> str:
    pending = pending_free_tool_video()
    return free_tool_landing_path(pending.get("locale")) if pending else ""


def clear_pending_free_tool_video() -> None:
    if not has_request_context():
        return
    session.pop(PENDING_FREE_TOOL_SESSION_KEY, None)
    session.modified = True


def persist_pending_free_tool_video(conn, user_id: str) -> bool:
    pending = pending_free_tool_video()
    if not pending or not str(user_id or "").strip():
        return False
    conn.execute(
        """
        UPDATE shorts_users
        SET pending_free_tool_url = ?,
            pending_free_tool_locale = ?,
            pending_free_tool_expires_at = ?,
            updated_at = now()
        WHERE CAST(id AS VARCHAR) = ?
        """,
        [
            pending["video_url"],
            pending["locale"],
            _as_utc(pending["expires_at"]),
            str(user_id),
        ],
    )
    return True


def restore_pending_free_tool_video(conn, user_id: str) -> dict[str, str]:
    clean_user_id = str(user_id or "").strip()
    if not clean_user_id:
        return {}
    row = conn.execute(
        """
        SELECT pending_free_tool_url, pending_free_tool_locale, pending_free_tool_expires_at
        FROM shorts_users
        WHERE CAST(id AS VARCHAR) = ?
        LIMIT 1
        """,
        [clean_user_id],
    ).fetchone()
    if not row or not str(row[0] or "").strip():
        return {}
    expiry = _as_utc(row[2])
    if not expiry or expiry <= datetime.now(timezone.utc):
        conn.execute(
            """
            UPDATE shorts_users
            SET pending_free_tool_url = NULL,
                pending_free_tool_locale = NULL,
                pending_free_tool_expires_at = NULL,
                updated_at = now()
            WHERE CAST(id AS VARCHAR) = ?
            """,
            [clean_user_id],
        )
        return {}
    return store_pending_free_tool_video(row[0], locale=row[1], expires_at=expiry)


def sync_pending_free_tool_video_after_auth(conn, user_id: str) -> dict[str, str]:
    current = pending_free_tool_video()
    if current:
        persist_pending_free_tool_video(conn, user_id)
        return current
    return restore_pending_free_tool_video(conn, user_id)


def clear_persisted_pending_free_tool_video(conn, user_id: str) -> None:
    clean_user_id = str(user_id or "").strip()
    if not clean_user_id:
        return
    conn.execute(
        """
        UPDATE shorts_users
        SET pending_free_tool_url = NULL,
            pending_free_tool_locale = NULL,
            pending_free_tool_expires_at = NULL,
            updated_at = now()
        WHERE CAST(id AS VARCHAR) = ?
        """,
        [clean_user_id],
    )
