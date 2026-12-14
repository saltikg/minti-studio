from flask import Flask, g, session

from app.video_shorts.routes import generation


class _OAuthResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _run_instagram_callback(monkeypatch, account_type):
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.add_url_rule(
        "/video_shorts/social/connect",
        "video_shorts_bp.social_connect",
        lambda: "",
    )
    oauth_state = {
        "owner_user_id": "customer-1",
        "brand_id": "brand-1",
        "next_url": "/video_shorts/social/connect",
    }
    saved = []

    monkeypatch.setattr(generation, "consume_oauth_state", lambda **kwargs: oauth_state)
    monkeypatch.setattr(
        generation.requests,
        "post",
        lambda *args, **kwargs: _OAuthResponse(
            {"access_token": "short-token", "user_id": "ig-user-1"}
        ),
    )
    monkeypatch.setattr(
        generation.requests,
        "get",
        lambda *args, **kwargs: _OAuthResponse(
            {"access_token": "long-token", "expires_in": 3600}
        ),
    )
    monkeypatch.setattr(
        generation,
        "_fetch_instagram_me",
        lambda token: {"id": "graph-ig-1", "user_id": "ig-user-1"},
    )
    monkeypatch.setattr(
        generation,
        "_fetch_instagram_profile",
        lambda token, ig_id: {
            "id": ig_id,
            "username": "creator.test",
            "account_type": account_type,
        },
    )
    monkeypatch.setattr(
        generation,
        "store_instagram_token",
        lambda **kwargs: saved.append(kwargs),
    )
    monkeypatch.setattr(generation, "track_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        generation,
        "subscribe_instagram_comment_webhooks",
        lambda *args, **kwargs: {"success": True},
    )
    monkeypatch.setattr(
        generation,
        "get_instagram_data",
        lambda *args, **kwargs: saved[0] if saved else None,
    )
    monkeypatch.setattr(generation, "_log_instagram_connect_validation", lambda *args: None)

    with app.test_request_context(
        "/video_shorts/instagram/oauth/callback?state=state-1&code=code-1"
    ):
        g.vs_current_user = {"id": "customer-1", "role": "member"}
        response = generation.instagram_oauth_callback()
        flashes = list(session.get("_flashes", []))

    return response, saved, flashes


def test_media_creator_callback_stores_returned_account_type(monkeypatch):
    response, saved, flashes = _run_instagram_callback(monkeypatch, "MEDIA_CREATOR")

    assert response.status_code == 302
    assert response.location.endswith("/video_shorts/social/connect")
    assert len(saved) == 1
    assert saved[0]["instagram_account_type"] == "MEDIA_CREATOR"
    assert ("success", "Instagram connected.") in flashes


def test_personal_callback_is_rejected(monkeypatch):
    response, saved, flashes = _run_instagram_callback(monkeypatch, "PERSONAL")

    assert response.status_code == 302
    assert response.location.endswith("/video_shorts/social/connect")
    assert saved == []
    assert flashes == [
        (
            "warning",
            "A Business or Creator Instagram account is required. "
            "You can switch account type in Instagram settings.",
        )
    ]
