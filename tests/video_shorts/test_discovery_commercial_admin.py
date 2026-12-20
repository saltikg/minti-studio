from pathlib import Path


def test_promote_card_shows_content_category_and_commercial_badge():
    template = Path("app/video_shorts/templates/shorts_admin_discovery_pipeline.html").read_text()

    assert "{{ lead.category or 'Uncategorized' }}" in template
    assert "Commercial / organization" in template
    assert "lead.commercial_or_org_reason" in template
