from __future__ import annotations

from dataclasses import dataclass
import logging
import re
from typing import Dict, Optional


YOUTUBE_DESCRIPTION_LIMIT = 5000
LANGUAGE_DIVIDER = "——"
SECTION_MARKERS = {
    "tr_description": "[[TR_DESCRIPTION]]",
    "tr_hashtags": "[[TR_HASHTAGS]]",
    "tr_full_text": "[[TR_FULL_TEXT]]",
    "en_description": "[[EN_DESCRIPTION]]",
    "en_hashtags": "[[EN_HASHTAGS]]",
    "en_full_text": "[[EN_FULL_TEXT]]",
}
_INVALID_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SENTENCE_END_RE = re.compile(r"[.!?](?=\s|$)")
_SECTION_LABEL_PATTERNS = {
    "tr_description": r"(?:TÜRKÇE\s+)?AÇIKLAMA",
    "tr_hashtags": r"(?:TÜRKÇE\s+)?HASHTAG(?:LER)?",
    "tr_full_text": r"(?:TÜRKÇE\s+)?TAM\s+MET[İI]N",
    "en_description": r"(?:(?:İNGİLİZCE|ENGLISH)\s+)?(?:AÇIKLAMA|DESCRIPTION)",
    "en_hashtags": r"(?:(?:İNGİLİZCE|ENGLISH)\s+)?HASHTAG(?:S|LER)?",
    "en_full_text": r"(?:(?:İNGİLİZCE|ENGLISH)\s+)?(?:TAM\s+MET[İI]N|FULL\s+TEXT)",
}


@dataclass(frozen=True)
class PreparedDescription:
    text: str
    invalid_characters_removed: int = 0
    full_texts_truncated: bool = False
    fallback_used: bool = False


def _strip_section_label(key: str, value: str) -> str:
    pattern = _SECTION_LABEL_PATTERNS.get(key)
    if not pattern:
        return str(value or "").strip()
    return re.sub(
        rf"^\s*(?:\d+[.)]\s*)?{pattern}\s*:\s*",
        "",
        str(value or ""),
        count=1,
        flags=re.IGNORECASE,
    ).strip()


def description_output_contract(languages: str) -> str:
    language_values = {item.strip() for item in str(languages or "").split(",") if item.strip()}
    keys = []
    if "tr" in language_values:
        keys.extend(("tr_description", "tr_hashtags", "tr_full_text"))
    if "en" in language_values:
        keys.extend(("en_description", "en_hashtags", "en_full_text"))
    marker_lines = "\n".join(f"{SECTION_MARKERS[key]}\n<content>" for key in keys)
    return (
        "FINAL OUTPUT CONTRACT (this overrides any earlier section-label or ordering instruction):\n"
        "Return only the marker blocks below, in exactly this order. Keep each marker unchanged. "
        "Do not add headings, numbered labels, markdown fences, or any other text.\n"
        f"{marker_lines}"
    )


def parse_marked_description_sections(value: object, languages: str) -> Optional[Dict[str, str]]:
    text = str(value or "").strip().replace("```text", "").replace("```", "").strip()
    language_values = {item.strip() for item in str(languages or "").split(",") if item.strip()}
    keys = []
    if "tr" in language_values:
        keys.extend(("tr_description", "tr_hashtags", "tr_full_text"))
    if "en" in language_values:
        keys.extend(("en_description", "en_hashtags", "en_full_text"))
    positions = []
    for key in keys:
        marker = SECTION_MARKERS[key]
        position = text.find(marker)
        if position < 0:
            return None
        positions.append((position, key, marker))
    if positions != sorted(positions):
        return None
    sections: Dict[str, str] = {}
    for index, (position, key, marker) in enumerate(positions):
        start = position + len(marker)
        end = positions[index + 1][0] if index + 1 < len(positions) else len(text)
        content = text[start:end].strip()
        if not content:
            return None
        sections[key] = _strip_section_label(key, content)
        if not sections[key]:
            return None
    return sections


def sanitize_youtube_text(value: object) -> tuple[str, int]:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = raw.replace("<", "").replace(">", "")
    cleaned = _INVALID_CONTROL_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, max(0, len(raw) - len(cleaned))


def _truncate_at_sentence(text: str, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= max(0, limit):
        return value
    if limit <= 1:
        return "…" if limit == 1 else ""
    candidate = value[: limit - 1].rstrip()
    endings = [match.end() for match in _SENTENCE_END_RE.finditer(candidate)]
    minimum_sentence_cut = min(len(candidate), max(40, int(limit * 0.45)))
    usable = [position for position in endings if position >= minimum_sentence_cut]
    if usable:
        candidate = candidate[: usable[-1]].rstrip()
    else:
        space = candidate.rfind(" ")
        if space > 0:
            candidate = candidate[:space].rstrip()
    return f"{candidate}…" if candidate else "…"


def _normalized_sections(sections: Dict[str, object]) -> tuple[Dict[str, str], int]:
    cleaned: Dict[str, str] = {}
    removed = 0
    for key in (
        "tr_description", "tr_hashtags", "tr_full_text",
        "en_description", "en_hashtags", "en_full_text",
    ):
        cleaned[key], count = sanitize_youtube_text(_strip_section_label(key, str(sections.get(key) or "")))
        removed += count
    return cleaned, removed


def _format_sections(sections: Dict[str, str], languages: str) -> str:
    values = []
    if "tr" in languages.split(","):
        values.append("\n\n".join(filter(None, (
            sections.get("tr_description", ""),
            sections.get("tr_hashtags", ""),
            sections.get("tr_full_text", ""),
        ))))
    if "en" in languages.split(","):
        values.append("\n\n".join(filter(None, (
            sections.get("en_description", ""),
            sections.get("en_hashtags", ""),
            sections.get("en_full_text", ""),
        ))))
    return f"\n{LANGUAGE_DIVIDER}\n".join(filter(None, values)).strip()


def format_youtube_description_sections(
    sections: Dict[str, object],
    *,
    languages: str,
    logger: Optional[logging.Logger] = None,
    log_context: str = "",
) -> PreparedDescription:
    cleaned, removed = _normalized_sections(sections)
    text = _format_sections(cleaned, languages)
    truncated = False
    if len(text) > YOUTUBE_DESCRIPTION_LIMIT:
        without_full_text = dict(cleaned)
        without_full_text["tr_full_text"] = ""
        without_full_text["en_full_text"] = ""
        fixed_text = _format_sections(without_full_text, languages)
        if len(fixed_text) > YOUTUBE_DESCRIPTION_LIMIT:
            raise ValueError("YouTube descriptions and hashtags alone exceed 5,000 characters.")
        available = YOUTUBE_DESCRIPTION_LIMIT - len(fixed_text)
        full_keys = [
            key for key in ("tr_full_text", "en_full_text")
            if cleaned.get(key) and key[:2] in languages.split(",")
        ]
        original_total = sum(len(cleaned[key]) for key in full_keys) or 1
        remaining = available
        for index, key in enumerate(full_keys):
            if index == len(full_keys) - 1:
                budget = remaining
            else:
                budget = max(0, int(available * len(cleaned[key]) / original_total))
                remaining -= budget
            cleaned[key] = _truncate_at_sentence(cleaned[key], budget)
        text = _format_sections(cleaned, languages)
        while len(text) > YOUTUBE_DESCRIPTION_LIMIT and full_keys:
            key = max(full_keys, key=lambda item: len(cleaned[item]))
            overflow = len(text) - YOUTUBE_DESCRIPTION_LIMIT
            cleaned[key] = _truncate_at_sentence(cleaned[key], max(0, len(cleaned[key]) - overflow - 1))
            text = _format_sections(cleaned, languages)
        truncated = True
    if logger and removed:
        logger.warning("YouTube description invalid characters removed count=%s context=%s", removed, log_context)
    if logger and truncated:
        logger.warning(
            "YouTube description full texts truncated original_limit_exceeded context=%s final_length=%s",
            log_context,
            len(text),
        )
    return PreparedDescription(
        text=text,
        invalid_characters_removed=removed,
        full_texts_truncated=truncated,
    )


def _parse_language_block(value: str, prefix: str) -> Optional[Dict[str, str]]:
    lines = value.strip().splitlines()
    hashtag_index = next((index for index, line in enumerate(lines) if line.strip().startswith("#")), None)
    if hashtag_index is None:
        return None
    full_start = hashtag_index + 1
    while full_start < len(lines) and not lines[full_start].strip():
        full_start += 1
    description = "\n".join(lines[:hashtag_index]).strip()
    hashtags = lines[hashtag_index].strip()
    full_text = "\n".join(lines[full_start:]).strip()
    if not description or not hashtags:
        return None
    return {
        f"{prefix}_description": description,
        f"{prefix}_hashtags": hashtags,
        f"{prefix}_full_text": full_text,
    }


def parse_formatted_youtube_description(value: object) -> Optional[tuple[Dict[str, str], str]]:
    text, _ = sanitize_youtube_text(value)
    blocks = re.split(rf"\n\s*{re.escape(LANGUAGE_DIVIDER)}\s*\n", text, maxsplit=1)
    if len(blocks) == 2:
        tr = _parse_language_block(blocks[0], "tr")
        en = _parse_language_block(blocks[1], "en")
        if tr and en:
            return {**tr, **en}, "en,tr"
    block = _parse_language_block(text, "tr")
    if block:
        return block, "tr"
    return None


def prepare_youtube_description(
    value: object,
    *,
    fallback: object,
    logger: Optional[logging.Logger] = None,
    log_context: str = "",
) -> PreparedDescription:
    cleaned, removed = sanitize_youtube_text(value)
    if cleaned and len(cleaned) <= YOUTUBE_DESCRIPTION_LIMIT:
        if logger and removed:
            logger.warning("YouTube description invalid characters removed count=%s context=%s", removed, log_context)
        return PreparedDescription(cleaned, invalid_characters_removed=removed)
    if cleaned:
        parsed = parse_formatted_youtube_description(cleaned)
        if parsed:
            sections, languages = parsed
            prepared = format_youtube_description_sections(
                sections, languages=languages, logger=logger, log_context=log_context,
            )
            return PreparedDescription(
                prepared.text,
                invalid_characters_removed=removed + prepared.invalid_characters_removed,
                full_texts_truncated=prepared.full_texts_truncated,
            )
    fallback_text, fallback_removed = sanitize_youtube_text(fallback)
    fallback_text = fallback_text or "Short"
    if len(fallback_text) > YOUTUBE_DESCRIPTION_LIMIT:
        fallback_text = _truncate_at_sentence(fallback_text, YOUTUBE_DESCRIPTION_LIMIT)
    if logger:
        logger.warning(
            "YouTube description fallback used context=%s reason=%s",
            log_context,
            "empty" if not cleaned else "unstructured_over_limit",
        )
    return PreparedDescription(
        fallback_text,
        invalid_characters_removed=removed + fallback_removed,
        fallback_used=True,
    )
