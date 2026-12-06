from flask import Flask

from app.video_shorts import video_shorts_bp
from app.video_shorts.services import email_verification


def _app():
    app = Flask(__name__)
    app.config["BASE_URL"] = "https://mintistudio.com"
    app.register_blueprint(video_shorts_bp, url_prefix="/video_shorts")
    return app


def test_welcome_email_uses_autopilot_and_dashboard_copy(monkeypatch):
    captured = {}
    monkeypatch.setattr(email_verification, "send_resend_email", lambda **kwargs: captured.update(kwargs) or {})
    with _app().test_request_context("/", base_url="https://mintistudio.com"):
        email_verification.send_welcome_email(to_email="info@mintistudio.com", recipient_name="Alex")
    assert captured["subject"] == "Welcome to Minti Studio"
    assert "Choose Autopilot: https://mintistudio.com/video_shorts/my-videos?intent=autopilot" in captured["text"]
    assert "Prefer to do it yourself? Paste a video in your dashboard:" in captured["text"]
    assert "— The Minti Studio team" in captured["text"]


def test_autopilot_confirmation_en_copy_and_tr_untouched(monkeypatch):
    sends = []
    monkeypatch.setattr(email_verification, "send_resend_email", lambda **kwargs: sends.append(kwargs) or {})
    with _app().test_request_context("/", base_url="https://mintistudio.com"):
        email_verification.send_autopilot_customer_confirmation_email(
            to_email="info@mintistudio.com", recipient_name="Alex", language="EN",
            set_password_url="https://mintistudio.com/set-password",
        )
        email_verification.send_autopilot_customer_confirmation_email(
            to_email="info@mintistudio.com", recipient_name="Ali", language="TR",
        )
    english, turkish = sends
    assert "Connect: https://mintistudio.com/video_shorts/youtube/connect" in english["text"]
    assert 'under "Your Niche" in your dashboard' in english["text"]
    assert "To set a password for future logins:\nhttps://mintistudio.com/set-password" in english["text"]
    assert "Minti Autopilot için hazırsınız!" in turkish["text"]


def test_autopilot_confirmation_omits_connect_step_after_oauth(monkeypatch):
    captured = {}
    monkeypatch.setattr(email_verification, "send_resend_email", lambda **kwargs: captured.update(kwargs) or {})
    with _app().test_request_context("/", base_url="https://mintistudio.com"):
        email_verification.send_autopilot_customer_confirmation_email(
            to_email="lead@example.com",
            recipient_name="Alex",
            language="EN",
            youtube_connected=True,
        )
    assert "You're all set with Minti Autopilot" in captured["text"]
    assert "Connect:" not in captured["text"]
    assert "connect your YouTube channel" not in captured["text"]
    assert 'under "Your Niche" in your dashboard' in captured["text"]
