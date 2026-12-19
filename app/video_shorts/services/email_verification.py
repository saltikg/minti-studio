from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from email.utils import formataddr
from typing import Optional
from urllib import error as urllib_error
from urllib import request as urllib_request

from flask import current_app, has_request_context, request, url_for
from app.video_shorts.services.trial_copy import (
    DEFAULT_SHARE_TRIAL_DAYS,
    trial_access_phrase,
)


logger = logging.getLogger(__name__)

VERIFY_TOKEN_TTL_HOURS = 24
VERIFY_RESEND_COOLDOWN_SECONDS = 60
PASSWORD_RESET_TOKEN_TTL_HOURS = 1
PASSWORD_RESET_COOLDOWN_SECONDS = 60
RESEND_API_URL = "https://api.resend.com/emails"


def _resolve_mail_settings() -> tuple[str, str, str]:
    api_key = (os.getenv("RESEND_API_KEY") or "").strip()
    mail_from = (os.getenv("MAIL_FROM") or "").strip()
    reply_to = (os.getenv("MAIL_REPLY_TO") or "").strip()
    if not api_key:
        logger.error("Resend email send aborted: RESEND_API_KEY is not set")
        raise RuntimeError("RESEND_API_KEY is not configured")
    if not mail_from:
        logger.error("Resend email send aborted: MAIL_FROM is not set")
        raise RuntimeError("MAIL_FROM is not configured")
    if not reply_to:
        logger.warning("Resend email send proceeding without MAIL_REPLY_TO")
    return api_key, mail_from, reply_to


def generate_email_verification_token() -> str:
    return secrets.token_urlsafe(32)


def hash_email_verification_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def verification_token_expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=VERIFY_TOKEN_TTL_HOURS)


def password_reset_token_expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=PASSWORD_RESET_TOKEN_TTL_HOURS)


def verification_resend_allowed_at(sent_at: Optional[datetime]) -> Optional[datetime]:
    if not sent_at:
        return None
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    return sent_at + timedelta(seconds=VERIFY_RESEND_COOLDOWN_SECONDS)


def password_reset_allowed_at(sent_at: Optional[datetime]) -> Optional[datetime]:
    if not sent_at:
        return None
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    return sent_at + timedelta(seconds=PASSWORD_RESET_COOLDOWN_SECONDS)


def can_resend_verification(sent_at: Optional[datetime]) -> tuple[bool, int]:
    allowed_at = verification_resend_allowed_at(sent_at)
    if not allowed_at:
        return True, 0
    remaining = int((allowed_at - datetime.now(timezone.utc)).total_seconds())
    if remaining <= 0:
        return True, 0
    return False, remaining


def can_send_password_reset(sent_at: Optional[datetime]) -> tuple[bool, int]:
    allowed_at = password_reset_allowed_at(sent_at)
    if not allowed_at:
        return True, 0
    remaining = int((allowed_at - datetime.now(timezone.utc)).total_seconds())
    if remaining <= 0:
        return True, 0
    return False, remaining


def build_verification_url(token: str) -> str:
    base_url = ""
    if has_request_context():
        base_url = request.url_root.rstrip("/")
    if not base_url:
        base_url = (current_app.config.get("BASE_URL") or "").rstrip("/")
    if base_url:
        if base_url.startswith("http://"):
            base_url = "https://" + base_url[len("http://") :]
        return f"{base_url}{url_for('video_shorts_bp.verify_email')}?token={token}"
    return url_for("video_shorts_bp.verify_email", token=token, _external=True, _scheme="https")


def build_dashboard_url() -> str:
    base_url = ""
    if has_request_context():
        base_url = request.url_root.rstrip("/")
    if not base_url:
        base_url = (current_app.config.get("BASE_URL") or "").rstrip("/")
    if base_url:
        if base_url.startswith("http://"):
            base_url = "https://" + base_url[len("http://") :]
        return f"{base_url}{url_for('video_shorts_bp.my_videos_page')}"
    return url_for("video_shorts_bp.my_videos_page", _external=True, _scheme="https")


def _resend_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "MintiStudio/1.0",
    }


def _resend_payload(
    *,
    to_email: str,
    subject: str,
    html: str,
    text: str,
    from_display_name: str = "Minti Studio",
    from_email: str = "",
    reply_to_email: str = "",
) -> dict[str, object]:
    _api_key, mail_from, reply_to = _resolve_mail_settings()
    resolved_from_name = (from_display_name or "").strip() or "Minti Studio"
    resolved_from_email = (from_email or "").strip() or mail_from
    payload: dict[str, object] = {
        "from": formataddr((resolved_from_name, resolved_from_email)),
        "to": [to_email],
        "subject": subject,
        "html": html,
        "text": text,
    }
    resolved_reply_to = (reply_to_email or "").strip() or reply_to
    if resolved_reply_to:
        payload["reply_to"] = resolved_reply_to
    return payload


def send_resend_email(
    *,
    to_email: str,
    subject: str,
    html: str,
    text: str,
    from_display_name: str = "Minti Studio",
    from_email: str = "",
    reply_to_email: str = "",
    error_message: str = "Verification email could not be sent.",
) -> dict[str, object]:
    api_key, mail_from, reply_to = _resolve_mail_settings()
    resolved_reply_to = (reply_to_email or "").strip() or reply_to
    resolved_from_name = (from_display_name or "").strip() or "Minti Studio"
    resolved_from_email = (from_email or "").strip() or mail_from
    payload = _resend_payload(
        to_email=to_email,
        subject=subject,
        html=html,
        text=text,
        from_display_name=resolved_from_name,
        from_email=resolved_from_email,
        reply_to_email=reply_to_email,
    )
    logger.info(
        "Resend email request prepared: from=%s reply_to=%s to=%s",
        formataddr((resolved_from_name, resolved_from_email)),
        resolved_reply_to or "(empty)",
        to_email,
    )
    body = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(
        RESEND_API_URL,
        data=body,
        headers=_resend_headers(api_key),
        method="POST",
    )
    try:
        with urllib_request.urlopen(req, timeout=15) as response:
            status_code = getattr(response, "status", 200)
            if status_code >= 400:
                raise RuntimeError(f"Resend returned status {status_code}")
            response_body = response.read().decode("utf-8", errors="replace")
            parsed_body: dict[str, object] = {}
            if response_body:
                try:
                    parsed_body = json.loads(response_body)
                except json.JSONDecodeError:
                    parsed_body = {}
            request_id = (
                response.headers.get("x-request-id")
                or response.headers.get("X-Request-Id")
                or str(parsed_body.get("id") or "").strip()
            )
            return {
                "status_code": status_code,
                "request_id": request_id,
                "response_body": response_body,
            }
    except urllib_error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        logger.exception("Resend email send failed: status=%s body=%s", exc.code, detail)
        raise RuntimeError(error_message) from exc
    except Exception as exc:
        logger.exception("Resend email send failed")
        raise RuntimeError(error_message) from exc


def send_verification_email(*, to_email: str, verify_token: str, recipient_name: str = "") -> None:
    verify_url = build_verification_url(verify_token)
    greeting = recipient_name.strip() or "there"
    subject = "Verify your Minti Studio email"
    html = f"""
    <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
      <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
        <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
        <p style="margin:0 0 12px;">Hi {greeting},</p>
        <p style="margin:0 0 16px;">Please verify your email address to finish creating your account.</p>
        <p style="margin:0 0 20px;">
          <a href="{verify_url}" style="display:inline-block;padding:12px 18px;border-radius:999px;background:#5df0d2;color:#07161d;text-decoration:none;font-weight:700;">Verify email</a>
        </p>
        <p style="margin:0 0 12px;">This link expires in 24 hours.</p>
        <p style="margin:0;color:#475569;font-size:14px;">If you did not create this account, you can ignore this email.</p>
      </div>
    </div>
    """.strip()
    text = (
        f"Hi {greeting},\n\n"
        "Please verify your email address to finish creating your Minti Studio account.\n\n"
        f"Verify email: {verify_url}\n\n"
        "This link expires in 24 hours.\n\n"
        "If you did not create this account, you can ignore this email."
    )
    send_resend_email(to_email=to_email, subject=subject, html=html, text=text)


def build_password_reset_url(token: str) -> str:
    base_url = ""
    if has_request_context():
        base_url = request.url_root.rstrip("/")
    if not base_url:
        base_url = (current_app.config.get("BASE_URL") or "").rstrip("/")
    if base_url:
        if base_url.startswith("http://"):
            base_url = "https://" + base_url[len("http://") :]
        return f"{base_url}{url_for('video_shorts_bp.reset_password')}?token={token}"
    return url_for("video_shorts_bp.reset_password", token=token, _external=True, _scheme="https")


def send_password_reset_email(
    *,
    to_email: str,
    reset_token: str,
    recipient_name: str = "",
    setup_password: bool = False,
) -> None:
    reset_url = build_password_reset_url(reset_token)
    greeting = recipient_name.strip() or "there"
    subject = "Set your Minti Studio password" if setup_password else "Reset your Minti Studio password"
    action_label = "Set password" if setup_password else "Reset password"
    intro = (
        "Your Minti Studio account is ready. Set a password so you can sign in anytime."
        if setup_password
        else "We received a request to reset your password."
    )
    ignore_copy = (
        "If you did not expect this email, you can ignore it."
        if setup_password
        else "If you did not request a password reset, you can ignore this email."
    )
    html = f"""
    <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
      <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
        <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
        <p style="margin:0 0 12px;">Hi {greeting},</p>
        <p style="margin:0 0 16px;">{intro}</p>
        <p style="margin:0 0 20px;">
          <a href="{reset_url}" style="display:inline-block;padding:12px 18px;border-radius:999px;background:#5df0d2;color:#07161d;text-decoration:none;font-weight:700;">{action_label}</a>
        </p>
        <p style="margin:0 0 12px;">This link expires in 1 hour.</p>
        <p style="margin:0;color:#475569;font-size:14px;">{ignore_copy}</p>
      </div>
    </div>
    """.strip()
    text = (
        f"Hi {greeting},\n\n"
        f"{intro}\n\n"
        f"{action_label}: {reset_url}\n\n"
        "This link expires in 1 hour.\n\n"
        f"{ignore_copy}"
    )
    send_resend_email(to_email=to_email, subject=subject, html=html, text=text)


def send_onboarding_magic_link_welcome_email(
    *,
    to_email: str,
    set_password_url: str,
    recipient_name: str = "",
    language: str = "EN",
    trial_days: int = DEFAULT_SHARE_TRIAL_DAYS,
) -> dict[str, object]:
    normalized_language = (language or "").strip().upper()
    display_name = recipient_name.strip() or ("Merhaba" if normalized_language == "TR" else "there")
    access_phrase = trial_access_phrase(trial_days, normalized_language)
    access_is_singular = str(access_phrase).strip().startswith("1 month")
    if normalized_language == "TR":
        subject = "Minti Studio hesabınız hazır"
        html_body = f"""
        <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
          <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
            <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
            <p style="margin:0 0 12px;">Merhaba {html.escape(display_name)},</p>
            <p style="margin:0 0 12px;">Minti Studio hesabınız hazır ({html.escape(to_email)}) ve {html.escape(access_phrase)} aktif.</p>
            <p style="margin:0 0 12px;">Bu cihazda zaten giriş yapmış durumdasınız. İleride şifreyle giriş yapmak için şifrenizi buradan belirleyebilirsiniz:</p>
            <p style="margin:0 0 20px;">
              <a href="{html.escape(set_password_url)}" style="display:inline-block;padding:12px 18px;border-radius:999px;background:#5df0d2;color:#07161d;text-decoration:none;font-weight:700;">Şifre belirle</a>
            </p>
            <p style="margin:0 0 12px;">Bu e-posta ile Google üzerinden de giriş yapabilirsiniz.</p>
            <p style="margin:0;">Selamlar,<br>Gokhan Saltik<br>Minti Studio</p>
          </div>
        </div>
        """.strip()
        text_body = (
            f"Merhaba {display_name},\n\n"
            f"Minti Studio hesabınız hazır ({to_email}) ve {access_phrase} aktif.\n"
            "Bu cihazda zaten giriş yapmış durumdasınız. İleride şifreyle giriş yapmak için "
            "şifrenizi buradan belirleyebilirsiniz:\n"
            f"{set_password_url}\n\n"
            "Bu e-posta ile Google üzerinden de giriş yapabilirsiniz.\n\n"
            "Selamlar,\n"
            "Gokhan Saltik\n"
            "Minti Studio"
        )
    else:
        subject = "Your Minti Studio account is ready"
        html_body = f"""
        <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
          <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
            <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
            <p style="margin:0 0 12px;">Hi {html.escape(display_name)},</p>
            <p style="margin:0 0 12px;">Your Minti Studio account is ready ({html.escape(to_email)}), and your {html.escape(access_phrase)} {"is" if access_is_singular else "are"} active.</p>
            <p style="margin:0 0 12px;">You're already signed in on this device. To set a password for future logins, use this link:</p>
            <p style="margin:0 0 20px;">
              <a href="{html.escape(set_password_url)}" style="display:inline-block;padding:12px 18px;border-radius:999px;background:#5df0d2;color:#07161d;text-decoration:none;font-weight:700;">Set your password</a>
            </p>
            <p style="margin:0 0 12px;">You can also sign in with Google using this email.</p>
            <p style="margin:0;">Best,<br>Gokhan Saltik<br>Minti Studio</p>
          </div>
        </div>
        """.strip()
        text_body = (
            f"Hi {display_name},\n\n"
            f"Your Minti Studio account is ready ({to_email}), and your {access_phrase} {'is' if access_is_singular else 'are'} active.\n"
            "You're already signed in on this device. To set a password for future logins, use this link:\n"
            f"{set_password_url}\n\n"
            "You can also sign in with Google using this email.\n\n"
            "Best,\n"
            "Gokhan Saltik\n"
            "Minti Studio"
        )
    return send_resend_email(
        to_email=to_email,
        subject=subject,
        html=html_body,
        text=text_body,
        error_message="Onboarding welcome email could not be sent.",
    )


def send_welcome_email(*, to_email: str, recipient_name: str = "") -> dict[str, object]:
    dashboard_url = build_dashboard_url()
    autopilot_url = f"{dashboard_url}{'&' if '?' in dashboard_url else '?'}intent=autopilot"
    greeting = recipient_name.strip() or "there"
    subject = "Welcome to Minti Studio"
    html_body = f"""
    <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
      <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
        <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
        <p style="margin:0 0 12px;">Hi {html.escape(greeting)},</p>
        <p style="margin:0 0 16px;">Your Minti Studio account is ready.</p>
        <p style="margin:0 0 16px;">Want us to handle it? With Autopilot, our team turns each new long video into Shorts, schedules them, and shows you what's working in your niche every week.<br>Choose Autopilot: <a href="{html.escape(autopilot_url, quote=True)}">{html.escape(autopilot_url)}</a></p>
        <p style="margin:0 0 16px;">Prefer to do it yourself? Paste a video in your dashboard: <a href="{html.escape(dashboard_url, quote=True)}">{html.escape(dashboard_url)}</a></p>
        <p style="margin:0;">— The Minti Studio team</p>
      </div>
    </div>
    """.strip()
    text_body = (
        f"Hi {greeting},\n\n"
        "Your Minti Studio account is ready.\n\n"
        "Want us to handle it? With Autopilot, our team turns each new long video into Shorts, schedules them, and shows you what's working in your niche every week.\n"
        f"Choose Autopilot: {autopilot_url}\n\n"
        f"Prefer to do it yourself? Paste a video in your dashboard: {dashboard_url}\n\n"
        "— The Minti Studio team"
    )
    return send_resend_email(
        to_email=to_email,
        subject=subject,
        html=html_body,
        text=text_body,
        error_message="Welcome email could not be sent.",
    )


def send_new_member_admin_email(
    *,
    user_email: str,
    signup_method: str,
    plan: str,
    activated_at: str,
) -> dict[str, object]:
    admin_email = (os.getenv("ADMIN_NOTIFICATION_EMAIL") or "info@mintistudio.com").strip()
    subject = "New member activated"
    escaped_user_email = html.escape(user_email)
    escaped_signup_method = html.escape(signup_method)
    escaped_plan = html.escape(plan)
    escaped_activated_at = html.escape(activated_at)
    html_body = f"""
    <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
      <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
        <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
        <p style="margin:0 0 16px;">A new member account was activated.</p>
        <ul style="padding-left:18px;margin:0;">
          <li>Email: {escaped_user_email}</li>
          <li>Signup method: {escaped_signup_method}</li>
          <li>Plan: {escaped_plan}</li>
          <li>Activated at (UTC): {escaped_activated_at}</li>
        </ul>
      </div>
    </div>
    """.strip()
    text_body = (
        "A new member account was activated.\n\n"
        f"Email: {user_email}\n"
        f"Signup method: {signup_method}\n"
        f"Plan: {plan}\n"
        f"Activated at (UTC): {activated_at}"
    )
    return send_resend_email(
        to_email=admin_email,
        subject=subject,
        html=html_body,
        text=text_body,
        error_message="Admin notification email could not be sent.",
    )


def send_autopilot_customer_admin_email(
    *,
    user_email: str,
    monthly_shorts: int,
    chosen_at: str,
    source: str = "first_login_modal",
) -> dict[str, object]:
    admin_email = "info@mintistudio.com"
    subject = "New autopilot customer"
    escaped_user_email = html.escape(user_email)
    escaped_chosen_at = html.escape(chosen_at)
    escaped_source = html.escape(source)
    html_body = f"""
    <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
      <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
        <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
        <p style="margin:0 0 16px;">A user chose the autopilot onboarding path.</p>
        <ul style="padding-left:18px;margin:0;">
          <li>Email: {escaped_user_email}</li>
          <li>Tier: {int(monthly_shorts or 0)} Shorts/mo</li>
          <li>Chosen at (UTC): {escaped_chosen_at}</li>
          <li>Source: {escaped_source}</li>
        </ul>
      </div>
    </div>
    """.strip()
    text_body = (
        "A user chose the autopilot onboarding path.\n\n"
        f"Email: {user_email}\n"
        f"Tier: {int(monthly_shorts or 0)} Shorts/mo\n"
        f"Chosen at (UTC): {chosen_at}\n"
        f"Source: {source}"
    )
    return send_resend_email(
        to_email=admin_email,
        subject=subject,
        html=html_body,
        text=text_body,
        error_message="Autopilot customer notification email could not be sent.",
    )


def send_autopilot_customer_confirmation_email(
    *,
    to_email: str,
    recipient_name: str = "",
    language: str = "EN",
    set_password_url: str = "",
    youtube_connected: bool = False,
) -> dict[str, object]:
    normalized_language = (language or "").strip().upper()
    greeting = recipient_name.strip() or "there"
    escaped_greeting = html.escape(greeting)
    escaped_password_url = html.escape(set_password_url.strip())
    if normalized_language == "TR":
        subject = "Shorts videolarınız hazırlanıyor 🎬"
        password_html = (
            f"""
            <p style="margin:0 0 12px;">Bu cihazda zaten giriş yapmış durumdasınız. İleride şifreyle giriş yapmak için şifrenizi buradan belirleyebilirsiniz:</p>
            <p style="margin:0 0 20px;">
              <a href="{escaped_password_url}" style="display:inline-block;padding:12px 18px;border-radius:999px;background:#5df0d2;color:#07161d;text-decoration:none;font-weight:700;">Şifre belirle</a>
            </p>
            """
            if escaped_password_url
            else ""
        )
        password_text = (
            "İleride şifreyle giriş yapmak için şifrenizi buradan belirleyebilirsiniz:\n"
            f"{set_password_url.strip()}\n\n"
            if set_password_url.strip()
            else ""
        )
        html_body = f"""
        <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
          <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
            <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
            <p style="margin:0 0 12px;">Merhaba {escaped_greeting},</p>
            <p style="margin:0 0 16px;">Minti Autopilot için hazırsınız! İlk Shorts videolarınızı hazırlıyoruz; izlemeye hazır olduklarında 1–2 gün içinde size e-posta göndereceğiz.</p>
            <p style="margin:0 0 16px;">Bu arada siz uzun videolarınızı üretmeye devam edin — gerisini biz halledeceğiz.</p>
            {password_html}
            <p style="margin:0;">Selamlar,<br>Gokhan<br>Minti Studio</p>
          </div>
        </div>
        """.strip()
        text_body = (
            f"Merhaba {greeting},\n\n"
            "Minti Autopilot için hazırsınız! İlk Shorts videolarınızı hazırlıyoruz; izlemeye hazır olduklarında 1–2 gün içinde size e-posta göndereceğiz.\n\n"
            "Bu arada siz uzun videolarınızı üretmeye devam edin — gerisini biz halledeceğiz.\n\n"
            f"{password_text}"
            "Selamlar,\nGokhan\nMinti Studio"
        )
    else:
        subject = "Your Shorts are on the way 🎬"
        dashboard_url = build_dashboard_url()
        base_url = dashboard_url.split("/video_shorts/", 1)[0].rstrip("/")
        connect_url = f"{base_url}{url_for('video_shorts_bp.youtube_connect')}"
        escaped_connect_url = html.escape(connect_url, quote=True)
        connect_html = (
            ""
            if youtube_connected
            else f'<p style="margin:0 0 16px;">One step that helps: connect your YouTube channel so we can schedule your Shorts for you.<br>Connect: <a href="{escaped_connect_url}">{html.escape(connect_url)}</a></p>'
        )
        connect_text = (
            ""
            if youtube_connected
            else (
                "One step that helps: connect your YouTube channel so we can schedule your Shorts for you.\n"
                f"Connect: {connect_url}\n\n"
            )
        )
        password_html = (
            f"""
            <p style="margin:0 0 12px;">To set a password for future logins:<br><a href="{escaped_password_url}">{escaped_password_url}</a></p>
            """
            if escaped_password_url
            else ""
        )
        password_text = (
            "To set a password for future logins:\n"
            f"{set_password_url.strip()}\n\n"
            if set_password_url.strip()
            else ""
        )
        html_body = f"""
        <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
          <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
            <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
            <p style="margin:0 0 12px;">Hi {escaped_greeting},</p>
            <p style="margin:0 0 16px;">You're all set with Minti Autopilot. We're preparing your first Shorts and will email you in 1–2 days when they're ready.</p>
            {connect_html}
            <p style="margin:0 0 16px;">We'll also start tracking creators in your niche. You'll see what's working each week under "Your Niche" in your dashboard.</p>
            {password_html}
            <p style="margin:0;">— The Minti Studio team</p>
          </div>
        </div>
        """.strip()
        text_body = (
            f"Hi {greeting},\n\n"
            "You're all set with Minti Autopilot. We're preparing your first Shorts and will email you in 1–2 days when they're ready.\n\n"
            f"{connect_text}"
            "We'll also start tracking creators in your niche. You'll see what's working each week under \"Your Niche\" in your dashboard.\n\n"
            f"{password_text}"
            "— The Minti Studio team"
        )
    return send_resend_email(
        to_email=to_email,
        subject=subject,
        html=html_body,
        text=text_body,
        error_message="Autopilot customer confirmation email could not be sent.",
    )


def send_autopilot_upgrade_request_email(
    *,
    user_email: str,
    current_tier: int,
    requested_tier: int,
) -> dict[str, object]:
    """Notify operations of a manual autopilot tier-change request."""
    subject = "Autopilot tier upgrade requested"
    escaped_email = html.escape(user_email)
    html_body = f"""
    <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
      <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
        <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
        <p style="margin:0 0 16px;">An autopilot customer requested a tier change.</p>
        <ul style="padding-left:18px;margin:0;">
          <li>Email: {escaped_email}</li>
          <li>Current tier: {int(current_tier)} Shorts/mo</li>
          <li>Requested tier: {int(requested_tier)} Shorts/mo</li>
        </ul>
      </div>
    </div>
    """.strip()
    text_body = (
        "An autopilot customer requested a tier change.\n\n"
        f"Email: {user_email}\n"
        f"Current tier: {int(current_tier)} Shorts/mo\n"
        f"Requested tier: {int(requested_tier)} Shorts/mo"
    )
    return send_resend_email(
        to_email="info@mintistudio.com",
        subject=subject,
        html=html_body,
        text=text_body,
        error_message="Autopilot upgrade request email could not be sent.",
    )


def send_autopilot_billing_reminder_email(
    *,
    to_email: str,
    recipient_name: str = "",
    billing_url: str,
    trial_end_label: str,
    monthly_price: int,
) -> dict[str, object]:
    greeting = html.escape((recipient_name or "").strip() or "there")
    safe_url = html.escape((billing_url or "").strip())
    safe_trial_end = html.escape((trial_end_label or "").strip())
    subject = "Add your card to keep Minti Autopilot running"
    html_body = f"""
    <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:560px;margin:0 auto;">
      <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
        <div style="font-size:24px;font-weight:700;margin-bottom:12px;">Minti Studio</div>
        <p style="margin:0 0 12px;">Hi {greeting},</p>
        <p style="margin:0 0 16px;">Your free Autopilot period ends on {safe_trial_end}. Add a card now to keep Short creation and publishing running without interruption.</p>
        <p style="margin:0 0 20px;"><a href="{safe_url}" style="display:inline-block;padding:12px 18px;border-radius:999px;background:#5df0d2;color:#07161d;text-decoration:none;font-weight:700;">Add billing details</a></p>
        <p style="margin:0;">No charge is due before {safe_trial_end}. After that, your plan is ${int(monthly_price)}/month.</p>
      </div>
    </div>
    """.strip()
    text_body = (
        f"Hi {(recipient_name or '').strip() or 'there'},\n\n"
        f"Your free Autopilot period ends on {trial_end_label}. Add a card now to keep Short creation and publishing running without interruption.\n\n"
        f"Add billing details: {billing_url}\n\n"
        f"No charge is due before {trial_end_label}. After that, your plan is ${int(monthly_price)}/month."
    )
    return send_resend_email(
        to_email=to_email,
        subject=subject,
        html=html_body,
        text=text_body,
        error_message="Autopilot billing reminder could not be sent.",
    )


def send_membership_activated_emails(*, user_id: str, signup_method: str) -> None:
    from app.video_shorts.services.db import (
        ensure_auth_user_schema,
        ensure_storage_user_schema,
        get_db_readonly,
    )

    conn = get_db_readonly()
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        row = conn.execute(
            """
            SELECT
                CAST(id AS VARCHAR),
                email,
                username,
                name,
                COALESCE(plan_id, '')
            FROM shorts_users
            WHERE CAST(id AS VARCHAR) = ?
            LIMIT 1
            """,
            [str(user_id)],
        ).fetchone()
    finally:
        conn.close()

    if not row:
        logger.warning("Membership activation email skipped: user not found user_id=%s", user_id)
        return

    user_email = (row[1] or row[2] or "").strip()
    recipient_name = (row[3] or row[2] or row[1] or "").strip()
    plan = (row[4] or "").strip() or "unknown"
    activated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    admin_email = (os.getenv("ADMIN_NOTIFICATION_EMAIL") or "info@mintistudio.com").strip()

    if user_email:
        try:
            result = send_welcome_email(to_email=user_email, recipient_name=recipient_name)
            logger.info(
                "Membership activation welcome email sent: user_id=%s to=%s status=%s request_id=%s",
                user_id,
                user_email,
                result.get("status_code"),
                result.get("request_id") or "(missing)",
            )
        except Exception:
            logger.exception("Membership activation welcome email failed: user_id=%s to=%s", user_id, user_email)
    else:
        logger.warning("Membership activation welcome email skipped: missing recipient user_id=%s", user_id)

    try:
        result = send_new_member_admin_email(
            user_email=user_email or "(missing)",
            signup_method=signup_method,
            plan=plan,
            activated_at=activated_at,
        )
        logger.info(
            "Membership activation admin email sent: user_id=%s to=%s status=%s request_id=%s signup_method=%s plan=%s",
            user_id,
            admin_email,
            result.get("status_code"),
            result.get("request_id") or "(missing)",
            signup_method,
            plan,
        )
    except Exception:
        logger.exception(
            "Membership activation admin email failed: user_id=%s to=%s signup_method=%s",
            user_id,
            admin_email,
            signup_method,
        )


def send_contact_email(*, name: str, email: str, message: str) -> None:
    sender_name = (name or "").strip()
    sender_email = (email or "").strip()
    message_body = (message or "").strip()
    subject = f"Contact form: {sender_name}"
    escaped_name = html.escape(sender_name)
    escaped_email = html.escape(sender_email)
    escaped_message = html.escape(message_body).replace("\n", "<br>")
    html_body = f"""
    <div style="font-family:Arial,sans-serif;line-height:1.6;color:#0f172a;max-width:640px;margin:0 auto;">
      <div style="padding:24px;border:1px solid #dbe4f0;border-radius:16px;background:#ffffff;">
        <div style="font-size:24px;font-weight:700;margin-bottom:16px;">New contact form message</div>
        <p style="margin:0 0 10px;"><strong>Name:</strong> {escaped_name}</p>
        <p style="margin:0 0 10px;"><strong>Email:</strong> {escaped_email}</p>
        <p style="margin:0 0 8px;"><strong>Message:</strong></p>
        <div style="white-space:normal;">{escaped_message}</div>
      </div>
    </div>
    """.strip()
    text_body = (
        "New contact form message\n\n"
        f"Name: {sender_name}\n"
        f"Email: {sender_email}\n\n"
        f"{message_body}"
    )
    send_resend_email(
        to_email="info@mintistudio.com",
        subject=subject,
        html=html_body,
        text=text_body,
        reply_to_email=sender_email,
        error_message="Contact message could not be sent.",
    )
