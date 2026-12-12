import re

import scripts.blog_pipeline as blog_pipeline
from scripts.blog_pipeline import (
    CTA_URL,
    _apply_keyword_faq_revision,
    _coerce_reading_time_minutes,
    _designer_guard_path,
    _existing_article_code_checks,
    _keyword_faq_revision_prompt,
    _keyword_faq_payload,
    _meta_description_retry_issue,
    _move_visual_blocks_after_intro_lists,
    _normalize_article_payload,
    _revision_rejection_reason,
    _strip_injected_markdown_images,
    _sync_component_blocks_to_visual_plan,
)


def _base_article(content_md: str, visuals=None):
    return {
        "title": "Placeholder Test",
        "slug": "placeholder-test",
        "summary": "A short summary.",
        "content_md": content_md,
        "visuals": visuals if visuals is not None else [],
    }


def test_keyword_faq_meta_retry_reports_failing_length_and_prompt_limit():
    meta_description = "x" * 158
    checks = {
        "ok": False,
        "issues": ["meta description must be a complete sentence of at most 155 characters"],
    }

    retry_issue = _meta_description_retry_issue({"meta_description": meta_description}, checks)

    assert "158 characters" in retry_issue
    assert "no more than 155 characters" in retry_issue
    assert "Return only meta_title, meta_description, and faq" in retry_issue
    assert "no more than 155 characters total" in _keyword_faq_revision_prompt()
    assert _meta_description_retry_issue({"meta_description": "Short sentence."}, {"ok": True, "issues": []}) is None


def test_keyword_faq_revision_never_receives_or_changes_content_md():
    article = {
        "content_md": "## Approved heading\n\nApproved body.",
        "meta_title": "Old title",
        "meta_description": "Old description.",
        "faq": [],
    }
    topic = {
        "title": "How Long Can YouTube Shorts Be?",
        "primary_keyword": "how long can youtube shorts be",
        "brief": "Use only the supplied platform limit.",
    }
    payload = _keyword_faq_payload(topic, article, ["keyword missing"])
    output = {
        "meta_title": "How Long Can YouTube Shorts Be?",
        "meta_description": "How long can YouTube Shorts be? Learn the current limit.",
        "faq": [{"question": "How long can YouTube Shorts be?", "answer": "Use the current platform limit."}],
        "content_md": "## Rewritten heading\n\nRewritten body.",
    }

    revised = _apply_keyword_faq_revision(article, output)

    assert "content_md" not in payload
    assert "content_md" not in payload["current_metadata"]
    assert revised["content_md"] == article["content_md"]
    assert revised["meta_description"] == output["meta_description"]


def test_existing_article_checks_cannot_mutate_approved_body(monkeypatch):
    article = {"content_md": "## Approved heading\n\nApproved body.", "slug": "approved"}

    def mutating_checks(candidate, _screenshots, _published, _topic):
        candidate["content_md"] = "rewritten"
        candidate["slug"] = "approved-2"
        return {"ok": True, "fixed": {"slug": "approved-2"}, "issues": []}

    monkeypatch.setattr(blog_pipeline, "_code_checks", mutating_checks)
    checks = _existing_article_code_checks(article, [], [], {})

    assert article["content_md"] == "## Approved heading\n\nApproved body."
    assert article["slug"] == "approved"
    assert "slug" not in checks["fixed"]


def test_designer_guard_retries_once_then_falls_back_to_approved_prose():
    approved = "## Keep this heading\n\nKeep this approved sentence."
    changed = "Keep this approved sentence."

    content, status, first_note = _designer_guard_path(approved, changed, final_attempt=False)
    assert content == approved
    assert status == "retry"
    assert "designer altered approved prose" in first_note

    content, status, final_note = _designer_guard_path(approved, changed, final_attempt=True)
    assert content == approved
    assert status == "skipped"
    assert final_note == "designer skipped: prose changed"


def test_reading_time_is_coerced_to_integer_minutes():
    article = _normalize_article_payload(
        {
            **_base_article(" ".join(["word"] * 401)),
            "reading_time": "8 min read",
        }
    )

    assert article["reading_time"] == 8
    assert isinstance(article["reading_time"], int)
    assert _coerce_reading_time_minutes("9", "short body") == 9
    assert _coerce_reading_time_minutes("read soon", " ".join(["word"] * 401)) == 3


def test_normalizes_bare_and_wrong_placeholder_syntax(monkeypatch):
    monkeypatch.setattr(
        blog_pipeline,
        "_load_manifest",
        lambda: [{"id": "s1", "alt": "One"}, {"id": "s2", "alt": "Two"}],
    )
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "Intro paragraph.",
                    "## First",
                    "Use IMAGE_1 here.",
                    "## Second",
                    "Use [IMAGE_2] here.",
                    "## Third",
                    "Use [[ IMAGE_3 ]] here.",
                ]
            ),
            visuals=[
                {"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": "s1"},
                {"marker": "IMAGE_2", "type": "screenshot", "screenshot_id": "s2"},
                {"marker": "IMAGE_3", "type": "generate", "prompt": "A text-free support visual"},
            ],
        )
    )

    assert article["content_md"].count("<!-- IMAGE_1 -->") == 1
    assert article["content_md"].count("<!-- IMAGE_2 -->") == 1
    assert article["content_md"].count("<!-- IMAGE_3 -->") == 1
    assert "IMAGE_1 here" not in article["content_md"]
    assert "[IMAGE_2]" not in article["content_md"]
    assert "[[ IMAGE_3 ]]" not in article["content_md"]


def test_removes_duplicate_placeholders(monkeypatch):
    monkeypatch.setattr(
        blog_pipeline,
        "_load_manifest",
        lambda: [{"id": "s1", "alt": "One"}, {"id": "s2", "alt": "Two"}],
    )
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "Intro paragraph.",
                    "## First",
                    "<!--IMAGE_1-->",
                    "More copy.",
                    "<!-- IMAGE_1 -->",
                    "## Second",
                    "IMAGE_2",
                    "## Third",
                    "IMAGE_3",
                ]
            ),
            visuals=[
                {"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": "s1"},
                {"marker": "IMAGE_2", "type": "screenshot", "screenshot_id": "s2"},
                {"marker": "IMAGE_3", "type": "generate", "prompt": "A text-free support visual"},
            ],
        )
    )

    assert article["content_md"].count("<!-- IMAGE_1 -->") == 1
    assert article["content_md"].count("<!-- IMAGE_2 -->") == 1
    assert article["content_md"].count("<!-- IMAGE_3 -->") == 1


def test_inserts_missing_placeholders_after_section_paragraphs(monkeypatch):
    monkeypatch.setattr(
        blog_pipeline,
        "_load_manifest",
        lambda: [{"id": "s1", "alt": "One"}, {"id": "s2", "alt": "Two"}],
    )
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "# Title",
                    "Intro paragraph.",
                    "## Plan the workflow",
                    "This paragraph explains the first workflow section.",
                    "- A list item should not receive an inserted marker.",
                    "## Batch the clips",
                    "This paragraph explains the second workflow section.",
                    "## Final CTA",
                    "Start creating clips today.",
                ]
            ),
            visuals=[
                {"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": "s1"},
                {"marker": "IMAGE_2", "type": "screenshot", "screenshot_id": "s2"},
                {"marker": "IMAGE_3", "type": "generate", "prompt": "A text-free support visual"},
            ],
        )
    )

    content = article["content_md"]
    assert content.count("<!-- IMAGE_1 -->") == 1
    assert content.count("<!-- IMAGE_2 -->") == 1
    assert content.count("<!-- IMAGE_3 -->") == 1
    assert content.index("This paragraph explains the first workflow section.") < content.index("<!-- IMAGE_1 -->")
    assert content.index("<!-- IMAGE_1 -->") < content.index("<!-- IMAGE_2 -->") < content.index("<!-- IMAGE_3 -->")
    assert content.index("<!-- IMAGE_3 -->") < content.index("## Final CTA")
    assert not re.search(
        r"<!--\s*IMAGE_[123]\s*-->\s*<!--\s*IMAGE_[123]\s*-->",
        content,
    )


def test_visuals_are_filled_and_valid_screenshot_ids_are_preserved(monkeypatch):
    monkeypatch.setattr(
        blog_pipeline,
        "_load_manifest",
        lambda: [
            {"id": "a", "alt": "A", "use_for": ["one"]},
            {"id": "b", "alt": "B", "use_for": ["two"]},
            {"id": "c", "alt": "C", "use_for": ["three"]},
        ],
    )
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## One",
                    "First context.",
                    "<!-- IMAGE_1 -->",
                    "## Two",
                    "Second context.",
                    "<!-- IMAGE_2 -->",
                    "## Three",
                    "Third context.",
                    "<!-- IMAGE_3 -->",
                ]
            ),
            visuals=[
                {"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": "a"},
                {"marker": "IMAGE_2", "type": "screenshot", "screenshot_id": "b"},
                {"marker": "IMAGE_3", "type": "screenshot", "screenshot_id": "c"},
            ],
        )
    )

    assert [visual["marker"] for visual in article["visuals"]] == ["IMAGE_1", "IMAGE_2", "IMAGE_3"]
    assert all(visual["type"] == "screenshot" for visual in article["visuals"])
    assert all("prompt" not in visual for visual in article["visuals"])


def test_empty_screenshot_id_repairs_to_relevant_available_screenshot(monkeypatch):
    monkeypatch.setattr(
        blog_pipeline,
        "_load_manifest",
        lambda: [
            {"id": "workflow-shot", "alt": "Workflow screenshot", "use_for": ["workflow", "shorts later"]},
            {"id": "analytics-shot", "alt": "Analytics screenshot", "use_for": ["analytics"]},
        ],
    )
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## How this becomes Shorts later",
                    "This section explains the workflow.",
                    "<!-- IMAGE_1 -->",
                    "## Second",
                    "More body.",
                    "<!-- IMAGE_2 -->",
                    "## Third",
                    "More body.",
                    "<!-- IMAGE_3 -->",
                ]
            ),
            visuals=[{"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": ""}],
        )
    )

    assert article["visuals"][0]["type"] == "screenshot"
    assert article["visuals"][0]["screenshot_id"] == "workflow-shot"
    assert "IMAGE_1: repaired screenshot slot" in article["visual_repairs"][0]


def test_held_or_unknown_screenshot_id_repairs_to_generate(monkeypatch):
    monkeypatch.setattr(blog_pipeline, "_load_manifest", lambda: [])
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## Objection planning",
                    "Use buyer questions as the source.",
                    "<!-- IMAGE_1 -->",
                    "## Second",
                    "More body.",
                    "<!-- IMAGE_2 -->",
                    "## Third",
                    "More body.",
                    "<!-- IMAGE_3 -->",
                ]
            ),
            visuals=[{"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": "held-shot"}],
        )
    )

    assert article["visuals"][0]["type"] == "generate"
    assert "Objection planning" in article["visuals"][0]["prompt"]
    assert "invalid id 'held-shot' to generate" in article["visual_repairs"][0]


def test_mislabeled_flow_and_compare_screenshot_slots_are_retyped(monkeypatch):
    monkeypatch.setattr(blog_pipeline, "_load_manifest", lambda: [])
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## Flow",
                    "A workflow section.",
                    ":::flow Workflow caption",
                    "video | Long video | Full recording",
                    "clips | Five Shorts | Best moments",
                    ":::",
                    "## Compare",
                    "The article mentions 100K views and +120 subscribers.",
                    ":::compare Metric caption",
                    "eye | 100K | Views on Shorts | up",
                    "users | +120 | New subscribers | flat",
                    "note: Views are useful.",
                    ":::",
                    "## Third",
                    "More body.",
                    "<!-- IMAGE_3 -->",
                ]
            ),
            visuals=[
                {"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": ""},
                {"marker": "IMAGE_2", "type": "screenshot", "screenshot_id": ""},
                {"marker": "IMAGE_3", "type": "generate", "prompt": "A text-free support visual"},
            ],
        )
    )

    assert article["visuals"][0]["type"] == "flow"
    assert article["visuals"][1]["type"] == "compare"
    assert "<!-- IMAGE_1 -->" not in article["content_md"]
    assert "<!-- IMAGE_2 -->" not in article["content_md"]
    assert any("to flow" in note for note in article["visual_repairs"])
    assert any("to compare" in note for note in article["visual_repairs"])


def test_valid_screenshot_ids_are_preserved_as_screenshots(monkeypatch):
    monkeypatch.setattr(
        blog_pipeline,
        "_load_manifest",
        lambda: [
            {"id": "a", "alt": "A", "use_for": ["one"]},
            {"id": "b", "alt": "B", "use_for": ["two"]},
            {"id": "c", "alt": "C", "use_for": ["three"]},
        ],
    )
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## One",
                    "First context.",
                    "<!-- IMAGE_1 -->",
                    "## Two",
                    "Second context.",
                    "<!-- IMAGE_2 -->",
                    "## Three",
                    "Third context.",
                    "<!-- IMAGE_3 -->",
                ]
            ),
            visuals=[
                {"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": "a"},
                {"marker": "IMAGE_2", "type": "screenshot", "screenshot_id": "b"},
                {"marker": "IMAGE_3", "type": "screenshot", "screenshot_id": "c"},
            ],
        )
    )

    assert [visual["type"] for visual in article["visuals"]] == ["screenshot", "screenshot", "screenshot"]
    assert all("prompt" not in visual for visual in article["visuals"])


def test_extra_generate_slot_is_removed_when_no_screenshot_fits(monkeypatch):
    monkeypatch.setattr(blog_pipeline, "_load_manifest", lambda: [])
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## One",
                    "First context.",
                    "<!-- IMAGE_1 -->",
                    "## Two",
                    "Second context.",
                    ":::flow Workflow",
                    "video | Long video | Full recording",
                    "clips | Five Shorts | Best moments",
                    ":::",
                    "## Three",
                    "Third context.",
                    "<!-- IMAGE_3 -->",
                ]
            ),
            visuals=[
                {"marker": "IMAGE_1", "type": "generate", "prompt": "A text-free support visual"},
                {"marker": "IMAGE_2", "type": "flow"},
                {"marker": "IMAGE_3", "type": "generate", "prompt": "Another text-free support visual"},
            ],
        )
    )

    assert [(visual["marker"], visual["type"]) for visual in article["visuals"]] == [
        ("IMAGE_1", "generate"),
        ("IMAGE_2", "flow"),
    ]
    assert "<!-- IMAGE_3 -->" not in article["content_md"]
    assert "IMAGE_3: removed extra generate slot and marker" in article["visual_repairs"]


def test_invalid_empty_markdown_image_url_is_removed(monkeypatch):
    monkeypatch.setattr(blog_pipeline, "_load_manifest", lambda: [])
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## One",
                    "First context.",
                    "![Broken visual](/video_shorts/static/img/blog/example/.png \"Broken\")",
                    "<!-- IMAGE_1 -->",
                ]
            ),
            visuals=[{"marker": "IMAGE_1", "type": "generate", "prompt": "A text-free support visual"}],
        )
    )

    assert "/.png" not in article["content_md"]
    assert "removed invalid markdown image URL: /video_shorts/static/img/blog/example/.png" in article["visual_repairs"]


def test_pre_rendered_article_markdown_image_is_removed(monkeypatch):
    monkeypatch.setattr(blog_pipeline, "_load_manifest", lambda: [])
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## One",
                    "First context.",
                    "![Duplicate screenshot](/video_shorts/static/img/blog/example/transcript-selection.png \"Duplicate\")",
                    "<!-- IMAGE_1 -->",
                ]
            ),
            visuals=[{"marker": "IMAGE_1", "type": "generate", "prompt": "A text-free support visual"}],
        )
    )

    assert "transcript-selection.png" not in article["content_md"]
    assert any("removed pre-rendered article image markdown" in note for note in article["visual_repairs"])


def test_extra_component_blocks_are_removed(monkeypatch):
    monkeypatch.setattr(blog_pipeline, "_load_manifest", lambda: [])
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## One",
                    "First context.",
                    ":::flow Planned",
                    "video | Long video | Full recording",
                    "clips | Five Shorts | Best moments",
                    ":::",
                    ":::flow Extra",
                    "calendar | Schedule | Keep cadence",
                    "check | Review | Approve clips",
                    ":::",
                ]
            ),
            visuals=[{"marker": "IMAGE_1", "type": "flow"}],
        )
    )

    assert article["content_md"].count(":::flow") == 1
    assert "Extra" not in article["content_md"]
    assert "removed unplanned :::flow block" in article["visual_repairs"]


def test_extra_generate_slot_repairs_to_relevant_screenshot(monkeypatch):
    monkeypatch.setattr(
        blog_pipeline,
        "_load_manifest",
        lambda: [{"id": "analytics-shot", "alt": "Analytics screenshot", "use_for": ["analytics"]}],
    )
    article = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## Creative",
                    "First context.",
                    "<!-- IMAGE_1 -->",
                    "## Analytics",
                    "Second context.",
                    "<!-- IMAGE_2 -->",
                    "## Ending",
                    "Final context.",
                    ":::flow Workflow",
                    "video | Long video | Full recording",
                    "clips | Five Shorts | Best moments",
                    ":::",
                ]
            ),
            visuals=[
                {"marker": "IMAGE_1", "type": "generate", "prompt": "A text-free support visual"},
                {"marker": "IMAGE_2", "type": "generate", "prompt": "Another text-free support visual"},
                {"marker": "IMAGE_3", "type": "flow"},
            ],
        )
    )

    assert [(visual["marker"], visual["type"]) for visual in article["visuals"]] == [
        ("IMAGE_1", "generate"),
        ("IMAGE_2", "screenshot"),
        ("IMAGE_3", "flow"),
    ]
    assert article["visuals"][1]["screenshot_id"] == "analytics-shot"
    assert "IMAGE_2: repaired extra generate slot to screenshot_id 'analytics-shot'" in article["visual_repairs"]


def test_code_checks_repairs_mechanical_generate_cap(monkeypatch):
    monkeypatch.setattr(blog_pipeline, "_load_manifest", lambda: [])
    monkeypatch.setattr(blog_pipeline, "_unique_slug", lambda slug: slug)
    article = _base_article(
        "\n\n".join(
            [
                "## One",
                f"Read more at {CTA_URL}. " + "Useful planning copy. " * 80,
                "<!-- IMAGE_1 -->",
                "## Two",
                "Useful production copy. " * 80,
                "<!-- IMAGE_2 -->",
                "## Three",
                "Useful review copy. " * 80,
                "<!-- IMAGE_3 -->",
            ]
        ),
        visuals=[
            {"marker": "IMAGE_1", "type": "generate", "prompt": "A text-free support visual"},
            {"marker": "IMAGE_2", "type": "generate", "prompt": "Another text-free support visual"},
            {"marker": "IMAGE_3", "type": "generate", "prompt": "A third text-free support visual"},
        ],
    )

    checks = blog_pipeline._code_checks(article, [], [{"url": CTA_URL, "title": "CTA"}])

    assert checks["ok"]
    assert len([visual for visual in article["visuals"] if visual["type"] == "generate"]) == 1
    assert article["content_md"].count("<!-- IMAGE_") == 1
    assert any("removed extra generate slot" in note for note in article["visual_repairs"])


def test_writer_schema_flags_empty_screenshot_id():
    violations = blog_pipeline._writer_schema_violations(
        _base_article(
            "## One\n\nBody.\n\n<!-- IMAGE_1 -->",
            visuals=[
                {"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": ""},
                {"marker": "IMAGE_2", "type": "flow"},
                {"marker": "IMAGE_3", "type": "compare"},
            ],
        ),
        [{"id": "valid-shot", "alt": "Valid shot"}],
    )

    assert "IMAGE_1: screenshot_id must be a listed available id, got ''" in violations


def test_writer_schema_rejects_visual_caption_headings():
    violations = blog_pipeline._writer_schema_violations(
        _base_article(
            "## One\n\nBody.\n\n### Screenshot: Product screen\n\n<!-- IMAGE_1 -->",
            visuals=[
                {"marker": "IMAGE_1", "type": "screenshot", "screenshot_id": "valid-shot"},
                {"marker": "IMAGE_2", "type": "flow"},
                {"marker": "IMAGE_3", "type": "compare"},
            ],
        ),
        [{"id": "valid-shot", "alt": "Valid shot", "type": "screenshot"}],
    )

    assert "visual labels must be captions, never Screenshot: or Example Short: headings" in violations


def test_inline_illustration_moves_to_first_matching_h2():
    content = """## Max length versus ideal length

The ideal cut keeps one point.

## When a longer Short makes sense

A longer story may need more room.

<!-- IMAGE_1 -->
"""
    moved, notes = blog_pipeline._move_inline_illustrations_to_matching_sections(
        content,
        [
            {
                "marker": "IMAGE_1",
                "type": "generate",
                "alt": "Max length versus ideal length illustration",
                "caption": "Max length versus ideal length",
            }
        ],
    )

    assert moved.count("<!-- IMAGE_1 -->") == 1
    assert moved.index("## Max length versus ideal length") < moved.index("<!-- IMAGE_1 -->")
    assert moved.index("<!-- IMAGE_1 -->") < moved.index("## When a longer Short makes sense")
    assert notes == ["IMAGE_1: moved inline illustration to matching section"]


def test_missing_inline_illustration_marker_is_placed_in_matching_h2():
    content = """## Max length versus ideal length

The ideal cut keeps one point.

## Other section

Other copy.
"""
    moved, notes = blog_pipeline._move_inline_illustrations_to_matching_sections(
        content,
        [
            {
                "marker": "IMAGE_1",
                "type": "generate",
                "caption": "Max length versus ideal length",
            }
        ],
    )

    assert moved.index("## Max length versus ideal length") < moved.index("<!-- IMAGE_1 -->")
    assert moved.index("<!-- IMAGE_1 -->") < moved.index("## Other section")
    assert notes == ["IMAGE_1: placed inline illustration in matching section"]


def test_manifest_visual_labels_render_as_captions_not_headings():
    article = {
        "slug": "caption-test",
        "content_md": "## Screen\n\n<!-- IMAGE_1 -->\n\n## Short\n\n<!-- IMAGE_2 -->",
        "visuals": [
            {
                "marker": "IMAGE_1",
                "type": "screenshot",
                "screenshot_id": "design-styles",
                "caption": "Caption styles",
            },
            {
                "marker": "IMAGE_2",
                "type": "screenshot",
                "screenshot_id": "real-short-doctor-busy",
                "caption": "Screenshot: A finished doctor Short",
            },
        ],
    }

    replaced = blog_pipeline._replace_screenshot_placeholders(
        article,
        blog_pipeline._load_manifest(),
        copy_files=False,
    )

    assert '"Screenshot: Caption styles [screenshot]"' in replaced["content_md"]
    assert ":::motion real-short-doctor-busy\nExample Short: A finished doctor Short\n:::" in replaced["content_md"]
    assert "### Screenshot:" not in replaced["content_md"]


def test_meta_fields_are_not_silently_truncated():
    long_title = "This is a deliberately long title that should be rewritten by the writer instead of truncated"
    long_description = (
        "This is a deliberately long meta description for a Minti Studio blog article that should be "
        "rewritten as a complete sentence instead of being cut off by normalization."
    )
    article = _normalize_article_payload(
        {
            **_base_article("## One\n\nBody paragraph.\n\n<!-- IMAGE_1 -->\n\n<!-- IMAGE_2 -->\n\n<!-- IMAGE_3 -->"),
            "meta_title": long_title,
            "meta_description": long_description,
        }
    )

    assert article["meta_title"] == long_title
    assert article["meta_description"] == long_description


def test_revision_guard_rejects_article_body_loss():
    previous = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## Plan",
                    f"Keep the CTA {CTA_URL} and enough words " * 80,
                    "<!-- IMAGE_1 -->",
                    "## Produce",
                    "This section survives in the real article body. " * 80,
                    "<!-- IMAGE_2 -->",
                    "## Review",
                    "This section also survives in the real article body. " * 80,
                    "<!-- IMAGE_3 -->",
                ]
            )
        )
    )
    candidate = _normalize_article_payload(
        _base_article("<!-- IMAGE_1 -->\n\n<!-- IMAGE_2 -->\n\n<!-- IMAGE_3 -->")
    )

    reason = _revision_rejection_reason(previous, candidate)

    assert reason
    assert "word count dropped" in reason


def test_revision_guard_rejects_missing_cta():
    previous = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## Plan",
                    f"Read more at {CTA_URL}. " + "Useful planning copy. " * 80,
                    "<!-- IMAGE_1 -->",
                    "## Produce",
                    "Useful production copy. " * 80,
                    "<!-- IMAGE_2 -->",
                    "## Review",
                    "Useful review copy. " * 80,
                    "<!-- IMAGE_3 -->",
                ]
            )
        )
    )
    candidate = _normalize_article_payload(
        _base_article(
            "\n\n".join(
                [
                    "## Plan",
                    "Useful planning copy. " * 80,
                    "<!-- IMAGE_1 -->",
                    "## Produce",
                    "Useful production copy. " * 80,
                    "<!-- IMAGE_2 -->",
                    "## Review",
                    "Useful review copy. " * 80,
                    "<!-- IMAGE_3 -->",
                ]
            )
        )
    )

    assert _revision_rejection_reason(previous, candidate) == "CTA link disappeared"


def test_protected_blocks_round_trip():
    content = "\n\n".join(
        [
            "## Plan",
            "Keep the prose visible to the model.",
            ":::flow Workflow",
            "video | Long video | Full recording",
            "clips | Five Shorts | Best moments",
            ":::",
            "![Clips dashboard](/video_shorts/static/img/blog/library/transcript-clips.png \"Clips dashboard\")",
            ":::compare Metrics",
            "eye | 100K | Views on Shorts | up",
            "users | +120 | New subscribers | flat",
            "note: Views are useful.",
            ":::",
            "<!-- IMAGE_3 -->",
        ]
    )

    masked, blocks = blog_pipeline._mask_protected_blocks(content)
    restored, repairs = blog_pipeline._restore_masked_blocks(masked, masked, blocks)

    assert [block.token for block in blocks] == ["[[BLOCK_1]]", "[[BLOCK_2]]", "[[BLOCK_3]]", "[[BLOCK_4]]"]
    assert ":::flow" not in masked
    assert ":::compare" not in masked
    assert "<!-- IMAGE_3 -->" not in masked
    assert "![Clips dashboard]" not in masked
    assert restored == content
    assert repairs == []


def test_run_52_fixed_wording_and_template_blocks_do_not_leak_from_revision():
    reviewer = blog_pipeline._reviewer_prompt("general")
    for wording in ("Start free with Minti Studio", "Free to start", "Try the free tool"):
        assert wording in reviewer
    assert "approved UI/CTA wording, not a price claim" in reviewer
    assert "do not flag it or ask to change it" in reviewer

    writer_content = "\n\n".join(
        [
            "## Format choices",
            ":::compare Format decision",
            "eye | 9:16 | Full-screen phone view | up",
            "eyes | 1:1 | Square phone view | flat",
            "note: Both values are explained in the prose.",
            ":::",
            "## Workflow",
            ":::flow From recording to Short",
            "video | Start with source | Use one talk or interview",
            "clips | Find the moment | Choose a clear standalone point",
            "calendar | Reframe and publish | Send it out vertically",
            ":::",
        ]
    )
    masked, blocks = blog_pipeline._mask_protected_blocks(writer_content)
    leaked_examples = "\n\n".join(
        [
            ":::compare Optional short caption",
            "vertical | Full-screen phone view | Easy to follow | up",
            "landscape | Side bars on phones | Harder to watch on mobile | down",
            "note: Qualitative contrasts work best unless the exact metric is stated in prose.",
            ":::",
            ":::flow Optional short caption",
            "video | Long video | Your full recording",
            "clips | Short moment | Best moment, captioned",
            "calendar | Weekly calendar | Mon, Wed, Fri",
            ":::",
        ]
    )
    candidate = masked.replace("[[BLOCK_1]]", "").replace("[[BLOCK_2]]", "") + "\n\n" + leaked_examples

    restored, repairs = blog_pipeline._restore_candidate_article(
        {"content_md": candidate}, masked, blocks
    )

    assert ":::compare Format decision" in restored["content_md"]
    assert ":::flow From recording to Short" in restored["content_md"]
    assert blog_pipeline._template_placeholder_issues(restored["content_md"]) == []
    assert len([note for note in repairs if "over template placeholder" in note]) == 2
    assert len(blog_pipeline._template_placeholder_issues(leaked_examples)) == 3


def test_run_53_normalizes_youtube_fields_and_allows_site_page_links():
    article = _normalize_article_payload(
        {
            "title": "youtube editing guide",
            "summary": "A youtube summary at https://youtube.com/youtube.",
            "content_md": "Read the youtube guide at [youtube](https://youtube.com/youtube).",
            "meta_description": "A youtube description.",
            "faq": [
                {
                    "question": "Who edits youtube Shorts?",
                    "answer": "A youtube editor. See https://youtube.com/youtube.",
                }
            ],
        }
    )

    assert article["title"] == "YouTube editing guide"
    assert article["summary"] == "A YouTube summary at https://youtube.com/youtube."
    assert article["content_md"].startswith(
        "Read the YouTube guide at [YouTube](https://youtube.com/youtube)."
    )
    assert article["meta_description"] == "A YouTube description."
    assert article["faq"] == [
        {
            "question": "Who edits YouTube Shorts?",
            "answer": "A YouTube editor. See https://youtube.com/youtube.",
        }
    ]
    assert blog_pipeline._lowercase_youtube_fields(article) == []

    links = " ".join(
        [
            "[Pricing](/pricing)",
            "[Service](https://mintistudio.com/services/short-form-video-editing)",
        ]
    )
    allowed_paths = blog_pipeline._allowed_internal_site_paths([])
    assert all(
        blog_pipeline._internal_site_path(url) in allowed_paths
        for url in blog_pipeline._article_links(links)
    )
    reviewer = blog_pipeline._reviewer_prompt("general")
    for path in blog_pipeline.ALLOWED_INTERNAL_SITE_PATHS:
        assert path in reviewer


def test_run_52_like_final_review_is_clean_and_publishes(monkeypatch):
    state = blog_pipeline.PipelineState(topic={"id": 561}, run_id=None, dry_run=True)
    stale_review = {"total": 85, "blocking_issues": ["Stale issue before revision"], "fixes": []}
    clean_review = {"total": 85, "blocking_issues": [], "fixes": []}
    checks = {"ok": True, "issues": [], "blocking_issues": []}
    article = {
        "slug": "youtube-shorts-aspect-ratio-size-and-dimensions-2026-guide",
        "content_md": "## Final guide\n\nThe revised content is clean.",
        "cover_image_url": "/video_shorts/static/img/blog/example/cover.png",
    }
    reviewer_calls = []

    def fake_call_stage(_state, stage, _model, _prompt, payload):
        reviewer_calls.append((stage, payload["article"]["content_md"]))
        return clean_review, 0

    monkeypatch.setattr(blog_pipeline, "_call_stage", fake_call_stage)
    monkeypatch.setattr(blog_pipeline, "_record_pipeline_stage", lambda *_args, **_kwargs: None)

    final_review = blog_pipeline._run_final_review_after_last_revision(
        state=state,
        revision_changed_content=True,
        current_review=stale_review,
        article=article,
        checks=checks,
        topic={"cluster_slug": "general"},
        user_base={},
        published=[],
    )
    run_status = blog_pipeline._pipeline_run_status(
        keyword_faq_issues=[],
        designer_status="done",
        image_status="done",
        final_review=final_review,
        checks=checks,
    )

    monkeypatch.setattr(blog_pipeline, "BLOG_AUTO_PUBLISH", True)
    monkeypatch.setattr(blog_pipeline, "update_blog_article_status", lambda _article_id, _status: True)
    monkeypatch.setattr(blog_pipeline, "_http_status", lambda _url: 200)
    monkeypatch.setattr(blog_pipeline, "_indexability_status", lambda _url: {"ok": True})
    monkeypatch.setattr(blog_pipeline, "_sitemap_status", lambda _url: {"ok": True})
    published, reason, _verification = blog_pipeline._publish_if_clean(
        article_id=6929,
        article=article,
        checks=checks,
        run_status=run_status,
        final_score=blog_pipeline._review_score(final_review),
        image_status="done",
    )

    assert reviewer_calls == [("reviewer_final", article["content_md"])]
    assert final_review == clean_review
    assert run_status == "draft_ready"
    assert published is True
    assert reason is None


def test_missing_protected_token_is_reinserted():
    content = "\n\n".join(
        [
            "## Plan",
            "Keep this paragraph.",
            ":::flow Workflow",
            "video | Long video | Full recording",
            "clips | Five Shorts | Best moments",
            ":::",
            "## Proof",
            "Keep the screenshot nearby.",
            "<!-- IMAGE_2 -->",
        ]
    )
    masked, blocks = blog_pipeline._mask_protected_blocks(content)
    candidate = masked.replace("[[BLOCK_1]]", "").replace("Keep this paragraph.", "Keep this paragraph. Add one fix.")

    restored, repairs = blog_pipeline._restore_masked_blocks(masked, candidate, blocks)

    assert ":::flow Workflow" in restored
    assert "<!-- IMAGE_2 -->" in restored
    assert "[[BLOCK_" not in restored
    assert any("[[BLOCK_1]]: reinserted missing protected token" == repair for repair in repairs)


def test_duplicate_protected_token_is_repaired_once():
    content = "## Plan\n\nFirst paragraph.\n\n<!-- IMAGE_1 -->"
    masked, blocks = blog_pipeline._mask_protected_blocks(content)
    candidate = masked + "\n\n[[BLOCK_1]]"

    restored, repairs = blog_pipeline._restore_masked_blocks(masked, candidate, blocks)

    assert restored.count("<!-- IMAGE_1 -->") == 1
    assert repairs == ["[[BLOCK_1]]: removed duplicate protected token"]


def test_designer_guard_rejects_component_block_text_changes():
    before = "\n\n".join(
        [
            "## Plan",
            f"Send readers to {CTA_URL}. The article sentence stays the same.",
            ":::flow Workflow",
            "video | Long video | Full recording",
            "clips | Five Shorts | Best moments",
            ":::",
            "<!-- IMAGE_2 -->",
        ]
    )
    after = "\n\n".join(
        [
            "## Plan",
            f"Send readers to {CTA_URL}. The article sentence stays the same.",
            ":::flow Workflow",
            "calendar | Weekly calendar | Mon Wed Fri",
            "check | Done | Ready to publish",
            ":::",
            "<!-- IMAGE_2 -->",
        ]
    )

    ok, reason = blog_pipeline._guard_designer(before, after)

    assert not ok
    assert reason.startswith("designer altered approved prose")


def test_designer_guard_rejects_prose_changes():
    before = "\n\n".join(
        [
            "## Plan",
            f"Send readers to {CTA_URL}. A Short can give them one clear idea quickly.",
            "<!-- IMAGE_1 -->",
        ]
    )
    after = before.replace("one clear idea", "a 1 clear idea")

    ok, reason = blog_pipeline._guard_designer(before, after)

    assert not ok
    assert reason.startswith("designer altered approved prose")


def test_designer_guard_allows_component_wrapping_and_markers():
    before = "\n\n".join(
        [
            "## Plan",
            f"Send readers to {CTA_URL}. A Short can give them one clear idea quickly.",
            "It can also protect one private story.",
        ]
    )
    after = "\n\n".join(
        [
            "## Plan",
            ":::key",
            f"Send readers to {CTA_URL}. A Short can give them one clear idea quickly.",
            ":::",
            "<!-- IMAGE_1 -->",
            "It can also protect one private story.",
        ]
    )

    ok, reason = blog_pipeline._guard_designer(before, after)

    assert ok
    assert reason == "prose preserved"


def test_designer_guard_allows_checklist_and_cards_with_presentation_attributes():
    before = """## Choose

### One point
The Short makes a single point.

### Let editors do it
Editors prepare every Short.

### Do it yourself
Pick the sentences yourself.
"""
    after = """## Choose

:::checklist
### One point
The Short makes a single point.
:::

:::cards
### Let editors do it {featured, badge: Done for you, icon: user-check, meta: Weekly service, button: Start now -> /autopilot}
Editors prepare every Short.

### Do it yourself {badge: Self-serve, icon: scissors, meta: Free to start, button: Try it -> /tools/youtube-to-shorts}
Pick the sentences yourself.
:::
"""

    ok, reason = blog_pipeline._guard_designer(before, after)

    assert ok
    assert reason == "prose preserved"


def test_designer_guard_rejects_wrapper_outside_whitelist():
    before = "## Choose\n\nKeep this sentence."
    after = "## Choose\n\n:::carousel\nKeep this sentence.\n:::"

    ok, reason = blog_pipeline._guard_designer(before, after)

    assert not ok
    assert reason.startswith("designer altered approved prose")


def test_strip_injected_designer_markdown_images_before_guard():
    before = "\n\n".join(
        [
            "## Plan",
            f"Send readers to {CTA_URL}. A Short can give them one clear idea quickly.",
            "<!-- IMAGE_1 -->",
        ]
    )
    after = before.replace(
        "<!-- IMAGE_1 -->",
        "![Invented crop](/video_shorts/static/img/blog/wrong-slug/phone-friendly-crop.png)\n\n<!-- IMAGE_1 -->",
    )

    cleaned, removed = _strip_injected_markdown_images(before, after)
    ok, reason = blog_pipeline._guard_designer(before, cleaned)

    assert removed == ["![Invented crop](/video_shorts/static/img/blog/wrong-slug/phone-friendly-crop.png)"]
    assert "wrong-slug" not in cleaned
    assert ok
    assert reason == "prose preserved"


def test_strip_injected_designer_markdown_images_preserves_source_images():
    image = "![Existing screenshot](/video_shorts/static/img/blog/example/screen.png)"
    before = f"## Plan\n\n{image}\n\nKeep this prose."
    after = f"{before}\n\n![New image](/video_shorts/static/img/blog/wrong/new.png)"

    cleaned, removed = _strip_injected_markdown_images(before, after)

    assert image in cleaned
    assert removed == ["![New image](/video_shorts/static/img/blog/wrong/new.png)"]


def test_sync_component_blocks_keeps_planned_compare_by_caption():
    content = "\n\n".join(
        [
            "## Review",
            "Before you publish, review the path.",
            ":::compare Offer path clarity",
            "eye | Clear CTA | Easy next step | up",
            "users | Vague pitch | Harder to act | down",
            ":::",
            "More prose.",
            ":::compare Format review",
            "eye | Readable frame | Easier to follow | up",
            "users | Crowded frame | Harder to learn | down",
            ":::",
        ]
    )
    visuals = [
        {"marker": "IMAGE_1", "type": "generate"},
        {"marker": "IMAGE_2", "type": "compare", "caption": "Format review"},
        {"marker": "IMAGE_3", "type": "screenshot"},
    ]

    cleaned, notes = _sync_component_blocks_to_visual_plan(content, visuals, "compare")

    assert "Offer path clarity" not in cleaned
    assert "Format review" in cleaned
    assert notes == ["removed unplanned :::compare block"]


def test_move_visual_blocks_after_intro_list():
    content = "\n\n".join(
        [
            "Before you publish, you are checking three things:",
            ":::key",
            "Keep this idea visible.",
            ":::",
            "- the viewer can read the text",
            "- the next step is obvious",
            "- the offer path is clear",
            "Next paragraph.",
        ]
    )

    moved, notes = _move_visual_blocks_after_intro_lists(content)

    assert "three things:\n\n- the viewer can read the text" in moved
    assert moved.index("- the offer path is clear") < moved.index(":::key")
    assert notes == ["moved visual/component block after introduced list"]


def test_revision_guard_ignores_protected_block_text():
    previous = _base_article(
        "\n\n".join(
            [
                "## Plan",
                f"Keep the CTA {CTA_URL}. " + "Stable prose only. " * 80,
                ":::compare Metrics",
                ("eye | noisy block words | not prose | up\n" * 120).strip(),
                "users | +120 | New subscribers | flat",
                ":::",
                "## Produce",
                "This section survives. " * 80,
            ]
        )
    )
    candidate = _base_article(
        "\n\n".join(
            [
                "## Plan",
                f"Keep the CTA {CTA_URL}. " + "Stable prose only. " * 80,
                ":::compare Metrics",
                "eye | compact | block | up",
                "users | +120 | New subscribers | flat",
                ":::",
                "## Produce",
                "This section survives. " * 80,
            ]
        )
    )

    assert _revision_rejection_reason(previous, candidate) is None
