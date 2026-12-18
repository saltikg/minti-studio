from __future__ import annotations

import logging
from typing import Any


logger = logging.getLogger(__name__)

OUTREACH_DEPLOY_PAUSE_STATE = "outreach_sender:deploy_pause"
OUTREACH_SENDER_ADVISORY_LOCK = 746192442


def acquire_outreach_sender_lock(conn: Any) -> None:
    """Serialize a sender pass with deploy pause/resume transitions."""
    if getattr(conn, "backend_name", "") == "postgres":
        conn.execute("SELECT pg_advisory_lock(?)", [OUTREACH_SENDER_ADVISORY_LOCK])


def release_outreach_sender_lock(conn: Any) -> None:
    if getattr(conn, "backend_name", "") == "postgres":
        conn.execute("SELECT pg_advisory_unlock(?)", [OUTREACH_SENDER_ADVISORY_LOCK])


def outreach_sends_paused(conn: Any) -> bool:
    try:
        row = conn.execute(
            """
            SELECT 1
            FROM shorts_scheduler_state
            WHERE name = ?
              AND last_worker_id = 'paused'
            LIMIT 1
            """,
            [OUTREACH_DEPLOY_PAUSE_STATE],
        ).fetchone()
        return bool(row)
    except Exception:
        # Local/legacy test schemas may not have scheduler state. Production does.
        logger.warning("Could not read outreach deploy pause state", exc_info=True)
        return False
