from pathlib import Path

from app.video_shorts.services.blog_markdown import render_markdown


def test_checklist_renders_timeline_items_with_check_badges():
    rendered = render_markdown(
        """:::checklist
### One point
The Short makes a single, clear point.
### Enough context
The first seconds tell viewers what it's about.
:::"""
    )

    assert 'class="steps checklist"' in rendered
    assert 'data-blog-component="checklist"' in rendered
    assert rendered.count('class="step checklist-item"') == 2
    assert rendered.count('class="step-num checklist-check" aria-hidden="true">✓') == 2
    assert "<h3>One point</h3>" in rendered
    assert "<p>The first seconds tell viewers what it's about.</p>" in rendered


def test_cards_render_two_columns_icons_featured_state_and_links():
    rendered = render_markdown(
        """:::cards
### Let our editors do it (Autopilot) {featured, icon: editor}
Editors prepare every Short. [Start with Autopilot](/autopilot).
### Or do it yourself {icon: scissors}
Pick the exact sentences from the transcript.
:::"""
    )

    assert 'class="blog-cards blog-cards--2"' in rendered
    assert 'data-blog-component="cards"' in rendered
    assert rendered.count("<article class=") == 2
    assert rendered.count('class="blog-card blog-card--featured"') == 1
    assert rendered.count('class="blog-card-icon"') == 2
    assert "{featured" not in rendered
    assert '<a href="/autopilot">Start with Autopilot</a>' in rendered


def test_cards_have_desktop_columns_and_mobile_stacking_rules():
    styles = Path("app/video_shorts/templates/_vs_blog_article_styles.html").read_text(encoding="utf-8")

    assert ".blog-cards--2" in styles
    assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in styles
    assert ".blog-cards--3" in styles
    assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in styles
    mobile = styles[styles.index("@media (max-width: 620px)") :]
    assert ".blog-cards--2" in mobile
    assert ".blog-cards--3" in mobile
    assert "grid-template-columns: 1fr;" in mobile
