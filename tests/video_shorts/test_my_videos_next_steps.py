from types import SimpleNamespace

import pytest
from flask import Flask, g
from werkzeug.security import check_password_hash

from app.video_shorts import video_shorts_bp
from app.video_shorts.routes import auth, channels


@pytest.fixture()
def app():
    test_app = Flask(__name__)
    test_app.secret_key = "test-secret"
    test_app.config["BASE_URL"] = "https://mintistudio.com"
    test_app.register_blueprint(video_shorts_bp, url_prefix="/video_shorts")
    return test_app


class _Result:
    def __init__(self, row=None, rowcount=1):
        self._row = row
        self.rowcount = rowcount

    def fetchone(self):
        return self._row


class _PasswordConnection:
    def __init__(self):
        self.saved_hash = None
        self.committed = False

    def execute(self, sql, params=None):
        if "SELECT COALESCE(email" in sql:
            return _Result(("new@example.com", None, None))
        if "UPDATE shorts_users SET password_hash" in sql:
            self.saved_hash = params[0]
            return _Result()
        return _Result()

    def commit(self): self.committed = True
    def rollback(self): self.committed = False
    def close(self): return None


def test_welcome_password_save_uses_reset_validation_and_logs_event(app, monkeypatch):
    conn = _PasswordConnection()
    events = []
    monkeypatch.setattr(auth, "_current_user", lambda: {"id": "user-1", "email": "new@example.com"})
    monkeypatch.setattr(auth, "_is_guest_user", lambda _user: False)
    monkeypatch.setattr(auth, "get_db", lambda: conn)
    monkeypatch.setattr(auth, "ensure_storage_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_auth_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "check_rate_limits", lambda *_args, **_kwargs: (True, 0))
    monkeypatch.setattr(auth, "track_event", lambda *args, **kwargs: events.append((args, kwargs)))
    monkeypatch.setattr(auth, "is_internal_request", lambda: True)

    with app.test_request_context("/video_shorts/my-videos/welcome/password", method="POST", json={"password": "Strong phrase 42!", "source": "modal"}):
        response = auth.set_welcome_card_password()
    assert response.get_json() == {"ok": True, "message": "Password saved."}
    assert conn.committed
    assert check_password_hash(conn.saved_hash, "Strong phrase 42!")
    assert events == [(('user-1', 'password_set'), {'metadata': {'source': 'modal', 'is_internal': True}})]


def test_welcome_password_rejects_same_weak_password_as_reset(app, monkeypatch):
    conn = _PasswordConnection()
    monkeypatch.setattr(auth, "_current_user", lambda: {"id": "user-1"})
    monkeypatch.setattr(auth, "_is_guest_user", lambda _user: False)
    monkeypatch.setattr(auth, "get_db", lambda: conn)
    monkeypatch.setattr(auth, "ensure_storage_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_auth_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "check_rate_limits", lambda *_args, **_kwargs: (True, 0))
    with app.test_request_context("/", method="POST", json={"password": "password"}):
        response, status = auth.set_welcome_card_password()
    assert status == 400
    assert "too common" in response.get_json()["message"]
    assert conn.saved_hash is None


@pytest.mark.parametrize(
    "password,google,magic,seen,expected",
    [
        (False, False, True, False, (True, True)),
        (False, False, True, True, (True, False)),
        (False, False, False, False, (True, False)),
        (True, False, True, False, (False, False)),
        (False, True, True, False, (False, False)),
    ],
)
def test_password_modal_visibility(password, google, magic, seen, expected):
    assert channels._password_modal_visibility(
        has_password=password,
        has_google_login=google,
        is_direct_customer_view=True,
        magic_link_session=magic,
        seen_this_session=seen,
    ) == expected
    assert channels._password_modal_visibility(
        has_password=False,
        has_google_login=False,
        is_direct_customer_view=False,
        magic_link_session=True,
        seen_this_session=False,
    ) == (False, False)


@pytest.mark.parametrize(
    "password,google,magic,expected",
    [
        (False, False, True, True),
        (True, False, True, False),
        (False, True, True, False),
        (False, False, False, False),
    ],
)
def test_magic_link_placeholder_coachmark_suppression(password, google, magic, expected):
    assert channels._suppress_coachmark_for_magic_link_account(
        has_password=password,
        has_google_login=google,
        magic_link_session=magic,
    ) is expected


@pytest.mark.parametrize("event_name", sorted(channels.MY_VIDEOS_NEXT_STEP_EVENTS))
def test_next_step_events_are_recorded_server_side(app, monkeypatch, event_name):
    recorded = []
    monkeypatch.setattr(channels, "is_obvious_bot_request", lambda: False)
    monkeypatch.setattr(channels, "is_internal_request", lambda: True)
    monkeypatch.setattr(channels, "track_event", lambda *args, **kwargs: recorded.append((args, kwargs)))
    with app.test_request_context("/", method="POST", json={"event_name": event_name}):
        g.vs_current_user = {"id": "user-1"}
        response = channels.my_videos_next_step_event()
    assert response == ("", 204)
    assert recorded == [(("user-1", event_name), {"metadata": {"source": "my_videos", "is_internal": True}})]


def test_admin_customer_schedule_prompt_event_is_attributed_to_customer(app, monkeypatch):
    recorded = []
    monkeypatch.setattr(channels, "is_obvious_bot_request", lambda: False)
    monkeypatch.setattr(channels, "is_internal_request", lambda: True)
    monkeypatch.setattr(channels, "track_event", lambda *args, **kwargs: recorded.append((args, kwargs)))
    with app.test_request_context("/", method="POST", json={"event_name": "schedule_connect_prompt_view", "source": "generate"}):
        g.vs_current_user = {"id": "admin-1", "role": "admin"}
        g.vs_admin_operation_scope = {
            "owner_user_id": "customer-1", "brand_id": "brand-1",
            "workspace_kind": "customer", "acting_admin_id": "admin-1",
        }
        response = channels.my_videos_next_step_event()
    assert response == ("", 204)
    assert recorded == [(("customer-1", "schedule_connect_prompt_view"), {"metadata": {"source": "generate", "is_internal": True}})]


class _GoogleConnection:
    def __init__(self):
        self.updated_user_id = None
        self.committed = False

    def execute(self, sql, params=None):
        if "WHERE google_sub = ?" in sql and "<>" in sql:
            return _Result(None)
        if "SET google_sub = ?" in sql:
            self.updated_user_id = params[1]
            return _Result(rowcount=1)
        return _Result()

    def commit(self): self.committed = True
    def rollback(self): self.committed = False
    def close(self): return None


class _FakeGoogleFlow:
    code_verifier = "verifier"
    credentials = SimpleNamespace(id_token="id-token")

    def fetch_token(self, authorization_response):
        return None


def _configure_google_callback(monkeypatch, *, google_email):
    monkeypatch.setattr(auth, "oauth_state_exists", lambda **_kwargs: False)
    monkeypatch.setattr(auth, "_google_oauth_enabled", lambda: True)
    monkeypatch.setattr(auth, "_build_google_flow", lambda state=None: _FakeGoogleFlow())
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", lambda *_args, **_kwargs: {
        "sub": "google-sub-1", "email": google_email, "name": "New User",
    })
    monkeypatch.setattr(auth, "GOOGLE_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setattr(auth, "ensure_storage_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "ensure_auth_user_schema", lambda _conn: None)
    monkeypatch.setattr(auth, "_is_guest_user", lambda _user: False)


def test_google_welcome_link_attaches_to_same_user(app, monkeypatch):
    conn = _GoogleConnection()
    events = []
    _configure_google_callback(monkeypatch, google_email="new@example.com")
    monkeypatch.setattr(auth, "_current_user", lambda: {"id": "user-1", "email": "new@example.com"})
    monkeypatch.setattr(auth, "get_db", lambda: conn)
    monkeypatch.setattr(auth, "track_event", lambda *args, **kwargs: events.append((args, kwargs)))
    monkeypatch.setattr(auth, "record_successful_login", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(auth, "is_internal_request", lambda: True)
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(
            google_oauth_state="state-1", google_oauth_code_verifier="verifier",
            google_link_source="password_modal", google_link_user_id="user-1",
            google_link_email="new@example.com", google_link_brand_id="brand-1",
        )
    response = client.get("/video_shorts/login/google/callback?state=state-1&code=code")
    assert response.status_code == 302
    assert "password_saved=google" in response.headers["Location"]
    assert conn.updated_user_id == "user-1"
    assert conn.committed
    assert events == [(('user-1', 'google_linked'), {'metadata': {'source': 'modal', 'is_internal': True}})]
    with client.session_transaction() as session:
        assert session["vs_user_id"] == "user-1"
        assert session["vs_brand_id"] == "brand-1"


def test_google_welcome_link_refuses_mismatched_email(app, monkeypatch):
    _configure_google_callback(monkeypatch, google_email="different@example.com")
    monkeypatch.setattr(auth, "_current_user", lambda: {"id": "user-1", "email": "new@example.com"})
    monkeypatch.setattr(auth, "get_db", lambda: pytest.fail("mismatched email must not reach the database update"))
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(
            google_oauth_state="state-1", google_oauth_code_verifier="verifier",
            google_link_source="password_modal", google_link_user_id="user-1",
            google_link_email="new@example.com", google_link_brand_id="brand-1",
        )
    response = client.get("/video_shorts/login/google/callback?state=state-1&code=code")
    assert response.status_code == 302
    assert "setup_password=1" in response.headers["Location"]
    with client.session_transaction() as session:
        assert "different email" in session["vs_password_modal_error"]


def test_my_videos_template_uses_small_modal_not_large_cards():
    source = open("app/video_shorts/templates/my_videos.html", encoding="utf-8").read()
    assert "Welcome to Minti Studio!" not in source
    assert "Ready for us to post these?" not in source
    assert "Create a password to come back to your Shorts anytime." in source
    assert "mv-password-modal-panel" in source
    assert "mv-password-modal-backdrop { position: absolute; inset: 0; z-index: 0;" in source
    assert "mv-password-modal-title" in source
    assert "text-transform: none;" in source
    assert "align-items: end" in source
    assert "window.setTimeout(() => openPasswordModal('modal'), 1000)" in source

