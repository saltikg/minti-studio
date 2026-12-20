from datetime import datetime, timezone
from pathlib import Path

import pytest
from flask import Flask
from jinja2 import Environment, FileSystemLoader

from app.video_shorts.routes import auth, channels, generation
from app.video_shorts.services import free_tool_analytics


SHARED_SHORT = {
    "generated_video_id": "short-1",
    "owner_user_id": "user-1",
    "share_link_id": "423",
    "token": "test-token",
    "token_source": "recipient",
    "recipient_email": "lead@example.com",
    "recipient_name": "Test Lead",
    "autopilot_lead_id": "lead-1",
    "clip_title": "Test Short",
    "source_video_title": "Test Demo Video",
    "created_at": datetime.now(timezone.utc),
}


class _ReadConnection:
    def __init__(self, *, yes_exists=False):
        self.yes_exists = yes_exists

    def execute(self, _sql, _params):
        return self

    def fetchone(self):
        return (1,) if self.yes_exists else None

    def close(self):
        pass


@pytest.fixture
def app():
    flask_app = Flask(__name__)
    flask_app.secret_key = "test-secret"
    return flask_app


def _run_yes_request(
    monkeypatch,
    app,
    *,
    yes_exists=False,
    internal=False,
    actual_admin=False,
    user_agent="Browser",
    source="",
):
    monkeypatch.setattr(generation, "check_rate_limits", lambda *_args, **_kwargs: (True, None))
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection(yes_exists=yes_exists))
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT))
    monkeypatch.setattr(generation, "is_recipient_declined", lambda *_args: False)
    monkeypatch.setattr(generation, "table_columns", lambda *_args: {"metadata"})
    monkeypatch.setattr(generation, "_user_event_metadata_text_sql", lambda *_args: "'423'")
    monkeypatch.setattr(generation, "_is_share_watch_internal_request", lambda: internal)
    monkeypatch.setattr(generation, "is_actual_admin_request", lambda: actual_admin)
    request_json = {"type": "yes_intent", "device_type": "desktop"}
    if source:
        request_json["source"] = source
    with app.test_request_context(
        "/w/test-token/event",
        method="POST",
        json=request_json,
        headers={"User-Agent": user_agent},
    ):
        return generation._handle_public_short_watch_event("test-token")


def test_first_yes_sends_once_and_cancels_followups(monkeypatch, app):
    recorded = []
    cancelled = []
    emailed = []
    monkeypatch.setattr(generation, "track_event", lambda *args, **kwargs: recorded.append((args, kwargs)) or True)
    monkeypatch.setattr(generation, "_cancel_share_yes_intent_followups", lambda share_id: cancelled.append(share_id) or 2)
    monkeypatch.setattr(
        generation,
        "_send_share_yes_intent_admin_email",
        lambda shared_short, **kwargs: emailed.append((shared_short, kwargs)),
    )

    response = _run_yes_request(monkeypatch, app)

    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "recorded": True, "confirmed": True}
    assert recorded[0][0][1] == "share_yes_intent"
    assert recorded[0][1]["metadata"]["is_internal"] is False
    assert cancelled == ["423"]
    assert len(emailed) == 1


def test_sticky_bar_yes_records_source(monkeypatch, app):
    recorded = []
    monkeypatch.setattr(generation, "track_event", lambda *args, **kwargs: recorded.append((args, kwargs)) or True)
    monkeypatch.setattr(generation, "_cancel_share_yes_intent_followups", lambda *_args: 0)
    monkeypatch.setattr(generation, "_send_share_yes_intent_admin_email", lambda *_args, **_kwargs: None)

    response = _run_yes_request(monkeypatch, app, source="sticky_bar")

    assert response.get_json()["confirmed"] is True
    assert recorded[0][1]["metadata"]["source"] == "sticky_bar"


def test_watch_page_yes_records_source_without_session(monkeypatch, app):
    recorded = []
    monkeypatch.setattr(generation, "track_event", lambda *args, **kwargs: recorded.append((args, kwargs)) or True)
    monkeypatch.setattr(generation, "_cancel_share_yes_intent_followups", lambda *_args: 0)
    monkeypatch.setattr(generation, "_send_share_yes_intent_admin_email", lambda *_args, **_kwargs: None)

    response = _run_yes_request(monkeypatch, app, source="watch_page")

    assert response.get_json() == {"ok": True, "recorded": True, "confirmed": True}
    assert recorded[0][1]["metadata"]["source"] == "watch_page"


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("A normal Video Title", "A normal Video Title"),
        ("DO YOU REALLY NEED EXTRACTIONS FOR BRACES?", "Do You Really Need Extractions For Braces?"),
        (
            "THIS IS A VERY LONG SOURCE VIDEO TITLE THAT MUST BE SHORTENED FOR THE WATCH PAGE",
            "This Is A Very Long Source Video Title That Must Be Shorten…",
        ),
    ],
)
def test_watch_source_title_formatting(raw_title, expected):
    assert generation._watch_source_title(raw_title) == expected


def test_view_uses_server_side_token_attribution(monkeypatch, app):
    recorded = []
    expected = {
        "utm_source": "outreach",
        "utm_medium": "email",
        "utm_campaign": "physical-therapy",
        "autopilot_lead_id": "lead-1",
        "outreach_sequence_number": 2,
        "outreach_step": "S2",
        "outreach_schedule_id": 88,
    }
    monkeypatch.setattr(generation, "check_rate_limits", lambda *_args, **_kwargs: (True, None))
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT))
    monkeypatch.setattr(generation, "load_share_token_outreach_attribution", lambda *_args, **_kwargs: expected)
    monkeypatch.setattr(generation, "_is_share_watch_internal_request", lambda: False)
    monkeypatch.setattr(generation, "track_event", lambda *args, **kwargs: recorded.append((args, kwargs)) or True)

    with app.test_request_context(
        "/w/test-token/event",
        method="POST",
        json={"type": "view", "device_type": "mobile"},
        headers={"User-Agent": "Browser"},
    ):
        response = generation._handle_public_short_watch_event("test-token")

    assert response == ("", 204)
    metadata = recorded[0][1]["metadata"]
    assert all(metadata[key] == value for key, value in expected.items())
    assert metadata["share_link_id"] == "423"


def test_duplicate_yes_does_not_send_or_cancel(monkeypatch, app):
    monkeypatch.setattr(generation, "track_event", lambda *_args, **_kwargs: pytest.fail("duplicate recorded"))
    monkeypatch.setattr(generation, "_cancel_share_yes_intent_followups", lambda *_args: pytest.fail("duplicate cancelled"))
    monkeypatch.setattr(generation, "_send_share_yes_intent_admin_email", lambda *_args, **_kwargs: pytest.fail("duplicate emailed"))

    response = _run_yes_request(monkeypatch, app, yes_exists=True)

    assert response.status_code == 200
    assert response.get_json()["confirmed"] is True
    assert response.get_json()["recorded"] is False


def test_internal_alias_member_confirms_yes_without_admin_email(monkeypatch, app):
    recorded = []
    cancelled = []
    monkeypatch.setattr(generation, "track_event", lambda *args, **kwargs: recorded.append((args, kwargs)) or True)
    monkeypatch.setattr(
        generation,
        "_cancel_share_yes_intent_followups",
        lambda share_id: cancelled.append(share_id) or 1,
    )
    monkeypatch.setattr(
        generation,
        "_send_share_yes_intent_admin_email",
        lambda *_args, **_kwargs: pytest.fail("internal alias sent admin email"),
    )

    response = _run_yes_request(monkeypatch, app, internal=True)

    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "recorded": True, "confirmed": True}
    assert recorded[0][0][1] == "share_yes_intent"
    assert recorded[0][1]["metadata"]["is_internal"] is True
    assert cancelled == ["423"]


@pytest.mark.parametrize(
    ("actual_admin", "user_agent"),
    [(True, "Browser"), (False, "Googlebot/2.1")],
)
def test_actual_admin_or_bot_cannot_confirm_yes(monkeypatch, app, actual_admin, user_agent):
    monkeypatch.setattr(generation, "track_event", lambda *_args, **_kwargs: pytest.fail("blocked request recorded"))
    monkeypatch.setattr(generation, "_cancel_share_yes_intent_followups", lambda *_args: pytest.fail("blocked request cancelled"))
    monkeypatch.setattr(generation, "_send_share_yes_intent_admin_email", lambda *_args, **_kwargs: pytest.fail("blocked request emailed"))

    response = _run_yes_request(
        monkeypatch,
        app,
        internal=actual_admin,
        actual_admin=actual_admin,
        user_agent=user_agent,
    )

    assert response.status_code == 200
    assert response.get_json()["is_internal"] is True
    assert response.get_json()["recorded"] is False
    assert response.get_json()["confirmed"] is False


def test_resend_exception_still_returns_success(monkeypatch, app):
    monkeypatch.setattr(generation, "track_event", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(generation, "_cancel_share_yes_intent_followups", lambda *_args: 1)

    def _raise_resend(*_args, **_kwargs):
        raise RuntimeError("resend unavailable")

    monkeypatch.setattr(generation, "_send_share_yes_intent_admin_email", _raise_resend)

    response = _run_yes_request(monkeypatch, app)

    assert response.status_code == 200
    assert response.get_json()["confirmed"] is True


def test_admin_email_contains_required_fields(app):
    app.config["BASE_URL"] = "https://mintistudio.com"
    with app.app_context():
        subject, text, html = generation._build_share_yes_intent_admin_email(
            context={
                "lead_id": "lead-1",
                "lead_name": "Dr. Test",
                "brand_name": "Test Dental",
                "email": "lead@example.com",
                "youtube_url": "https://youtube.com/channel/UCtest",
            },
            shared_short=SHARED_SHORT,
            clicked_at=datetime(2026, 12, 5, 18, 53, 43, tzinfo=timezone.utc),
            max_watched=62.04,
            cards_seen=3,
            max_feed_position=6,
        )

    assert subject == "YES — Test Dental wants their Shorts"
    for expected in (
        "Dr. Test",
        "lead@example.com",
        "https://youtube.com/channel/UCtest",
        "Test Demo Video",
        "https://mintistudio.com/w/test-token",
        "10:53:43 AM PST",
        "62.0%",
        "3/3 cards",
        "/video_shorts/admin/leads?q=lead-1",
    ):
        assert expected in text
    assert "Test Dental" in html


def test_metrics_failure_still_sends_basic_admin_email(monkeypatch, app):
    class _Connection:
        def close(self):
            pass

    sent = []
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _Connection())
    monkeypatch.setattr(
        generation,
        "_share_yes_intent_context",
        lambda *_args: {
            "lead_id": "lead-1",
            "lead_name": "Dr. Test",
            "brand_name": "Test Dental",
            "email": "lead@example.com",
            "youtube_url": "https://youtube.com/channel/UCtest",
        },
    )
    monkeypatch.setattr(
        generation,
        "_share_yes_intent_metrics",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("metrics unavailable")),
    )
    monkeypatch.setattr(
        generation,
        "send_resend_email",
        lambda **kwargs: sent.append(kwargs) or {"response_body": '{"id":"email-1"}'},
    )

    with app.app_context():
        generation._send_share_yes_intent_admin_email(
            SHARED_SHORT,
            clicked_at=datetime(2026, 12, 5, 18, 53, 43, tzinfo=timezone.utc),
        )

    assert len(sent) == 1
    assert sent[0]["to_email"] == "info@mintistudio.com"
    assert sent[0]["subject"] == "YES — Test Dental wants their Shorts"
    assert "Dr. Test" in sent[0]["text"]
    assert "Test Demo Video" in sent[0]["text"]
    assert "Max watched: 0.0%" in sent[0]["text"]


def test_admin_watch_preview_does_not_mint_lead_magic_link(monkeypatch, app):
    class _Connection:
        def close(self):
            pass

    monkeypatch.setattr(generation, "get_db_readonly", lambda: _Connection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT, clip_filename="clip.mp4"))
    monkeypatch.setattr(generation, "_count_additional_lead_shorts", lambda *_args, **_kwargs: 2)
    monkeypatch.setattr(generation, "_share_yes_intent_exists", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(generation, "_watch_owner_service_mode", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(generation, "_short_public_url", lambda *_args, **_kwargs: "/clip.mp4")
    monkeypatch.setattr(generation, "_short_poster_public_url", lambda *_args, **_kwargs: "")
    app.add_url_rule(
        "/w/<token>/continue",
        "public_short_watch_continue_alias",
        lambda token: "",
    )
    app.add_url_rule(
        "/w/<token>/refresh-access",
        "public_short_watch_refresh_access_alias",
        lambda token: "",
        methods=["POST"],
    )
    monkeypatch.setattr(generation, "is_actual_admin_request", lambda: True)
    monkeypatch.setattr(
        generation,
        "mint_onboarding_magic_link",
        lambda **_kwargs: pytest.fail("admin preview minted a lead magic link"),
    )
    monkeypatch.setattr(generation, "render_template", lambda _template, **context: context)

    with app.test_request_context("/w/test-token?preview=1"):
        context = generation._render_public_short_watch_page("test-token")

    assert context["admin_preview"] is True
    assert context["onboarding_url"] == "/w/test-token/continue?intent=autopilot"
    assert context["source_video_title"] == "Test Demo Video"


def _render_watch_template(*, confirmed=False, converted=False, admin_preview=False, shorts_count=3):
    template_dir = Path(__file__).resolve().parents[2] / "app" / "video_shorts" / "templates"
    environment = Environment(loader=FileSystemLoader(template_dir))
    environment.globals["url_for"] = lambda *_args, **_kwargs: "/static/favicon.ico"
    return environment.get_template("short_share_watch.html").render(
        language="EN",
        clip_title="Test Short",
        source_video_title="Test Demo Video",
        playback_url="/clip.mp4#t=1",
        poster_url="",
        onboarding_url="/w/test-token/continue?intent=autopilot",
        event_url="/w/test-token/event",
        admin_preview=admin_preview,
        yes_intent_confirmed=confirmed,
        converted_autopilot=converted,
        shorts_count=shorts_count,
    )


def test_watch_page_confirmed_and_admin_preview_states():
    confirmed = _render_watch_template(confirmed=True)
    assert "Got it! We're polishing your Shorts. You'll get an email within 24 hours." in confirmed
    assert "See all 3 Shorts →" in confirmed
    assert 'id="watch-yes-action" class="is-hidden"' in confirmed

    admin = _render_watch_template(admin_preview=True)
    assert 'disabled title="Requests are disabled in admin preview"' in admin
    assert "Yes — post my Shorts for me" in admin


def test_watch_page_converted_and_single_short_wording():
    converted = _render_watch_template(converted=True)
    assert ">Open your Shorts →<" in converted
    assert "Yes — post my Shorts for me" not in converted

    one_short = _render_watch_template(shorts_count=1)
    assert "or open your Short in Minti →" in one_short
    assert "or see all 1 Shorts" not in one_short


def test_watch_page_render_loads_existing_yes_and_converted_state(monkeypatch, app):
    class _Connection:
        def close(self):
            pass

    monkeypatch.setattr(generation, "get_db_readonly", lambda: _Connection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT, clip_filename="clip.mp4"))
    monkeypatch.setattr(generation, "_count_additional_lead_shorts", lambda *_args, **_kwargs: 2)
    monkeypatch.setattr(generation, "_share_yes_intent_exists", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(generation, "_watch_owner_service_mode", lambda *_args, **_kwargs: "autopilot")
    monkeypatch.setattr(generation, "_short_public_url", lambda *_args, **_kwargs: "/clip.mp4")
    monkeypatch.setattr(generation, "_short_poster_public_url", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(generation, "is_actual_admin_request", lambda: False)
    monkeypatch.setattr(generation, "render_template", lambda _template, **context: context)
    app.add_url_rule("/w/<token>/continue", "public_short_watch_continue_alias", lambda token: "")
    app.add_url_rule(
        "/w/<token>/event",
        "public_short_watch_event_alias",
        lambda token: "",
        methods=["POST"],
    )

    with app.test_request_context("/w/test-token"):
        context = generation._render_public_short_watch_page("test-token")

    assert context["yes_intent_confirmed"] is True
    assert context["converted_autopilot"] is True
    assert context["shorts_count"] == 3
    assert "landing=my_videos" in context["onboarding_url"]


def test_actual_admin_magic_link_redemption_is_blocked_before_db_write(monkeypatch, app):
    monkeypatch.setattr(auth, "is_actual_admin_request", lambda: True)
    monkeypatch.setattr(auth, "get_db", lambda: pytest.fail("internal preview opened write connection"))

    with app.test_request_context("/onboard/secret?intent=autopilot"):
        with pytest.raises(Exception) as exc_info:
            auth.redeem_onboarding_magic_link("secret")

    assert getattr(exc_info.value, "code", None) == 403


def test_alias_member_is_not_blocked_as_admin(monkeypatch, app):
    with app.test_request_context("/onboard/secret?intent=autopilot"):
        assert free_tool_analytics.is_actual_admin_request(
            {"role": "member", "email": "gokhansaltik+lead1@gmail.com"}
        ) is False
        assert free_tool_analytics.is_actual_admin_request(
            {"role": "admin", "email": "admin@example.com"}
        ) is True


def test_second_watch_click_with_existing_lead_session_goes_to_feed(monkeypatch, app):
    app.add_url_rule("/lead-feed", "video_shorts_bp.lead_feed_page", lambda: "")
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT))

    with app.test_request_context("/w/test-token/continue?intent=autopilot"):
        from flask import g, session

        g.vs_current_user = {"id": "user-1", "role": "member"}
        response = generation.public_short_watch_continue("test-token")
        assert session.get("vs_brand_id") is None

    assert response.status_code == 302
    assert response.location.endswith("/lead-feed")


def test_converted_watch_click_with_existing_session_goes_to_my_videos(monkeypatch, app):
    app.add_url_rule("/my-videos", "video_shorts_bp.my_videos_page", lambda: "")
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT))
    monkeypatch.setattr(generation, "_watch_owner_service_mode", lambda *_args, **_kwargs: "autopilot")

    with app.test_request_context("/w/test-token/continue?intent=autopilot&landing=my_videos"):
        from flask import g

        g.vs_current_user = {"id": "user-1", "role": "member"}
        response = generation.public_short_watch_continue("test-token")

    assert response.status_code == 302
    assert response.location.endswith("/my-videos")


def test_second_watch_click_resolves_existing_user_from_session(monkeypatch, app):
    app.add_url_rule("/lead-feed", "video_shorts_bp.lead_feed_page", lambda: "")
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT))
    monkeypatch.setattr(auth, "_current_user", lambda: {"id": "user-1", "role": "member"})
    monkeypatch.setattr(
        generation,
        "mint_onboarding_magic_link",
        lambda **_kwargs: pytest.fail("existing session minted another magic link"),
    )

    with app.test_request_context("/w/test-token/continue?intent=autopilot"):
        response = generation.public_short_watch_continue("test-token")

    assert response.status_code == 302
    assert response.location.endswith("/lead-feed")


def test_second_watch_click_in_new_browser_mints_and_redeems_fresh_link(monkeypatch, app):
    minted = []
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT))
    monkeypatch.setattr(
        generation,
        "mint_onboarding_magic_link",
        lambda **kwargs: minted.append(kwargs) or {"token": "fresh-token"},
    )
    monkeypatch.setattr(auth, "redeem_onboarding_magic_link", lambda token: ("redeemed", token))

    with app.test_request_context("/w/test-token/continue?intent=autopilot"):
        response = generation.public_short_watch_continue("test-token")

    assert response == ("redeemed", "fresh-token")
    assert minted[0]["share_link_id"] == 423


def test_converted_watch_click_in_new_browser_opens_without_lead_feed_binding(monkeypatch, app):
    minted = []
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT))
    monkeypatch.setattr(generation, "_watch_owner_service_mode", lambda *_args, **_kwargs: "autopilot")
    monkeypatch.setattr(
        generation,
        "mint_onboarding_magic_link",
        lambda **kwargs: minted.append(kwargs) or {"token": "fresh-token"},
    )
    monkeypatch.setattr(auth, "redeem_onboarding_magic_link", lambda token: ("redeemed", token))

    with app.test_request_context("/w/test-token/continue?intent=autopilot&landing=my_videos"):
        response = generation.public_short_watch_continue("test-token")

    assert response == ("redeemed", "fresh-token")
    assert minted[0]["share_link_id"] is None
    assert minted[0]["share_link_token"] == ""


def test_expired_watch_link_uses_friendly_page(monkeypatch, app):
    app.add_url_rule(
        "/w/<token>/refresh-access",
        "public_short_watch_refresh_access_alias",
        lambda token: "",
        methods=["POST"],
    )
    expired = dict(SHARED_SHORT, created_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: expired)
    monkeypatch.setattr(generation, "render_template", lambda template, **context: (template, context))

    with app.test_request_context("/w/test-token"):
        template, context = generation._render_public_short_watch_page("test-token")

    assert template == "short_share_expired.html"
    assert context["email_sent"] is False


def test_expired_watch_link_button_emails_fresh_one_time_link(monkeypatch, app):
    app.add_url_rule(
        "/w/<token>/refresh-access",
        "public_short_watch_refresh_access_alias",
        lambda token: "",
        methods=["POST"],
    )
    sent = []
    monkeypatch.setattr(generation, "check_rate_limits", lambda *_args, **_kwargs: (True, None))
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadConnection())
    monkeypatch.setattr(generation, "_load_shared_short_row", lambda *_args: dict(SHARED_SHORT))
    monkeypatch.setattr(
        generation,
        "mint_onboarding_magic_link",
        lambda **_kwargs: {"url": "https://mintistudio.com/onboard/fresh-token"},
    )
    monkeypatch.setattr(generation, "send_resend_email", lambda **kwargs: sent.append(kwargs) or {})
    monkeypatch.setattr(generation, "render_template", lambda template, **context: (template, context))

    with app.test_request_context("/w/test-token/refresh-access", method="POST"):
        template, context = generation.public_short_watch_refresh_access("test-token")

    assert template == "short_share_expired.html"
    assert context["email_sent"] is True
    assert sent[0]["to_email"] == "lead@example.com"
    assert "fresh-token?intent=autopilot" in sent[0]["text"]


def test_internal_lead_feed_events_are_tagged_internal(monkeypatch, app):
    captured = []
    monkeypatch.setattr(channels, "current_brand_id", lambda: "brand-1")
    monkeypatch.setattr(
        channels,
        "_load_current_lead_feed_tracking_context",
        lambda *_args, **_kwargs: {
            "autopilot_lead_id": "lead-1",
            "share_link_id": "423",
            "brand_id": "brand-1",
        },
    )
    monkeypatch.setattr(channels, "check_rate_limits", lambda *_args, **_kwargs: (True, None))
    monkeypatch.setattr(channels, "is_internal_request", lambda *_args: True)
    monkeypatch.setattr(channels, "is_obvious_bot_request", lambda: False)
    monkeypatch.setattr(channels, "track_event", lambda *args, **kwargs: captured.append((args, kwargs)) or True)

    with app.test_request_context(
        "/lead-feed/event",
        method="POST",
        json={"event_name": "lead_feed_view", "device_type": "desktop"},
    ):
        from flask import g

        g.vs_current_user = {"id": "user-1", "role": "member"}
        response = channels.lead_feed_event()

    assert response == ("", 204)
    assert captured[0][1]["metadata"]["is_internal"] is True
