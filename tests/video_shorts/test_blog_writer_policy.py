from pathlib import Path

from flask import Flask

import scripts.blog_pipeline as blog_pipeline
from app.video_shorts import video_shorts_bp
from app.video_shorts.routes.blog import (
    DOCTORS_SHORTS_GUIDE_SLUG,
    OLD_DOCTORS_SHORTS_GUIDE_SLUG,
)
from scripts.update_doctors_shorts_guide import (
    AUTOPILOT_DESCRIPTION,
    META_DESCRIPTION,
    TARGET_TITLE,
    rewrite_content,
)


def test_writer_policy_keeps_topic_title_and_blocks_prices_and_bad_meta(monkeypatch):
    topic = {"title": TARGET_TITLE}
    article = blog_pipeline._normalize_article_payload(
        {
            "title": "A rewritten literary title that should not survive",
            "slug": "test",
            "summary": "The plan costs $20.",
            "content_md": (
                "Intro with the required CTA https://mintistudio.com/video_shorts/register and a $20 price.\n\n"
                "## Where Minti Studio helps\n\nPitch one.\n\n"
                "## DIY or Autopilot\n\nPitch two.\n\n" + "word " * 1100
            ),
            "meta_title": "An intentionally overlong meta title that cannot fit within sixty characters cleanly",
            "meta_description": "This description ends in the middle",
            "visuals": [],
        },
        topic,
    )
    monkeypatch.setattr(blog_pipeline, "_unique_slug", lambda slug: slug)
    checks = blog_pipeline._code_checks(article, [], [], topic)

    assert article["title"] == TARGET_TITLE
    assert "auto-generated posts must not mention prices" in checks["blocking_issues"]
    assert "meta title must be complete and at most 60 characters" in checks["blocking_issues"]
    assert "meta description must be a complete sentence of at most 155 characters" in checks["blocking_issues"]
    assert "more than one product pitch section before the final CTA" in checks["blocking_issues"]


def test_writer_and_reviewer_prompts_make_policy_blocking():
    writer = blog_pipeline._writer_prompt()
    reviewer = blog_pipeline._reviewer_prompt("doctors")

    assert "The article title must equal topic.title exactly" in writer
    assert "Never state a price" in writer
    assert "at most one product pitch section" in writer
    assert "Never truncate either field" in writer
    assert "any price mention" in reviewer
    assert "more than one product pitch section" in reviewer
    assert "editor-led workflow and review-before-live description" in reviewer


def test_leading_title_is_removed_and_internal_labels_and_lowercase_youtube_are_blocked(monkeypatch):
    title = "YouTube Shorts Planning Guide"
    article = blog_pipeline._normalize_article_payload(
        {
            "title": title,
            "slug": "youtube-shorts-planning-guide",
            "summary": "A practical guide.",
            "content_md": (
                f"# {title}\n\n"
                "## Final CTA\n\n"
                "Use youtube to plan a complete Short. "
                f"Read more at {blog_pipeline.CTA_URL}. "
                + "Useful planning copy. " * 1100
            ),
            "meta_title": "youtube Shorts Planning Guide",
            "meta_description": "Plan youtube Shorts with a complete workflow.",
            "faq": [
                {"question": "Can youtube help?", "answer": "Use a complete moment."},
                {"question": "What should I cut?", "answer": "One point."},
                {"question": "When should it end?", "answer": "When the point ends."},
            ],
            "visuals": [],
        }
    )
    monkeypatch.setattr(blog_pipeline, "_unique_slug", lambda slug: slug)

    checks = blog_pipeline._code_checks(article, [], [], {"title": title})

    assert not article["content_md"].startswith(f"# {title}")
    assert "internal section labels are not allowed as headings: Final CTA" in checks["blocking_issues"]
    capitalization_issue = next(
        issue for issue in checks["blocking_issues"] if 'must use proper capitalization as "YouTube"' in issue
    )
    assert "content_md" in capitalization_issue
    assert "meta_title" in capitalization_issue
    assert "meta_description" in capitalization_issue
    assert "faq" in capitalization_issue


def test_prompts_forbid_internal_headings_and_lowercase_youtube():
    writer = blog_pipeline._writer_prompt()
    designer = blog_pipeline._designer_prompt()
    keyword_revision = blog_pipeline._keyword_faq_revision_prompt()

    assert "never put an H1 or a title line in content_md" in writer
    assert 'including "Final CTA", "CTA", "Intro"' in writer
    assert 'including "Final CTA", "CTA", "Intro"' in designer
    assert 'never lowercase "youtube" or "youtube shorts"' in writer
    assert 'never return lowercase "youtube"' in keyword_revision


def test_lowercase_youtube_check_ignores_link_destinations_but_not_link_text():
    clean = {
        "content_md": "[YouTube Help](https://support.google.com/youtube/answer/15424877)",
        "meta_title": "YouTube Shorts guide",
        "meta_description": "Learn the YouTube Shorts rules.",
        "faq": [],
    }
    bad = {**clean, "content_md": "[youtube Help](https://support.google.com/youtube/answer/15424877)"}

    assert blog_pipeline._lowercase_youtube_fields(clean) == []
    assert blog_pipeline._lowercase_youtube_fields(bad) == ["content_md"]


def test_semrush_topics_require_a_markdown_table_and_every_brief_source():
    topic = {
        "source_type": "semrush",
        "brief": (
            "Use the official facts from https://support.google.com/youtube/answer/15424877 "
            "and https://support.google.com/youtube/answer/10059070."
        ),
    }
    complete_content = """## Rules at a glance

| Rule | Detail |
|---|---|
| Maximum | Use the official limit. |

Source: [YouTube Help](https://support.google.com/youtube/answer/15424877)
Also see [YouTube Shorts help](https://support.google.com/youtube/answer/10059070).
"""

    assert blog_pipeline._semrush_content_issues(complete_content, topic) == []

    issues = blog_pipeline._semrush_content_issues(
        "Read https://support.google.com/youtube/answer/15424877.",
        topic,
    )

    assert "Semrush topic content must include at least one markdown table" in issues
    assert (
        "brief source URL is missing from content: https://support.google.com/youtube/answer/10059070"
        in issues
    )


def test_writer_prompt_states_semrush_table_source_and_neutrality_rules():
    writer = blog_pipeline._writer_prompt()

    assert 'topic.source_type is "semrush"' in writer
    assert 'one compact "at a glance" Markdown table near the top' in writer
    assert "Link every official source URL listed in topic.brief" in writer
    assert "keep all other sections neutral and educational" in writer


def test_product_facts_use_current_autopilot_description_without_prices():
    facts = Path("app/video_shorts/blog_pipeline/minti_facts.md").read_text(encoding="utf-8")

    assert "$" not in facts
    assert "per month" not in facts.lower()
    assert "Nothing goes out that they don't want" not in facts
    assert (
        "With Autopilot, Minti's editors take your new long videos, use Minti's AI to find the moments, "
        "check every clip and fix the cuts, then add captions, framing and your branding. "
        "You review every Short before it goes live."
    ) in facts


def test_doctors_post_rewrite_removes_extra_pitches_and_prices():
    source = f"""## Where Minti Studio helps

If your bottleneck is not ideas but time, Autopilot is the cleanest fit. You share a link and review every prepared Short before anything goes out.

## DIY or Autopilot: a simple choice

Autopilot is $20 per month and DIY is $9.

## A practical example of a Shorts workflow for a clinician

Keep this example.

If you want more control, the DIY plans let you work through the process yourself. If you want less work, use Autopilot.

## The practical next step

Use Autopilot when you want done-for-you help.
"""
    updated = rewrite_content(source)

    assert AUTOPILOT_DESCRIPTION in updated
    assert "DIY or Autopilot" not in updated
    assert "$" not in updated
    assert "per month" not in updated
    assert "Keep this example." in updated
    assert "If you want more control" not in updated
    assert len(META_DESCRIPTION) <= 155
    assert META_DESCRIPTION.endswith(".")


def test_old_doctors_slug_redirects_to_new_slug():
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test-secret")
    app.register_blueprint(video_shorts_bp)
    response = app.test_client().get(
        f"/video_shorts/blog/{OLD_DOCTORS_SHORTS_GUIDE_SLUG}/",
        follow_redirects=False,
    )

    assert response.status_code == 301
    assert response.headers["Location"].endswith(f"/video_shorts/blog/{DOCTORS_SHORTS_GUIDE_SLUG}/")
