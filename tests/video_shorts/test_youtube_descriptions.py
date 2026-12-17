import logging

from app.video_shorts.services.youtube_descriptions import (
    LANGUAGE_DIVIDER,
    YOUTUBE_DESCRIPTION_LIMIT,
    description_output_contract,
    format_youtube_description_sections,
    parse_marked_description_sections,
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


def test_empty_or_unstructured_over_limit_description_uses_nonempty_fallback(caplog):
    with caplog.at_level(logging.WARNING):
        empty = prepare_youtube_description(
            "<>", fallback="Clip title", logger=logging.getLogger("test.youtube.description"), log_context="empty",
        )
        oversized = prepare_youtube_description(
            "x" * 6000, fallback="Clip title", logger=logging.getLogger("test.youtube.description"), log_context="large",
        )

    assert empty.text == "Clip title" and empty.fallback_used
    assert oversized.text == "Clip title" and oversized.fallback_used
    assert caplog.text.count("fallback used") == 2
