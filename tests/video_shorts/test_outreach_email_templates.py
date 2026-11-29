from app.video_shorts.services.outreach_email_templates import (
    LONGFORM_NO_SHORTS_SIGNAL_EN,
    render_bucket_followup_outreach_email,
    render_outreach_email,
    should_include_longform_no_shorts_signal,
)


def test_longform_no_shorts_signal_condition_is_conservative():
    assert should_include_longform_no_shorts_signal(language="EN", longform_last_60d=2, shorts_last_15d=0)
    assert not should_include_longform_no_shorts_signal(language="EN", longform_last_60d=1, shorts_last_15d=0)
    assert not should_include_longform_no_shorts_signal(language="EN", longform_last_60d=2, shorts_last_15d=1)
    assert not should_include_longform_no_shorts_signal(language="EN", longform_last_60d=None, shorts_last_15d=0)
    assert not should_include_longform_no_shorts_signal(language="TR", longform_last_60d=2, shorts_last_15d=0)


def test_first_en_includes_signal_without_counts_when_condition_matches():
    rendered = render_outreach_email(
        stage="first",
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
        longform_last_60d=4,
        shorts_last_15d=0,
    )

    assert LONGFORM_NO_SHORTS_SIGNAL_EN in rendered["text"]
    assert "4" not in LONGFORM_NO_SHORTS_SIGNAL_EN
    assert "0" not in LONGFORM_NO_SHORTS_SIGNAL_EN
    assert "[signal]" not in rendered["text"]


def test_first_en_omits_signal_when_data_missing_or_shorts_present():
    rendered = render_outreach_email(
        stage="first",
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
        longform_last_60d=4,
        shorts_last_15d=2,
    )
    missing_data = render_outreach_email(
        stage="first",
        language="EN",
        recipient_name="Alex",
        share_url="https://mintistudio.com/w/test",
        trial_days=30,
        video_title="A useful webinar",
    )

    assert LONGFORM_NO_SHORTS_SIGNAL_EN not in rendered["text"]
    assert LONGFORM_NO_SHORTS_SIGNAL_EN not in missing_data["text"]
    assert "[signal]" not in rendered["text"]
    assert "\n\n\n" not in rendered["text"]
    assert "\n\n\n" not in missing_data["text"]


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

    assert rendered["text"].splitlines()[0] == "Hi"
    assert "Hi there" not in rendered["text"]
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
