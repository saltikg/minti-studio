from pathlib import Path

import pytest

from app.video_shorts.routes import generation


ROOT = Path(__file__).resolve().parents[2]


def test_disconnected_schedule_actions_use_connect_prompt():
    template = (ROOT / "app/video_shorts/templates/generate_short.html").read_text(
        encoding="utf-8"
    )

    assert "Connect YouTube to schedule this Short" in template
    assert "Or download it and post it yourself." in template
    assert 'trackScheduleConnectEvent("schedule_connect_prompt_view")' in template
    assert 'trackScheduleConnectEvent("schedule_connect_click")' in template
    assert "and not schedule_connect_prompt_enabled %}disabled" in template
    assert (
        "(!hasConnectedPlatform && !scheduleConnectPromptEnabled)" in template
    )


def test_old_connections_footer_is_hidden_when_prompt_is_available():
    template = (ROOT / "app/video_shorts/templates/generate_short.html").read_text(
        encoding="utf-8"
    )

    footer = "Connect a publishing platform in"
    assert footer in template
    before_footer = template[: template.index(footer)]
    assert (
        "and not schedule_connect_prompt_enabled %}" in before_footer[-500:]
    )


def test_generate_route_supplies_connect_prompt_urls():
    route = (ROOT / "app/video_shorts/routes/generation.py").read_text(encoding="utf-8")

    assert "schedule_connect_prompt_enabled=schedule_connect_prompt_enabled" in route
    assert '"video_shorts_bp.youtube_authorize"' in route
    assert '"video_shorts_bp.my_videos_next_step_event"' in route


def test_customer_admin_editor_enables_scoped_connect_prompt():
    route = (ROOT / "app/video_shorts/routes/generation.py").read_text(encoding="utf-8")

    assert 'editor_context.get("workspace_kind") == "customer"' in route
    assert '"admin_operation_brand": editor_context["brand_id"]' in route
    assert '"admin_operation_kind": editor_context["workspace_kind"]' in route


def test_publish_safety_user_stays_blocked_in_ui_and_route():
    config = (ROOT / "app/video_shorts/config.py").read_text(encoding="utf-8")
    route = (ROOT / "app/video_shorts/routes/generation.py").read_text(encoding="utf-8")
    template = (ROOT / "app/video_shorts/templates/generate_short.html").read_text(encoding="utf-8")

    assert "bb724a27-c3d1-45fd-83f9-268a4eaa05dc" in config
    assert "Publishing and scheduling are disabled for this test account." in route
    assert "publishingSafetyBlocked" in template


@pytest.mark.parametrize(
    "owner_user_id,guest_mode,editor_context,expected",
    [
        ("customer-1", False, {"is_admin_operation": False, "workspace_kind": ""}, (False, True)),
        ("customer-1", False, {"is_admin_operation": True, "workspace_kind": "customer"}, (False, True)),
        ("lead-1", False, {"is_admin_operation": True, "workspace_kind": "lead"}, (False, False)),
        ("guest-1", True, {"is_admin_operation": False, "workspace_kind": ""}, (False, False)),
        (
            "bb724a27-c3d1-45fd-83f9-268a4eaa05dc",
            False,
            {"is_admin_operation": False, "workspace_kind": ""},
            (True, False),
        ),
    ],
)
def test_schedule_connect_prompt_state(owner_user_id, guest_mode, editor_context, expected):
    assert generation._schedule_connect_prompt_state(
        owner_user_id=owner_user_id,
        guest_mode=guest_mode,
        editor_context=editor_context,
    ) == expected
