from itertools import product

from app.video_shorts.services.outreach_email_templates import (
    LONGFORM_NO_SHORTS_SIGNAL_EN,
    add_outreach_utms_to_text,
    render_bucket_followup_outreach_email,
    render_first_outreach_email_variant,
    render_outreach_email,
    shorten_outreach_video_title,
    should_include_longform_no_shorts_signal,
)


def test_longform_no_shorts_signal_condition_is_conservative():
    assert should_include_longform_no_shorts_signal(language="EN", longform_last_60d=2, shorts_last_15d=0)
    assert not should_include_longform_no_shorts_signal(language="EN", longform_last_60d=1, shorts_last_15d=0)
    assert not should_include_longform_no_shorts_signal(language="EN", longform_last_60d=2, shorts_last_15d=1)
    assert not should_include_longform_no_shorts_signal(language="EN", longform_last_60d=None, shorts_last_15d=0)
    assert not should_include_longform_no_shorts_signal(language="TR", longform_last_60d=2, shorts_last_15d=0)


def test_first_en_variants_have_exactly_one_link_and_requested_copy():
    rendered = render_first_outreach_email_variant(
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        video_title="A useful webinar about making better content",
        short_title="The best moment",
        postal_address="123 Test Street",
        variant_ids="S3/O2/L1/W3/C1",
    )

    assert rendered["variant_ids"] == "S3/O2/L1/W3/C1"
    assert rendered["subject"] == 'Made some Shorts from "A useful webinar about making better…"'
    assert rendered["text"].startswith("Hi Alex,")
    assert "Minti Studio picked" in rendered["text"]
    assert "Not just an AI clipping tool" in rendered["text"]
    niche_line = "We also track the channels in your niche and show you each week which Shorts are working for them."
    assert rendered["text"].count(niche_line) == 1
    assert rendered["text"].index("Not just an AI clipping tool") < rendered["text"].index(niche_line)
    assert rendered["text"].index(niche_line) < rendered["text"].index("Want the rest?")
    assert rendered["text"].count("https://mintistudio.com/w/test") == 1
    assert "utm_" not in rendered["text"]
    assert rendered["html"].count('href="https://mintistudio.com/w/test"') == 1
    assert ">Watch the Short →</a>" in rendered["html"]
    assert ">https://mintistudio.com/w/test</a>" not in rendered["html"]
    assert "123 Test Street\n\nNot interested?" in rendered["text"]


def test_outreach_utms_cover_minti_links_and_preserve_existing_query_params():
    body = "\n".join(
        [
            "https://mintistudio.com/w/watch-token?preview=1",
            "https://mintistudio.com/video_shorts/lead-feed?lid=lead-7",
            "https://mintistudio.com/autopilot",
            "https://mintistudio.com/video_shorts/register?next=%2Fvideo_shorts%2Fmy-videos",
            "https://example.com/unchanged?x=1",
        ]
    )

    rendered = add_outreach_utms_to_text(body, campaign="physical-therapy")

    for path in ("/w/watch-token", "/video_shorts/lead-feed", "/autopilot", "/video_shorts/register"):
        line = next(line for line in rendered.splitlines() if path in line)
        assert "utm_source=outreach" in line
        assert "utm_medium=email" in line
        assert "utm_campaign=physical-therapy" in line
    assert "preview=1" in rendered
    assert "lid=lead-7" in rendered
    assert "next=%2Fvideo_shorts%2Fmy-videos" in rendered
    assert "https://example.com/unchanged?x=1" in rendered


def test_every_first_en_variant_includes_niche_line_before_close():
    niche_line = "We also track the channels in your niche and show you each week which Shorts are working for them."

    for subject_id, open_id, link_id, what_id, close_id in product(
        ("S1", "S2", "S3", "S4", "S5"),
        ("O1", "O2", "O3"),
        ("L1", "L2"),
        ("W1", "W2", "W3"),
        ("C1", "C2"),
    ):
        rendered = render_first_outreach_email_variant(
            recipient_name="Alex",
            share_url="https://mintistudio.com/w/test",
            video_title="A useful webinar",
            short_title="A useful Short",
            variant_ids=f"{subject_id}/{open_id}/{link_id}/{what_id}/{close_id}",
        )

        assert rendered["text"].count(niche_line) == 1
        close_text = "Want the rest?" if close_id == "C1" else 'Reply "yes"'
        assert rendered["text"].index(niche_line) < rendered["text"].index(close_text)


def test_first_en_missing_name_never_uses_subject_two():
    for _ in range(30):
        rendered = render_first_outreach_email_variant(
            recipient_name="THE CHANNEL TEAM",
            share_url="https://example.com/watch",
            video_title="A useful webinar",
            short_title="A useful Short",
            variant_ids="S2/O1/L2/W1/C2",
        )
        assert rendered["subject_id"] != "S2"
        assert rendered["text"].startswith("Hi there,")


def test_first_en_title_shortening_uses_word_boundary():
    shortened = shorten_outreach_video_title(
        "A very useful webinar explaining a thoughtful content system for creators"
    )

    assert len(shortened) <= 40
    assert shortened.endswith("…")
    assert not shortened[:-1].endswith("conte")


def test_title_shortening_strips_separator_before_ellipsis():
    shortened = shorten_outreach_video_title(
        "From Performing to Purpose: A complete guide for thoughtful creators",
        max_chars=28,
    )

    assert shortened == "From Performing to Purpose…"


def test_old_utm_share_url_renders_as_clean_plain_and_anchored_html():
    rendered = render_first_outreach_email_variant(
        recipient_name="Alex",
        share_url=(
            "https://mintistudio.com/w/test-token?utm_source=outreach&"
            "utm_medium=email&utm_campaign=legacy"
        ),
        video_title="A useful webinar",
        short_title="A useful Short",
        variant_ids="S1/O1/L1/W1/C1",
    )

    assert "https://mintistudio.com/w/test-token" in rendered["text"]
    assert "utm_" not in rendered["text"]
    assert 'href="https://mintistudio.com/w/test-token">Watch the Short →</a>' in rendered["html"]


def test_first_en_without_postal_address_places_footer_after_signature():
    rendered = render_first_outreach_email_variant(
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        video_title="A useful webinar",
        short_title="A useful Short",
        postal_address="",
        variant_ids="S1/O1/L1/W1/C1",
    )

    assert "Gokhan Saltik\nMinti Studio\n\nNot interested?" in rendered["text"]


def test_shorts_poster_first_email_uses_captured_count_and_requested_subject():
    rendered = render_outreach_email(
        stage="first",
        language="EN",
        recipient_name="Alex Creator",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        shorts_last_15d=12,
        postal_address="123 Test Street",
        s1_template="shorts_poster",
        s1_subject_id="SP2",
        variant_ids="SP2/PO1/L1/PW1/PC1",
    )

    assert rendered["key"] == "SHORTS_POSTER_EN"
    assert rendered["subject"] == "Alex, more Shorts from the videos you already make"
    assert "12 in the last two weeks" in rendered["text"]
    assert "Minti is a tool plus real editors" in rendered["text"]
    assert "AI finds the best moments" in rendered["text"]
    assert 'Just reply "yes". The first month is free.' in rendered["text"]
    assert "123 Test Street\n\nNot interested?" in rendered["text"]
    assert rendered["variant_ids"] == "SP2/PO1/L1/PW1/PC1"


def test_shorts_poster_first_email_supports_each_requested_block_combo():
    first = render_outreach_email(
        stage="first",
        language="EN",
        recipient_name="Alex Creator",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        shorts_last_15d=12,
        short_title="A useful Short",
        s1_template="shorts_poster",
        variant_ids="SP1/PO1/L1/PW1/PC1",
    )
    second = render_outreach_email(
        stage="first",
        language="EN",
        recipient_name="Alex Creator",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        shorts_last_15d=12,
        short_title="A useful Short",
        s1_template="shorts_poster",
        variant_ids="SP3/PO2/L1/PW2/PC2",
    )

    assert first["variant_ids"] == "SP1/PO1/L1/PW1/PC1"
    assert "12 in the last two weeks" in first["text"]
    assert "Minti is a tool plus real editors" in first["text"]
    assert second["variant_ids"] == "SP3/PO2/L1/PW2/PC2"
    assert "instead of pitching you on them" in second["text"]
    assert "Most creators who post Shorts regularly" in second["text"]
    assert second["text"].count("https://mintistudio.com/w/test") == 1
    assert "utm_" not in second["text"]


def test_shorts_poster_missing_safe_name_never_uses_sp2():
    for _ in range(20):
        rendered = render_outreach_email(
            stage="first",
            language="EN",
            recipient_name="THE CHANNEL TEAM",
            share_url="https://mintistudio.com/w/test",
            trial_days=30,
            shorts_last_15d=12,
            s1_template="shorts_poster",
            variant_ids="SP2/PO1/L1/PW1/PC1",
        )
        assert rendered["subject_id"] != "SP2"
        assert rendered["text"].startswith("Hi there,")


def test_shorts_poster_falls_back_to_standard_when_count_is_zero_or_missing():
    for count in (0, None):
        rendered = render_outreach_email(
            stage="first",
            language="EN",
            recipient_name="Alex",
            share_url="https://mintistudio.com/w/test",
            trial_days=30,
            shorts_last_15d=count,
            s1_template="shorts_poster",
            variant_ids="S1/O1/L1/W1/C1",
        )

        assert rendered["key"] == "FIRST_EN_VARIANT"
        assert rendered["subject"] == "I turned your video into Shorts"


def test_bucket_followup_en_day_three_uses_service_copy():
    rendered = render_bucket_followup_outreach_email(
        bucket="watched_no_convert",
        sequence_number=2,
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
        longform_last_60d=3,
        shorts_last_15d=0,
        generated_count=5,
        free_tool_url="https://mintistudio.com/tools/youtube-to-shorts?utm_source=outreach",
    )

    assert rendered["key"] == "FOLLOWUP_EN"
    assert rendered["subject"] == 'Your Shorts from "A useful webinar"'
    assert 'We turned your video "A useful webinar" into 5 Shorts' in rendered["text"]
    assert "We make Shorts for long-form creators every week" in rendered["text"]
    assert "free tool" not in rendered["text"]
    assert "youtube-to-shorts" not in rendered["text"]
    assert "utm_" not in rendered["text"]
    assert 'href="https://mintistudio.com/w/test">See your Shorts →</a>' in rendered["html"]


def test_bucket_followup_en_sequence_three_uses_niche_copy():
    rendered = render_bucket_followup_outreach_email(
        bucket="sent_no_visit",
        sequence_number=3,
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
        generated_count=5,
        free_tool_url="https://mintistudio.com/tools/youtube-to-shorts?utm_source=outreach",
        channel_name="Alex Channel",
    )

    assert rendered["key"] == "FOLLOWUP_EN"
    assert rendered["subject"] == "Who's winning Shorts in your niche?"
    assert 'Last note from me. Your Shorts from "A useful webinar" are still here:' in rendered["text"]
    assert "we build your niche together" in rendered["text"]
    assert "Reply with 2–3 channels" in rendered["text"]
    assert "youtube-to-shorts" not in rendered["text"]


def test_shorts_poster_followups_use_own_fixed_copy_and_ids():
    s2 = render_bucket_followup_outreach_email(
        bucket="scheduled",
        sequence_number=2,
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        video_title="A useful webinar",
        s1_template="shorts_poster",
    )
    s3 = render_bucket_followup_outreach_email(
        bucket="scheduled",
        sequence_number=3,
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        video_title="A useful webinar",
        s1_template="shorts_poster",
    )

    assert s2["subject_id"] == "SPFU2"
    assert s2["variant_ids"] == "SPFU2_BODY"
    assert s2["subject"] == 'Your Shorts from "A useful webinar"'
    assert "Same pace, a few hours back each week." in s2["text"]
    assert s2["text"].endswith("Gokhan")
    assert s3["subject_id"] == "SPFU3"
    assert s3["variant_ids"] == "SPFU3_BODY"
    assert s3["subject"] == "Which Shorts are winning in your niche?"
    assert "Since you're already posting Shorts" in s3["text"]
    assert s3["text"].endswith("Gokhan")


def test_bucket_followup_en_day_three_uses_singular_and_truncates_long_subject():
    long_title = "A very long source video title about building a thoughtful weekly content system for creators"
    rendered = render_bucket_followup_outreach_email(
        bucket="watched_no_convert",
        sequence_number=2,
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title=long_title,
        generated_count=1,
        free_tool_url="https://mintistudio.com/tools/youtube-to-shorts",
        channel_name="Alex Channel",
    )

    assert len(rendered["subject"]) <= 80
    assert rendered["subject"].endswith('…"')
    assert f'We turned your video "{long_title}" into 1 Short' in rendered["text"]
    assert "1 Shorts" not in rendered["text"]


def test_tr_templates_do_not_include_signal():
    rendered = render_outreach_email(
        stage="first",
        language="TR",
        recipient_name="Ali",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="Bir video",
        longform_last_60d=5,
        shorts_last_15d=0,
    )

    assert LONGFORM_NO_SHORTS_SIGNAL_EN not in rendered["text"]
    assert "[signal]" not in rendered["text"]


def test_first_en_without_safe_name_uses_plain_hi():
    rendered = render_outreach_email(
        stage="first",
        language="EN",
        recipient_name=",",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
    )

    assert rendered["text"].splitlines()[0] == "Hi there,"
    assert "Hi ," not in rendered["text"]


def test_bucket_followup_without_safe_name_uses_plain_hi():
    rendered = render_bucket_followup_outreach_email(
        bucket="sent_no_visit",
        sequence_number=2,
        language="EN",
        recipient_name="THE RIPPED GRANDPA",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
        generated_count=5,
        free_tool_url="https://mintistudio.com/tools/youtube-to-shorts?utm_source=outreach",
    )

    assert rendered["text"].startswith("Hi there,")


def test_followup_en_uses_day_three_copy_and_generated_count():
    rendered = render_outreach_email(
        stage="followup",
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
        generated_count=7,
        free_tool_url="https://mintistudio.com/tools/youtube-to-shorts?utm_source=outreach&utm_medium=email&utm_campaign=followup&lid=123",
    )

    assert rendered["subject"] == 'Your Shorts from "A useful webinar"'
    assert 'We turned your video "A useful webinar" into 7 Shorts' in rendered["text"]
    assert "First month is free" in rendered["text"]
    assert "No sign-up needed to try it" not in rendered["text"]
    assert "lid=123" not in rendered["text"]


def test_followup_en_single_clip_uses_singular_short():
    rendered = render_outreach_email(
        stage="followup",
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
        generated_count=1,
        free_tool_url="https://mintistudio.com/tools/youtube-to-shorts",
    )

    assert 'We turned your video "A useful webinar" into 1 Short' in rendered["text"]
    assert "1 Shorts" not in rendered["text"]
    assert "They're still here" not in rendered["text"]
