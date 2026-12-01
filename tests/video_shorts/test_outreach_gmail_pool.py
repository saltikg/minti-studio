from datetime import date, datetime, timezone
from email import policy
from email.parser import BytesParser
import json

from flask import Flask

from app.video_shorts.services import outreach_email_send


def _accounts_json() -> str:
    return json.dumps(
        [
            {
                "email": "first@example.com",
                "app_password": "aaaa bbbb cccc dddd",
                "warmup_start": "12-1-2026",
            },
            {
                "email": "second@example.com",
                "app_password": "eeee ffff gggg hhhh",
                "warmup_start": "2026-11-24",
            },
        ]
    )


def test_gmail_accounts_and_warmup_caps(monkeypatch):
    monkeypatch.setenv("OUTREACH_GMAIL_ACCOUNTS", _accounts_json())

    accounts = outreach_email_send.outreach_gmail_accounts()

    assert accounts[0]["app_password"] == "aaaabbbbccccdddd"
    assert outreach_email_send.gmail_mailbox_daily_cap(accounts[0], today=date(2026, 12, 1)) == 5
    assert outreach_email_send.gmail_mailbox_daily_cap(accounts[1], today=date(2026, 12, 1)) == 10
    assert outreach_email_send.gmail_mailbox_daily_cap(accounts[1], today=date(2027, 2, 1)) == 25


def test_gmail_pool_rotates_and_skips_capped_mailbox(monkeypatch):
    monkeypatch.setenv("OUTREACH_GMAIL_ACCOUNTS", _accounts_json())

    class Result:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class Conn:
        def execute(self, sql, _params=None):
            if "COUNT(*)" in sql:
                return Result([("first@example.com", 5), ("second@example.com", 2)])
            return Result([("second@example.com",)])

    selected = outreach_email_send._select_gmail_outreach_account(
        Conn(),
        now=datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc),
    )

    assert selected["email"] == "second@example.com"


def test_gmail_smtp_sender_reply_to_and_footer(monkeypatch):
    sent_messages: list[bytes] = []

    class FakeSmtp:
        def __init__(self, host, port, **_kwargs):
            assert host == "smtp.gmail.com"
            assert port == 465

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def login(self, user, password):
            assert user == "first@example.com"
            assert password == "aaaabbbbccccdddd"

        def sendmail(self, from_addr, to_addrs, message):
            assert from_addr == "first@example.com"
            assert to_addrs == ["recipient@example.com"]
            sent_messages.append(message)
            return {}

    monkeypatch.setattr(outreach_email_send.smtplib, "SMTP_SSL", FakeSmtp)
    monkeypatch.setenv("OUTREACH_POSTAL_ADDRESS", "123 Test Street")
    text, html = outreach_email_send._append_outreach_footer(text="Hello", html="<p>Hello</p>")
    outreach_email_send.send_gmail_outreach_email(
        account={
            "email": "first@example.com",
            "app_password": "aaaabbbbccccdddd",
            "warmup_start": date(2026, 12, 1),
        },
        to_email="recipient@example.com",
        subject="Test",
        text=text,
        html=html,
    )

    message = BytesParser(policy=policy.default).parsebytes(sent_messages[0])
    assert str(message["From"].addresses[0]) == "Gokhan Saltik <first@example.com>"
    assert str(message["Reply-To"].addresses[0]) == "first@example.com"
    assert "Minti Studio · 123 Test Street" in message.get_body(preferencelist=("plain",)).get_content()
    assert 'Just reply "no"' in message.get_body(preferencelist=("plain",)).get_content()


def _rendered_outreach(mailbox: str) -> dict:
    return {
        "row": [None] * 13 + [""],
        "recipient_email": "lead@example.com",
        "recipient_name": "Lead",
        "share_url": "https://mintistudio.com/s/test-token",
        "trial_days": 90,
        "video_title": "Video",
        "generated_count": 1,
        "free_tool_url": "https://mintistudio.com/tools/youtube-to-shorts",
        "discovery_signal": {},
        "email": {"key": "FIRST_EN", "language": "EN", "subject": "Test", "text": "Text", "html": "<p>HTML</p>"},
        "emailed_at": None,
        "first_email_template_key": "",
        "followup_sent_at": None,
        "followup_template_key": "",
        "outreach_sending_mailbox": mailbox,
    }


def test_followup_uses_first_email_gmail_mailbox(monkeypatch):
    monkeypatch.setenv("OUTREACH_MAILER", "zoho")
    monkeypatch.setenv("OUTREACH_POSTAL_ADDRESS", "123 Test Street")
    monkeypatch.setenv("OUTREACH_GMAIL_ACCOUNTS", _accounts_json())
    monkeypatch.setattr(
        outreach_email_send,
        "render_share_link_outreach_email",
        lambda *_args, **_kwargs: _rendered_outreach("second@example.com"),
    )
    monkeypatch.setattr(
        outreach_email_send,
        "render_bucket_followup_outreach_email",
        lambda **_kwargs: {"key": "FOLLOWUP_EN", "language": "EN", "subject": "Follow up", "text": "Text", "html": "<p>HTML</p>"},
    )
    sent_from: list[str] = []
    monkeypatch.setattr(
        outreach_email_send,
        "send_gmail_outreach_email",
        lambda **kwargs: sent_from.append(kwargs["account"]["email"]) or {"request_id": "gmail-message-id"},
    )

    result = outreach_email_send.send_share_link_outreach_email(
        object(),
        share_link_id=123,
        stage="followup",
        language="EN",
        recipient_email_override="test@example.com",
        sequence_number=2,
    )

    assert result["ok"] is True
    assert result["transport"] == "gmail"
    assert sent_from == ["second@example.com"]


def test_gmail_send_is_blocked_when_postal_address_is_empty(monkeypatch, caplog):
    monkeypatch.setenv("OUTREACH_MAILER", "gmail")
    monkeypatch.setenv("OUTREACH_POSTAL_ADDRESS", "")
    monkeypatch.setenv("OUTREACH_GMAIL_ACCOUNTS", _accounts_json())
    monkeypatch.setattr(
        outreach_email_send,
        "render_share_link_outreach_email",
        lambda *_args, **_kwargs: _rendered_outreach(""),
    )
    app = Flask(__name__)

    with app.app_context():
        result = outreach_email_send.send_share_link_outreach_email(
            object(),
            share_link_id=456,
            stage="first",
            language="EN",
            recipient_email_override="test@example.com",
        )

    assert result == {
        "ok": False,
        "error": "outreach_postal_address_missing",
        "transport": "gmail",
    }
    assert "OUTREACH_POSTAL_ADDRESS is empty" in caplog.text
