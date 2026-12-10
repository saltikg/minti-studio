from pathlib import Path


TEMPLATE = Path("app/video_shorts/templates/shorts_admin_discovery_pipeline.html")


def test_periodic_refresh_pauses_for_inline_edits():
    template = TEMPLATE.read_text()

    assert "function periodicRefreshIsPaused()" in template
    assert "[data-greeting-edit-form].is-open" in template
    assert "field.dataset.savedValue" in template
    assert "!promoteLeadIds.length || periodicRefreshIsPaused()" in template
    assert "!leadIds.length || periodicRefreshIsPaused()" in template


def test_frame_poll_only_updates_frame_review_panels():
    template = TEMPLATE.read_text()

    assert "window.setInterval(refreshPromoteStatuses, 10000)" in template
    assert "window.setInterval(loadFrameReviews, 15000)" in template
    assert 'document.querySelector(`[data-frame-review-content="${leadId}"]`)' in template
    assert "panel.innerHTML" in template

