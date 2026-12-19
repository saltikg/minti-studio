from pathlib import Path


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
