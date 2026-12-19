from __future__ import annotations

from email import policy
from email.parser import BytesParser
from datetime import datetime, timezone

import pytest
from flask import Flask, g
from werkzeug.exceptions import Forbidden

from app.video_shorts import video_shorts_bp
from app.video_shorts.routes import generation
from app.video_shorts.services import customer_short_notifications as notifications
from app.video_shorts.services import email_verification
from app.video_shorts.services import outreach_email_send


class _AuditConnection:
    def __init__(self):
        self.inserts = []

    def execute(self, sql, params=None):
        self.inserts.append((sql, params or []))
        return self

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None


@pytest.fixture()
def app():
    test_app = Flask(__name__)
    test_app.secret_key = "test-secret"
    test_app.config["BASE_URL"] = "https://mintistudio.com"
    test_app.register_blueprint(video_shorts_bp, url_prefix="/video_shorts")
    return test_app


@pytest.mark.parametrize("connected,video_pk", [(True, 7923), (False, 7943)])
def test_mocked_smtp_through_real_handler_renders_both_variants(app, monkeypatch, connected, video_pk, capsys):
    scope = {"owner_user_id": "owner-1", "brand_id": "brand-1", "acting_admin_id": "admin-1"}
    payload = {
        "recipient": "customer@example.com",
        "first_name": "Shelley" if connected else "Matt",
        "video_title": "A useful long-form customer video",
        "short_titles": [
            {"title": "A clean opening", "state": "published", "scheduled_at": None},
            {
                "title": "The key takeaway",
                "state": "scheduled",
                "scheduled_at": datetime(2026, 11, 9, 8, tzinfo=timezone.utc),
            },
        ],
        "youtube_connected": connected,
        "last_notified_at": None,
    }
    audit = _AuditConnection()
    smtp_calls = {}
    monkeypatch.setattr(generation, "_require_customer_notification_scope", lambda _brand, _pk: scope)
    monkeypatch.setattr(generation, "_resolve_customer_notification_payload", lambda _scope, _pk: payload)
    monkeypatch.setattr(generation, "get_db", lambda: audit)

    monkeypatch.setenv("CUSTOMER_NOTIFY_MAILER", "zoho")
    monkeypatch.setattr(
        outreach_email_send,
        "_zoho_smtp_settings",
        lambda: {"host": "smtp.zoho.com", "port": 465, "user": "info@mintistudio.com", "password": "app-password"},
    )

    class FakeSmtp:
        def __init__(self, host, port, **kwargs):
            smtp_calls.update(host=host, port=port, kwargs=kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def login(self, user, password):
            smtp_calls.update(login_user=user, login_password=password)

        def sendmail(self, from_addr, to_addrs, raw_message):
            smtp_calls.update(from_addr=from_addr, to_addrs=to_addrs, raw_message=raw_message)
            return {}

    monkeypatch.setattr(outreach_email_send.smtplib, "SMTP_SSL", FakeSmtp)
    path = f"/video_shorts/admin/operation/customer/brand-1/video/{video_pk}/notify"
    with app.test_request_context(path, method="POST", json={"personal_note": "Thanks for the great source video."}):
        g.vs_current_user = {"id": "admin-1", "role": "admin"}
        response = generation.admin_operation_notify_customer("brand-1", video_pk)
    assert response.status_code == 200
    message = BytesParser(policy=policy.default).parsebytes(smtp_calls["raw_message"])
    html_body = message.get_body(preferencelist=("html",)).get_content()
    assert smtp_calls["host"] == "smtp.zoho.com"
    assert smtp_calls["port"] == 465
    assert smtp_calls["login_user"] == "info@mintistudio.com"
    assert smtp_calls["from_addr"] == "info@mintistudio.com"
    assert smtp_calls["to_addrs"] == ["customer@example.com"]
    assert message["From"].addresses[0].addr_spec == "info@mintistudio.com"
    assert message["From"].addresses[0].display_name == "Minti Studio"
    assert message["Reply-To"].addresses[0].addr_spec == "info@mintistudio.com"
    assert message["To"].addresses[0].addr_spec == "customer@example.com"
    assert str(message["Message-ID"]).endswith("@mintistudio.com>")
    assert str(message["Subject"]) == "2 new Shorts are ready"
    assert "See your Shorts" in html_body
    assert "admin" not in html_body.lower()
    expected = "1 is already live" if connected else "Watch them and download"
    assert expected in html_body
    assert "reviewed by our team" not in html_body
    assert "A clean opening" not in html_body
    assert "The key takeaway" not in html_body
    assert "— The Minti Studio team" in html_body
    assert audit.inserts
    audit_params = audit.inserts[-1][1]
    assert audit_params[-3] == str(message["Message-ID"])
    assert audit_params[-2] is None
    click_token = audit_params[-1]
    assert len(click_token) >= 40
    assert "customer" not in click_token
    assert f"/video_shorts/n/{click_token}" in html_body
    print(f"\n--- {'CONNECTED' if connected else 'NOT CONNECTED'} HTML ({video_pk}) ---\n{html_body}")
    assert expected in capsys.readouterr().out


def test_customer_notify_resend_is_explicit_rollback(monkeypatch):
    captured = {}
    monkeypatch.setenv("CUSTOMER_NOTIFY_MAILER", "resend")

    def fake_resend(**kwargs):
        captured.update(kwargs)
        return {"request_id": "resend-id"}

    monkeypatch.setattr(email_verification, "send_resend_email", fake_resend)
    result = notifications.send_customer_notification_email(
        to_email="customer@example.com", subject="Ready", html_body="<p>Ready</p>", text_body="Ready"
    )
    assert result["transport"] == "resend"
    assert captured["reply_to_email"] == "info@mintistudio.com"


def test_customer_notify_mailer_defaults_to_zoho(monkeypatch):
    monkeypatch.delenv("CUSTOMER_NOTIFY_MAILER", raising=False)
    assert notifications.customer_notify_mailer() == "zoho"


def test_customer_notify_from_name_is_configurable(monkeypatch):
    monkeypatch.delenv("CUSTOMER_NOTIFY_FROM_NAME", raising=False)
    assert notifications.customer_notify_from_name() == "Minti Studio"
    monkeypatch.setenv("CUSTOMER_NOTIFY_FROM_NAME", "  Customer   Success  ")
    assert notifications.customer_notify_from_name() == "Customer Success"


def test_smtp_failure_is_logged_and_returned_without_success_state(app, monkeypatch):
    scope = {"owner_user_id": "owner-1", "brand_id": "brand-1", "acting_admin_id": "admin-1"}
    payload = {
        "recipient": "customer@example.com", "first_name": "Matt", "video_title": "Source",
        "short_titles": ["Ready Short"], "youtube_connected": False, "last_notified_at": None,
    }
    audit = _AuditConnection()
    monkeypatch.setattr(generation, "_require_customer_notification_scope", lambda _brand, _pk: scope)
    monkeypatch.setattr(generation, "_resolve_customer_notification_payload", lambda _scope, _pk: payload)
    monkeypatch.setattr(generation, "get_db", lambda: audit)
    monkeypatch.setenv("CUSTOMER_NOTIFY_MAILER", "zoho")
    monkeypatch.setattr(outreach_email_send, "send_zoho_email", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("authentication failed")))
    with app.test_request_context("/notify", method="POST", json={}):
        g.vs_current_user = {"id": "admin-1", "role": "admin"}
        response, status = generation.admin_operation_notify_customer("brand-1", 7943)
    assert status == 502
    assert "Zoho SMTP failed: authentication failed" in response.get_json()["message"]
    assert audit.inserts[-1][1][-3] is None
    assert audit.inserts[-1][1][-2] == "Zoho SMTP failed: authentication failed"
    assert len(audit.inserts[-1][1][-1]) >= 40


def test_notification_brand_mismatch_fails_closed_with_403(app, monkeypatch):
    monkeypatch.setattr(
        generation,
        "_require_admin_operation_scope",
        lambda **_kwargs: {"owner_user_id": "owner-1", "brand_id": "brand-1", "acting_admin_id": "admin-1"},
    )

    class _ReadConnection:
        def execute(self, *_args, **_kwargs):
            return self

        def fetchone(self):
            return None

        def close(self):
            return None

    monkeypatch.setattr(generation, "get_db_readonly", _ReadConnection)
    with app.test_request_context("/video_shorts/admin/operation/customer/brand-1/video/9/notify"):
        g.vs_current_user = {"id": "admin-1", "role": "admin"}
        with pytest.raises(Forbidden):
            generation._require_customer_notification_scope("brand-1", 9)


def test_notification_non_admin_is_403(app):
    with app.test_request_context("/video_shorts/admin/operation/customer/brand-1/video/9/notify"):
        g.vs_current_user = {"id": "member-1", "role": "member"}
        with pytest.raises(Forbidden):
            generation._require_customer_notification_scope("brand-1", 9)


def test_email_content_and_note_limit():
    email = notifications.build_customer_shorts_email(
        first_name="Matt",
        video_title="A very useful video",
        short_titles=["First", "Second"],
        youtube_connected=False,
        tracking_url="https://mintistudio.com/video_shorts/n/test-token",
        personal_note="Nice work.",
    )
    assert email["subject"] == "2 new Shorts are ready"
    assert "Nice work." in email["html"]
    assert "— The Minti Studio team" in email["text"]
    assert "See your Shorts" in email["html"]
    assert "/video_shorts/n/test-token" in email["html"]
    assert "First" not in email["html"]
    assert "Second" not in email["html"]
    assert "reviewed by our team" not in email["text"]
    assert "Your video is now 2 Shorts:" in email["html"]
    assert "<strong>A very useful video</strong>" in email["html"]
    assert "'A very useful video'" not in email["html"]
    with pytest.raises(ValueError):
        notifications.normalize_personal_note("x" * 301)


@pytest.mark.parametrize("is_new_user", [False, True])
def test_email_uses_singular_short_copy(is_new_user):
    email = notifications.build_customer_shorts_email(
        first_name="Joyce", video_title="Source", short_titles=["Only Short"],
        youtube_connected=False, tracking_url="https://mintistudio.com/video_shorts/n/token",
        is_new_user=is_new_user,
    )
    assert email["subject"] == "1 new Short is ready"
    assert "is now 1 Short" in email["text"]
    assert "is now 1 Short" in email["html"]
    assert "1 Shorts" not in email["text"]


def test_email_adds_niche_link_only_when_supplied():
    without_niche = notifications.build_customer_shorts_email(
        first_name="Matt", video_title="Source", short_titles=["First"],
        youtube_connected=True, tracking_url="https://mintistudio.com/video_shorts/n/token",
    )
    with_niche = notifications.build_customer_shorts_email(
        first_name="Matt", video_title="Source", short_titles=["First"],
        youtube_connected=True, tracking_url="https://mintistudio.com/video_shorts/n/token",
        niche_url="https://mintistudio.com/video_shorts/niche",
    )
    assert "See what's working in your niche this week" not in without_niche["text"]
    assert "See what's working in your niche this week: https://mintistudio.com/video_shorts/niche" in with_niche["text"]
    assert "https://mintistudio.com/video_shorts/niche" in with_niche["html"]


def test_new_user_email_has_exact_subject_and_one_click_copy():
    email = notifications.build_customer_shorts_email(
        first_name="Joyce", video_title="A source video", short_titles=["One", "Two"],
        youtube_connected=False, tracking_url="https://mintistudio.com/video_shorts/n/new-token",
        is_new_user=True, personal_note="Welcome aboard.",
    )
    assert email["subject"] == "Your Shorts are ready"
    assert 'Your video "A source video" is now 2 Shorts, and your Minti Studio account is ready.' in email["text"]
    assert "One click signs you in. No password needed." in email["text"]
    assert "• Watch and download your Shorts" in email["text"]
    assert "• Connect YouTube, and we'll post them for you" in email["text"]
    assert "Next time, sign in with Google or set a password from your account." in email["text"]
    assert "See your Shorts" in email["html"]
    assert "Welcome aboard." in email["html"]


def test_existing_disconnected_email_has_connect_button_and_niche_copy():
    email = notifications.build_customer_shorts_email(
        first_name="Matt", video_title="Source", short_titles=["One"],
        youtube_connected=False, tracking_url="https://mintistudio.com/video_shorts/n/token",
        connect_url="https://mintistudio.com/video_shorts/n/token?connect_youtube=1",
        niche_url="https://mintistudio.com/video_shorts/niche",
    )
    assert ">See your Shorts<" in email["html"]
    assert ">Connect YouTube<" in email["html"]
    assert "Once connected, you'll also see each week where your channel stands in your niche" in email["text"]
    assert "See what's working in your niche this week" in email["text"]


def test_email_video_title_removes_pipe_suffix_and_truncates_at_word_boundary():
    assert notifications.shorten_video_title_for_email(
        "5 Haftada 14 Kilo Verdi! Gerçek Bir Değişim Hikayesi | Prof. Dr. Osman Karakaya"
    ) == "5 Haftada 14 Kilo Verdi! Gerçek Bir Değişim Hikayesi"
    shortened = notifications.shorten_video_title_for_email(
        "This is a deliberately long customer video title that should stop cleanly at the final complete word"
    )
    assert shortened == "This is a deliberately long customer video title that should stop…"
    assert len(shortened) <= 70


def test_notification_click_records_first_click_and_count_then_redirects(app, monkeypatch):
    class ClickConnection:
        def __init__(self):
            self.first_clicked_at = None
            self.click_count = 0
            self.commits = 0

        def execute(self, sql, params=None):
            if "SELECT n.owner_user_id" in sql:
                self.row = (
                    "owner-1", "brand-1", 22, "customer@example.com",
                    datetime.now(timezone.utc), "password-hash", None,
                ) if params == ["known-token"] else None
                return self
            assert "first_clicked_at = COALESCE" in sql
            assert "click_count = COALESCE" in sql
            if params == ["known-token"]:
                self.first_clicked_at = self.first_clicked_at or "2026-11-05T12:00:00Z"
                self.click_count += 1
            return self

        def fetchone(self):
            return getattr(self, "row", None)

        def commit(self):
            self.commits += 1

        def rollback(self):
            raise AssertionError("click tracking should not roll back")

        def close(self):
            return None

    conn = ClickConnection()
    monkeypatch.setattr(generation, "get_db", lambda: conn)
    client = app.test_client()
    for token in ("known-token", "known-token", "unknown-token"):
        response = client.get(f"/video_shorts/n/{token}")
        if token == "unknown-token":
            assert response.status_code == 410
        else:
            assert response.status_code == 302
            assert "/video_shorts/my-videos?notification=known-token" in response.headers["Location"]
    assert conn.first_clicked_at == "2026-11-05T12:00:00Z"
    assert conn.click_count == 2
    assert conn.commits == 2


@pytest.mark.parametrize("password_hash,google_sub", [("hash", None), (None, "google-123")])
def test_credentialed_customer_notification_uses_normal_login_path(app, monkeypatch, password_hash, google_sub):
    class Connection:
        def execute(self, sql, params=None):
            self.row = (
                "owner-1", "brand-1", 22, "customer@example.com",
                datetime.now(timezone.utc), password_hash, google_sub,
            ) if "SELECT n.owner_user_id" in sql else None
            return self
        def fetchone(self): return self.row
        def commit(self): return None
        def rollback(self): return None
        def close(self): return None
    monkeypatch.setattr(generation, "get_db", Connection)
    response = app.test_client().get("/video_shorts/n/credential-token")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/video_shorts/my-videos?notification=credential-token")


def test_new_customer_notification_mints_one_time_onboarding_link(app, monkeypatch):
    class Connection:
        def execute(self, sql, params=None):
            self.row = (
                "owner-1", "brand-1", 22, "new@example.com",
                datetime.now(timezone.utc), None, None,
            ) if "SELECT n.owner_user_id" in sql else None
            return self
        def fetchone(self): return self.row
        def commit(self): return None
        def rollback(self): return None
        def close(self): return None
    monkeypatch.setattr(generation, "get_db", Connection)
    monkeypatch.setattr(generation, "mint_onboarding_magic_link", lambda **kwargs: {
        "url": "https://mintistudio.com/video_shorts/onboard/fresh-token"
    })
    response = app.test_client().get("/video_shorts/n/new-token?connect_youtube=1")
    assert response.status_code == 302
    location = response.headers["Location"]
    assert "/video_shorts/onboard/fresh-token?" in location
    assert "landing=my_videos" in location
    assert "notification=new-token" in location
    assert "connect_youtube=1" in location


def test_notify_preview_labels_new_user_version(app, monkeypatch):
    monkeypatch.setattr(generation, "_require_customer_notification_scope", lambda *_args: {
        "owner_user_id": "owner-1", "brand_id": "brand-1", "acting_admin_id": "admin-1"
    })
    monkeypatch.setattr(generation, "_resolve_customer_notification_payload", lambda *_args: {
        "recipient": "new@example.com", "first_name": "Joyce", "video_title": "Source",
        "short_titles": [{"title": "Ready Short", "state": "unscheduled"}], "youtube_connected": False,
        "last_notified_at": None, "is_new_user": True, "has_niche": False,
    })
    with app.test_request_context("/notify", method="GET"):
        g.vs_current_user = {"id": "admin-1", "role": "admin"}
        response = generation.admin_operation_notify_customer("brand-1", 22)
    payload = response.get_json()
    assert payload["email_version"] == "New user email — one-click sign-in"
    assert payload["subject"] == "1 new Short is ready"


def test_click_tokens_are_random_and_contain_no_recipient_data():
    first = notifications.generate_click_token()
    second = notifications.generate_click_token()
    assert first != second
    assert len(first) >= 40
    assert "@" not in first


@pytest.mark.parametrize(
    "states,expected",
    [
        (["published", "published"], "They're already live on your channel."),
        (["scheduled", "scheduled"], "No action needed. They'll go out on your channel on the scheduled dates."),
        (["published", "scheduled", "scheduled"], "1 is already live, and the other 2 will go out on the scheduled dates."),
        (["unscheduled", "scheduled"], "No action needed. We'll schedule them on your channel shortly."),
        (["published", "unscheduled"], "1 is already live. No action needed. We'll schedule the unscheduled Shorts on your channel shortly."),
    ],
)
def test_connected_delivery_sentence_matches_reality(states, expected):
    items = [{"title": f"Short {index}", "state": state} for index, state in enumerate(states)]
    assert notifications.connected_delivery_sentence(items) == expected


def test_delivery_loader_combines_all_platform_rows_with_tenant_scope():
    class Result:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

    class Connection:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params=None):
            self.calls.append((sql, params or []))
            if "FROM shorts_generated_videos" in sql:
                return Result([
                    ("Instagram live", "ig.mp4", '{"plan_index": 1}', "ready", None, None, None, None, None, None),
                    ("Facebook scheduled", "fb.mp4", '{"plan_index": 2}', "ready", None, None, None, None, None, None),
                    ("TikTok live", "tt.mp4", '{"plan_index": 3}', "ready", None, None, None, None, None, None),
                    ("YouTube scheduled", "yt.mp4", '{"plan_index": 4}', "ready", None, None, None, None, None, None),
                ])
            if "FROM shorts_instagram_queue" in sql:
                return Result([("ig.mp4", "1", "published", None, "2026-11-05T08:00:00Z")])
            if "FROM shorts_facebook_queue" in sql:
                return Result([("fb.mp4", "2", "pending", "2026-11-10T08:00:00Z", None)])
            if "FROM shorts_tiktok_queue" in sql:
                return Result([("tt.mp4", "3", "published", None, "2026-11-05T08:00:00Z")])
            if "FROM shorts_youtube_schedules" in sql:
                return Result([('{"filename":"yt.mp4","plan_index":4}', "pending", datetime(2026, 11, 12, 8), None)])
            raise AssertionError(sql)

    conn = Connection()
    items = notifications.load_video_short_delivery_items(
        conn, video_pk=22, source_video_id="source-22", owner_user_id="owner-1", brand_id="brand-1"
    )
    assert [item["state"] for item in items] == ["published", "scheduled", "published", "scheduled"]
    assert notifications.short_delivery_label(items[1]) == "Facebook scheduled · Nov 10"
    assert notifications.short_delivery_label(items[3]) == "YouTube scheduled · Nov 12"
    queue_calls = [params for sql, params in conn.calls if "_queue" in sql or "youtube_schedules" in sql]
    assert all("owner-1" in params and "brand-1" in params for params in queue_calls)


def test_customer_first_name_skips_honorific(app, monkeypatch):
    scope = {"owner_user_id": "owner-1", "brand_id": "brand-1"}
    monkeypatch.setattr(
        generation,
        "_require_active_customer_workspace",
        lambda _scope: {"account_email": "shelley@example.com", "account_name": "Dr. Shelley Meyer"},
    )

    class _Rows:
        def __init__(self):
            self.query = ""

        def execute(self, sql, _params=None):
            self.query = sql
            return self

        def fetchone(self):
            if "SELECT title" in self.query:
                return ("Source video", "source-id")
            if "SELECT sent_at" in self.query:
                return None
            return None

        def fetchall(self):
            return [("A ready Short",)]

        def close(self):
            return None

    monkeypatch.setattr(generation, "get_db_readonly", _Rows)
    monkeypatch.setattr(
        notifications,
        "load_video_short_delivery_items",
        lambda *_args, **_kwargs: [{"title": "A ready Short", "state": "unscheduled", "scheduled_at": None}],
    )
    from app.video_shorts.services import youtube_token_store
    monkeypatch.setattr(youtube_token_store, "get_youtube_connection", lambda *_args: {"reauth_required": False})
    with app.test_request_context("/"):
        payload = generation._resolve_customer_notification_payload(scope, 7923)
    assert payload["first_name"] == "Shelley"
