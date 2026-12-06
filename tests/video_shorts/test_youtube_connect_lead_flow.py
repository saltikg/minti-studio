import json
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
            service_tier INTEGER, service_mode_chosen_at TIMESTAMP, updated_at TIMESTAMP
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
        "INSERT INTO shorts_users VALUES ('user-1','lead@example.com','lead@example.com','Lead',NULL,'autopilot',15,NULL,NULL,NULL,now())"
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
    )
    second = auth.apply_service_mode(
        "user-1", "autopilot", onboarding_autopilot_lead_id="lead-1",
        only_if_not_active=True, youtube_already_connected=True,
    )
    assert first["activation_applied"] is True
    assert second["activation_applied"] is False
    assert len(admin_emails) == len(customer_emails) == 1
    assert customer_emails[0]["youtube_connected"] is True
    with duckdb.connect(path) as conn:
        chosen_at, converted_at = conn.execute(
            "SELECT u.service_mode_chosen_at,l.converted_at FROM shorts_users u JOIN autopilot_leads l ON l.user_id=u.id"
        ).fetchone()
    assert chosen_at is not None and converted_at is not None


def test_non_yes_user_is_not_activated(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    with duckdb.connect(path) as conn:
        conn.execute("CREATE TABLE short_share_links(id BIGINT, autopilot_lead_id VARCHAR)")
        conn.execute("CREATE TABLE user_events(event_name VARCHAR, metadata JSON)")
    monkeypatch.setattr(auth, "get_db_readonly", lambda: duckdb.connect(path, read_only=True))
    monkeypatch.setattr(auth, "apply_service_mode", lambda *_args, **_kwargs: pytest.fail("non-YES user activated"))
    result = auth.activate_pending_yes_lead_after_youtube_oauth(user_id="user-1", brand_id="brand-1")
    assert result == {"activated": False, "reason": "not_pending_yes_lead"}


def test_external_yes_hook_activates_exactly_once(monkeypatch, tmp_path):
    path = _token_db(tmp_path)
    with duckdb.connect(path) as conn:
        conn.execute("CREATE TABLE short_share_links(id BIGINT, autopilot_lead_id VARCHAR)")
        conn.execute("CREATE TABLE user_events(event_name VARCHAR, metadata JSON)")
        conn.execute("INSERT INTO short_share_links VALUES (423, 'lead-1')")
        conn.execute(
            "INSERT INTO user_events VALUES ('share_yes_intent', ?)",
            [json.dumps({"share_link_id": "423", "is_internal": False, "is_bot": False})],
        )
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
