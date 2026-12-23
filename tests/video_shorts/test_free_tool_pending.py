from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import Flask, session

from app.video_shorts.services.free_tool_pending import (
    PENDING_FREE_TOOL_SESSION_KEY,
    clear_pending_free_tool_video,
    pending_free_tool_landing_path,
    pending_free_tool_video,
    restore_pending_free_tool_video,
    store_pending_free_tool_video,
    sync_pending_free_tool_video_after_auth,
)


class _Result:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class _PendingConnection:
    def __init__(self, row):
        self.row = row
        self.executed = []

    def execute(self, sql, params):
        self.executed.append((sql, params))
        return _Result(self.row if sql.lstrip().startswith("SELECT") else None)


def _app() -> Flask:
    app = Flask(__name__)
    app.secret_key = "pending-free-tool-test"
    return app


def test_pending_url_is_server_side_locale_aware_and_clearable() -> None:
    app = _app()
    with app.test_request_context("/"):
        stored = store_pending_free_tool_video("https://www.youtube.com/watch?v=abc12345678", locale="tr")

        assert stored["video_url"].endswith("abc12345678")
        assert pending_free_tool_landing_path() == "/tr/araclar/youtube-shorts"
        assert PENDING_FREE_TOOL_SESSION_KEY in session

        clear_pending_free_tool_video()
        assert pending_free_tool_video() == {}


def test_expired_pending_url_is_removed() -> None:
    app = _app()
    with app.test_request_context("/"):
        store_pending_free_tool_video(
            "https://www.youtube.com/watch?v=abc12345678",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )

        assert pending_free_tool_video() == {}
        assert PENDING_FREE_TOOL_SESSION_KEY not in session


def test_pending_url_restores_for_email_verification_in_another_browser() -> None:
    app = _app()
    expires_at = datetime.now(timezone.utc) + timedelta(hours=23)
    conn = _PendingConnection(
        ("https://www.youtube.com/watch?v=abc12345678", "en", expires_at)
    )

    with app.test_request_context("/"):
        restored = restore_pending_free_tool_video(conn, "user-1")

        assert restored["video_url"].endswith("abc12345678")
        assert pending_free_tool_landing_path() == "/tools/youtube-to-shorts"
        assert len(conn.executed) == 1


def test_fresh_browser_pending_url_wins_over_an_older_saved_url() -> None:
    app = _app()
    expires_at = datetime.now(timezone.utc) + timedelta(hours=23)
    conn = _PendingConnection(("https://www.youtube.com/watch?v=old12345678", "en", expires_at))

    with app.test_request_context("/"):
        store_pending_free_tool_video("https://www.youtube.com/watch?v=new12345678", locale="tr")
        synced = sync_pending_free_tool_video_after_auth(conn, "user-1")

        assert synced["video_url"].endswith("new12345678")
        assert pending_free_tool_landing_path() == "/tr/araclar/youtube-shorts"
        assert "UPDATE shorts_users" in conn.executed[0][0]
