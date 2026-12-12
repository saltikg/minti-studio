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


def test_cards_v2_render_optional_fields_material_icons_and_buttons():
    rendered = render_markdown(
        """:::cards
### Our editors choose the cut {featured, badge: Done for you, icon: user-check, meta: Autopilot · first month free, button: Start with Autopilot -> /autopilot}
Each Short starts and ends on one clear point. Every week.
### Choose the cut yourself {badge: Self-serve, icon: scissors, meta: Free to start, button: Try the free tool -> /tools/youtube-to-shorts}
Mark the start and end in the transcript. Minti makes the Short.
:::"""
    )

    assert 'class="blog-cards blog-cards--2"' in rendered
    assert 'data-blog-component="cards"' in rendered
    assert rendered.count("<article class=") == 2
    assert rendered.count('class="blog-card blog-card--featured"') == 1
    assert rendered.count('class="blog-card-icon"') == 2
    assert rendered.count('class="blog-card-badge"') == 2
    assert rendered.count('class="blog-card-meta"') == 2
    assert rendered.count('class="blog-card-button"') == 2
    assert ">how_to_reg</span>" in rendered
    assert ">content_cut</span>" in rendered
    assert "{featured" not in rendered
    assert 'href="/autopilot">Start with Autopilot' in rendered
    assert 'href="/tools/youtube-to-shorts">Try the free tool' in rendered


def test_cards_remain_compatible_without_badge_meta_or_button():
    rendered = render_markdown(
        """:::cards
### Editors {featured, icon: editor}
Editors prepare every Short.
### Self-serve {icon: scissors}
Choose the sentences yourself.
:::"""
    )

    assert rendered.count('<article class="blog-card') == 2
    assert rendered.count('class="blog-card-icon"') == 2
    assert 'class="blog-card-badge"' not in rendered
    assert 'class="blog-card-meta"' not in rendered
    assert 'class="blog-card-button"' not in rendered


def test_cards_render_people_branding_and_movie_material_icons():
    rendered = render_markdown(
        """:::cards
### Freelancer {icon: person}
One editor.
### Branded {icon: palette}
Your visual identity.
### Agency {icon: groups}
A full team.
:::

:::cards
### Heavy edit {icon: movie}
Motion graphics and sound design.
### Talking head {icon: mic}
One clear moment.
:::"""
    )

    for material_icon in ("person", "palette", "groups", "movie", "mic"):
        assert f">{material_icon}</span>" in rendered
    assert ">auto_awesome</span>" not in rendered


def test_cards_have_desktop_columns_and_mobile_stacking_rules():
    styles = Path("app/video_shorts/templates/_vs_blog_article_styles.html").read_text(encoding="utf-8")

    assert ".blog-cards--2" in styles
    assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in styles
    assert ".blog-cards--3" in styles
    assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in styles
    assert "width: 72px;" in styles
    assert "font-size: 36px;" in styles
    assert "border: 2px solid" in styles
    mobile = styles[styles.index("@media (max-width: 620px)") :]
    assert ".blog-cards--2" in mobile
    assert ".blog-cards--3" in mobile
    assert "grid-template-columns: 1fr;" in mobile
