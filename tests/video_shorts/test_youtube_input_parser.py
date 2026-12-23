from flask import Flask

from app import create_app
from app.video_shorts.routes import generation, quick_short as quick_short_routes
from app.video_shorts.services import error_capture
from app.video_shorts.youtube_api import (
    YOUTUBE_INPUT_MESSAGES,
    extract_video_id,
    parse_youtube_video_input,
    sanitize_rejected_youtube_input,
)


def test_extracts_supported_youtube_video_urls():
    cases = {
        "https://www.youtube.com/watch?v=watch123&list=PL1&t=9": "watch123",
        "https://m.youtube.com/watch?v=mobile123&si=x": "mobile123",
        "https://music.youtube.com/watch?v=music123": "music123",
        "https://youtu.be/short123?si=x": "short123",
        "https://youtube.com/shorts/shorts123?feature=share": "shorts123",
        "https://youtube.com/live/live123?si=x": "live123",
        "https://youtube.com/embed/embed123": "embed123",
        "https://www.youtube-nocookie.com/embed/private123": "private123",
        "Some title https://youtu.be/abc123?si=x More text": "abc123",
    }
    for value, expected in cases.items():
        assert extract_video_id(value) == expected


def test_uses_the_first_youtube_url_in_pasted_text():
    value = "Article https://example.com/x then https://youtu.be/first123 and https://youtu.be/second456"
    assert extract_video_id(value) == "first123"


def test_rejection_messages_are_specific():
    cases = {
        "https://youtube.com/@doctor": "channel_link",
        "https://youtube.com/channel/UC123": "channel_link",
        "https://youtube.com/c/creator": "channel_link",
        "https://youtube.com/playlist?list=PL123": "playlist_link",
        "not a youtube link": "unreadable_link",
    }
    for value, reason in cases.items():
        result = parse_youtube_video_input(value)
        assert result.video_id is None
        assert result.rejection_reason == reason
        assert result.message == YOUTUBE_INPUT_MESSAGES[reason]


def test_rejected_input_sanitizer_keeps_only_allowed_query_fields():
    value = "Title https://youtube.com/playlist?list=PL123&t=5&si=secret&email=a%40b.com trailing"
    assert sanitize_rejected_youtube_input(value) == "https://youtube.com/playlist?list=PL123&t=5"
    assert len(sanitize_rejected_youtube_input("x" * 500)) == 200


def test_http_error_event_names_keep_status_code(monkeypatch):
    recorded = []
    monkeypatch.setattr(error_capture, "_record_event", lambda **kwargs: recorded.append(kwargs))
    app = Flask(__name__)

    with app.test_request_context("/example"):
        error_capture.capture_server_error(status_code=400)
        assert recorded[-1]["event_name"] == "client_error"
        assert recorded[-1]["status"] == "400"

    with app.test_request_context("/example"):
        error_capture.capture_server_error(status_code=500)
        assert recorded[-1]["event_name"] == "server_error"
        assert recorded[-1]["status"] == "500"


def test_ingest_logs_sanitized_rejection_but_preview_does_not(monkeypatch):
    events = []
    monkeypatch.setattr(quick_short_routes, "_require_quick_user", lambda: ({"id": "user-1"}, None))
    monkeypatch.setattr(quick_short_routes, "_ensure_quick_schema", lambda: None)
    monkeypatch.setattr(quick_short_routes, "current_brand_id", lambda: "brand-1")
    monkeypatch.setattr(quick_short_routes, "track_event", lambda *args, **kwargs: events.append((args, kwargs)))
    app = create_app()

    with app.test_request_context(
        "/video_shorts/shorts/quick/api/youtube-metadata",
        method="POST",
        json={"video_url": "https://youtube.com/@doctor?email=private"},
    ):
        response, status = quick_short_routes.quick_short_youtube_metadata()
        assert status == 400
        assert response.get_json()["code"] == "url_rejected"
        assert events == []

    with app.test_request_context(
        "/video_shorts/shorts/quick/api/ingest-youtube",
        method="POST",
        json={"video_url": "https://youtube.com/playlist?list=PL123&email=private"},
    ):
        response, status = quick_short_routes.quick_short_ingest_youtube()
        assert status == 400
        assert response.get_json()["rejection_reason"] == "playlist_link"

    assert len(events) == 1
    _, kwargs = events[0]
    assert kwargs["status"] == "url_rejected"
    assert kwargs["metadata"]["sanitized_input"] == "https://youtube.com/playlist?list=PL123"


def test_guest_over_30_preview_keeps_url_and_tracks_length_gate(monkeypatch):
    tracked = []
    monkeypatch.setattr(quick_short_routes, "_require_quick_user", lambda: (None, object()))
    monkeypatch.setattr(quick_short_routes, "_free_tool_metadata_preview_visible", lambda: True)
    monkeypatch.setattr(quick_short_routes, "_free_tool_metadata_rate_limit_allowed", lambda: (True, 0))
    monkeypatch.setattr(
        quick_short_routes,
        "fetch_video_metadata",
        lambda video_id: {
            "video_id": video_id,
            "title": "A very long guest video",
            "duration_seconds": 31 * 60,
            "channel_title": "Test Channel",
        },
    )
    monkeypatch.setattr(
        quick_short_routes,
        "track_free_tool_event",
        lambda event_name, **kwargs: tracked.append((event_name, kwargs)),
    )
    app = create_app()
    app.secret_key = "test-secret"

    with app.test_request_context(
        "/video_shorts/shorts/quick/api/youtube-metadata",
        method="POST",
        json={"video_url": "https://youtu.be/abc12345678", "source": "free_tool"},
        headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14) Mobile"},
    ):
        response = quick_short_routes.quick_short_youtube_metadata()
        payload = response.get_json()
        assert payload["ok"] is True
        assert payload["logged_in"] is False
        assert payload["quota"]["allowed"] is True
        assert [event[0] for event in tracked] == ["free_tool_lookup", "free_tool_length_gate_shown"]
        assert tracked[0][1]["metadata"] == {
            "duration_bucket": "30-60",
            "logged_in": False,
            "device": "mobile",
        }
        assert quick_short_routes.session["pending_free_tool_video"]["video_url"].endswith("abc12345678")


def test_logged_in_plan_free_over_30_uses_shared_quota_result(monkeypatch):
    tracked = []
    monkeypatch.setattr(
        quick_short_routes,
        "_require_quick_user",
        lambda: ({"id": "plan-free-user", "is_guest": False}, None),
    )
    monkeypatch.setattr(
        quick_short_routes,
        "fetch_video_metadata",
        lambda video_id: {"video_id": video_id, "title": "Long source", "duration_seconds": 45 * 60},
    )
    monkeypatch.setattr(quick_short_routes, "source_video_quota_error", lambda user_id, duration: None)
    monkeypatch.setattr(
        quick_short_routes,
        "track_free_tool_event",
        lambda event_name, **kwargs: tracked.append((event_name, kwargs)),
    )
    app = create_app()
    app.secret_key = "test-secret"

    with app.test_request_context(
        "/video_shorts/shorts/quick/api/youtube-metadata",
        method="POST",
        json={"video_url": "https://youtu.be/abc12345678", "source": "free_tool"},
    ):
        payload = quick_short_routes.quick_short_youtube_metadata().get_json()

    assert payload["logged_in"] is True
    assert payload["quota"]["allowed"] is True
    assert [event[0] for event in tracked] == ["free_tool_lookup"]


def test_auto_render_status_passes_persisted_tenant_to_plan_loader(monkeypatch):
    captured = {}

    class _Connection:
        def close(self):
            return None

    monkeypatch.setattr(generation, "get_db_readonly", lambda: _Connection())
    monkeypatch.setattr(
        generation,
        "_fetch_scoped_video_row",
        lambda *args, **kwargs: (8587, "jNQXAC9IVRw", "done", "downloaded", "guest-user", "guest-brand"),
    )
    monkeypatch.setattr(generation, "_auto_suggest_render_state_for_video", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        generation,
        "_load_plan_entries",
        lambda video_id, **kwargs: captured.update({"video_id": video_id, **kwargs}) or [],
    )
    monkeypatch.setattr(generation, "_is_discovery_demo_scope", lambda *args, **kwargs: False)
    app = Flask(__name__)

    with app.test_request_context("/tools/youtube-to-shorts/status/8587"):
        payload, status = generation.build_auto_suggest_render_status_payload(
            8587,
            {"id": "guest-user", "is_guest": True},
        )

    assert status == 200
    assert payload["success"] is True
    assert captured == {
        "video_id": "jNQXAC9IVRw",
        "video_pk": 8587,
        "owner_user_id": "guest-user",
        "brand_id": "guest-brand",
    }
