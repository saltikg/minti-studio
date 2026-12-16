from pathlib import Path


def test_discovery_lead_card_offers_both_promote_buttons():
    template = Path("app/video_shorts/templates/shorts_admin_discovery_pipeline.html").read_text()

    assert ">Promote</button>" in template
    assert ">Promote (Shorts email)</button>" in template
    assert 'data-s1-template="shorts_poster"' in template
    assert "blocked_category" in template


def test_share_links_has_template_filter_and_row_value():
    template = Path("app/video_shorts/templates/shorts_admin_share_links.html").read_text()

    assert 'name="template"' in template
    assert 'value="standard"' in template
    assert 'value="shorts_poster"' in template
    assert "{{ link.s1_template }}" in template
