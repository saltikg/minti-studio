from __future__ import annotations

import io
import json
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4


def _ensure_module(name: str) -> ModuleType:
    module = sys.modules.get(name)
    if isinstance(module, ModuleType):
        return module
    module = ModuleType(name)
    sys.modules[name] = module
    return module


dotenv_module = _ensure_module("dotenv")
dotenv_module.load_dotenv = lambda *args, **kwargs: None

google_auth_oauthlib_module = _ensure_module("google_auth_oauthlib")
google_auth_oauthlib_flow_module = _ensure_module("google_auth_oauthlib.flow")
google_auth_oauthlib_flow_module.Flow = type("Flow", (), {})
google_auth_oauthlib_module.flow = google_auth_oauthlib_flow_module

google_oauth2_module = _ensure_module("google.oauth2")
google_oauth2_id_token_module = _ensure_module("google.oauth2.id_token")
google_oauth2_id_token_module.verify_oauth2_token = lambda *args, **kwargs: {}
google_oauth2_credentials_module = _ensure_module("google.oauth2.credentials")
google_oauth2_credentials_module.Credentials = type("Credentials", (), {})
google_oauth2_module.id_token = google_oauth2_id_token_module
google_oauth2_module.credentials = google_oauth2_credentials_module

google_auth_module = _ensure_module("google.auth")
google_auth_exceptions_module = _ensure_module("google.auth.exceptions")
google_auth_exceptions_module.RefreshError = type("RefreshError", (Exception,), {})
google_auth_exceptions_module.TransportError = type("TransportError", (Exception,), {})
google_auth_transport_module = _ensure_module("google.auth.transport")
google_auth_transport_requests_module = _ensure_module("google.auth.transport.requests")
google_auth_transport_requests_module.Request = type("Request", (), {})
google_auth_module.exceptions = google_auth_exceptions_module
google_auth_module.transport = google_auth_transport_module
google_auth_transport_module.requests = google_auth_transport_requests_module

googleapiclient_module = _ensure_module("googleapiclient")
googleapiclient_discovery_module = _ensure_module("googleapiclient.discovery")
googleapiclient_discovery_module.build = lambda *args, **kwargs: None
googleapiclient_http_module = _ensure_module("googleapiclient.http")
googleapiclient_http_module.MediaFileUpload = type("MediaFileUpload", (), {})
googleapiclient_module.discovery = googleapiclient_discovery_module
googleapiclient_module.http = googleapiclient_http_module

stripe_module = _ensure_module("stripe")
stripe_module.Customer = type("Customer", (), {"create": staticmethod(lambda *args, **kwargs: None)})
stripe_module.Subscription = type(
    "Subscription",
    (),
    {
        "retrieve": staticmethod(lambda *args, **kwargs: None),
        "modify": staticmethod(lambda *args, **kwargs: None),
    },
)
stripe_module.checkout = SimpleNamespace(
    Session=type(
        "Session",
        (),
        {
            "create": staticmethod(lambda *args, **kwargs: None),
            "retrieve": staticmethod(lambda *args, **kwargs: None),
        },
    )
)
stripe_module.billing_portal = SimpleNamespace(
    Session=type("Session", (), {"create": staticmethod(lambda *args, **kwargs: None)})
)

requests_module = _ensure_module("requests")
requests_module.Response = type("Response", (), {})
requests_module.RequestException = type("RequestException", (Exception,), {})
requests_module.get = lambda *args, **kwargs: None
requests_module.post = lambda *args, **kwargs: None
requests_module.delete = lambda *args, **kwargs: None
requests_module.request = lambda *args, **kwargs: None

boto3_module = _ensure_module("boto3")
boto3_module.client = lambda *args, **kwargs: None
boto3_module.resource = lambda *args, **kwargs: None

botocore_module = _ensure_module("botocore")
botocore_exceptions_module = _ensure_module("botocore.exceptions")
botocore_exceptions_module.ClientError = type("ClientError", (Exception,), {})
botocore_module.exceptions = botocore_exceptions_module


from app import create_app
from app.video_shorts.routes import auth as auth_routes
from app.video_shorts.routes import quick_short as quick_short_routes
from app.video_shorts.services import db as db_service
from app.video_shorts.services import usage_metering
from app.video_shorts.services.free_tool_pending import PENDING_FREE_TOOL_SESSION_KEY
from app.video_shorts.services.quick_short_flow import create_session, ensure_quick_short_schema


def _configure_duckdb(monkeypatch, tmp_path, filename: str) -> None:
    db_path = tmp_path / filename
    monkeypatch.setattr(db_service, "VIDEO_SHORTS_DB_BACKEND", "duckdb")
    monkeypatch.setattr(db_service, "VIDEO_SHORTS_DB", str(db_path))


def _insert_user(user_id: str, *, email: str, plan_id: str = "plan_free", google_sub: str | None = None) -> None:
    conn = db_service.get_db()
    try:
        usage_metering.ensure_usage_metering_schema(conn)
        ensure_quick_short_schema(conn)
        conn.execute(
            """
            INSERT INTO shorts_users (id, name, email, username, role, plan_id, google_sub, email_verified)
            VALUES (?, ?, ?, ?, 'member', ?, ?, TRUE)
            """,
            [user_id, "Test User", email, email, plan_id, google_sub],
        )
        conn.commit()
    finally:
        conn.close()


def test_forgot_password_email_query_prefills_without_redirect_and_escapes_html():
    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()

    response = client.get("/video_shorts/forgot-password?email=Test%40Example.com")

    assert response.status_code == 200
    assert b'value="test@example.com"' in response.data

    injection_response = client.get("/video_shorts/forgot-password?email=%22%3E%3Cscript%3E")

    assert injection_response.status_code == 200
    assert b'value=""><script>' not in injection_response.data
    assert b'value="&#34;&gt;&lt;script&gt;"' in injection_response.data


def test_forgot_password_subtitle_uses_auth_secondary_text_color():
    template = (
        Path(__file__).resolve().parents[2]
        / "app/video_shorts/templates/vs_forgot_password.html"
    ).read_text(encoding="utf-8")

    subtitle = "Enter your email and we'll send you a reset link if an account exists."
    assert f'<p class="text-center mb-4">{subtitle}</p>' in template


def test_register_page_and_post_are_blocked_when_signups_disabled(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "signup_blocked.duckdb")
    monkeypatch.setenv("SIGNUPS_ENABLED", "false")

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()

    response = client.get("/video_shorts/register")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert "We&#39;re at capacity right now" in page
    assert "Create your account" in page
    assert "<form method=\"post\">" not in page

    post_response = client.post(
        "/video_shorts/register",
        data={
            "email": "new@example.com",
            "password": "102030Aa@@",
            "password_confirm": "102030Aa@@",
        },
    )
    assert post_response.status_code == 403
    post_page = post_response.get_data(as_text=True)
    assert "We&#39;re at capacity right now" in post_page


def test_password_signup_records_first_touch_attribution(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "signup_attribution.duckdb")
    monkeypatch.setenv("SIGNUPS_ENABLED", "true")
    monkeypatch.setattr(auth_routes, "_verify_turnstile_or_fail", lambda: True)
    monkeypatch.setattr(auth_routes, "send_verification_email", lambda **kwargs: None)
    monkeypatch.setattr(auth_routes, "create_brand_record", lambda *args, **kwargs: {"id": "brand-test"})

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    first = client.get(
        "/?utm_source=test_attr&utm_medium=check&utm_campaign=first",
        headers={"Referer": "https://chatgpt.com/c/example?secret=not-stored"},
    )
    assert first.status_code in {200, 301, 302}
    assert "utm_source=test_attr" in first.headers.get("Location", "")
    assert "utm_medium=check" in first.headers.get("Location", "")
    client.get("/video_shorts/?utm_source=overwrite&utm_medium=wrong")

    email = "signup-attribution@example.com"
    response = client.post(
        "/video_shorts/register",
        data={
            "email": email,
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/video_shorts/register/check-email")
    assert email not in response.headers["Location"]
    check_email_page = client.get(response.headers["Location"])
    assert check_email_page.status_code == 200
    check_email_html = check_email_page.get_data(as_text=True)
    assert "si••" in check_email_html
    assert "@example.com" in check_email_html
    assert "gtag('consent', 'default'" in check_email_html
    assert "region: mintiConsentRegion" in check_email_html
    assert "wait_for_update" not in check_email_html
    assert "page_location: mintiSanitizedPageLocation()" in check_email_html
    assert "data-ga-consent-banner" not in check_email_html
    assert '"name": "sign_up"' in check_email_html
    assert '"method": "email"' in check_email_html
    second_check_email_page = client.get(response.headers["Location"])
    assert '"name": "sign_up"' not in second_check_email_page.get_data(as_text=True)

    conn = db_service.get_db()
    try:
        row = conn.execute(
            """
            SELECT ue.metadata
            FROM user_events ue
            JOIN shorts_users u ON CAST(u.id AS VARCHAR) = CAST(ue.user_id AS VARCHAR)
            WHERE lower(u.email) = lower(?) AND ue.event_name = 'signup'
            ORDER BY ue.created_at ASC
            LIMIT 1
            """,
            [email],
        ).fetchone()
    finally:
        conn.close()
    metadata = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    assert metadata["utm_source"] == "test_attr"
    assert metadata["utm_medium"] == "check"
    assert metadata["utm_campaign"] == "first"
    assert metadata["referrer_host"] == "chatgpt.com"
    assert metadata["landing_path"].startswith("/?utm_source=test_attr")
    assert "secret" not in json.dumps(metadata)
    assert metadata["first_seen_at"]


def test_resend_verification_rate_limit_shows_countdown(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "resend_verification_countdown.duckdb")
    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    email = f"missing-{uuid4()}@example.com"

    first = client.post(
        "/video_shorts/verification/resend",
        data={"email": email, "context": "login"},
    )
    assert first.status_code == 302
    second = client.post(
        "/video_shorts/verification/resend",
        data={"email": email, "context": "login"},
    )

    assert second.status_code == 429
    page = second.get_data(as_text=True)
    assert "You can resend in" in page
    assert 'data-resend-verification' in page
    assert 'data-resend-retry-after="0"' not in page


def test_existing_google_user_can_sign_in_when_signups_disabled(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "google_existing_user.duckdb")
    monkeypatch.setenv("SIGNUPS_ENABLED", "no")
    monkeypatch.setattr(auth_routes, "GOOGLE_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setattr(auth_routes, "GOOGLE_OAUTH_CLIENT_SECRET", "client-secret")

    user_id = str(uuid4())
    email = "existing@example.com"
    _insert_user(user_id, email=email, plan_id="plan_free")

    class _FakeFlow:
        def __init__(self):
            self.code_verifier = "verifier"
            self.credentials = SimpleNamespace(id_token="token")

        def fetch_token(self, authorization_response):
            return None

    monkeypatch.setattr(auth_routes, "_build_google_flow", lambda state=None: _FakeFlow())
    monkeypatch.setattr(
        auth_routes,
        "ensure_brand_for_user",
        lambda *args, **kwargs: {"id": "brand-1"},
    )
    monkeypatch.setattr(
        auth_routes.id_token,
        "verify_oauth2_token",
        lambda *args, **kwargs: {"sub": "google-sub-1", "email": email, "name": "Existing User"},
    )

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["google_oauth_state"] = "state-123"
        session["google_oauth_code_verifier"] = "verifier"
        session["google_login_next"] = "/video_shorts/channels"

    response = client.get("/video_shorts/login/google/callback?state=state-123&code=test-code")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/video_shorts/channels")
    session_cookie = SimpleCookie()
    session_cookie.load(response.headers["Set-Cookie"])
    cookie = session_cookie[app.config["SESSION_COOKIE_NAME"]]
    assert cookie["secure"]
    assert cookie["httponly"]
    assert cookie["samesite"] == "Lax"
    expires_at = parsedate_to_datetime(cookie["expires"])
    lifetime = expires_at - datetime.now(timezone.utc)
    assert 59 <= lifetime.days <= 60
    with client.session_transaction() as session:
        assert session["vs_user_id"] == user_id
        assert session.permanent is True

    conn = db_service.get_db()
    try:
        row = conn.execute("SELECT google_sub FROM shorts_users WHERE id = ?", [user_id]).fetchone()
    finally:
        conn.close()
    assert row[0] == "google-sub-1"


def test_pending_free_tool_url_survives_google_signup(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "google_pending_free_tool.duckdb")
    monkeypatch.setenv("SIGNUPS_ENABLED", "true")
    monkeypatch.setattr(auth_routes, "GOOGLE_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setattr(auth_routes, "GOOGLE_OAUTH_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(auth_routes, "ensure_brand_for_user", lambda *args, **kwargs: {"id": "brand-1"})
    monkeypatch.setattr(auth_routes, "send_membership_activated_emails", lambda **kwargs: None)

    class _FakeFlow:
        def __init__(self):
            self.code_verifier = "verifier"
            self.credentials = SimpleNamespace(id_token="token")

        def authorization_url(self, prompt):
            return "https://accounts.example.test/authorize", "state-123"

        def fetch_token(self, authorization_response):
            return None

    monkeypatch.setattr(auth_routes, "_build_google_flow", lambda state=None: _FakeFlow())
    monkeypatch.setattr(
        auth_routes.id_token,
        "verify_oauth2_token",
        lambda *args, **kwargs: {
            "sub": "google-pending-sub",
            "email": "google-pending@example.com",
            "name": "Pending Google",
        },
    )

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session[PENDING_FREE_TOOL_SESSION_KEY] = {
            "video_url": "https://www.youtube.com/watch?v=abc12345678",
            "locale": "en",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }

    start = client.get("/video_shorts/login/google")
    assert start.status_code == 302
    with client.session_transaction() as session:
        assert session["google_login_next"] == "/tools/youtube-to-shorts"

    callback = client.get("/video_shorts/login/google/callback?state=state-123&code=test-code")
    assert callback.status_code == 302
    assert callback.headers["Location"].endswith("/tools/youtube-to-shorts")

    conn = db_service.get_db()
    try:
        row = conn.execute(
            "SELECT pending_free_tool_url, pending_free_tool_locale FROM shorts_users WHERE lower(email) = lower(?)",
            ["google-pending@example.com"],
        ).fetchone()
    finally:
        conn.close()
    assert row == ("https://www.youtube.com/watch?v=abc12345678", "en")


def test_pending_free_tool_url_survives_email_verification_and_login(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "email_pending_free_tool.duckdb")
    monkeypatch.setenv("SIGNUPS_ENABLED", "true")
    monkeypatch.setenv("FREE_TOOL_ENABLED", "true")
    monkeypatch.setattr(auth_routes, "_verify_turnstile_or_fail", lambda: True)
    monkeypatch.setattr(auth_routes, "create_brand_record", lambda *args, **kwargs: {"id": "brand-test"})
    monkeypatch.setattr(auth_routes, "ensure_brand_for_user", lambda *args, **kwargs: {"id": "brand-test"})
    monkeypatch.setattr(auth_routes, "send_membership_activated_emails", lambda **kwargs: None)
    verification = {}
    monkeypatch.setattr(
        auth_routes,
        "send_verification_email",
        lambda **kwargs: verification.update(kwargs),
    )

    app = create_app()
    app.secret_key = "test-secret"
    signup_client = app.test_client()
    video_url = "https://www.youtube.com/watch?v=abc12345678"
    with signup_client.session_transaction() as session:
        session[PENDING_FREE_TOOL_SESSION_KEY] = {
            "video_url": video_url,
            "locale": "tr",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }

    response = signup_client.post(
        "/video_shorts/register",
        data={
            "email": "pending-email@example.com",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "next": "/tr/araclar/youtube-shorts",
        },
    )
    assert response.status_code == 302
    assert verification["verify_token"]

    conn = db_service.get_db()
    try:
        pending_row = conn.execute(
            "SELECT pending_free_tool_url, pending_free_tool_locale FROM shorts_users WHERE lower(email) = lower(?)",
            ["pending-email@example.com"],
        ).fetchone()
    finally:
        conn.close()
    assert pending_row == (video_url, "tr")

    other_browser = app.test_client()
    verified = other_browser.get(f"/video_shorts/verify-email?token={verification['verify_token']}")
    assert verified.status_code == 302
    assert "next=/tr/araclar/youtube-shorts" in verified.headers["Location"]

    logged_in = other_browser.post(
        verified.headers["Location"],
        data={
            "username": "pending-email@example.com",
            "password": "StrongPassword123!",
            "next": "/tr/araclar/youtube-shorts",
        },
    )
    assert logged_in.status_code == 302
    assert logged_in.headers["Location"].endswith("/tr/araclar/youtube-shorts")
    with other_browser.session_transaction() as session:
        assert session[PENDING_FREE_TOOL_SESSION_KEY]["video_url"] == video_url

    landing = other_browser.get("/tr/araclar/youtube-shorts")
    assert landing.status_code == 200
    assert video_url in landing.get_data(as_text=True)


def test_direct_upload_rejects_oversized_file_before_temp_write(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "upload_size_limit.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, email="upload@example.com", plan_id="plan_free")

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["vs_user_id"] = user_id

    monkeypatch.setattr(quick_short_routes, "disk_guard_triggered", lambda *args, **kwargs: False)
    monkeypatch.setattr(quick_short_routes, "_declared_upload_size_bytes", lambda upload_file: 3 * 1024 ** 3)
    monkeypatch.setattr(quick_short_routes.tempfile, "NamedTemporaryFile", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("temp file should not be created")))

    response = client.post(
        "/video_shorts/shorts/quick/api/upload/direct",
        data={
            "upload_kind": "video",
            "file": (io.BytesIO(b"x"), "oversized.mp4"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 413
    payload = response.get_json()
    assert "Your Free plan allows up to 2 GB per video." in payload["message"]


def test_upload_complete_rejects_over_duration_before_enqueue_and_deletes_object(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "upload_duration_limit.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, email="duration@example.com", plan_id="plan_free")

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["vs_user_id"] = user_id

    monkeypatch.setattr(quick_short_routes, "disk_guard_triggered", lambda *args, **kwargs: False)

    session_row = create_session(
        user_id=user_id,
        brand_id=None,
        source_type="upload",
        upload_kind="video",
        source_filename="long-video.mp4",
        payload={
            "upload": {
                "video_id": "local_duration_test",
                "source_key": "videos/local_duration_test.mp4",
                "filename": "long-video.mp4",
                "size_bytes": 1024,
                "content_type": "video/mp4",
            }
        },
    )

    deleted_keys: list[str] = []
    enqueued: list[dict] = []

    class _FakeStorage:
        backend_name = "s3"

        def public_url(self, key: str) -> str:
            return f"https://example.test/{key}"

        def delete(self, key: str) -> None:
            deleted_keys.append(key)

        def download_to_temp(self, key: str):
            raise AssertionError("should not download source to EC2 for duration rejection")

    monkeypatch.setattr(quick_short_routes, "get_media_storage", lambda *args, **kwargs: _FakeStorage())
    monkeypatch.setattr(quick_short_routes, "_probe_duration_seconds", lambda *args, **kwargs: 7200)
    monkeypatch.setattr(
        quick_short_routes,
        "enqueue_job",
        lambda *args, **kwargs: enqueued.append({"args": args, "kwargs": kwargs}) or {"job": {"id": "job-1"}},
    )

    response = client.post(
        "/video_shorts/shorts/quick/api/upload/complete",
        json={"session_id": session_row["id"]},
    )
    assert response.status_code == 413
    payload = response.get_json()
    assert "This video is 2h. Your Free plan allows up to 60 minutes per video." == payload["message"]
    assert deleted_keys == ["videos/local_duration_test.mp4"]
    assert enqueued == []


def test_youtube_import_rejects_plan_duration_before_session_creation(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "youtube_duration_limit.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, email="youtube-duration@example.com", plan_id="plan_free")
    monkeypatch.setattr(
        quick_short_routes,
        "fetch_video_metadata",
        lambda video_id: {"video_id": video_id, "title": "Long source", "duration_seconds": 61 * 60},
    )
    monkeypatch.setattr(
        quick_short_routes,
        "create_session",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("session must not be created")),
    )

    app = create_app()
    with app.app_context():
        try:
            quick_short_routes.ingest_youtube_for_user(
                user_id=user_id,
                brand_id=str(uuid4()),
                video_url="https://www.youtube.com/watch?v=quota123456",
            )
        except quick_short_routes.SourceVideoQuotaError as exc:
            assert exc.code == "source_video_too_long"
            assert exc.status_code == 413
            assert str(exc) == "This video is 1h 1m. Your Free plan allows up to 60 minutes per video."
        else:
            raise AssertionError("expected source duration quota rejection")


def test_youtube_import_rejects_monthly_quota_but_allows_short_source(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "youtube_monthly_limit.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, email="youtube-monthly@example.com", plan_id="plan_free")
    usage_metering.add_transcription_minutes(user_id, 55, video_id="prior-source")
    metadata = {"video_id": "quota123456", "title": "Source", "duration_seconds": 10 * 60}
    monkeypatch.setattr(quick_short_routes, "fetch_video_metadata", lambda video_id: dict(metadata, video_id=video_id))

    app = create_app()
    with app.app_context():
        try:
            quick_short_routes.ingest_youtube_for_user(
                user_id=user_id,
                brand_id=str(uuid4()),
                video_url="https://www.youtube.com/watch?v=quota123456",
            )
        except quick_short_routes.SourceVideoQuotaError as exc:
            assert exc.code == "transcription_limit_reached"
            assert "you have 5 minutes of transcription left this month" in str(exc)
        else:
            raise AssertionError("expected monthly transcription quota rejection")

        metadata["duration_seconds"] = 5 * 60
        expected = {"job_id": "short-job"}
        monkeypatch.setattr(
            quick_short_routes,
            "create_youtube_ingest_session_for_user",
            lambda **kwargs: expected,
        )
        assert quick_short_routes.ingest_youtube_for_user(
            user_id=user_id,
            brand_id=str(uuid4()),
            video_url="https://www.youtube.com/watch?v=quota123456",
        ) is expected


def test_youtube_ingest_api_returns_upgrade_link_for_quota_error(monkeypatch):
    user_id = str(uuid4())
    monkeypatch.setattr(quick_short_routes, "_require_quick_user", lambda: ({"id": user_id}, None))
    monkeypatch.setattr(quick_short_routes, "_ensure_quick_schema", lambda: None)
    monkeypatch.setattr(quick_short_routes, "current_brand_id", lambda: "brand-1")
    monkeypatch.setattr(
        quick_short_routes,
        "ingest_youtube_for_user",
        lambda **kwargs: (_ for _ in ()).throw(
            quick_short_routes.SourceVideoQuotaError(
                "This video is 10 minutes, but you have 5 minutes of transcription left this month.",
                code="transcription_limit_reached",
            )
        ),
    )

    app = create_app()
    with app.test_request_context(
        "/video_shorts/shorts/quick/api/ingest-youtube",
        method="POST",
        json={"video_url": "https://www.youtube.com/watch?v=quota123456"},
    ):
        response, status = quick_short_routes.quick_short_ingest_youtube()

    payload = response.get_json()
    assert status == 403
    assert payload["code"] == "transcription_limit_reached"
    assert payload["upgrade_url"].endswith("/video_shorts/shorts/storage/plans")
