from pathlib import Path

from flask import Flask, g
from jinja2 import Environment, FileSystemLoader

from app.video_shorts.routes import channels


class _LeadFeedConnection:
    def execute(self, sql, params):
        assert params == ["user-1", "brand-1"]
        assert "LEFT JOIN shorts_storage_assets poster_asset" in sql
        return self

    def fetchall(self):
        return [("short-1", "clip.mp4", "Test Short", None, "clip-poster.jpg")]

    def close(self):
        pass


def test_lead_feed_scopes_media_urls_to_current_tenant(monkeypatch):
    app = Flask(__name__)
    app.add_url_rule("/my-videos", "video_shorts_bp.my_videos_page", lambda: "")
    app.add_url_rule(
        "/autopilot-confirmation",
        "video_shorts_bp.autopilot_confirmation_page",
        lambda: "",
    )
    app.add_url_rule("/lead-feed/event", "video_shorts_bp.lead_feed_event", lambda: "")

    media_calls = []
    monkeypatch.setattr(channels, "current_brand_id", lambda: "brand-1")
    monkeypatch.setattr(channels, "_current_user_is_pending_autopilot_lead", lambda *_args: True)
    monkeypatch.setattr(channels, "_load_current_lead_feed_tracking_context", lambda *_args: {})
    monkeypatch.setattr(channels, "get_db_readonly", _LeadFeedConnection)
    monkeypatch.setattr(
        channels,
        "_short_card_media_urls",
        lambda filename, user_id, brand_id, poster_filename: (
            media_calls.append((filename, user_id, brand_id, poster_filename)) or "/media/clip.mp4",
            "/media/poster.jpg",
        ),
    )
    monkeypatch.setattr(channels, "stripe_is_configured", lambda: False)
    monkeypatch.setattr(channels, "render_template", lambda _template, **context: context)

    with app.test_request_context("/lead-feed"):
        g.vs_current_user = {"id": "user-1", "pending_service_intent": "autopilot"}
        context = channels.lead_feed_page()

    assert media_calls == [("clip.mp4", "user-1", "brand-1", "clip-poster.jpg")]
    assert context["shorts"][0]["video_url"] == "/media/clip.mp4"
    assert context["first_short"]["poster_url"] == "/media/poster.jpg"


def test_lead_feed_admin_preview_requires_actual_admin_role(monkeypatch):
    app = Flask(__name__)
    app.add_url_rule("/my-videos", "video_shorts_bp.my_videos_page", lambda: "")
    app.add_url_rule("/autopilot-confirmation", "video_shorts_bp.autopilot_confirmation_page", lambda: "")
    app.add_url_rule("/lead-feed/event", "video_shorts_bp.lead_feed_event", lambda: "")
    monkeypatch.setattr(channels, "current_brand_id", lambda: "brand-1")
    monkeypatch.setattr(channels, "_current_user_is_pending_autopilot_lead", lambda *_args: True)
    monkeypatch.setattr(channels, "_load_current_lead_feed_tracking_context", lambda *_args: {})
    monkeypatch.setattr(channels, "get_db_readonly", _LeadFeedConnection)
    monkeypatch.setattr(channels, "_short_card_media_urls", lambda *_args: ("/media/clip.mp4", ""))
    monkeypatch.setattr(channels, "stripe_is_configured", lambda: False)
    monkeypatch.setattr(channels, "render_template", lambda _template, **context: context)
    monkeypatch.setattr(
        channels,
        "is_actual_admin_request",
        lambda user: str(user.get("role") or "").lower() == "admin",
    )

    for role, expected in (("member", False), ("admin", True)):
        with app.test_request_context("/lead-feed"):
            g.vs_current_user = {
                "id": "user-1",
                "role": role,
                "pending_service_intent": "autopilot",
            }
            context = channels.lead_feed_page()
        assert context["admin_preview"] is expected


def test_lead_feed_click_event_records_sticky_source(monkeypatch):
    app = Flask(__name__)
    recorded = []
    monkeypatch.setattr(channels, "current_brand_id", lambda: "brand-1")
    monkeypatch.setattr(
        channels,
        "_load_current_lead_feed_tracking_context",
        lambda *_args, **_kwargs: {
            "autopilot_lead_id": "lead-1",
            "share_link_id": "share-1",
            "brand_id": "brand-1",
        },
    )
    monkeypatch.setattr(channels, "check_rate_limits", lambda *_args, **_kwargs: (True, None))
    monkeypatch.setattr(channels, "is_obvious_bot_request", lambda: False)
    monkeypatch.setattr(channels, "is_internal_request", lambda *_args: False)
    monkeypatch.setattr(channels, "track_event", lambda *args, **kwargs: recorded.append((args, kwargs)))

    with app.test_request_context(
        "/lead-feed/event",
        method="POST",
        json={
            "event_name": "lead_feed_trial_cta_click",
            "item_type": "short",
            "item_index": 0,
            "source": "sticky_bar",
        },
    ):
        g.vs_current_user = {"id": "user-1"}
        assert channels.lead_feed_event() == ("", 204)

    assert recorded[0][1]["metadata"]["source"] == "sticky_bar"


def _render_feed_template(*, confirmed=False, admin_preview=False):
    template_dir = Path(__file__).resolve().parents[2] / "app" / "video_shorts" / "templates"
    environment = Environment(loader=FileSystemLoader(template_dir))
    environment.globals["url_for"] = lambda *_args, **_kwargs: "/static/favicon.ico"
    return environment.get_template("lead_feed.html").render(
        shorts=[{"id": "short-1", "title": "Short", "video_url": "/short.mp4", "poster_url": ""}],
        first_short={"poster_url": ""},
        yes_intent_confirmed=confirmed,
        admin_preview=admin_preview,
        autopilot_plan={"shorts": 15},
        yes_intent_event_url="/w/token/event",
        lead_feed_event_url="/lead-feed/event",
    )


def test_sticky_yes_bar_visible_on_load_and_mobile_controls_clear_it():
    rendered = _render_feed_template()
    assert 'data-sticky-yes-bar' in rendered
    assert 'data-cta-source="sticky_bar"' in rendered
    assert "Yes — post my Shorts" in rendered
    assert "First month free · No card · You approve every Short" in rendered
    assert 'fireFeedEvent("lead_feed_view", { source: "sticky_bar" })' in rendered
    assert "bottom: calc(124px + env(safe-area-inset-bottom))" in rendered
    assert "bottom: calc(8px + env(safe-area-inset-bottom))" in rendered


def test_sticky_yes_bar_confirmed_and_admin_preview_states():
    confirmed = _render_feed_template(confirmed=True)
    assert "Got it! We're polishing your Shorts. You'll get an email within 24 hours." in confirmed
    sticky = confirmed.split('data-sticky-yes-bar', 1)[1].split('</aside>', 1)[0]
    assert 'lead-feed-sticky-confirmation d-none' not in sticky
    assert 'data-sticky-offer' in sticky and 'd-none lead-feed-sticky-copy' in sticky

    admin = _render_feed_template(admin_preview=True)
    sticky_admin = admin.split('data-sticky-yes-bar', 1)[1].split('</aside>', 1)[0]
    assert 'disabled title="Requests are disabled in admin preview"' in sticky_admin
