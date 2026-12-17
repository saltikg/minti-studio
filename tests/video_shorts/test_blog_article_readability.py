from datetime import datetime
from pathlib import Path

from app.video_shorts.routes import blog as blog_routes
from scripts import blog_pipeline


def test_article_serialization_adds_unique_h2_anchors_toc_and_updated_date(monkeypatch):
    monkeypatch.setattr(blog_routes, "url_for", lambda endpoint, **values: f"/blog/{values['slug']}/")
    monkeypatch.setattr(blog_routes, "_base_url", lambda: "https://mintistudio.com")
    article = {
        "title": "Readable article",
        "slug": "readable-article",
        "content": "## First section\n\nCopy.\n\n## First section\n\nMore copy.",
        "published_at": datetime(2026, 12, 10, 8, 0),
        "content_updated_at": datetime(2026, 12, 16, 9, 30),
        "cover_image_url": "",
    }

    serialized = blog_routes._serialize_article(article)

    assert serialized["table_of_contents"] == [
        {"id": "first-section", "title": "First section"},
        {"id": "first-section-2", "title": "First section"},
    ]
    assert '<h2 id="first-section">First section</h2>' in serialized["content_html"]
    assert '<h2 id="first-section-2">First section</h2>' in serialized["content_html"]
    assert serialized["updated_on_display"] == "December 16, 2026"


def test_article_readability_css_has_requested_type_scale_and_mobile_table_scroll():
    styles = Path("app/video_shorts/templates/_vs_blog_article_styles.html").read_text(encoding="utf-8")

    assert "--blog-prose-width: 820px;" in styles
    assert "--blog-wide-width: 860px;" in styles
    assert "max-width: var(--blog-prose-width);" in styles
    assert "font-size: 20px;" in styles
    assert "line-height: 1.75;" in styles
    assert "font-size: 34px;" in styles
    assert "font-size: 24px;" in styles
    mobile = styles[styles.index("@media (max-width: 620px)") :]
    assert "font-size: 18px;" in mobile
    assert "overflow-x: auto;" in mobile


def test_blog_visual_components_break_out_to_cover_width():
    styles = Path("app/video_shorts/templates/_vs_blog_article_styles.html").read_text(encoding="utf-8")

    for selector in (
        ".vs-blog-article-body > .table-shell",
        ".vs-blog-article-body > .blog-cards",
        ".vs-blog-article-body > .steps",
        ".vs-blog-article-body > .diagram-figure",
        ".vs-blog-article-body > .figure",
        ".vs-blog-article-body > .blog-motion",
        ".vs-blog-article-body > img",
    ):
        assert selector in styles
    assert "--blog-component-width: min(var(--blog-wide-width), calc(100vw - 24px));" in styles
    assert "width: var(--blog-component-width);" in styles
    assert "margin-left: calc((100% - var(--blog-component-width)) / 2);" in styles


def test_blog_template_renders_closed_toc_and_updated_line():
    template = Path("app/video_shorts/templates/vs_blog_article.html").read_text(encoding="utf-8")

    assert '<details class="vs-blog-toc">' in template
    assert '<details class="vs-blog-toc" open>' not in template
    assert "Updated {{ article.updated_on_display }}" in template
    assert 'href="#{{ item.id }}"' in template


def test_writer_prompt_requires_direct_bold_opening_answer():
    prompt = blog_pipeline._writer_prompt({"source_type": "semrush"})

    assert "first paragraph after the opening callout" in prompt
    assert "one bold sentence that directly answers the title's question" in prompt
    assert "followed by one or two normal sentences" in prompt
