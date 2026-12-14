from pathlib import Path
import re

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


RUN_47_URL_LINES_FIXTURE = """Sources: [YouTube Partner Program updates for 2027](https://blog.youtube/news-and-events/youtube-partner-program-updates-2027-new-opportunities-earn/) and [YouTube Help: eligibility basics](https://support.google.com/youtube/answer/72857)
- [How Long Can YouTube Shorts Be? 2026 Limits and the Length That Works](https://mintistudio.com/video_shorts/blog/how-long-can-youtube-shorts-be-2026-limits-and-the-length-that-works/)
- [How to Turn YouTube Videos into Shorts](https://mintistudio.com/video_shorts/blog/how-to-turn-youtube-videos-into-shorts/)
"""

RUN_47_CARDS_FIXTURE = """:::cards
### Managed Shorts workflow {featured, badge: Done for you, icon: user-check, meta: Minti's editors find and prepare the clips, and you review each Short before it goes live, button: Start with Autopilot -> /tools/youtube-to-shorts}
Minti’s editors turn your long videos into reviewed Shorts that match your channel.

### Transcript to Short {badge: Self-serve, icon: scissors, meta: Choose your own workflow, button: Try it -> /tools/youtube-to-shorts}
Pick the moment from your transcript and shape a Short yourself in Minti.
:::
"""

RUN_48_CARDS_FIXTURE = """:::cards
### Revenue-ready clips {featured, badge: Done for you, icon: user-check, meta: Autopilot · first month free, button: Start with Autopilot -> /autopilot}
Editors find the moments, fix the cuts, and prepare Shorts for your channel.

### Self-serve clipping {badge: Self-serve, icon: scissors, meta: Free to start, button: Try the free tool -> /video_shorts/#pricing}
Paste a YouTube link and turn one recording into Shorts yourself.
:::
"""

RUN_51_FINAL_FIXTURE = """## At a glance

| Channel | Best use |
|---|---|
| Short video | Explain one point clearly |

## Why short video changes the first impression

Short video lets people hear how you explain a topic.

## A simple weekly workflow

Record one useful talk and turn it into several Shorts.

## Where Minti Studio helps

Choose the workflow that fits your week.

:::cards
### Editors turn talks into Shorts {featured, badge: Done for you, icon: user-check, meta: Autopilot · first month free, button: Start with Autopilot -> /autopilot}
Editors find moments, refine each clip, add captions and branding, then send every Short for your review.
### Clip your own teaching {badge: Self-serve, icon: scissors, meta: Free to start, button: Try the free tool -> /tools/youtube-to-shorts}
Paste a YouTube link or upload a file, then select moments in the self-serve workflow.
:::

## A practical way to think about visibility

Clear teaching helps people understand your style.

## Related guides

- [How Busy Doctors Can Grow a YouTube Channel in One Hour a Week](/video_shorts/blog/how-busy-doctors-can-grow-a-youtube-channel-in-one-hour-a-week/)

[Start free with Minti Studio](https://mintistudio.com/video_shorts/register)

<!-- IMAGE_1 -->

<!-- IMAGE_2 -->

<!-- IMAGE_3 -->"""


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
    assert "/autopilot, /tools/youtube-to-shorts" in reviewer
    assert "700–1,300 words is the advisory range" in reviewer
    assert "near-top register CTA is blocking" in reviewer


def test_leading_title_is_removed_and_lowercase_youtube_is_normalized(monkeypatch):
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
    assert not any('must use proper capitalization as "YouTube"' in issue for issue in checks["blocking_issues"])
    assert "Use YouTube to plan" in article["content_md"]
    assert article["meta_title"] == "YouTube Shorts Planning Guide"
    assert article["meta_description"] == "Plan YouTube Shorts with a complete workflow."
    assert article["faq"][0]["question"] == "Can YouTube help?"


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


def test_run_47_url_fixture_does_not_trigger_lowercase_youtube_check():
    article = {
        "content_md": RUN_47_URL_LINES_FIXTURE + RUN_47_CARDS_FIXTURE,
        "meta_title": "YouTube Monetization Guide",
        "meta_description": "Learn how YouTube monetization works.",
        "faq": [],
    }

    assert blog_pipeline._lowercase_youtube_fields(article) == []

    article["content_md"] += "\nUse youtube monetization rules in your plan."
    assert blog_pipeline._lowercase_youtube_fields(article) == ["content_md"]


def test_lowercase_youtube_check_ignores_bare_and_url_like_tokens():
    clean = {
        "content_md": (
            "https://support.google.com/youtube/answer/72857 "
            "blog.youtube/news-and-events/youtube-update "
            "[blog.youtube/youtube-update](https://blog.youtube/youtube-update) "
            "/tools/youtube-to-shorts"
        ),
        "meta_title": "YouTube guide",
        "meta_description": "Use the YouTube guide.",
        "faq": [],
    }

    assert blog_pipeline._lowercase_youtube_fields(clean) == []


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

## Where Minti Studio helps

Choose the workflow that fits this topic.

:::cards
### Editors apply the rule {featured, badge: Done for you, icon: user-check, meta: Autopilot · first month free, button: Start with Autopilot -> /autopilot}
Editors find complete moments that follow the rule for you.
### Apply the rule yourself {badge: Self-serve, icon: scissors, meta: Free to start, button: Try the free tool -> /tools/youtube-to-shorts}
Choose the exact transcript sentences that follow the rule.
:::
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


def test_internal_brief_term_is_rejected_in_content_and_faq_as_a_whole_word():
    article = {
        "content_md": "Use the brief to plan this article, but debrief is a different word.",
        "faq": [{"question": "What is the Brief?", "answer": "An internal term."}],
    }

    assert blog_pipeline._internal_term_fields(article) == ["content_md", "faq"]
    assert blog_pipeline._internal_term_fields(
        {"content_md": "A short debrief helps.", "faq": []}
    ) == []


def test_duplicate_markdown_image_url_is_rejected():
    content = """![First](/img/revenue.png \"Revenue\")

![Second](/img/revenue.png \"Reach\")

![Unique](/img/thresholds.png)
"""

    assert blog_pipeline._duplicate_markdown_image_urls(content) == ["/img/revenue.png"]
    assert blog_pipeline._duplicate_markdown_image_urls("![Only](/img/revenue.png)") == []


def test_semrush_rejects_promotional_links_before_cards_block():
    topic = {"source_type": "semrush", "brief": ""}
    content = """## At a glance

| Rule | Detail |
|---|---|
| One | Two |

[Register](https://mintistudio.com/video_shorts/register/)
[Autopilot](/autopilot)

## Where Minti Studio helps

Choose a workflow.

:::cards
### Editors help {featured, button: Start with Autopilot -> /autopilot}
Editors prepare the topic for you.
### Do it yourself {button: Try the free tool -> /tools/youtube-to-shorts}
Choose the topic yourself in Minti.
:::

[Final CTA](https://mintistudio.com/video_shorts/register)
"""

    issues = blog_pipeline._semrush_content_issues(content, topic)

    assert "Semrush topic contains promotional link before :::cards block: /autopilot" in issues
    assert "Semrush topic contains promotional link before :::cards block: /video_shorts/register" in issues
    clean = content.replace(
        "[Register](https://mintistudio.com/video_shorts/register/)\n[Autopilot](/autopilot)\n\n",
        "",
    )
    assert blog_pipeline._semrush_content_issues(clean, topic) == []


def test_steps_and_checklist_require_labeled_items_with_body_lines():
    valid = """:::steps
### Upload the Short
Open YouTube Studio and choose the file.
### Schedule it
Choose the date, time and time zone.
:::

:::checklist
### Same slot
Post at the same time each day you publish.
### Enough data
Compare several Shorts, not one.
:::
"""
    malformed = """:::steps
1. Upload the Short.
2. Choose Schedule.
:::

:::checklist
### Same slot
### Enough data
Compare several Shorts, not one.
:::
"""

    assert blog_pipeline._structured_list_component_issues(valid) == []
    issues = blog_pipeline._structured_list_component_issues(malformed)
    assert ':::steps block 1 must use "### label" items followed by body lines' in issues
    assert ":::checklist block 1 item 1 must include body lines" in issues


def test_run_55_repairs_designer_bullets_and_fills_failure_reason(monkeypatch):
    source = """## A simple educational clip

- Open with the problem or question
- Show the exercise or explain the mistake
- End with a clear reminder that the clip is educational"""
    designer_output = """## A simple educational clip

:::steps
- Open with the problem or question
- Show the exercise or explain the mistake
- End with a clear reminder that the clip is educational
:::"""

    repaired, repairs, fell_back = blog_pipeline._repair_designer_blocks(
        source,
        designer_output,
        {"source_type": "semrush"},
    )

    assert repaired == source
    assert fell_back is False
    assert repairs == ["designer :::steps plain-bullet block converted back to a bullet list"]

    other_invalid = designer_output.replace("- Open", "1. Open")
    fallback, fallback_repairs, fell_back = blog_pipeline._repair_designer_blocks(
        source,
        other_invalid,
        {"source_type": "semrush"},
    )
    assert fallback == source
    assert fell_back is True
    assert any("designer skipped: invalid introduced block" in note for note in fallback_repairs)

    blocking_issue = ':::steps block 1 must use "### label" items followed by body lines'
    reason = blog_pipeline._final_failure_reason(
        RuntimeError("pre-save blog checks failed"),
        {"blocking_issues": [blocking_issue]},
    )
    sent = {}

    def fake_send(**kwargs):
        sent.update(kwargs)
        return {"status": "accepted"}

    monkeypatch.setattr(blog_pipeline, "send_blog_run_notification", fake_send)
    notification = blog_pipeline._notify_run(
        state=blog_pipeline.PipelineState(topic={"id": 562}, run_id=None, dry_run=True),
        status_label="failed",
        title="Run 55 test",
        reason=reason,
    )

    assert notification["status"] == "done"
    assert sent["reason"] == blocking_issue


def test_writer_prompt_states_semrush_table_source_and_neutrality_rules():
    writer = blog_pipeline._writer_prompt()
    reviewer = blog_pipeline._reviewer_prompt("doctors")
    designer = blog_pipeline._designer_prompt()

    assert 'topic.source_type is "semrush"' in writer
    assert 'one compact "at a glance" Markdown table near the top' in writer
    assert "Link every official source URL listed in topic.brief" in writer
    assert 'exactly one "Where Minti Studio helps" section' in writer
    assert "button: Start with Autopilot -> /autopilot" in writer
    assert "button: Try the free tool -> /tools/youtube-to-shorts" in writer
    assert "topic-specific title of about six words maximum" in writer
    assert "Never reuse the example titles" in writer
    assert "Each Short starts and ends on one clear point. Every week." in writer
    assert "Mark the start and end in the transcript. Minti makes the Short." in writer
    assert "the only exception to the general no-price language rule" in writer
    assert "hard limit of 15 words" in writer
    assert blog_pipeline.SEMRUSH_CARD_DEFAULT_BODIES[0] in writer
    assert blog_pipeline.SEMRUSH_CARD_DEFAULT_BODIES[1] in writer
    assert "Never create a second cards block" in designer
    for prompt in (writer, reviewer):
        assert "https://support.google.com/youtube/answer/12796915" in prompt
        assert 'must not be labeled "Create Shorts"' in prompt or 'never label it "Create Shorts"' in prompt
        assert "https://support.google.com/youtube/answer/57407" in prompt


def test_run_51_final_output_repairs_cards_images_and_related_titles(monkeypatch):
    monkeypatch.setattr(
        blog_pipeline,
        "_load_manifest",
        lambda: [
            {"id": "weekly-shorts-routine", "alt": "Weekly routine", "use_for": ["workflow"]},
            {"id": "layout-auto-single", "alt": "Centered speaker", "use_for": ["layout"]},
            {"id": "your-clips-ai-scores", "alt": "Scored clips", "use_for": ["clips"]},
        ],
    )
    topic = {"source_type": "semrush", "title": "Marketing for Doctors"}
    article = {
        "title": topic["title"],
        "slug": "marketing-for-doctors",
        "summary": "A practical guide.",
        "content_md": RUN_51_FINAL_FIXTURE,
        "visuals": [
            {
                "marker": "IMAGE_1",
                "type": "generate",
                "screenshot_id": "weekly-shorts-routine",
                "prompt": "Generate a weekly routine",
            },
            {"marker": "IMAGE_2", "type": "screenshot", "screenshot_id": "layout-auto-single"},
            {"marker": "IMAGE_3", "type": "screenshot", "screenshot_id": "your-clips-ai-scores"},
        ],
    }
    published = [
        {
            "url": "https://mintistudio.com/video_shorts/blog/how-busy-doctors-can-grow-a-youtube-channel-in-one-hour-a-week/",
            "title": "Social Media for Doctors: A Simple Weekly Video Plan",
        }
    ]

    article = blog_pipeline._apply_post_designer_repairs(article, topic, published)
    article = blog_pipeline._normalize_article_payload(article, topic)

    assert blog_pipeline.SEMRUSH_CARD_DEFAULT_BODIES[0] in article["content_md"]
    assert blog_pipeline.SEMRUSH_CARD_DEFAULT_BODIES[1] in article["content_md"]
    assert blog_pipeline._semrush_cards_issues(article["content_md"]) == []
    assert "[Social Media for Doctors: A Simple Weekly Video Plan]" in article["content_md"]
    assert [visual["type"] for visual in article["visuals"]] == ["screenshot", "screenshot", "screenshot"]
    assert "prompt" not in article["visuals"][0]
    assert article["content_md"].rfind("<!-- IMAGE_") < article["content_md"].rfind(blog_pipeline.CTA_URL)
    assert not re.search(
        r"<!--\s*IMAGE_[123]\s*-->\s*<!--\s*IMAGE_[123]\s*-->",
        article["content_md"],
    )
    marker_sections = {
        blog_pipeline._previous_h2_and_first_paragraph(article["content_md"], marker)[0]
        for marker in blog_pipeline.IMAGE_MARKERS
    }
    assert len(marker_sections) == 3
    repairs = article["visual_repairs"]
    assert any("replaced 17-word body" in note for note in repairs)
    assert any("forced valid screenshot_id" in note for note in repairs)
    assert any("evenly spaced H2 section ends" in note for note in repairs)
    assert any("related guide title" in note for note in repairs)


def test_writer_prompt_uses_flexible_word_target_only_for_semrush_topics():
    semrush = blog_pipeline._writer_prompt({"source_type": "semrush"})
    other = blog_pipeline._writer_prompt({"source_type": "llm"})
    rule = (
        "700–1,300 words, only as long as the topic needs; never repeat the same point "
        "or add filler to reach a length."
    )

    assert rule in semrush
    assert rule not in other
    assert other == blog_pipeline._writer_prompt()


def test_semrush_cards_check_accepts_the_standard_topic_specific_block():
    content = """## Where Minti Studio helps

Choose the workflow that fits this topic.

:::cards
### Editors shape each lesson {featured, badge: Done for you, icon: user-check, meta: Autopilot · first month free, button: Start with Autopilot -> /autopilot}
Editors turn each lesson into a focused Short for you.
### Shape each lesson yourself {badge: Self-serve, icon: scissors, meta: Free to start, button: Try the free tool -> /tools/youtube-to-shorts}
Mark the lesson sentences you want to turn into a Short.
:::
"""

    assert blog_pipeline._semrush_cards_issues(content) == []


def test_semrush_cards_check_rejects_missing_link_and_long_body():
    content = """## Where Minti Studio helps

Choose the workflow that fits this topic.

:::cards
### Editors shape each lesson {featured, button: Start with Autopilot -> /autopilot}
This body line contains far too many words for a concise visual card and must be rejected by the deterministic check today.
### Shape each lesson yourself {button: Try it -> /wrong-tool}
Mark the lesson sentences yourself.
:::
"""

    issues = blog_pipeline._semrush_cards_issues(content)

    assert any("missing required button link: /tools/youtube-to-shorts" in issue for issue in issues)
    assert any("card 1 body" in issue and "maximum is 15" in issue for issue in issues)


def test_semrush_cards_check_rejects_duplicate_blocks_and_wrong_card_count():
    one_card = """## Where Minti Studio helps

Choose one.

:::cards
### One card {button: Start -> /autopilot}
Short body with /tools/youtube-to-shorts included for this check.
:::
"""
    duplicate = one_card + "\n:::cards\n### Extra\nShort body.\n### Extra two\nShort body.\n:::\n"

    assert "Semrush :::cards block must contain exactly 2 cards; found 1" in blog_pipeline._semrush_cards_issues(one_card)
    assert blog_pipeline._semrush_cards_issues(duplicate) == [
        "Semrush topic content must contain exactly one complete :::cards block"
    ]


def test_run_47_cards_fixture_keeps_missing_autopilot_failure_actionable():
    content = "## Where Minti Studio helps\n\nChoose a workflow.\n\n" + RUN_47_CARDS_FIXTURE

    issues = blog_pipeline._semrush_cards_issues(content)

    assert len(issues) == 1
    assert "missing required button link: /autopilot" in issues[0]
    assert "button: Start with Autopilot -> /autopilot" in issues[0]


def test_cards_link_check_normalizes_absolute_urls_and_trailing_slashes():
    corrected = RUN_47_CARDS_FIXTURE.replace(
        "button: Start with Autopilot -> /tools/youtube-to-shorts",
        "button: Start with Autopilot -> https://mintistudio.com/autopilot/",
        1,
    ).replace(
        "button: Try it -> /tools/youtube-to-shorts",
        "button: Try it -> https://www.mintistudio.com/tools/youtube-to-shorts/",
        1,
    )
    content = "## Where Minti Studio helps\n\nChoose a workflow.\n\n" + corrected

    assert blog_pipeline._semrush_cards_issues(content) == []


def test_run_48_cards_revision_repairs_only_the_wrong_button_attribute():
    content = "## Where Minti Studio helps\n\nChoose a workflow.\n\n" + RUN_48_CARDS_FIXTURE

    repaired, notes = blog_pipeline._repair_semrush_card_button_links(content)

    assert notes == [
        "card 2: set `button: Try the free tool -> /tools/youtube-to-shorts`"
    ]
    assert "### Revenue-ready clips" in repaired
    assert "Editors find the moments, fix the cuts, and prepare Shorts for your channel." in repaired
    assert "### Self-serve clipping" in repaired
    assert "Paste a YouTube link and turn one recording into Shorts yourself." in repaired
    assert "/video_shorts/#pricing" not in repaired
    assert blog_pipeline._semrush_cards_issues(repaired) == []


def test_run_47_cards_revision_adds_the_missing_autopilot_button():
    content = "## Where Minti Studio helps\n\nChoose a workflow.\n\n" + RUN_47_CARDS_FIXTURE

    repaired, notes = blog_pipeline._repair_semrush_card_button_links(content)

    assert notes == [
        "card 1: set `button: Start with Autopilot -> /autopilot`"
    ]
    assert "button: Start with Autopilot -> /autopilot" in repaired
    assert "button: Try it -> /tools/youtube-to-shorts" in repaired
    assert blog_pipeline._semrush_cards_issues(repaired) == []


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
