import logging

from app.video_shorts.services.youtube_descriptions import (
    LANGUAGE_DIVIDER,
    YOUTUBE_DESCRIPTION_LIMIT,
    description_output_contract,
    format_youtube_description_sections,
    parse_marked_description_sections,
    prepare_social_caption,
    prepare_youtube_description,
)


def _sections(full_text: str = "Kısa tam metin."):
    return {
        "tr_description": "Türkçe açıklama.",
        "tr_hashtags": "#turkce #video",
        "tr_full_text": full_text,
        "en_description": "English description.",
        "en_hashtags": "#english #video",
        "en_full_text": full_text.replace("Kısa", "Short").replace("tam metin", "full text"),
    }


def test_bilingual_format_has_no_labels_and_turkish_comes_first():
    prepared = format_youtube_description_sections(_sections(), languages="en,tr")

    assert prepared.text == (
        "Türkçe açıklama.\n\n#turkce #video\n\nKısa tam metin.\n"
        f"{LANGUAGE_DIVIDER}\n"
        "English description.\n\n#english #video\n\nShort full text."
    )
    assert "TÜRKÇE AÇIKLAMA" not in prepared.text
    assert "ENGLISH DESCRIPTION" not in prepared.text


def test_invalid_characters_are_removed_and_full_texts_are_truncated_first(caplog):
    sections = _sections(("Bir cümle biter. Sonraki cümle de biter. " * 180))
    sections["tr_description"] = "Açıklama <güvenli> kalır."
    sections["en_description"] = "Description > remains."
    with caplog.at_level(logging.WARNING):
        prepared = format_youtube_description_sections(
            sections,
            languages="en,tr",
            logger=logging.getLogger("test.youtube.description"),
            log_context="unit",
        )

    assert len(prepared.text) <= YOUTUBE_DESCRIPTION_LIMIT
    assert "<" not in prepared.text and ">" not in prepared.text
    assert "Açıklama güvenli kalır." in prepared.text
    assert "Description  remains." in prepared.text
    assert "#turkce #video" in prepared.text and "#english #video" in prepared.text
    assert prepared.full_texts_truncated is True
    assert "full texts truncated" in caplog.text


def test_marked_contract_parses_all_sections_in_required_order():
    contract = description_output_contract("en,tr")
    assert contract.index("[[TR_DESCRIPTION]]") < contract.index("[[EN_DESCRIPTION]]")
    response = """[[TR_DESCRIPTION]]
1. TÜRKÇE AÇIKLAMA: TR desc
[[TR_HASHTAGS]]
TÜRKÇE HASHTAG: #tr
[[TR_FULL_TEXT]]
TÜRKÇE TAM METİN: TR full
[[EN_DESCRIPTION]]
ENGLISH DESCRIPTION: EN desc
[[EN_HASHTAGS]]
ENGLISH HASHTAG: #en
[[EN_FULL_TEXT]]
ENGLISH FULL TEXT: EN full"""

    parsed = parse_marked_description_sections(response, "en,tr")

    assert parsed == {
        "tr_description": "TR desc",
        "tr_hashtags": "#tr",
        "tr_full_text": "TR full",
        "en_description": "EN desc",
        "en_hashtags": "#en",
        "en_full_text": "EN full",
    }


def test_empty_description_uses_fallback_and_free_form_over_limit_is_truncated(caplog):
    with caplog.at_level(logging.WARNING):
        empty = prepare_youtube_description(
            "<>", fallback="Clip title", logger=logging.getLogger("test.youtube.description"), log_context="empty",
        )
        oversized = prepare_youtube_description(
            "x" * 6000, fallback="Clip title", logger=logging.getLogger("test.youtube.description"), log_context="large",
        )

    assert empty.text == "Clip title" and empty.fallback_used
    assert len(oversized.text) <= YOUTUBE_DESCRIPTION_LIMIT
    assert oversized.text.endswith("…")
    assert oversized.fallback_used is False
    assert caplog.text.count("fallback used") == 1


def _legacy_labeled_description(tr_description: str = "Türkçe açıklama.") -> str:
    return f"""1.  türkçe   açıklama : {tr_description}

2) TÜRKÇE HASHTAG:#tr #video

3 - TÜRKÇE TAM METİN : Türkçe tam metin burada.

4. English Description: English description.

5) ENGLISH HASHTAGS : #en #video

6- english full text: English full text here."""


def test_legacy_labeled_description_is_canonicalized_before_early_return():
    prepared = prepare_youtube_description(
        _legacy_labeled_description(),
        fallback="Clip title",
    )

    assert prepared.text == (
        "Türkçe açıklama.\n\n#tr #video\n\nTürkçe tam metin burada.\n"
        f"{LANGUAGE_DIVIDER}\n"
        "English description.\n\n#en #video\n\nEnglish full text here."
    )
    assert not prepared.text.startswith("1.")
    assert "ENGLISH FULL TEXT:" not in prepared.text.upper()


def test_legacy_description_with_implicit_hashtag_lines_is_canonicalized():
    value = """TÜRKÇE AÇIKLAMA:
Türkçe açıklama.

#tr #video

TÜRKÇE TAM METİN:
Türkçe tam metin.

İNGİLİZCE AÇIKLAMA:
English description.

#en #video

İNGİLİZCE TAM METİN:
English full text."""

    prepared = prepare_youtube_description(value, fallback="Clip title")

    assert prepared.text == (
        "Türkçe açıklama.\n\n#tr #video\n\nTürkçe tam metin.\n"
        f"{LANGUAGE_DIVIDER}\n"
        "English description.\n\n#en #video\n\nEnglish full text."
    )


def test_youtube_derived_social_caption_omits_full_texts_and_stays_under_limit():
    caption = prepare_social_caption(
        _legacy_labeled_description(),
        derived_from_youtube=True,
    )

    assert len(caption) <= 2200
    assert "#tr #video" in caption
    assert "Türkçe tam metin burada" not in caption
    assert "English full text here" not in caption
    assert not caption.startswith("1.")
    assert f"\n{LANGUAGE_DIVIDER}\nEnglish description.\n\n#en #video" in caption


def test_long_youtube_derived_social_caption_truncates_tr_description_and_keeps_hashtags():
    caption = prepare_social_caption(
        _legacy_labeled_description("Uzun Türkçe cümle. " * 300),
        derived_from_youtube=True,
    )

    assert len(caption) <= 2200
    assert caption.endswith("#tr #video")
    assert "…\n\n#tr #video" in caption
    assert LANGUAGE_DIVIDER not in caption


def test_free_form_text_is_unchanged_except_invalid_character_cleanup():
    value = "Manual <caption> stays in this exact order.\n\nSecond line."

    youtube = prepare_youtube_description(value, fallback="Clip title")
    social = prepare_social_caption(value, derived_from_youtube=False)

    expected = "Manual caption stays in this exact order.\n\nSecond line."
    assert youtube.text == expected
    assert social == expected


def test_explicit_social_caption_removes_legacy_labels_but_keeps_written_sections():
    caption = prepare_social_caption(
        _legacy_labeled_description(),
        derived_from_youtube=False,
    )

    assert "1." not in caption
    assert "ENGLISH FULL TEXT:" not in caption.upper()
    assert "Türkçe tam metin burada." in caption
    assert "English full text here." in caption
