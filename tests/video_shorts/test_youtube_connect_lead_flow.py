from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pytest
from flask import Blueprint, Flask, g, session

from app.video_shorts.routes import auth
from app.video_shorts.services import onboarding_magic_links as magic


def _app():
    app = Flask(__name__, template_folder="../../app/video_shorts/templates")
    app.secret_key = "test-secret"
    app.add_url_rule(
        "/youtube/authorize",
        "video_shorts_bp.youtube_authorize",
        lambda: "",
    )
    app.add_url_rule(
        "/autopilot-connect/complete",
        "video_shorts_bp.autopilot_connect_complete",
        lambda: "",
    )
    app.add_url_rule("/login", "video_shorts_bp.login", lambda: "")
    return app


def _token_db(tmp_path):
    path = str(tmp_path / "connect.duckdb")
    conn = duckdb.connect(path)
    conn.execute(
        """
        CREATE TABLE shorts_users (
            id VARCHAR PRIMARY KEY, username VARCHAR, email VARCHAR, name VARCHAR,
            password_hash VARCHAR, pending_service_intent VARCHAR,
            pending_service_tier INTEGER, service_mode VARCHAR,
            service_tier INTEGER, pricing_offer VARCHAR,
            service_mode_chosen_at TIMESTAMP, updated_at TIMESTAMP,
            subscription_status VARCHAR, autopilot_billing_paused_at TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE autopilot_leads (
            id VARCHAR PRIMARY KEY, user_id VARCHAR, brand_id VARCHAR,
            recipient_name VARCHAR, creator_name VARCHAR, converted_at TIMESTAMP,
            created_at TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE onboarding_magic_links (
            id BIGINT PRIMARY KEY, token_hash VARCHAR, recipient_email VARCHAR,
            recipient_name VARCHAR, share_link_id BIGINT, share_link_token VARCHAR,
            user_id VARCHAR, autopilot_lead_id VARCHAR, purpose VARCHAR, landing VARCHAR,
            language VARCHAR, trial_days INTEGER, expires_at TIMESTAMP, used_at TIMESTAMP,
            clicked_at TIMESTAMP, clicked_user_agent TEXT, clicked_ip_hash VARCHAR,
            engaged_at TIMESTAMP, created_at TIMESTAMP
        )
        """
    )
    conn.execute("CREATE SEQUENCE onboarding_magic_links_id_seq START 1")
    conn.execute(
        "ALTER TABLE onboarding_magic_links ALTER id SET DEFAULT nextval('onboarding_magic_links_id_seq')"
    )
    conn.execute(
        """
        INSERT INTO shorts_users (
            id, username, email, name, password_hash, pending_service_intent,
            pending_service_tier, service_mode, service_tier, pricing_offer,
            service_mode_chosen_at, updated_at
        ) VALUES ('user-1','lead@example.com','lead@example.com','Lead',NULL,'autopilot',15,NULL,NULL,NULL,NULL,now())
        """
    )
    conn.execute(
        "INSERT INTO autopilot_leads VALUES ('lead-1','user-1','brand-1','Lead','Lead',NULL,now())"
    )
    conn.close()
    return path


def test_connect_token_is_hashed_bound_and_72_hours(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    monkeypatch.setattr(magic, "get_db", lambda: duckdb.connect(path))
    app = _app()
    with app.test_request_context("/"):
        minted = magic.mint_youtube_connect_token(autopilot_lead_id="lead-1", user_id="user-1")
    with duckdb.connect(path) as conn:
        row = conn.execute(
            "SELECT token_hash,user_id,autopilot_lead_id,purpose,landing,expires_at FROM onboarding_magic_links"
        ).fetchone()
    assert minted["token"] not in row[0]
    assert row[:5] == (
        magic.hash_onboarding_magic_token(minted["token"]),
        "user-1",
        "lead-1",
        "youtube_connect",
        "youtube_connect",
    )
    assert abs((row[5] - minted["expires_at"].replace(tzinfo=None)).total_seconds()) < 1


def test_connect_token_url_uses_registered_blueprint_prefix():
    app = Flask(__name__)
    blueprint = Blueprint("video_shorts_bp", __name__, url_prefix="/video_shorts")
    blueprint.add_url_rule(
        "/autopilot-connect/<token>",
        "redeem_youtube_connect_token",
        lambda token: token,
    )
    app.register_blueprint(blueprint)
    with app.test_request_context("/", base_url="https://mintistudio.com"):
        assert magic.build_youtube_connect_token_url("test-token") == (
            "https://mintistudio.com/video_shorts/autopilot-connect/test-token"
        )


def test_connect_flow_templates_extend_existing_base_templates():
    template_dir = Path(__file__).resolve().parents[2] / "app" / "video_shorts" / "templates"
    expected_bases = {
        "vs_youtube_connect_link_status.html": "vs_auth_base.html",
        "autopilot_connect_complete.html": "vs_base.html",
    }
    for template_name, base_name in expected_bases.items():
        source = (template_dir / template_name).read_text()
        assert f'{{% extends "{base_name}" %}}' in source
        assert (template_dir / base_name).is_file()


def test_my_videos_removes_large_connect_banner_and_keeps_existing_service_mode_ui():
    template_dir = Path(__file__).resolve().parents[2] / "app" / "video_shorts" / "templates"
    my_videos = (template_dir / "my_videos.html").read_text()
    base = (template_dir / "vs_base.html").read_text()
    assert "Ready for us to post these?" not in my_videos
    assert "show_youtube_connect_banner" not in my_videos
    assert "not (vs_service_mode and vs_service_mode.show_connect_banner)" in my_videos
    assert "vs_service_mode.show_connect_banner" in base
    assert "Connect YouTube" in base


def test_my_videos_avoids_programmatic_media_playback_on_ios():
    template = (
        Path(__file__).resolve().parents[2]
        / "app"
        / "video_shorts"
        / "templates"
        / "my_videos.html"
    ).read_text()
    assert "const isIOSWebKit" in template
    assert "!canHoverShortPreviews || isIOSWebKit" in template
    assert "const safelyPlayPreview" in template


def test_connect_token_redeems_once_and_redirects_directly(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    monkeypatch.setattr(magic, "get_db", lambda: duckdb.connect(path))
    app = _app()
    with app.test_request_context("/"):
        minted = magic.mint_youtube_connect_token(autopilot_lead_id="lead-1", user_id="user-1")
    monkeypatch.setattr(auth, "get_db", lambda: duckdb.connect(path))
    monkeypatch.setattr(auth, "is_internal_request", lambda: False)
    monkeypatch.setattr(auth, "track_event", lambda *args, **kwargs: True)
    monkeypatch.setattr(auth, "record_successful_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(auth, "render_template", lambda *_args, **_kwargs: "expired")

    with app.test_request_context(f"/autopilot-connect/{minted['token']}"):
        response = auth.redeem_youtube_connect_token(minted["token"])
        assert session["vs_user_id"] == "user-1"
        assert session["vs_brand_id"] == "brand-1"
    assert response.status_code == 302
    assert response.location.startswith("/youtube/authorize?next=")
    assert "/autopilot-connect/complete" in response.location

    with app.test_request_context(f"/autopilot-connect/{minted['token']}"):
        response, status = auth.redeem_youtube_connect_token(minted["token"])
    assert status == 410
    assert response == "expired"


@pytest.mark.parametrize("mutation", ["expired", "wrong_purpose"])
def test_connect_token_rejects_expiry_and_wrong_purpose(monkeypatch, tmp_path, mutation):
    path = _token_db(tmp_path)
    monkeypatch.setattr(magic, "get_db", lambda: duckdb.connect(path))
    app = _app()
    with app.test_request_context("/"):
        minted = magic.mint_youtube_connect_token(autopilot_lead_id="lead-1", user_id="user-1")
    with duckdb.connect(path) as conn:
        if mutation == "expired":
            conn.execute("UPDATE onboarding_magic_links SET expires_at = now() - INTERVAL 1 HOUR")
        else:
            conn.execute("UPDATE onboarding_magic_links SET purpose = 'password_reset'")
    monkeypatch.setattr(auth, "get_db", lambda: duckdb.connect(path))
    monkeypatch.setattr(auth, "is_internal_request", lambda: False)
    monkeypatch.setattr(auth, "render_template", lambda *_args, **_kwargs: "expired")
    with app.test_request_context(f"/autopilot-connect/{minted['token']}"):
        response, status = auth.redeem_youtube_connect_token(minted["token"])
    assert status == 410
    assert response == "expired"


def test_admin_cannot_redeem_connect_token(monkeypatch):
    app = _app()
    monkeypatch.setattr(auth, "is_internal_request", lambda: True)
    monkeypatch.setattr(auth, "get_db", lambda: pytest.fail("admin redemption opened the database"))
    with app.test_request_context("/autopilot-connect/secret"):
        with pytest.raises(Exception) as exc_info:
            auth.redeem_youtube_connect_token("secret")
    assert getattr(exc_info.value, "code", None) == 403


def test_apply_service_mode_database_guard_prevents_duplicate_email(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    monkeypatch.setattr(auth, "get_db", lambda: duckdb.connect(path))
    monkeypatch.setattr(auth, "ensure_storage_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_auth_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_brand_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_onboarding_magic_links_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "autopilot_leads_table_ready", lambda _conn: True)
    monkeypatch.setattr(auth, "_create_password_reset_token_for_user", lambda *_args, **_kwargs: ("reset", datetime.now(timezone.utc)))
    monkeypatch.setattr(auth, "build_password_reset_url", lambda _token: "https://example.test/reset")
    admin_emails = []
    customer_emails = []
    monkeypatch.setattr(auth, "send_autopilot_customer_admin_email", lambda **kwargs: admin_emails.append(kwargs))
    monkeypatch.setattr(auth, "send_autopilot_customer_confirmation_email", lambda **kwargs: customer_emails.append(kwargs))

    first = auth.apply_service_mode(
        "user-1", "autopilot", onboarding_autopilot_lead_id="lead-1",
        only_if_not_active=True, youtube_already_connected=True,
        initiated_by_admin=True, activation_source="admin_service_mode",
    )
    second = auth.apply_service_mode(
        "user-1", "autopilot", onboarding_autopilot_lead_id="lead-1",
        only_if_not_active=True, youtube_already_connected=True,
        initiated_by_admin=True, activation_source="admin_service_mode",
    )
    assert first["activation_applied"] is True
    assert second["activation_applied"] is False
    assert len(admin_emails) == len(customer_emails) == 1
    assert admin_emails[0]["source"] == "admin_service_mode"
    assert customer_emails[0]["youtube_connected"] is True
    with duckdb.connect(path) as conn:
        chosen_at, converted_at, pricing_offer = conn.execute(
            "SELECT u.service_mode_chosen_at,l.converted_at,u.pricing_offer FROM shorts_users u JOIN autopilot_leads l ON l.user_id=u.id"
        ).fetchone()
    assert chosen_at is not None and converted_at is not None
    assert pricing_offer == "autopilot_lp_v1"


def test_autopilot_activation_preserves_paused_publish_guard(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    paused_at = datetime(2026, 12, 18, 12, 0, 0)
    with duckdb.connect(path) as conn:
        conn.execute(
            "UPDATE shorts_users SET subscription_status='paused', autopilot_billing_paused_at=? WHERE id='user-1'",
            [paused_at],
        )
    monkeypatch.setattr(auth, "get_db", lambda: duckdb.connect(path))
    monkeypatch.setattr(auth, "ensure_storage_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_auth_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_brand_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_onboarding_magic_links_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "autopilot_leads_table_ready", lambda _conn: True)
    monkeypatch.setattr(auth, "_create_password_reset_token_for_user", lambda *_args, **_kwargs: ("reset", datetime.now(timezone.utc)))
    monkeypatch.setattr(auth, "build_password_reset_url", lambda _token: "https://example.test/reset")
    monkeypatch.setattr(auth, "send_autopilot_customer_admin_email", lambda **_kwargs: None)
    monkeypatch.setattr(auth, "send_autopilot_customer_confirmation_email", lambda **_kwargs: None)

    result = auth.apply_service_mode(
        "user-1",
        "autopilot",
        onboarding_autopilot_lead_id="lead-1",
        only_if_not_active=True,
        youtube_already_connected=True,
    )

    assert result["activation_applied"] is True
    with duckdb.connect(path) as conn:
        state = conn.execute(
            "SELECT service_mode, subscription_status, autopilot_billing_paused_at FROM shorts_users WHERE id='user-1'"
        ).fetchone()
    assert state == ("autopilot", "paused", paused_at)


def test_pending_lead_activates_without_yes_after_youtube_oauth(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    monkeypatch.setattr(auth, "get_db_readonly", lambda: duckdb.connect(path, read_only=True))
    calls = []
    monkeypatch.setattr(
        auth,
        "apply_service_mode",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"activation_applied": True},
    )
    result = auth.activate_pending_yes_lead_after_youtube_oauth(user_id="user-1", brand_id="brand-1")
    assert result == {"activated": True, "already_active": False, "lead_id": "lead-1"}
    assert calls[0][1]["only_if_not_active"] is True
    assert calls[0][1]["youtube_already_connected"] is True


def test_pending_lead_hook_activates_exactly_once(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    monkeypatch.setattr(auth, "get_db", lambda: duckdb.connect(path))
    monkeypatch.setattr(auth, "get_db_readonly", lambda: duckdb.connect(path, read_only=True))
    monkeypatch.setattr(auth, "ensure_storage_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_auth_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_brand_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_onboarding_magic_links_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "autopilot_leads_table_ready", lambda _conn: True)
    monkeypatch.setattr(auth, "_create_password_reset_token_for_user", lambda *_args, **_kwargs: ("reset", datetime.now(timezone.utc)))
    monkeypatch.setattr(auth, "build_password_reset_url", lambda _token: "https://example.test/reset")
    admin_emails = []
    customer_emails = []
    monkeypatch.setattr(auth, "send_autopilot_customer_admin_email", lambda **kwargs: admin_emails.append(kwargs))
    monkeypatch.setattr(auth, "send_autopilot_customer_confirmation_email", lambda **kwargs: customer_emails.append(kwargs))

    first = auth.activate_pending_yes_lead_after_youtube_oauth(user_id="user-1", brand_id="brand-1")
    second = auth.activate_pending_yes_lead_after_youtube_oauth(user_id="user-1", brand_id="brand-1")
    assert first["activated"] is True
    assert second == {"activated": False, "reason": "not_pending_yes_lead"}
    assert len(admin_emails) == len(customer_emails) == 1


def test_pending_lead_without_youtube_gets_banner_and_server_rejection(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    app = _app()
    user = {
        "id": "user-1",
        "pending_service_intent": "autopilot",
        "service_mode": None,
        "is_guest": False,
        "guest_video_count": 0,
    }
    monkeypatch.setattr(auth, "_current_user", lambda: user)
    monkeypatch.setattr(auth, "current_brand_id", lambda: "brand-1")
    monkeypatch.setattr(auth, "get_db_readonly", lambda: duckdb.connect(path, read_only=True))
    monkeypatch.setattr(auth, "has_refresh_token", lambda *_args, **_kwargs: False)

    with app.test_request_context("/video_shorts/my-videos"):
        context = auth._build_service_mode_context()
        assert context["show_modal"] is False
        assert context["show_connect_banner"] is True
        assert context["connect_url"] == "/youtube/authorize?next=/autopilot-connect/complete"
    with app.test_request_context(
        "/onboarding/service-mode",
        method="POST",
        json={"service_mode": "autopilot"},
    ):
        response, status = auth.save_service_mode_choice()
    assert status == 409
    assert response["error"] == "youtube_connection_required"
    assert response["connect_url"] == "/youtube/authorize?next=/autopilot-connect/complete"


def test_normal_user_service_mode_choice_is_unchanged(monkeypatch):
    app = _app()
    user = {"id": "user-2", "pending_service_intent": None, "service_mode": None}
    monkeypatch.setattr(auth, "_current_user", lambda: user)
    monkeypatch.setattr(auth, "current_brand_id", lambda: "brand-2")
    monkeypatch.setattr(auth, "get_db_readonly", lambda: type("Conn", (), {
        "execute": lambda *_args, **_kwargs: type("Result", (), {"fetchone": lambda _self: None})(),
        "close": lambda _self: None,
    })())
    fixed_activation = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        auth,
        "apply_service_mode",
        lambda *_args, **_kwargs: {
            "ok": True,
            "activation_applied": True,
            "service_mode_chosen_at": fixed_activation.isoformat(),
        },
    )

    with app.test_request_context(
        "/onboarding/service-mode",
        method="POST",
        json={"service_mode": "autopilot"},
    ):
        response = auth.save_service_mode_choice()
    assert response == {
        "ok": True,
        "activation_applied": True,
        "service_mode_chosen_at": fixed_activation.isoformat(),
        "autopilot_started": True,
    }
