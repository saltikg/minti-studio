from pathlib import Path


TEMPLATE = Path("app/video_shorts/templates/shorts_admin_discovery_pipeline.html")


def test_only_queued_cards_have_a_periodic_status_check():
    template = TEMPLATE.read_text()

    assert "setInterval" not in template
    assert template.count("setTimeout") == 1
    assert "window.setTimeout(checkQueuedPromoteStatuses, 15000)" in template
    assert "every " not in template.lower()
    assert "const leadIds = Array.from(queuedPromoteLeadIds)" in template
    assert "if (!queuedPromoteLeadIds.size || queuedPromoteStatusTimer) return" in template


def test_queued_status_updates_only_the_target_card():
    template = TEMPLATE.read_text()

    assert "function markLeadQueued(leadId)" in template
    assert "setPromoteBadge(leadId, 'Queued', 'queued')" in template
    assert "leadCard(leadId)?.remove()" in template
    assert "setPromoteBadge(leadId, 'Failed', 'failed')" in template
    assert "button.disabled = false" in template


def test_frame_reviews_load_once_without_a_frame_timer():
    template = TEMPLATE.read_text()

    assert "function renderFrameReview(leadId, review)" in template
    assert "async function loadFrameReviews()" in template
    assert template.count("loadFrameReviews();") == 1
    assert "setInterval(loadFrameReviews" not in template
    assert "setTimeout(loadFrameReviews" not in template


def test_inline_email_editor_only_closes_on_save_or_cancel():
    template = TEMPLATE.read_text()

    assert "form.classList.add('is-open')" in template
    assert template.count("form.classList.remove('is-open')") == 2
    assert "form.addEventListener('focusout'" not in template
    assert "event.target.closest('[data-greeting-edit-form], input, textarea, select, button, a')" in template

