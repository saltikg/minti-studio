import json
import math
from difflib import SequenceMatcher
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont, features

from flask import current_app

from app.video_shorts.config import (
    DESIGN_GEOMETRY,
    ARABIC_FALLBACK_FONT_PATH,
    DEFAULT_SUB_FONT_KEY,
    DEFAULT_SUBTITLE_PRESET,
    DEFAULT_SUBTITLE_BG_ALPHA,
    DEFAULT_SUBTITLE_BG_COLOR,
    DEFAULT_SUBTITLE_TEXT_ALPHA,
    FFMPEG_RENDER_TIMEOUT,
    FFPROBE_TIMEOUT,
    OPENAI_MODEL,
    TITLE_MODEL,
    SUB_FONT_CHOICES,
    SUBTITLE_PILL_FONT_MAP,
    SUBTITLE_PRESETS,
    SUBTITLE_HIGHLIGHT_COLOR,
    caption_effect_values,
    WHISPER_MODEL,
    clamp_design_position,
    caption_block_top,
    normalize_caption_anchor,
    _openai_client,
)
from app.video_shorts.services.arabic_text import (
    add_ass_arabic_font_fallback,
    contains_arabic_script,
    find_arabic_runs,
    replace_arabic_runs,
)
from app.video_shorts.services.db import _ensure_transcript_schema, get_db, get_db_readonly, table_columns
from app.video_shorts.services.media_utils import _extract_audio_segment, _resolve_ffmpeg, run_media_subprocess
from app.video_shorts.services.transcript_lang_tagging import infer_lang_from_text, tag_segments_with_language
from app.video_shorts.services.text_case import uppercase_text
from app.video_shorts.services.transcription_engines import resolve_transcription_engine
from app.video_shorts.services.word_timing import create_engine
import re


_EN_STOPWORDS = {
    "the", "and", "to", "of", "in", "is", "it", "that", "for", "on", "with",
    "as", "are", "was", "be", "this", "you", "we", "they", "have", "from",
    "at", "or", "not", "but", "your", "our", "their", "can", "will",
}
_TR_STOPWORDS = {
    "ve", "bir", "bu", "ile", "için", "ama", "gibi", "çok", "daha", "de",
    "da", "mi", "mı", "mu", "mü", "sen", "ben", "biz", "siz", "onlar",
}
_MIN_BOUNDARY_CUE_SECONDS = 0.7
KARAOKE_MAX_WORDS = DESIGN_GEOMETRY["caption_words"]
_ASS_RENDER_WIDTH = DESIGN_GEOMETRY["width"]
_ASS_RENDER_HEIGHT = DESIGN_GEOMETRY["height"]
_ASS_MARGIN_L = DESIGN_GEOMETRY["caption_side_margin"]
_ASS_MARGIN_R = DESIGN_GEOMETRY["caption_side_margin"]
_PILL_CURVE_FACTOR = 0.55228475
_PILLOW_CAPTION_WIDTH = DESIGN_GEOMETRY["width"]
_PILLOW_CAPTION_HEIGHT = DESIGN_GEOMETRY["height"]
_WORD_HIGHLIGHT_OVERLAY_FPS = 30
_ARABIC_TRANSLITERATION_VERSION = 1
_PILLOW_RAQM_AVAILABLE = bool(features.check("raqm"))

_WHISPER_LANGUAGE_CODES = {
    "afrikaans": "af", "albanian": "sq", "amharic": "am", "arabic": "ar",
    "armenian": "hy", "assamese": "as", "azerbaijani": "az", "bashkir": "ba",
    "basque": "eu", "belarusian": "be", "bengali": "bn", "bosnian": "bs",
    "breton": "br", "bulgarian": "bg", "burmese": "my", "catalan": "ca",
    "chinese": "zh", "croatian": "hr", "czech": "cs", "danish": "da",
    "dutch": "nl", "english": "en", "estonian": "et", "faroese": "fo",
    "finnish": "fi", "french": "fr", "galician": "gl", "georgian": "ka",
    "german": "de", "greek": "el", "gujarati": "gu", "haitian creole": "ht",
    "hausa": "ha", "hawaiian": "haw", "hebrew": "he", "hindi": "hi",
    "hungarian": "hu", "icelandic": "is", "indonesian": "id", "italian": "it",
    "japanese": "ja", "javanese": "jw", "kannada": "kn", "kazakh": "kk",
    "khmer": "km", "korean": "ko", "lao": "lo", "latin": "la",
    "latvian": "lv", "lingala": "ln", "lithuanian": "lt", "luxembourgish": "lb",
    "macedonian": "mk", "malagasy": "mg", "malay": "ms", "malayalam": "ml",
    "maltese": "mt", "maori": "mi", "marathi": "mr", "mongolian": "mn",
    "nepali": "ne", "norwegian": "no", "nynorsk": "nn", "occitan": "oc",
    "pashto": "ps", "persian": "fa", "polish": "pl", "portuguese": "pt",
    "punjabi": "pa", "romanian": "ro", "russian": "ru", "sanskrit": "sa",
    "serbian": "sr", "shona": "sn", "sindhi": "sd", "sinhala": "si",
    "slovak": "sk", "slovenian": "sl", "somali": "so", "spanish": "es",
    "sundanese": "su", "swahili": "sw", "swedish": "sv", "tagalog": "tl",
    "tajik": "tg", "tamil": "ta", "tatar": "tt", "telugu": "te", "thai": "th",
    "tibetan": "bo", "turkish": "tr", "turkmen": "tk", "ukrainian": "uk",
    "urdu": "ur", "uzbek": "uz", "vietnamese": "vi", "welsh": "cy",
    "yiddish": "yi", "yoruba": "yo",
}


def _normalize_whisper_language(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return ""
    val = val.replace("_", "-")
    if val in {"turkce", "türkçe"}:
        return "tr"
    if val in _WHISPER_LANGUAGE_CODES:
        return _WHISPER_LANGUAGE_CODES[val]
    primary = val.split("-", 1)[0]
    if 2 <= len(primary) <= 3 and primary.isalpha():
        return primary
    return val


def _extract_transcription_language(resp: Any) -> str:
    # OpenAI client objects may expose fields via attributes, dicts, or model_dump.
    raw = getattr(resp, "language", None)
    if raw:
        return _normalize_whisper_language(raw)
    if isinstance(resp, dict):
        return _normalize_whisper_language(resp.get("language"))
    try:
        dumped = resp.model_dump()  # pydantic-style response object
    except Exception:
        dumped = None
    if isinstance(dumped, dict):
        return _normalize_whisper_language(dumped.get("language"))
    return ""


def _looks_english_text(text: str) -> bool:
    if not text:
        return False
    tokens = [t.lower() for t in re.findall(r"[a-zA-Z']+", text)]
    if len(tokens) < 6:
        return False
    en_hits = sum(1 for t in tokens if t in _EN_STOPWORDS)
    tr_hits = sum(1 for t in tokens if t in _TR_STOPWORDS)
    tr_chars = sum(1 for ch in text if ch in "çğıöşüÇĞİÖŞÜ")
    return tr_chars == 0 and en_hits >= 2 and en_hits >= (tr_hits + 1)


def _arabic_run_key(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def _arabic_word_groups(words: Any) -> List[Tuple[int, int, str]]:
    if not isinstance(words, list):
        return []
    groups: List[Tuple[int, int, str]] = []
    index = 0
    while index < len(words):
        item = words[index]
        token = str(item.get("word") or "") if isinstance(item, dict) else ""
        if not contains_arabic_script(token):
            index += 1
            continue
        end_index = index + 1
        tokens = [token.strip()]
        while end_index < len(words):
            next_item = words[end_index]
            next_token = str(next_item.get("word") or "") if isinstance(next_item, dict) else ""
            if not contains_arabic_script(next_token):
                break
            tokens.append(next_token.strip())
            end_index += 1
        groups.append((index, end_index, " ".join(part for part in tokens if part)))
        index = end_index
    return groups


def _transcript_is_turkish(
    full_text: str,
    segments: List[Dict[str, Any]],
    *,
    language_hint: str = "",
) -> bool:
    normalized_hint = _normalize_whisper_language(language_hint)
    if normalized_hint:
        return normalized_hint == "tr"
    language_counts: Dict[str, int] = {}
    for segment in segments or []:
        language = _normalize_whisper_language(segment.get("lang") or segment.get("language"))
        if language:
            language_counts[language] = language_counts.get(language, 0) + 1
    if language_counts:
        if language_counts.get("tr", 0) > 0:
            return language_counts.get("tr", 0) >= language_counts.get("en", 0)
        if language_counts.get("en", 0) > 0:
            return False
    return infer_lang_from_text(full_text or "") == "tr" and not _looks_english_text(full_text or "")


def _request_turkish_arabic_transliterations(runs: List[str]) -> Dict[str, str]:
    if not runs or not _openai_client:
        return {}
    payload_runs = [{"id": f"r{index}", "arabic": run} for index, run in enumerate(runs)]
    response = _openai_client.chat.completions.create(
        model=TITLE_MODEL,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": (
                    "You transliterate Arabic-script quotations inside Turkish transcripts into the common "
                    "Turkish Latin spelling. Do not translate, summarize, or add words. Return exactly one Latin "
                    "transliteration for every input id. Prefer familiar Turkish forms, for example "
                    "بسم الله الرحمن الرحيم -> Bismillahirrahmanirrahim, إن شاء الله -> inşallah, "
                    "الحمد لله -> elhamdülillah. Output JSON only as "
                    "{\"runs\":[{\"id\":\"r0\",\"latin\":\"...\"}]} and never include Arabic script in latin."
                ),
            },
            {"role": "user", "content": json.dumps({"runs": payload_runs}, ensure_ascii=False)},
        ],
    )
    raw = response.choices[0].message.content if response.choices else ""
    parsed = json.loads(raw or "{}")
    result: Dict[str, str] = {}
    items = parsed.get("runs") if isinstance(parsed, dict) else None
    if not isinstance(items, list):
        return result
    by_id = {entry["id"]: entry["arabic"] for entry in payload_runs}
    for item in items:
        if not isinstance(item, dict):
            continue
        source = by_id.get(str(item.get("id") or ""))
        latin = " ".join(str(item.get("latin") or "").strip().split())
        if source and latin and not contains_arabic_script(latin):
            result[_arabic_run_key(source)] = latin
    return result


def _replace_arabic_word_groups(words: Any, replacements: Dict[str, str]) -> Tuple[Any, bool]:
    if not isinstance(words, list) or not words:
        return words, False
    groups = _arabic_word_groups(words)
    if not groups:
        return words, False
    updated: List[Dict[str, Any]] = []
    cursor = 0
    changed = False
    for start_index, end_index, source in groups:
        updated.extend(dict(item) if isinstance(item, dict) else item for item in words[cursor:start_index])
        source_items = [item for item in words[start_index:end_index] if isinstance(item, dict)]
        latin = replacements.get(_arabic_run_key(source))
        latin_words = [token for token in str(latin or "").split() if token]
        if not source_items or not latin_words:
            updated.extend(dict(item) if isinstance(item, dict) else item for item in words[start_index:end_index])
            cursor = end_index
            continue
        try:
            span_start = float(source_items[0].get("start"))
            span_end = float(source_items[-1].get("end"))
        except (TypeError, ValueError):
            span_start = span_end = 0.0
        duration = max(0.0, span_end - span_start)
        for word_index, latin_word in enumerate(latin_words):
            replacement = dict(source_items[min(word_index, len(source_items) - 1)])
            replacement["word"] = latin_word
            if duration > 0:
                replacement["start"] = span_start + (duration * word_index / len(latin_words))
                replacement["end"] = span_start + (duration * (word_index + 1) / len(latin_words))
            updated.append(replacement)
        changed = True
        cursor = end_index
    updated.extend(dict(item) if isinstance(item, dict) else item for item in words[cursor:])
    return updated, changed


def transliterate_turkish_arabic_transcript(
    full_text: str,
    segments: List[Dict[str, Any]],
    *,
    language_hint: str = "",
) -> Tuple[str, List[Dict[str, Any]], bool]:
    """Transliterate Arabic runs once while retaining the original word timing span."""
    source_full_text = str(full_text or "")
    source_segments = [dict(segment) for segment in (segments or []) if isinstance(segment, dict)]
    has_arabic = contains_arabic_script(source_full_text) or any(
        contains_arabic_script(segment.get(key))
        for segment in source_segments
        for key in ("text", "tr_text", "ar_text")
    ) or any(
        contains_arabic_script(word.get("word"))
        for segment in source_segments
        for word in (segment.get("words") or [])
        if isinstance(word, dict)
    )
    if not has_arabic or not _transcript_is_turkish(source_full_text, source_segments, language_hint=language_hint):
        return source_full_text, source_segments, False

    unique_runs: Dict[str, str] = {}
    for value in [source_full_text] + [
        segment.get(key) or ""
        for segment in source_segments
        for key in ("text", "tr_text", "ar_text")
    ]:
        for run in find_arabic_runs(value):
            unique_runs.setdefault(_arabic_run_key(run), run.strip())
    for segment in source_segments:
        for _start, _end, run in _arabic_word_groups(segment.get("words")):
            if run:
                unique_runs.setdefault(_arabic_run_key(run), run)
    if not unique_runs:
        return source_full_text, source_segments, False

    try:
        replacements = _request_turkish_arabic_transliterations(list(unique_runs.values()))
    except Exception as exc:
        try:
            current_app.logger.warning("Arabic transliteration failed; preserving transcript: %s", exc)
        except Exception:
            pass
        return source_full_text, source_segments, False
    if not replacements:
        return source_full_text, source_segments, False

    def replace_run(run: str) -> str:
        return replacements.get(_arabic_run_key(run), run)

    updated_full_text = replace_arabic_runs(source_full_text, replace_run)
    changed = updated_full_text != source_full_text
    updated_segments: List[Dict[str, Any]] = []
    for source_segment in source_segments:
        segment = dict(source_segment)
        segment_changed = False
        for key in ("text", "tr_text", "ar_text"):
            if segment.get(key) is None:
                continue
            before = str(segment.get(key) or "")
            after = replace_arabic_runs(before, replace_run)
            if after != before:
                segment[key] = after
                segment_changed = True
        updated_words, words_changed = _replace_arabic_word_groups(segment.get("words"), replacements)
        if words_changed:
            segment["words"] = updated_words
            segment["word_tags"] = None
            segment_changed = True
        if segment_changed:
            segment["lang"] = "tr"
            segment["arabic_transliteration_version"] = _ARABIC_TRANSLITERATION_VERSION
        changed = changed or segment_changed
        updated_segments.append(segment)
    return updated_full_text, updated_segments, changed


def _detect_primary_audio_language(video_path: Path) -> str:
    """
    Fast language gate before heavy transcript logic.
    Return Whisper's ISO language code only when sampled windows agree.
    An empty result deliberately means full-file auto detection.
    """
    if not _openai_client or not video_path.exists():
        return ""
    try:
        def _log_probe_result(result: str, path_label: str, votes: List[str], duration_seconds: Optional[float]) -> None:
            try:
                current_app.logger.info(
                    "lang_probe result=%s path=%s votes=%s duration=%.1f",
                    result,
                    path_label,
                    votes,
                    float(duration_seconds) if duration_seconds is not None else -1.0,
                )
            except Exception:
                pass

        def _probe_window_language(start_seconds: float, duration_seconds: float) -> str:
            probe_path: Optional[Path] = None
            try:
                end_seconds = start_seconds + duration_seconds
                probe_path = _extract_audio_segment(video_path, start_seconds, end_seconds)
                with probe_path.open("rb") as f:
                    resp = _openai_client.audio.transcriptions.create(
                        model=WHISPER_MODEL,
                        file=f,
                        response_format="verbose_json",
                    )
                lang = _extract_transcription_language(resp)
                if lang:
                    return lang
            except Exception as exc:
                try:
                    current_app.logger.warning(
                        "Language probe window failed at %.1fs for %.1fs; ignoring window: %s",
                        start_seconds,
                        duration_seconds,
                        exc,
                    )
                except Exception:
                    pass
            finally:
                if probe_path and probe_path.exists():
                    try:
                        probe_path.unlink()
                    except Exception:
                        pass
            return ""

        duration_seconds: Optional[float] = None
        try:
            ffmpeg_bin = Path(_resolve_ffmpeg())
            ffprobe_bin = ffmpeg_bin.with_name("ffprobe")
            try:
                current_app.logger.info(
                    "lang_probe ffmpeg_resolved=%r ffprobe_bin=%r exists=%s",
                    str(ffmpeg_bin),
                    str(ffprobe_bin),
                    ffprobe_bin.exists(),
                )
            except Exception:
                pass
            ffprobe_cmd = [
                str(ffprobe_bin if ffprobe_bin.exists() else "ffprobe"),
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ]
            try:
                current_app.logger.info("lang_probe ffprobe_cmd=%s", ffprobe_cmd)
            except Exception:
                pass
            proc = run_media_subprocess(
                ffprobe_cmd,
                operation="language_probe_duration",
                context=f"path={video_path.name}",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
                timeout=FFPROBE_TIMEOUT,
            )
            try:
                current_app.logger.info(
                    "lang_probe ffprobe rc=%s stdout=%r stderr=%r",
                    proc.returncode,
                    (proc.stdout or "").strip(),
                    (proc.stderr or "").strip()[:500],
                )
            except Exception:
                pass
            if proc.returncode == 0:
                raw_duration = (proc.stdout or "").strip()
                if raw_duration:
                    duration_seconds = float(raw_duration)
        except Exception as e:
            try:
                current_app.logger.warning("lang_probe ffprobe exception: %r", e)
            except Exception:
                pass
            duration_seconds = None
        try:
            current_app.logger.info("lang_probe parsed_duration=%r", duration_seconds)
        except Exception:
            pass

        if not duration_seconds or duration_seconds < 90.0:
            # Short clips keep the original single-window behavior.
            result = _probe_window_language(0.0, 45.0)
            _log_probe_result(result, "single_window", [result], duration_seconds)
            return result

        window_duration = 30.0
        max_start = max(duration_seconds - window_duration, 0.0)
        votes: List[str] = []
        for fraction in (0.20, 0.50, 0.80):
            start_seconds = min(max(duration_seconds * fraction, 0.0), max_start)
            lang = _probe_window_language(start_seconds, window_duration)
            if lang:
                votes.append(lang)
        if len(votes) == 3 and len(set(votes)) == 1:
            result = votes[0]
            _log_probe_result(result, "multi_window", votes, duration_seconds)
            return result
    except Exception as exc:
        try:
            current_app.logger.warning("Language probe failed; fallback to auto mode: %s", exc)
        except Exception:
            pass
    try:
        current_app.logger.info(
            "lang_probe result=%s path=%s votes=%s duration=%.1f",
            "",
            "multi_window" if 'votes' in locals() else "single_window",
            votes if 'votes' in locals() else [],
            float(duration_seconds) if 'duration_seconds' in locals() and duration_seconds is not None else -1.0,
        )
    except Exception:
        pass
    return ""


def _split_text_into_chunks(text: str, max_words: int = 10) -> List[str]:
    if not text:
        return []
    tokens = re.findall(r"\S+", text)
    chunks: List[str] = []
    for start in range(0, len(tokens), max_words):
        chunk = " ".join(tokens[start : start + max_words])
        chunks.append(chunk)
    return chunks


def _chunked_subtitle_intervals(rel_start: float, rel_end: float, chunk_count: int) -> List[Tuple[float, float]]:
    if chunk_count <= 0:
        return []
    span = max(rel_end - rel_start, 0.05)
    per_chunk = span / chunk_count
    per_chunk = max(per_chunk, 0.05)
    intervals: List[Tuple[float, float]] = []
    current_start = rel_start
    for idx in range(chunk_count):
        if idx == chunk_count - 1:
            current_end = rel_end
        else:
            current_end = min(rel_end, current_start + per_chunk)
        if current_end <= current_start:
            current_end = current_start + 0.01
        intervals.append((current_start, current_end))
        current_start = current_end
    return intervals


def _seg_val(seg: Any, key: str, default=None):
    if isinstance(seg, dict):
        return seg.get(key, default)
    try:
        val = getattr(seg, key)
    except Exception:
        return default
    return val if val is not None else default


def _unicode_alignment_key(value: Any) -> str:
    """Normalize only for comparison; never use this value as transcript copy."""
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _split_punctuated_token(value: str, normalized_lengths: List[int]) -> List[str]:
    """Split one raw token across ASR timing tokens without losing punctuation."""
    text = str(value or "")
    if len(normalized_lengths) <= 1:
        return [text]
    alnum_offsets = [index for index, character in enumerate(text) if character.isalnum()]
    if sum(normalized_lengths) != len(alnum_offsets):
        return [text, *([""] * (len(normalized_lengths) - 1))]
    parts: List[str] = []
    start = 0
    consumed = 0
    for length in normalized_lengths[:-1]:
        consumed += length
        boundary = alnum_offsets[consumed] if consumed < len(alnum_offsets) else len(text)
        parts.append(text[start:boundary])
        start = boundary
    parts.append(text[start:])
    return parts


def _segment_absolute_timed_words(seg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return segment words in source time, deciding relative offsets per segment."""
    def number(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    words_raw = seg.get("words") or []
    if not isinstance(words_raw, list):
        return []
    segment_start = number(seg.get("start"), 0.0)
    segment_end = number(seg.get("end"), segment_start)
    if segment_end <= segment_start:
        segment_end = segment_start + max(number(seg.get("duration"), 0.0), 0.0)
    timed: List[Dict[str, Any]] = []
    for source_word_index, word in enumerate(words_raw):
        if not isinstance(word, dict):
            continue
        try:
            word_start = float(word.get("start"))
            word_end = float(word.get("end"))
        except (TypeError, ValueError):
            continue
        word_text = str(word.get("word") or word.get("text") or "").strip()
        if not word_text or word_end < word_start:
            continue
        timed.append({
            **word,
            "word": word_text,
            "start": word_start,
            "end": word_end,
            "_source_word_index": source_word_index,
        })
    if not timed or segment_start <= 0:
        return timed

    tolerance = 0.75
    absolute_score = sum(
        1 for word in timed
        if segment_start - tolerance <= (float(word["start"]) + float(word["end"])) / 2.0 <= segment_end + tolerance
    )
    relative_score = sum(
        1 for word in timed
        if segment_start - tolerance
        <= segment_start + (float(word["start"]) + float(word["end"])) / 2.0
        <= segment_end + tolerance
    )
    if relative_score > absolute_score:
        for word in timed:
            word["start"] = float(word["start"]) + segment_start
            word["end"] = float(word["end"]) + segment_start
            word["_segment_relative_timing"] = True
    return timed


def _display_timed_words(seg: Dict[str, Any], *, merge_joined: bool = False) -> List[Dict[str, Any]]:
    """Project punctuated segment text onto normalized word timings.

    Whisper's timed-word track can omit punctuation or split ``2.1%`` into
    ``2`` and ``1``. Segment text remains the copy source; word text is used
    only to align timestamps.
    """
    timed = _segment_absolute_timed_words(seg)
    if not timed:
        return []

    source_text = str(seg.get("tr_text") or seg.get("text") or seg.get("ar_text") or "").strip()
    raw_tokens = re.findall(r"\S+", source_text)
    if not raw_tokens:
        return timed
    raw_keys = [_unicode_alignment_key(token) for token in raw_tokens]
    timed_keys = [_unicode_alignment_key(word["word"]) for word in timed]
    projected: List[Dict[str, Any]] = []
    matcher = SequenceMatcher(None, raw_keys, timed_keys, autojunk=False)
    for tag, raw_start, raw_end, timed_start, timed_end in matcher.get_opcodes():
        if tag == "equal":
            for raw_index, timed_index in zip(range(raw_start, raw_end), range(timed_start, timed_end)):
                projected.append({
                    **timed[timed_index],
                    "display_word": raw_tokens[raw_index],
                    "display_join_left": False,
                    "_source_word_indexes": [timed[timed_index]["_source_word_index"]],
                })
            continue
        if tag == "insert":
            # Segment copy is canonical; timing-only tokens do not leak into it.
            continue
        raw_slice = raw_tokens[raw_start:raw_end]
        timed_slice = timed[timed_start:timed_end]
        left_boundary = (
            float(projected[-1]["end"])
            if projected else float(seg.get("start") or (timed_slice[0]["start"] if timed_slice else 0.0))
        )
        right_boundary = (
            float(timed[timed_end]["start"])
            if timed_end < len(timed) else float(seg.get("end") or (timed_slice[-1]["end"] if timed_slice else left_boundary))
        )
        if timed_slice:
            span_start = float(timed_slice[0]["start"])
            span_end = float(timed_slice[-1]["end"])
            source_indexes = [int(word["_source_word_index"]) for word in timed_slice]
        else:
            span_start = left_boundary
            span_end = max(left_boundary, right_boundary)
            source_indexes = []
        slot = max(0.0, span_end - span_start) / max(1, len(raw_slice))
        for offset, token in enumerate(raw_slice):
            token_start = span_start + slot * offset
            token_end = span_end if offset == len(raw_slice) - 1 else span_start + slot * (offset + 1)
            source_index = source_indexes[min(offset, len(source_indexes) - 1)] if source_indexes else None
            projected.append({
                "word": token,
                "display_word": token,
                "display_join_left": False,
                "start": token_start,
                "end": token_end,
                "_source_word_index": source_index,
                "_source_word_indexes": source_indexes,
                "_interpolated_display_timing": not bool(timed_slice),
            })

    # One canonical identity per segment-text token. Preserve spoken order and
    # clamp overlaps forward rather than sorting, deleting, or relocating words.
    monotonic: List[Dict[str, Any]] = []
    previous_end: Optional[float] = None
    for word in projected:
        start = float(word["start"])
        end = max(start, float(word["end"]))
        if previous_end is not None and start < previous_end:
            start = previous_end
        end = max(start + 0.01, end)
        monotonic.append({**word, "start": start, "end": end, "word": word["display_word"]})
        previous_end = end
    return monotonic


def replace_display_word_text(display_word: Any, alignment_word: Any, replacement: Any) -> str:
    """Replace an alignment token while retaining its surrounding punctuation."""
    display = str(display_word or "")
    old = str(alignment_word or "").strip()
    new = str(replacement or "").strip()
    if not display or not new:
        return new
    if old:
        offset = display.find(old)
        if offset >= 0:
            return f"{display[:offset]}{new}{display[offset + len(old):]}"
    alnum_offsets = [index for index, character in enumerate(display) if character.isalnum()]
    if not alnum_offsets:
        return new
    return f"{display[:alnum_offsets[0]]}{new}{display[alnum_offsets[-1] + 1:]}"


def join_display_timed_words(words: List[Dict[str, Any]]) -> str:
    """Rebuild copy from projected words while honoring punctuation joins."""
    text = ""
    for word in words or []:
        value = str(word.get("display_word") or word.get("word") or "")
        if not value:
            continue
        if text and not word.get("display_join_left"):
            text += " "
        text += value
    return text.strip()


def _chunk_text_entries(text: str, rel_start: float, rel_end: float, max_words: int = 10) -> List[Tuple[float, float, str]]:
    chunks = _split_text_into_chunks(text, max_words=max_words)
    if not chunks:
        return []
    intervals = _chunked_subtitle_intervals(rel_start, rel_end, len(chunks))
    entries: List[Tuple[float, float, str]] = []
    for (start, end), chunk in zip(intervals, chunks):
        entries.append((start, end, chunk))
    return entries


def _trim_text_to_segment_overlap(
    text: str,
    *,
    segment_start: float,
    segment_end: float,
    overlap_start: float,
    overlap_end: float,
) -> str:
    text = str(text or "").strip()
    if not text:
        return ""
    tokens = re.findall(r"\S+", text)
    if not tokens:
        return ""
    full_duration = max(float(segment_end) - float(segment_start), 0.0)
    overlap_duration = max(float(overlap_end) - float(overlap_start), 0.0)
    if full_duration <= 0.0 or overlap_duration <= 0.0:
        return ""
    if overlap_start <= segment_start and overlap_end >= segment_end:
        return text

    token_count = len(tokens)
    start_ratio = min(max((float(overlap_start) - float(segment_start)) / full_duration, 0.0), 1.0)
    end_ratio = min(max((float(overlap_end) - float(segment_start)) / full_duration, 0.0), 1.0)
    start_index = min(token_count - 1, max(0, int(start_ratio * token_count)))
    end_index = min(token_count, max(start_index + 1, int(round(end_ratio * token_count))))
    trimmed = tokens[start_index:end_index]
    if not trimmed:
        keep_words = max(1, min(token_count, int(round(token_count * (overlap_duration / full_duration)))))
        trimmed = tokens[-keep_words:] if overlap_start > segment_start else tokens[:keep_words]
    return " ".join(trimmed).strip()


def _word_timed_text_for_overlap(
    seg: Dict[str, Any],
    *,
    clip_start: float,
    clip_end: float,
) -> Optional[Tuple[str, float, float]]:
    words_raw = _display_timed_words(seg, merge_joined=True)
    if not isinstance(words_raw, list) or not words_raw:
        return None
    kept: List[Tuple[str, float, float]] = []
    saw_timed_word = False
    for word in words_raw:
        if not isinstance(word, dict):
            continue
        word_text = str(word.get("word") or "").strip()
        if not word_text:
            continue
        try:
            word_start = float(word.get("start"))
            word_end = float(word.get("end"))
        except Exception:
            continue
        saw_timed_word = True
        midpoint = (word_start + word_end) / 2.0
        if midpoint < clip_start or midpoint >= clip_end:
            continue
        kept.append((word_text, max(word_start, clip_start), min(word_end, clip_end)))
    if not saw_timed_word:
        return None
    if not kept:
        return "", clip_start, clip_start
    return " ".join(word for word, _start, _end in kept).strip(), kept[0][1], kept[-1][2]


def _build_srt_for_clip(
    segments: List[Dict[str, Any]],
    clip_start: float,
    clip_end: float,
    *,
    force_uppercase: bool = False,
    language: str = "",
) -> Path | None:
    """
    Build a temp SRT file for segments within [clip_start, clip_end].
    Returns path or None if no lines.
    """
    lines = []

    def fmt(ts: float) -> str:
        hrs = int(ts // 3600)
        ts -= hrs * 3600
        mins = int(ts // 60)
        ts -= mins * 60
        secs = int(ts)
        ms = int(round((ts - secs) * 1000))
        return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"

    idx = 1
    for seg in segments:
        try:
            s = float(seg.get("start", 0.0) or 0.0)
        except Exception:
            continue
        try:
            d = seg.get("duration")
            d = float(d) if d is not None else None
        except Exception:
            d = None
        try:
            e_val = seg.get("end")
            e = float(e_val) if e_val is not None else None
        except Exception:
            e = None
        if e is None:
            e = s + max(d or 0.0, 0.0)
        if d is None:
            d = max(e - s, 0.0)
        if e <= clip_start or s >= clip_end:
            continue
        overlap_start = max(s, clip_start)
        overlap_end = min(e, clip_end)
        overlap_duration = max(overlap_end - overlap_start, 0.0)
        text = (seg.get("tr_text") or seg.get("text") or seg.get("ar_text") or "").strip()
        if not text:
            continue
        is_boundary_segment = s < clip_start or e > clip_end
        word_slice = None
        if is_boundary_segment:
            word_slice = _word_timed_text_for_overlap(seg, clip_start=clip_start, clip_end=clip_end)
            if word_slice is not None:
                text, overlap_start, overlap_end = word_slice
                overlap_duration = max(overlap_end - overlap_start, 0.0)
        if is_boundary_segment:
            if word_slice is None:
                text = _trim_text_to_segment_overlap(
                    text,
                    segment_start=s,
                    segment_end=e,
                    overlap_start=overlap_start,
                    overlap_end=overlap_end,
                )
            if not text or overlap_duration < _MIN_BOUNDARY_CUE_SECONDS:
                continue
        rel_start = max(0.0, overlap_start - clip_start)
        rel_end = max(rel_start + 0.1, overlap_end - clip_start)
        entries = _chunk_text_entries(text, rel_start, rel_end, max_words=10)
        for start, end, chunk_text in entries:
            if is_boundary_segment and (end - start) < _MIN_BOUNDARY_CUE_SECONDS:
                continue
            lines.append(f"{idx}")
            lines.append(f"{fmt(start)} --> {fmt(end)}")
            lines.append(uppercase_text(chunk_text, language) if force_uppercase else chunk_text)
            lines.append("")
            idx += 1

    if not lines:
        return None

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".srt")
    tmp_path = Path(tmp.name)
    tmp.write("\n".join(lines).encode("utf-8"))
    tmp.close()
    return tmp_path


def _format_ass_time(ts: float) -> str:
    total_cs = max(0, int(round(float(ts or 0.0) * 100)))
    hrs = total_cs // 360000
    total_cs -= hrs * 360000
    mins = total_cs // 6000
    total_cs -= mins * 6000
    secs = total_cs // 100
    cs = total_cs - secs * 100
    return f"{hrs}:{mins:02d}:{secs:02d}.{cs:02d}"


def _hex_to_ass_color_with_alpha(
    color: Optional[str],
    alpha_percent: Optional[int],
    fallback: str,
    fallback_alpha: int,
) -> str:
    value = str(color or fallback or "").strip()
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        value = fallback
    try:
        alpha = int(alpha_percent if alpha_percent is not None else fallback_alpha)
    except Exception:
        alpha = fallback_alpha
    alpha = max(0, min(100, alpha))
    rr = int(value[1:3], 16)
    gg = int(value[3:5], 16)
    bb = int(value[5:7], 16)
    aa = int(round((100 - alpha) * 255 / 100))
    return f"&H{aa:02X}{bb:02X}{gg:02X}{rr:02X}"


def _resolve_subtitle_preset(subtitle_preset: Optional[str]) -> Dict[str, Any]:
    preset_key = str(subtitle_preset or DEFAULT_SUBTITLE_PRESET).strip() or DEFAULT_SUBTITLE_PRESET
    return SUBTITLE_PRESETS.get(preset_key, SUBTITLE_PRESETS[DEFAULT_SUBTITLE_PRESET])


def _pill_font_metrics(
    preset_key: str,
    resolved_font: str,
    subtitle_font_size: int,
) -> tuple[ImageFont.FreeTypeFont, str] | None:
    entry = SUBTITLE_PILL_FONT_MAP.get(preset_key)
    if not entry:
        return None
    expected_font_name = str(entry.get("ass_font_name") or "").strip()
    font_path = Path(entry.get("font_path") or "")
    if not expected_font_name or not font_path.exists():
        current_app.logger.warning(
            "pill_font_missing preset=%s expected=%r path=%s",
            preset_key,
            expected_font_name,
            font_path,
        )
        return None
    if resolved_font != expected_font_name:
        current_app.logger.warning(
            "pill_font_mismatch preset=%s resolved=%r expected=%r; falling back to box highlight",
            preset_key,
            resolved_font,
            expected_font_name,
        )
        return None
    try:
        font = ImageFont.truetype(str(font_path), int(subtitle_font_size))
    except Exception as exc:
        current_app.logger.warning(
            "pill_font_load_failed preset=%s path=%s size=%s error=%s",
            preset_key,
            font_path,
            subtitle_font_size,
            exc,
        )
        return None
    return font, expected_font_name


def _measure_text_width(font: ImageFont.FreeTypeFont, text: str) -> int:
    if not text:
        return 0
    try:
        return int(round(float(font.getlength(text))))
    except Exception:
        bbox = font.getbbox(text)
        return int(max(0, bbox[2] - bbox[0]))


def _measure_line_height(font: ImageFont.FreeTypeFont) -> int:
    try:
        ascent, descent = font.getmetrics()
        return int(max(1, ascent + descent))
    except Exception:
        bbox = font.getbbox("Ag")
        return int(max(1, bbox[3] - bbox[1]))


def _load_arabic_fallback_font(font_size: int) -> Optional[ImageFont.FreeTypeFont]:
    if not ARABIC_FALLBACK_FONT_PATH.exists():
        return None
    kwargs: Dict[str, Any] = {}
    if _PILLOW_RAQM_AVAILABLE:
        kwargs["layout_engine"] = ImageFont.Layout.RAQM
    try:
        font = ImageFont.truetype(str(ARABIC_FALLBACK_FONT_PATH), max(1, int(font_size)), **kwargs)
        try:
            font.set_variation_by_name("Bold")
        except Exception:
            pass
        return font
    except Exception:
        return None


def _font_for_script(text: Any, font: ImageFont.FreeTypeFont) -> ImageFont.FreeTypeFont:
    if not contains_arabic_script(text):
        return font
    fallback = _load_arabic_fallback_font(int(getattr(font, "size", 1) or 1))
    return fallback or font


def _font_ascent(font: ImageFont.FreeTypeFont) -> int:
    try:
        ascent, _descent = font.getmetrics()
        return int(max(1, ascent))
    except Exception:
        return _measure_line_height(font)


def _caption_display_words(words: List[str], *, force_uppercase: bool = False, language: str = "") -> List[str]:
    if not force_uppercase:
        return [str(word) for word in words]
    return [uppercase_text(word, language) for word in words]


def _build_ass_pill_shape(width: float, height: float) -> str:
    safe_width = max(1.0, float(width))
    safe_height = max(1.0, float(height))
    radius = max(1.0, min(safe_height / 2.0, safe_width / 2.0))
    curve = radius * _PILL_CURVE_FACTOR
    right = safe_width
    bottom = safe_height
    return (
        f"m {radius:.2f} 0 "
        f"l {right - radius:.2f} 0 "
        f"b {right - radius + curve:.2f} 0 {right:.2f} {radius - curve:.2f} {right:.2f} {radius:.2f} "
        f"l {right:.2f} {bottom - radius:.2f} "
        f"b {right:.2f} {bottom - radius + curve:.2f} {right - radius + curve:.2f} {bottom:.2f} {right - radius:.2f} {bottom:.2f} "
        f"l {radius:.2f} {bottom:.2f} "
        f"b {radius - curve:.2f} {bottom:.2f} 0 {bottom - radius + curve:.2f} 0 {bottom - radius:.2f} "
        f"l 0 {radius:.2f} "
        f"b 0 {radius - curve:.2f} {radius - curve:.2f} 0 {radius:.2f} 0"
    )


def _rendered_active_token(word: str, padding_spaces: int) -> str:
    hard_padding = " " * max(0, int(padding_spaces))
    return f"{hard_padding}{word}{hard_padding}" if hard_padding else word


def _rendered_line_parts(words: List[str], active_index: int, padding_spaces: int) -> tuple[str, str, str]:
    rendered_words: List[str] = []
    for index, word in enumerate(words):
        if index == active_index:
            rendered_words.append(_rendered_active_token(word, padding_spaces))
        else:
            rendered_words.append(word)
    full_line = " ".join(rendered_words)
    before_parts = rendered_words[:active_index]
    before_text = " ".join(before_parts)
    if before_text:
        before_text += " "
    active_token = rendered_words[active_index]
    return full_line, before_text, active_token


def _compute_single_line_pill_layout(
    font: ImageFont.FreeTypeFont,
    words: List[str],
    *,
    active_index: int,
    pad_x: int,
    subtitle_margin: int,
    pad_y: int,
    effective_line_width: int,
    caption_anchor: str = "bottom",
    canvas_width: int = _ASS_RENDER_WIDTH,
    canvas_height: int = _ASS_RENDER_HEIGHT,
    margin_left: int = _ASS_MARGIN_L,
) -> Dict[str, int] | None:
    full_line = " ".join(words)
    before_text = " ".join(words[:active_index])
    if before_text:
        before_text += " "
    line_width = _measure_text_width(font, full_line)
    if line_width > effective_line_width:
        return None
    line_height = _measure_line_height(font)
    text_top = int(round(caption_block_top(subtitle_margin, caption_anchor, line_height, canvas_height)))
    x0 = max(margin_left, int(round((canvas_width - line_width) / 2)))
    before_width = _measure_text_width(font, before_text)
    active_word_width = _measure_text_width(font, words[active_index])
    pill_height = line_height + (pad_y * 2)
    pill_width = max(active_word_width + (pad_x * 2), pill_height + 2)
    word_left = x0 + before_width
    pill_left = int(round(word_left - pad_x))
    pill_top = text_top - pad_y
    return {
        "x0": x0,
        "text_top": text_top,
        "line_width": line_width,
        "line_height": line_height,
        "before_width": before_width,
        "active_word_width": active_word_width,
        "word_left": int(round(word_left)),
        "pill_left": pill_left,
        "pill_top": pill_top,
        "pill_width": int(round(pill_width)),
        "pill_height": pill_height,
    }


def _build_active_word_text(
    words: List[str],
    active_index: int,
    *,
    active_word_tags: str,
    active_style_name: str = "ActiveWord",
    reset_style_name: str = "Default",
    padding_spaces: int = 0,
) -> str:
    parts: List[str] = []
    active_word_padding = "\\h" * max(0, int(padding_spaces))
    for index, word in enumerate(words):
        if index == active_index:
            padded_word = f"{active_word_padding}{word}{active_word_padding}" if active_word_padding else word
            parts.append(f"{{\\r{active_style_name}{active_word_tags}}}{padded_word}{{\\r{reset_style_name}}}")
        else:
            parts.append(word)
    return " ".join(parts)


def _build_ass_karaoke_for_clip(
    segments: List[Dict[str, Any]],
    clip_start: float,
    clip_end: float,
    *,
    subtitle_font: str,
    subtitle_font_size: int,
    subtitle_margin: int,
    caption_anchor: str,
    subtitle_text_color: Optional[str],
    subtitle_text_alpha: Optional[int],
    subtitle_bg_color: Optional[str],
    subtitle_bg_alpha: Optional[int],
    subtitle_highlight_color: Optional[str] = None,
    subtitle_effect: Optional[str] = None,
    subtitle_preset: Optional[str] = None,
    force_uppercase: Optional[bool] = None,
    caption_language: str = "",
    target_width: int = _ASS_RENDER_WIDTH,
    target_height: int = _ASS_RENDER_HEIGHT,
) -> Path | None:
    safe_target_width = max(2, int(target_width or _ASS_RENDER_WIDTH))
    safe_target_height = max(2, int(target_height or _ASS_RENDER_HEIGHT))
    render_scale = float(safe_target_width) / float(DESIGN_GEOMETRY["width"])
    render_margin_l = max(0, int(round(float(_ASS_MARGIN_L) * render_scale)))
    render_margin_r = max(0, int(round(float(_ASS_MARGIN_R) * render_scale)))
    preset = _resolve_subtitle_preset(subtitle_preset)
    effective_uppercase = bool(preset.get("force_uppercase")) if force_uppercase is None else bool(force_uppercase)
    preset_key = str(subtitle_preset or DEFAULT_SUBTITLE_PRESET).strip() or DEFAULT_SUBTITLE_PRESET
    active_color = str(subtitle_highlight_color or preset.get("active_color") or SUBTITLE_HIGHLIGHT_COLOR).strip() or SUBTITLE_HIGHLIGHT_COLOR
    inactive_color = str(subtitle_text_color or preset.get("inactive_color") or "#FFFFFF").strip() or "#FFFFFF"
    outline_color = str(preset.get("outline_color") or "#000000").strip() or "#000000"
    active_box_color = str(preset.get("active_box_color") or "").strip()
    active_box_outline_color = str(preset.get("active_box_outline_color") or active_box_color or outline_color).strip() or outline_color
    effect_values = caption_effect_values(subtitle_effect, preset)
    try:
        outline_width = max(0, int(round(float(effect_values.get("outline_width", 0) or 0) * render_scale)))
    except Exception:
        outline_width = 1
    try:
        active_box_outline_width = max(
            0,
            int(
                round(
                    float(preset.get("active_box_outline_width", preset.get("outline_width", 1)) or 1)
                    * render_scale
                )
            ),
        )
    except Exception:
        active_box_outline_width = outline_width
    try:
        border_style = int(preset.get("border_style", 4) or 4)
    except Exception:
        border_style = 4
    try:
        active_box_border_style = int(preset.get("active_box_border_style", 4) or 4)
    except Exception:
        active_box_border_style = 4
    try:
        active_box_padding_spaces = max(0, int(preset.get("active_box_padding_spaces", 0) or 0))
    except Exception:
        active_box_padding_spaces = 0
    pill_enabled = bool(preset.get("active_pill"))
    bg_alpha_percent = _normalize_alpha_percent(subtitle_bg_alpha, DEFAULT_SUBTITLE_BG_ALPHA)
    show_box = bg_alpha_percent > 0
    use_active_word_style = bool(active_box_color)
    try:
        active_scale = max(1, int(preset.get("active_scale", 100) or 100))
    except Exception:
        active_scale = 100
    bold = -1 if bool(preset.get("bold")) else 0
    preset_font = str(preset.get("font") or "").strip()
    resolved_font = str(subtitle_font or preset_font or "DejaVu Sans").strip() or "DejaVu Sans"
    pill_metrics = _pill_font_metrics(preset_key, resolved_font, subtitle_font_size) if pill_enabled else None
    pill_font = pill_metrics[0] if pill_metrics else None
    pill_padding_x = max(int(round(DESIGN_GEOMETRY["pill_padding_min_x"] * render_scale)), int(round(float(subtitle_font_size) * DESIGN_GEOMETRY["pill_padding_x"])))
    pill_padding_y = max(int(round(DESIGN_GEOMETRY["pill_padding_min_y"] * render_scale)), int(round(float(subtitle_font_size) * DESIGN_GEOMETRY["pill_padding_y"])))
    effective_line_width = safe_target_width - render_margin_l - render_margin_r
    pill_single_line_count = 0
    pill_wrap_fallback_count = 0
    pill_font_fallback_count = 0
    active_word_tags = ""
    if active_scale != 100:
        active_word_tags = f"\\fscx{active_scale}\\fscy{active_scale}"

    events: List[Dict[str, Any]] = []
    caption_previous_end: Optional[float] = None
    for seg in segments:
        try:
            s = float(seg.get("start", 0.0) or 0.0)
        except Exception:
            continue
        try:
            d = seg.get("duration")
            d = float(d) if d is not None else None
        except Exception:
            d = None
        try:
            e_val = seg.get("end")
            e = float(e_val) if e_val is not None else None
        except Exception:
            e = None
        if e is None:
            e = s + max(d or 0.0, 0.0)
        if d is None:
            d = max(e - s, 0.0)
        if e <= clip_start or s >= clip_end:
            continue

        overlap_start = max(s, clip_start)
        overlap_end = min(e, clip_end)
        overlap_duration = max(overlap_end - overlap_start, 0.0)
        rel_start = max(0.0, overlap_start - clip_start)
        rel_end = max(rel_start + 0.1, overlap_end - clip_start)

        words_raw = _display_timed_words(seg, merge_joined=True)
        karaoke_words: List[Dict[str, Any]] = []
        if isinstance(words_raw, list):
            for word in words_raw:
                if not isinstance(word, dict):
                    continue
                word_text = str(word.get("word") or "").strip()
                if not word_text:
                    continue
                try:
                    word_start = float(word.get("start"))
                except Exception:
                    word_start = None
                try:
                    word_end = float(word.get("end"))
                except Exception:
                    word_end = None
                if word_start is None or word_end is None:
                    continue
                if caption_previous_end is not None and word_start < caption_previous_end:
                    word_start = caption_previous_end
                word_end = max(word_start + 0.01, word_end)
                caption_previous_end = word_end
                if word_end <= clip_start or word_start >= clip_end:
                    continue
                karaoke_words.append(
                    {
                        "word": word_text,
                        "start": max(word_start, clip_start),
                        "end": min(word_end, clip_end),
                    }
                )

        if karaoke_words:
            chunk_start = 0
            while chunk_start < len(karaoke_words):
                chunk_words = karaoke_words[chunk_start:chunk_start + KARAOKE_MAX_WORDS]
                chunk_start += KARAOKE_MAX_WORDS
                if not chunk_words:
                    continue
                if effective_uppercase:
                    chunk_words = [
                        {**item, "word": uppercase_text(item.get("word"), caption_language)}
                        for item in chunk_words
                    ]
                chunk_rel_start = max(0.0, float(chunk_words[0]["start"]) - clip_start)
                chunk_rel_end = max(chunk_rel_start + 0.1, float(chunk_words[-1]["end"]) - clip_start)
                if (s < clip_start or e > clip_end) and (chunk_rel_end - chunk_rel_start) < _MIN_BOUNDARY_CUE_SECONDS:
                    continue
                if use_active_word_style:
                    word_tokens = [str(item["word"]).strip() for item in chunk_words if str(item.get("word") or "").strip()]
                    if pill_enabled and pill_font and word_tokens:
                        layout_probe = _compute_single_line_pill_layout(
                            pill_font,
                            word_tokens,
                            active_index=0,
                            pad_x=pill_padding_x,
                            subtitle_margin=subtitle_margin,
                            pad_y=pill_padding_y,
                            effective_line_width=effective_line_width,
                            caption_anchor=caption_anchor,
                        )
                        if layout_probe is not None:
                            for index, item in enumerate(chunk_words):
                                item_start = max(0.0, float(item["start"]) - clip_start)
                                next_start = (
                                    max(0.0, float(chunk_words[index + 1]["start"]) - clip_start)
                                    if index + 1 < len(chunk_words)
                                    else chunk_rel_end
                                )
                                layout = _compute_single_line_pill_layout(
                                    pill_font,
                                    word_tokens,
                                    active_index=index,
                                    pad_x=pill_padding_x,
                                    subtitle_margin=subtitle_margin,
                                    pad_y=pill_padding_y,
                                    effective_line_width=effective_line_width,
                                    caption_anchor=caption_anchor,
                                )
                                if layout is None:
                                    pill_wrap_fallback_count += (len(chunk_words) - index)
                                    break
                                events.append(
                                    {
                                        "layer": 0,
                                        "start": item_start,
                                        "end": max(item_start + 0.01, next_start),
                                        "style": "PillShape",
                                        "text": f"{{\\an7\\pos({layout['pill_left']},{layout['pill_top']})\\bord0\\shad0\\fscx100\\fscy100\\p1}}{_build_ass_pill_shape(layout['pill_width'], layout['pill_height'])}{{\\p0}}",
                                    }
                                )
                                events.append(
                                    {
                                        "layer": 1,
                                        "start": item_start,
                                        "end": max(item_start + 0.01, next_start),
                                        "style": "Default",
                                        "text": (
                                            f"{{\\an7\\pos({layout['x0']},{layout['text_top']})}}"
                                            + _build_active_word_text(
                                                word_tokens,
                                                index,
                                                active_word_tags="",
                                                active_style_name="GhostWord",
                                                reset_style_name="Default",
                                                padding_spaces=0,
                                            )
                                        ),
                                    }
                                )
                                events.append(
                                    {
                                        "layer": 2,
                                        "start": item_start,
                                        "end": max(item_start + 0.01, next_start),
                                        "style": "ActiveWordText",
                                        "text": f"{{\\an7\\pos({layout['word_left']},{layout['text_top']}){active_word_tags}}}{word_tokens[index]}",
                                    }
                                )
                                pill_single_line_count += 1
                            else:
                                continue
                        pill_wrap_fallback_count += len(chunk_words)
                    elif pill_enabled and not pill_font:
                        pill_font_fallback_count += len(chunk_words)
                    for index, item in enumerate(chunk_words):
                        item_start = max(0.0, float(item["start"]) - clip_start)
                        next_start = (
                            max(0.0, float(chunk_words[index + 1]["start"]) - clip_start)
                            if index + 1 < len(chunk_words)
                            else chunk_rel_end
                        )
                        events.append(
                            {
                                "layer": 0,
                                "start": item_start,
                                "end": max(item_start + 0.01, next_start),
                                "style": "Default",
                                "text": _build_active_word_text(
                                    word_tokens,
                                    index,
                                    active_word_tags=active_word_tags,
                                    active_style_name="ActiveWord",
                                    reset_style_name="Default",
                                    padding_spaces=active_box_padding_spaces,
                                ),
                            }
                        )
                    continue
                parts: List[str] = []
                for item in chunk_words:
                    duration_cs = max(1, int(round(max(float(item["end"]) - float(item["start"]), 0.01) * 100)))
                    parts.append(f"{{\\k{duration_cs}}}{item['word']}")
                events.append(
                    {
                        "layer": 0,
                        "start": chunk_rel_start,
                        "end": chunk_rel_end,
                        "style": "Default",
                        "text": "{\\k0}" + " ".join(parts),
                    }
                )
            continue

        text = (seg.get("tr_text") or seg.get("text") or seg.get("ar_text") or "").strip()
        if effective_uppercase:
            text = uppercase_text(text, caption_language)
        if not text:
            continue
        is_boundary_segment = s < clip_start or e > clip_end
        if is_boundary_segment:
            text = _trim_text_to_segment_overlap(
                text,
                segment_start=s,
                segment_end=e,
                overlap_start=overlap_start,
                overlap_end=overlap_end,
            )
            if not text or overlap_duration < _MIN_BOUNDARY_CUE_SECONDS:
                continue
        entries = _chunk_text_entries(text, rel_start, rel_end, max_words=KARAOKE_MAX_WORDS)
        for start, end, chunk_text in entries:
            if is_boundary_segment and (end - start) < _MIN_BOUNDARY_CUE_SECONDS:
                continue
            words = [token for token in re.findall(r"\S+", chunk_text) if token]
            if not words:
                continue
            if use_active_word_style:
                per_word = max((end - start) / len(words), 0.01)
                if pill_enabled and pill_font:
                    layout_probe = _compute_single_line_pill_layout(
                        pill_font,
                        words,
                        active_index=0,
                        pad_x=pill_padding_x,
                        subtitle_margin=subtitle_margin,
                        pad_y=pill_padding_y,
                        effective_line_width=effective_line_width,
                        caption_anchor=caption_anchor,
                    )
                    if layout_probe is not None:
                        for index in range(len(words)):
                            word_start = start + (per_word * index)
                            word_end = end if index == len(words) - 1 else start + (per_word * (index + 1))
                            layout = _compute_single_line_pill_layout(
                                pill_font,
                                words,
                                active_index=index,
                                pad_x=pill_padding_x,
                                subtitle_margin=subtitle_margin,
                                pad_y=pill_padding_y,
                                effective_line_width=effective_line_width,
                                caption_anchor=caption_anchor,
                                canvas_width=safe_target_width,
                                canvas_height=safe_target_height,
                                margin_left=render_margin_l,
                            )
                            if layout is None:
                                pill_wrap_fallback_count += (len(words) - index)
                                break
                            events.append(
                                {
                                    "layer": 0,
                                    "start": word_start,
                                    "end": max(word_start + 0.01, word_end),
                                    "style": "PillShape",
                                    "text": f"{{\\an7\\pos({layout['pill_left']},{layout['pill_top']})\\bord0\\shad0\\fscx100\\fscy100\\p1}}{_build_ass_pill_shape(layout['pill_width'], layout['pill_height'])}{{\\p0}}",
                                }
                            )
                            events.append(
                                {
                                    "layer": 1,
                                    "start": word_start,
                                    "end": max(word_start + 0.01, word_end),
                                    "style": "Default",
                                    "text": (
                                        f"{{\\an7\\pos({layout['x0']},{layout['text_top']})}}"
                                        + _build_active_word_text(
                                            words,
                                            index,
                                            active_word_tags="",
                                            active_style_name="GhostWord",
                                            reset_style_name="Default",
                                            padding_spaces=0,
                                        )
                                    ),
                                }
                            )
                            events.append(
                                {
                                    "layer": 2,
                                    "start": word_start,
                                    "end": max(word_start + 0.01, word_end),
                                    "style": "ActiveWordText",
                                    "text": f"{{\\an7\\pos({layout['word_left']},{layout['text_top']}){active_word_tags}}}{words[index]}",
                                }
                            )
                            pill_single_line_count += 1
                        else:
                            continue
                    pill_wrap_fallback_count += len(words)
                elif pill_enabled and not pill_font:
                    pill_font_fallback_count += len(words)
                for index in range(len(words)):
                    word_start = start + (per_word * index)
                    word_end = end if index == len(words) - 1 else start + (per_word * (index + 1))
                    events.append(
                        {
                            "layer": 0,
                            "start": word_start,
                            "end": max(word_start + 0.01, word_end),
                            "style": "Default",
                            "text": _build_active_word_text(
                                words,
                                index,
                                active_word_tags=active_word_tags,
                                active_style_name="ActiveWord",
                                reset_style_name="Default",
                                padding_spaces=active_box_padding_spaces,
                            ),
                        }
                    )
                continue
            total_cs = max(1, int(round(max(end - start, 0.01) * 100)))
            base_cs = max(1, total_cs // len(words))
            remaining = total_cs - (base_cs * len(words))
            parts = []
            for idx, token in enumerate(words):
                duration_cs = max(1, base_cs + (1 if idx < remaining else 0))
                parts.append(f"{{\\k{duration_cs}}}{token}")
            events.append({"layer": 0, "start": start, "end": end, "style": "Default", "text": "{\\k0}" + " ".join(parts)})

    if not events:
        return None
    if show_box:
        back_color = _hex_to_ass_color_with_alpha(
            subtitle_bg_color,
            bg_alpha_percent,
            DEFAULT_SUBTITLE_BG_COLOR,
            DEFAULT_SUBTITLE_BG_ALPHA,
        )
    else:
        back_color = _hex_to_ass_color_with_alpha(
            effect_values.get("shadow_color") or "#000000",
            int(round(float(effect_values.get("shadow_opacity", 0) or 0) * 100)),
            "#000000",
            0,
        )
    ass_shadow = max(
        abs(int(effect_values.get("shadow_offset_x", 0) or 0)),
        abs(int(effect_values.get("shadow_offset_y", 0) or 0)),
    )

    normalized_anchor = normalize_caption_anchor(caption_anchor)
    alignment = {"top": 8, "center": 5, "bottom": 2}[normalized_anchor]
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        f"PlayResX: {safe_target_width}",
        f"PlayResY: {safe_target_height}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,"
        f"{resolved_font},"
        f"{int(subtitle_font_size)},"
        f"{_hex_to_ass_color_with_alpha(inactive_color if use_active_word_style else active_color, 100, SUBTITLE_HIGHLIGHT_COLOR, 100)},"
        f"{_hex_to_ass_color_with_alpha(inactive_color, subtitle_text_alpha, '#FFFFFF', DEFAULT_SUBTITLE_TEXT_ALPHA)},"
        f"{_hex_to_ass_color_with_alpha(outline_color, 100, '#000000', 100)},"
        f"{back_color},"
        f"{bold},0,0,0,100,100,0,0,{4 if show_box else border_style},{outline_width},{ass_shadow},{alignment},{render_margin_l},{render_margin_r},"
        f"{int(subtitle_margin)},1",
    ]
    if use_active_word_style:
        lines.append(
            "Style: ActiveWord,"
            f"{resolved_font},"
            f"{int(subtitle_font_size)},"
            f"{_hex_to_ass_color_with_alpha(active_color, 100, '#111827', 100)},"
            f"{_hex_to_ass_color_with_alpha(active_color, 100, '#111827', 100)},"
            f"{_hex_to_ass_color_with_alpha(active_box_outline_color, 100, '#FFD84D', 100)},"
            f"{_hex_to_ass_color_with_alpha(active_box_color, 100, '#FFD84D', 100)},"
            f"{bold},0,0,0,100,100,0,0,{active_box_border_style},{active_box_outline_width},{ass_shadow},{alignment},{render_margin_l},{render_margin_r},"
            f"{int(subtitle_margin)},1"
        )
        lines.append(
            "Style: ActiveWordText,"
            f"{resolved_font},"
            f"{int(subtitle_font_size)},"
            f"{_hex_to_ass_color_with_alpha(active_color, 100, '#111827', 100)},"
            f"{_hex_to_ass_color_with_alpha(active_color, 100, '#111827', 100)},"
            f"{_hex_to_ass_color_with_alpha(outline_color, 0, '#000000', 0)},"
            f"{_hex_to_ass_color_with_alpha('#000000', 0, '#000000', 0)},"
            f"{bold},0,0,0,100,100,0,0,1,0,0,7,0,0,0,1"
        )
        lines.append(
            "Style: GhostWord,"
            f"{resolved_font},"
            f"{int(subtitle_font_size)},"
            "&HFF000000,"
            "&HFF000000,"
            "&HFF000000,"
            "&HFF000000,"
            f"{bold},0,0,0,100,100,0,0,{border_style},{outline_width},0,{alignment},{render_margin_l},{render_margin_r},{int(subtitle_margin)},1"
        )
        lines.append(
            "Style: PillShape,"
            f"{resolved_font},"
            f"{int(subtitle_font_size)},"
            f"{_hex_to_ass_color_with_alpha(active_box_color, 100, '#FFD84D', 100)},"
            f"{_hex_to_ass_color_with_alpha(active_box_color, 100, '#FFD84D', 100)},"
            f"{_hex_to_ass_color_with_alpha(active_box_color, 100, '#FFD84D', 100)},"
            f"{_hex_to_ass_color_with_alpha(active_box_color, 100, '#FFD84D', 100)},"
            "0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1"
        )
    lines.extend([
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ])
    for event in events:
        text = str(event["text"])
        if normalized_anchor != "bottom" and "\\pos(" not in text:
            anchor_y = (
                int(subtitle_margin) if normalized_anchor == "top"
                else (safe_target_height - int(subtitle_margin) if normalized_anchor == "bottom" else int(subtitle_margin))
            )
            text = f"{{\\an{alignment}\\pos({safe_target_width // 2},{anchor_y})}}" + text
        if active_word_tags and not use_active_word_style:
            text = re.sub(
                r"\{\\k(\d+)\}([^\s]+)",
                lambda match: f"{{\\k{match.group(1)}{active_word_tags}}}{match.group(2)}{{\\rDefault}}",
                text,
            )
        text = add_ass_arabic_font_fallback(text, base_font=resolved_font)
        lines.append(
            f"Dialogue: {int(event.get('layer', 0))},{_format_ass_time(float(event['start']))},{_format_ass_time(float(event['end']))},{event.get('style', 'Default')},,0,0,0,,{text}"
        )
    if pill_enabled:
        current_app.logger.info(
            "subtitle_pill_stats preset=%s single_line=%s wrap_fallback=%s font_fallback=%s",
            preset_key,
            pill_single_line_count,
            pill_wrap_fallback_count,
            pill_font_fallback_count,
        )

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".ass")
    tmp_path = Path(tmp.name)
    tmp.write("\n".join(lines).encode("utf-8"))
    tmp.close()
    return tmp_path


def _hex_to_rgba(color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    value = str(color or "").strip()
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        value = "#FFFFFF"
    return (
        int(value[1:3], 16),
        int(value[3:5], 16),
        int(value[5:7], 16),
        max(0, min(255, int(alpha))),
    )


def _normalize_alpha_percent(value: Any, default: int = 100) -> int:
    try:
        raw = int(round(float(value)))
    except (TypeError, ValueError):
        raw = int(default)
    return max(0, min(100, raw))


def _alpha_percent_to_byte(value: Any, default: int = 100) -> int:
    return int(round(_normalize_alpha_percent(value, default) * 255 / 100.0))


def _subtitle_font_path_for_key(font_key: Optional[str]) -> Optional[Path]:
    key = str(font_key or "").strip()
    if not key:
        return None
    for candidate_key, _label, font_path, _font_name in SUB_FONT_CHOICES:
        if str(candidate_key) != key:
            continue
        path = Path(font_path)
        return path if path.exists() else None
    return None


def _pillow_subtitle_font_path(
    subtitle_font_key: Optional[str],
    preset_key: str,
) -> tuple[Optional[Path], Optional[Dict[str, Any]]]:
    """Resolve an explicit caption font before consulting preset defaults."""
    requested_key = str(subtitle_font_key or "").strip()
    if requested_key:
        font_path = _subtitle_font_path_for_key(requested_key)
        if font_path:
            return font_path, None
        return None, {"reason": "missing_font_file", "font_key": requested_key}

    font_info = SUBTITLE_PILL_FONT_MAP.get(preset_key)
    if font_info:
        font_path = Path(font_info.get("font_path") or "")
        if font_path.exists():
            return font_path, None
        return None, {"reason": "missing_font_file", "font_path": str(font_path)}

    preset_font_name = str((_resolve_subtitle_preset(preset_key) or {}).get("font") or "").strip().lower()
    for _key, label, font_path, font_name in SUB_FONT_CHOICES:
        if preset_font_name not in {str(label).strip().lower(), str(font_name).strip().lower()}:
            continue
        path = Path(font_path)
        if path.exists():
            return path, None
        return None, {"reason": "missing_font_file", "font_path": str(path)}
    default_path = _subtitle_font_path_for_key(DEFAULT_SUB_FONT_KEY)
    if default_path:
        return default_path, None
    return None, {"reason": "missing_font_map", "preset": preset_key}


def _build_blurred_shadow_region(
    layout: Dict[str, Any],
    *,
    font: ImageFont.FreeTypeFont,
    shadow_color: str,
    shadow_opacity: float,
    shadow_offset_x: int,
    shadow_offset_y: int,
    shadow_blur_radius: int,
    canvas_width: int = _PILLOW_CAPTION_WIDTH,
    canvas_height: int = _PILLOW_CAPTION_HEIGHT,
) -> Dict[str, Any] | None:
    words = list(layout.get("words") or [])
    if not words:
        return None
    if not str(shadow_color or "").strip():
        return None
    opacity = max(0.0, min(1.0, float(shadow_opacity or 0.0)))
    if opacity <= 0.0:
        return None

    probe_image = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    probe_draw = ImageDraw.Draw(probe_image)
    word_bboxes: List[Tuple[int, int, int, int]] = []
    for word in words:
        word_font = _font_for_script(word["word"], font)
        bbox = probe_draw.textbbox(
            (int(word["x"]), int(word["y"])),
            str(word["word"]),
            font=word_font,
            anchor="la",
            stroke_width=0,
        )
        word_bboxes.append((int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])))
    min_x = min(bbox[0] for bbox in word_bboxes)
    min_y = min(bbox[1] for bbox in word_bboxes)
    max_x = max(bbox[2] for bbox in word_bboxes)
    max_y = max(bbox[3] for bbox in word_bboxes)
    blur_pad = max(2, int(round(max(0, shadow_blur_radius) * 3)))
    region_left = max(0, min_x + min(0, int(shadow_offset_x)) - blur_pad)
    region_top = max(0, min_y + min(0, int(shadow_offset_y)) - blur_pad)
    region_right = min(int(canvas_width), max_x + max(0, int(shadow_offset_x)) + blur_pad)
    region_bottom = min(int(canvas_height), max_y + max(0, int(shadow_offset_y)) + blur_pad)
    region_width = max(1, int(region_right - region_left))
    region_height = max(1, int(region_bottom - region_top))

    shadow_region = Image.new("RGBA", (region_width, region_height), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow_region)
    shadow_fill = _hex_to_rgba(shadow_color, int(round(opacity * 255)))
    for word in words:
        word_font = _font_for_script(word["word"], font)
        shadow_draw.text(
            (
                int(word["x"]) - region_left + int(shadow_offset_x),
                int(word["y"]) - region_top + int(shadow_offset_y),
            ),
            str(word["word"]),
            font=word_font,
            fill=shadow_fill,
            anchor="la",
        )
    if shadow_blur_radius > 0:
        shadow_region = shadow_region.filter(ImageFilter.GaussianBlur(int(shadow_blur_radius)))
    return {
        "image": shadow_region,
        "x": region_left,
        "y": region_top,
    }


def _wrap_words_to_lines(
    words: List[str],
    font: ImageFont.FreeTypeFont,
    max_width: int,
    slot_widths: Optional[List[int]] = None,
    word_fonts: Optional[List[ImageFont.FreeTypeFont]] = None,
) -> List[List[Dict[str, Any]]]:
    lines: List[List[Dict[str, Any]]] = []
    current_line: List[Dict[str, Any]] = []
    current_width = 0
    space_width = _measure_text_width(font, " ")

    for index, word in enumerate(words):
        word_font = word_fonts[index] if word_fonts and index < len(word_fonts) else font
        word_width = _measure_text_width(word_font, word)
        slot_width = max(word_width, int((slot_widths or [])[index])) if slot_widths and index < len(slot_widths) else word_width
        candidate_width = slot_width if not current_line else current_width + space_width + slot_width
        if current_line and candidate_width > max_width:
            lines.append(current_line)
            current_line = [{"word": word, "width": word_width, "slot_width": slot_width, "font": word_font}]
            current_width = slot_width
            continue
        current_line.append({"word": word, "width": word_width, "slot_width": slot_width, "font": word_font})
        current_width = candidate_width

    if current_line:
        lines.append(current_line)
    return lines


def _layout_wrapped_caption(
    words: List[str],
    *,
    font: ImageFont.FreeTypeFont,
    subtitle_margin: int,
    max_width: int,
    canvas_width: int,
    canvas_height: int,
    slot_widths: Optional[List[int]] = None,
    word_fonts: Optional[List[ImageFont.FreeTypeFont]] = None,
    line_height_font: Optional[ImageFont.FreeTypeFont] = None,
    caption_anchor: str,
) -> Dict[str, Any]:
    lines = _wrap_words_to_lines(words, font, max_width, slot_widths=slot_widths, word_fonts=word_fonts)
    space_width = _measure_text_width(font, " ")
    measured_fonts = [font, line_height_font or font, *(word_fonts or [])]
    line_height = max(_measure_line_height(item) for item in measured_fonts)
    line_ascent = max(_font_ascent(item) for item in measured_fonts)
    render_scale = max(0.01, float(canvas_width) / float(DESIGN_GEOMETRY["width"]))
    line_gap = max(
        int(round(DESIGN_GEOMETRY["caption_line_gap_min"] * render_scale)),
        int(round(line_height * DESIGN_GEOMETRY["caption_line_gap"])),
    )
    total_height = (line_height * len(lines)) + (line_gap * max(0, len(lines) - 1))
    if normalize_caption_anchor(caption_anchor) == "center":
        safe_margin = max(total_height / 2.0, min(canvas_height - total_height / 2.0, float(subtitle_margin)))
    else:
        safe_margin = max(0.0, min(canvas_height - total_height, float(subtitle_margin)))
    block_top = int(round(caption_block_top(safe_margin, caption_anchor, total_height, canvas_height)))

    positioned_lines: List[Dict[str, Any]] = []
    flat_words: List[Dict[str, Any]] = []
    word_index = 0
    for line_number, line_words in enumerate(lines):
        line_width = sum(int(item.get("slot_width") or item["width"]) for item in line_words)
        if len(line_words) > 1:
            line_width += space_width * (len(line_words) - 1)
        line_x = int(round((canvas_width - line_width) / 2))
        line_y = block_top + (line_number * (line_height + line_gap))
        slot_x = line_x
        positioned_words: List[Dict[str, Any]] = []
        for pos, item in enumerate(line_words):
            slot_width = int(item.get("slot_width") or item["width"])
            word_x = int(round(slot_x + max(0, (slot_width - item["width"]) / 2.0)))
            word_font = item.get("font") or font
            word_y = line_y + max(0, line_ascent - _font_ascent(word_font))
            entry = {
                "word": item["word"],
                "width": item["width"],
                "slot_width": slot_width,
                "slot_x": slot_x,
                "x": word_x,
                "y": word_y,
                "line_index": line_number,
                "line_width": line_width,
                "global_index": word_index,
            }
            positioned_words.append(entry)
            flat_words.append(entry)
            word_index += 1
            slot_x += slot_width
            if pos < len(line_words) - 1:
                slot_x += space_width
        positioned_lines.append(
            {
                "x": line_x,
                "y": line_y,
                "width": line_width,
                "words": positioned_words,
            }
        )

    return {
        "lines": positioned_lines,
        "words": flat_words,
        "line_height": line_height,
        "line_gap": line_gap,
        "total_height": total_height,
    }


def _draw_outlined_text(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    *,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int, int],
    stroke_fill: tuple[int, int, int, int],
    stroke_width: int,
) -> None:
    draw.text(
        (x, y),
        text,
        font=font,
        fill=fill,
        stroke_fill=stroke_fill,
        stroke_width=stroke_width,
        anchor="la",
    )


def _build_vertical_gradient_strip(
    height: int,
    top_color: str,
    mid_color: str,
    bottom_color: str,
) -> Image.Image:
    safe_height = max(1, int(height))
    top_rgba = _hex_to_rgba(top_color)
    mid_rgba = _hex_to_rgba(mid_color)
    bottom_rgba = _hex_to_rgba(bottom_color)
    gradient = Image.new("RGBA", (1, safe_height), (0, 0, 0, 0))
    pixels = gradient.load()
    mid_position = DESIGN_GEOMETRY["gradient_mid"]
    for y in range(safe_height):
        ratio = 0.0 if safe_height <= 1 else float(y) / float(safe_height - 1)
        if ratio <= mid_position:
            local_ratio = 0.0 if mid_position <= 0 else ratio / mid_position
            start = top_rgba
            end = mid_rgba
        else:
            denom = max(1e-6, 1.0 - mid_position)
            local_ratio = (ratio - mid_position) / denom
            start = mid_rgba
            end = bottom_rgba
        pixels[0, y] = tuple(
            int(round(start[channel] + ((end[channel] - start[channel]) * local_ratio)))
            for channel in range(4)
        )
    return gradient


def _build_gradient_word_layer(
    word: Dict[str, Any],
    *,
    line_y: int,
    line_height: int,
    font: ImageFont.FreeTypeFont,
    gradient_strip: Image.Image,
) -> Dict[str, Any] | None:
    font = _font_for_script(word.get("word"), font)
    probe_image = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    probe_draw = ImageDraw.Draw(probe_image)
    bbox = probe_draw.textbbox(
        (int(word["x"]), int(word["y"])),
        str(word["word"]),
        font=font,
        anchor="la",
        stroke_width=0,
    )
    left = int(bbox[0])
    top = int(bbox[1])
    right = int(bbox[2])
    bottom = int(bbox[3])
    width = max(1, right - left)
    height = max(1, bottom - top)
    text_mask = Image.new("L", (width, height), 0)
    mask_draw = ImageDraw.Draw(text_mask)
    mask_draw.text(
        (
            int(word["x"]) - left,
            int(word["y"]) - top,
        ),
        str(word["word"]),
        font=font,
        fill=255,
        anchor="la",
    )
    relative_top = max(0, int(top - int(line_y)))
    relative_bottom = max(relative_top + 1, min(int(line_height), int(bottom - int(line_y))))
    gradient_region = gradient_strip.crop((0, relative_top, 1, relative_bottom)).resize((width, height))
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    layer.paste(gradient_region, (0, 0), text_mask)
    return {
        "image": layer,
        "x": left,
        "y": top,
        "bbox": (left, top, right, bottom),
    }


def _caption_frame_layout(
    words, *, active_index, font, active_font=None, caption_language="",
    subtitle_margin, font_size, outline_width, force_uppercase=False,
    precomputed_layout=None, canvas_width=_PILLOW_CAPTION_WIDTH,
    canvas_height=_PILLOW_CAPTION_HEIGHT, caption_anchor="bottom",
    draw_pill=True,
    stable_highlight_geometry=False,
):
    """Font-measured geometry shared by the renderer and live DOM preview."""
    render_scale = max(0.01, float(canvas_width) / float(DESIGN_GEOMETRY["width"]))
    active_font = active_font or font
    display_words = _caption_display_words(words, force_uppercase=force_uppercase, language=caption_language)
    word_fonts = [
        _font_for_script(
            word,
            active_font if stable_highlight_geometry or index == active_index else font,
        )
        for index, word in enumerate(display_words)
    ]
    base_pad_x = max(int(round(DESIGN_GEOMETRY["pill_padding_min_x"] * render_scale)), int(round(float(font_size) * DESIGN_GEOMETRY["pill_padding_x"])))
    pad_y = max(int(round(DESIGN_GEOMETRY["pill_padding_min_y"] * render_scale)), int(round(float(font_size) * DESIGN_GEOMETRY["pill_padding_y"])))
    if precomputed_layout is None:
        probe_image = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
        probe_draw = ImageDraw.Draw(probe_image)
        word_metrics: List[Dict[str, int]] = []
        for index, word in enumerate(display_words):
            word_font = word_fonts[index]
            bbox = probe_draw.textbbox(
                (0, 0),
                str(word),
                font=word_font,
                anchor="la",
                stroke_width=outline_width,
            )
            text_w = max(1, int(bbox[2] - bbox[0]))
            text_h = max(1, int(bbox[3] - bbox[1]))
            pill_h = text_h + (pad_y * 2)
            desired_pill_w = max(text_w + (base_pad_x * 2), int(round(pill_h * DESIGN_GEOMETRY["pill_min_aspect"])))
            word_metrics.append(
                {
                    "text_w": text_w,
                    "text_h": text_h,
                    "pill_h": pill_h,
                    "desired_pill_w": desired_pill_w,
                }
            )

        slot_widths = [metric["text_w"] for metric in word_metrics]
        if draw_pill:
            pill_indexes = range(len(slot_widths)) if stable_highlight_geometry else (active_index,)
            for pill_index in pill_indexes:
                slot_widths[pill_index] = max(
                    slot_widths[pill_index],
                    word_metrics[pill_index]["desired_pill_w"],
                )
        layout = _layout_wrapped_caption(
            display_words,
            font=font,
            subtitle_margin=subtitle_margin,
            max_width=max(
                int(round(80 * render_scale)),
                int(canvas_width) - int(round(_ASS_MARGIN_L * render_scale)) - int(round(_ASS_MARGIN_R * render_scale)),
            ),
            canvas_width=int(canvas_width),
            canvas_height=int(canvas_height),
            slot_widths=slot_widths,
            word_fonts=word_fonts,
            line_height_font=active_font,
            caption_anchor=caption_anchor,
        )
    else:
        layout = precomputed_layout

    # The editor positions the caption's padded visual box. Pillow's ``la``
    # anchor, however, positions the font's line origin. Keep those two
    # coordinate systems explicit so the saved position has the same meaning
    # in the preview and in the rendered frame.
    visual_pad_y = max(
        int(round(DESIGN_GEOMETRY["caption_padding_min_y"] * render_scale)),
        int(round(float(font_size) * DESIGN_GEOMETRY["caption_padding_y"])),
    )
    visual_height = int(layout.get("total_height") or 0) + (visual_pad_y * 2)
    placement_signature = (
        int(subtitle_margin),
        normalize_caption_anchor(caption_anchor),
        int(canvas_height),
        visual_pad_y,
        visual_height,
    )
    if layout.get("_visual_placement_signature") != placement_signature and layout.get("lines"):
        current_visual_top = int(layout["lines"][0]["y"]) - visual_pad_y
        target_visual_top = int(round(caption_block_top(
            subtitle_margin,
            caption_anchor,
            visual_height,
            canvas_height,
        )))
        delta_y = target_visual_top - current_visual_top
        if delta_y:
            for line in layout["lines"]:
                line["y"] = int(line["y"]) + delta_y
            # The flat list and per-line lists share the same word dictionaries.
            for word in layout["words"]:
                word["y"] = int(word["y"]) + delta_y
        layout["visual_top"] = target_visual_top
        layout["visual_height"] = visual_height
        layout["visual_padding_y"] = visual_pad_y
        layout["_visual_placement_signature"] = placement_signature
    return layout


def _render_word_highlight_caption_frame(
    words: List[str],
    *,
    active_index: int,
    font: ImageFont.FreeTypeFont,
    active_font: Optional[ImageFont.FreeTypeFont] = None,
    caption_language: str = "",
    subtitle_margin: int,
    caption_anchor: str,
    font_size: int,
    inactive_color: str,
    active_color: str,
    outline_color: str,
    outline_width: int,
    inactive_alpha: int = 255,
    active_outline: bool = False,
    pill_color: str,
    caption_bg_color: Optional[str] = None,
    caption_bg_alpha: Optional[int] = None,
    draw_pill: bool = True,
    force_uppercase: bool = False,
    precomputed_layout: Optional[Dict[str, Any]] = None,
    stable_highlight_geometry: bool = False,
    shadow_region: Optional[Dict[str, Any]] = None,
    fill_mode: str = "flat",
    gradient_layers: Optional[Dict[int, Dict[str, Dict[str, Any] | None]]] = None,
    canvas_width: int = _PILLOW_CAPTION_WIDTH,
    canvas_height: int = _PILLOW_CAPTION_HEIGHT,
    out_path: Path,
) -> Dict[str, Any]:
    render_scale = max(0.01, float(canvas_width) / float(DESIGN_GEOMETRY["width"]))
    active_font = active_font or font
    layout = _caption_frame_layout(
        words, active_index=active_index, font=font, active_font=active_font,
        caption_language=caption_language, subtitle_margin=subtitle_margin,
        font_size=font_size, outline_width=outline_width,
        force_uppercase=force_uppercase, precomputed_layout=precomputed_layout,
        canvas_width=canvas_width, canvas_height=canvas_height,
        caption_anchor=caption_anchor,
        draw_pill=draw_pill,
        stable_highlight_geometry=stable_highlight_geometry,
    )
    pad_y = max(int(round(DESIGN_GEOMETRY["pill_padding_min_y"] * render_scale)), int(round(float(font_size) * DESIGN_GEOMETRY["pill_padding_y"])))
    image = Image.new("RGBA", (int(canvas_width), int(canvas_height)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    if shadow_region:
        image.alpha_composite(
            shadow_region["image"],
            (int(shadow_region["x"]), int(shadow_region["y"])),
        )

    caption_bg_alpha_byte = _alpha_percent_to_byte(caption_bg_alpha, 0)
    if caption_bg_alpha_byte > 0 and layout.get("lines"):
        line_boxes: List[Tuple[int, int, int, int]] = []
        for line in layout["lines"]:
            words_in_line = list(line.get("words") or [])
            if not words_in_line:
                continue
            line_left = min(int(word.get("x", 0)) for word in words_in_line)
            line_right = max(int(word.get("x", 0)) + int(word.get("slot_width") or word.get("width") or 0) for word in words_in_line)
            line_y = int(line.get("y", 0))
            line_height = int(line.get("height") or layout.get("line_height") or font_size)
            line_boxes.append((line_left, line_y, line_right, line_y + line_height))
        if line_boxes:
            bg_pad_x = max(int(round(DESIGN_GEOMETRY["caption_padding_min_x"] * render_scale)), int(round(float(font_size) * DESIGN_GEOMETRY["caption_padding_x"])))
            bg_pad_y = max(int(round(DESIGN_GEOMETRY["caption_padding_min_y"] * render_scale)), int(round(float(font_size) * DESIGN_GEOMETRY["caption_padding_y"])))
            bg_left = max(0, min(box[0] for box in line_boxes) - bg_pad_x)
            bg_top = max(0, min(box[1] for box in line_boxes) - bg_pad_y)
            bg_right = min(int(canvas_width), max(box[2] for box in line_boxes) + bg_pad_x)
            bg_bottom = min(int(canvas_height), max(box[3] for box in line_boxes) + bg_pad_y)
            radius = max(int(round(DESIGN_GEOMETRY["box_radius_min"] * render_scale)), int(round(float(font_size) * DESIGN_GEOMETRY["box_radius"])))
            draw.rounded_rectangle(
                [bg_left, bg_top, bg_right, bg_bottom],
                radius=radius,
                fill=_hex_to_rgba(caption_bg_color or DEFAULT_SUBTITLE_BG_COLOR, caption_bg_alpha_byte),
            )

    active_word = layout["words"][active_index]
    active_draw_font = _font_for_script(active_word["word"], active_font)
    active_bbox = draw.textbbox(
        (int(active_word["x"]), int(active_word["y"])),
        str(active_word["word"]),
        font=active_draw_font,
        anchor="la",
        stroke_width=outline_width,
    )
    active_text_w = max(1, int(active_bbox[2] - active_bbox[0]))
    active_text_h = max(1, int(active_bbox[3] - active_bbox[1]))
    pill_h = active_text_h + (pad_y * 2)
    left_gap = None
    right_gap = None
    pill_w = 0
    pill_left = 0
    pill_top = 0
    pad_left = 0
    pad_right = 0
    if draw_pill:
        radius = pill_h // 2
        min_pill_w = int(round(pill_h * DESIGN_GEOMETRY["pill_min_aspect"]))
        slot_width = max(int(active_word.get("slot_width") or active_text_w), min_pill_w)

        line_words = layout["lines"][int(active_word["line_index"])]["words"]
        line_index = next(
            (
                idx
                for idx, candidate in enumerate(line_words)
                if int(candidate["global_index"]) == int(active_word["global_index"])
            ),
            0,
        )

        if line_index > 0:
            prev_word = line_words[line_index - 1]
            prev_bbox = draw.textbbox(
                (int(prev_word["x"]), int(prev_word["y"])),
                str(prev_word["word"]),
                font=_font_for_script(prev_word["word"], font),
                anchor="la",
                stroke_width=outline_width,
            )
            left_gap = max(0, int(active_bbox[0] - prev_bbox[2]))
        if line_index + 1 < len(line_words):
            next_word = line_words[line_index + 1]
            next_bbox = draw.textbbox(
                (int(next_word["x"]), int(next_word["y"])),
                str(next_word["word"]),
                font=_font_for_script(next_word["word"], font),
                anchor="la",
                stroke_width=outline_width,
            )
            right_gap = max(0, int(next_bbox[0] - active_bbox[2]))

        pill_w = slot_width
        pill_left = int(round((int(active_word.get("slot_x") or active_bbox[0]) + (slot_width / 2.0)) - (pill_w / 2.0)))
        pill_top = int(active_bbox[1] - pad_y)
        pad_left = int(active_bbox[0] - pill_left)
        pad_right = int((pill_left + pill_w) - active_bbox[2])
        draw.rounded_rectangle(
            [pill_left, pill_top, pill_left + pill_w, pill_top + pill_h],
            radius=radius,
            fill=_hex_to_rgba(pill_color),
        )

    inactive_rgba = _hex_to_rgba(inactive_color, inactive_alpha)
    active_rgba = _hex_to_rgba(active_color)
    outline_rgba = _hex_to_rgba(outline_color)

    if str(fill_mode or "flat").strip().lower() == "gradient" and gradient_layers:
        for word in layout["words"]:
            is_active_word = int(word["global_index"]) == int(active_index)
            layer_entry = (gradient_layers.get(int(word["global_index"])) or {}).get(
                "active" if is_active_word else "inactive"
            )
            if layer_entry:
                if outline_width and int(outline_width) > 0:
                    _draw_outlined_text(
                        draw,
                        int(word["x"]),
                        int(word["y"]),
                        str(word["word"]),
                        font=_font_for_script(word["word"], active_font if is_active_word else font),
                        fill=(0, 0, 0, 0),
                        stroke_fill=outline_rgba,
                        stroke_width=int(outline_width),
                    )
                image.alpha_composite(
                    layer_entry["image"],
                    (int(layer_entry["x"]), int(layer_entry["y"])),
                )
                continue
            fill = active_rgba if is_active_word else inactive_rgba
            _draw_outlined_text(
                draw,
                int(word["x"]),
                int(word["y"]),
                str(word["word"]),
                font=_font_for_script(word["word"], active_font if is_active_word else font),
                fill=fill,
                stroke_fill=outline_rgba,
                stroke_width=outline_width if is_active_word and active_outline else (0 if is_active_word else outline_width),
            )
    else:
        for word in layout["words"]:
            is_active_word = int(word["global_index"]) == int(active_index)
            fill = active_rgba if is_active_word else inactive_rgba
            _draw_outlined_text(
                draw,
                int(word["x"]),
                int(word["y"]),
                str(word["word"]),
                font=_font_for_script(word["word"], active_font if is_active_word else font),
                fill=fill,
                stroke_fill=outline_rgba,
                stroke_width=outline_width if is_active_word and active_outline else (0 if is_active_word else outline_width),
            )

    # Placement metadata describes the chunk's widest highlighted styling,
    # not the currently highlighted word. Every highlight state therefore
    # shares one line break and one split-layout geometry.
    glyph_boxes_by_line: Dict[int, List[Tuple[int, int, int, int]]] = {}
    for word in layout["words"]:
        word_font = _font_for_script(
            word["word"], active_font if stable_highlight_geometry else font,
        )
        rendered_outline = outline_width
        glyph_bbox = draw.textbbox(
            (int(word["x"]), int(word["y"])),
            str(word["word"]),
            font=word_font,
            anchor="la",
            stroke_width=rendered_outline,
        )
        glyph_boxes_by_line.setdefault(int(word.get("line_index") or 0), []).append(
            tuple(int(value) for value in glyph_bbox)
        )
    line_glyph_boxes = []
    for line_index in range(len(layout.get("lines") or [])):
        boxes = glyph_boxes_by_line.get(line_index) or []
        if not boxes:
            continue
        line_glyph_boxes.append([
            min(box[0] for box in boxes),
            min(box[1] for box in boxes),
            max(box[2] for box in boxes),
            max(box[3] for box in boxes),
        ])

    content_bbox = image.getbbox()
    if content_bbox:
        block_bbox = [int(content_bbox[0]), int(content_bbox[1]), int(content_bbox[2]), int(content_bbox[3])]
    else:
        block_bbox = [0, 0, 0, 0]
    image.save(out_path)
    return {
        "layout": layout,
        "block_bbox": block_bbox,
        "block_center_y": (block_bbox[1] + block_bbox[3]) / 2.0 if block_bbox[3] > block_bbox[1] else None,
        "block_height": max(0, block_bbox[3] - block_bbox[1]),
        "line_glyph_boxes": line_glyph_boxes,
        "active_word": active_word,
        "active_text_bbox": [int(active_bbox[0]), int(active_bbox[1]), int(active_bbox[2]), int(active_bbox[3])],
        "active_text_w": active_text_w,
        "active_text_h": active_text_h,
        "pad_left": pad_left,
        "pad_right": pad_right,
        "pad_y": pad_y,
        "left_gap": left_gap,
        "right_gap": right_gap,
        "pill_left": pill_left,
        "pill_top": pill_top,
        "pill_w": pill_w,
        "pill_h": pill_h,
        "delta_px": round(abs((active_word["x"] + (active_word["width"] / 2.0)) - (pill_left + (pill_w / 2.0))), 2),
    }


def _ffconcat_quote(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace("'", r"'\''")


def _build_word_highlight_overlay_video(
    *,
    temp_dir: Path,
    overlay_specs: List[Dict[str, Any]],
    clip_duration: float,
    canvas_width: int = _PILLOW_CAPTION_WIDTH,
    canvas_height: int = _PILLOW_CAPTION_HEIGHT,
    output_fps: float = _WORD_HIGHLIGHT_OVERLAY_FPS,
) -> tuple[Path, tuple[int, int]]:
    if not overlay_specs:
        raise ValueError("overlay_specs required")

    bounds = None
    for spec in overlay_specs:
        with Image.open(spec["path"]) as frame:
            frame_bounds = frame.getchannel("A").getbbox()
        if frame_bounds:
            bounds = frame_bounds if bounds is None else (
                min(bounds[0], frame_bounds[0]),
                min(bounds[1], frame_bounds[1]),
                max(bounds[2], frame_bounds[2]),
                max(bounds[3], frame_bounds[3]),
            )
    if bounds:
        left = max(0, ((bounds[0] - 2) // 2) * 2)
        top = max(0, ((bounds[1] - 2) // 2) * 2)
        right = min(int(canvas_width), ((bounds[2] + 3) // 2) * 2)
        bottom = min(int(canvas_height), ((bounds[3] + 3) // 2) * 2)
    else:
        left, top, right, bottom = 0, 0, 2, 2
    band = (left, top, right, bottom)
    prepared_specs: List[Dict[str, Any]] = []
    for index, spec in enumerate(overlay_specs):
        frame_path = Path(spec["path"])
        with Image.open(frame_path) as frame:
            cropped = frame.crop(band)
        # Preserve the full-canvas source frames. Auto-layout may need to bake
        # split/fill/fit positions into them before building the final compact
        # overlay video.
        cropped_path = temp_dir / f"caption_crop_{index:04d}.png"
        cropped.save(cropped_path)
        prepared_specs.append({**spec, "path": cropped_path})

    blank_frame = temp_dir / "caption_blank.png"
    Image.new("RGBA", (right - left, bottom - top), (0, 0, 0, 0)).save(blank_frame)

    timeline: List[Tuple[Path, float]] = []
    cursor = 0.0
    clip_duration = max(float(clip_duration or 0.0), 0.01)
    for spec in prepared_specs:
        start = max(0.0, min(float(spec["start"]), clip_duration))
        end = max(start + 0.01, min(float(spec["end"]), clip_duration))
        if start > cursor:
            timeline.append((blank_frame, start - cursor))
        timeline.append((Path(spec["path"]), end - start))
        cursor = end
    if cursor < clip_duration:
        timeline.append((blank_frame, clip_duration - cursor))
    if not timeline:
        timeline.append((blank_frame, clip_duration))

    concat_file = temp_dir / "overlay.ffconcat"
    concat_lines = ["ffconcat version 1.0"]
    for frame_path, duration in timeline:
        concat_lines.append(f"file '{_ffconcat_quote(frame_path)}'")
        concat_lines.append(f"duration {max(float(duration), 0.01):.6f}")
    concat_lines.append(f"file '{_ffconcat_quote(timeline[-1][0])}'")
    concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    overlay_path = temp_dir / "word_highlight_overlay.mov"
    ffmpeg = _resolve_ffmpeg()
    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_file),
        "-vf",
        f"fps={max(1.0, float(output_fps or _WORD_HIGHLIGHT_OVERLAY_FPS)):.6f},format=rgba",
        "-an",
        "-c:v",
        "qtrle",
        "-pix_fmt",
        "argb",
        str(overlay_path),
    ]
    run_media_subprocess(
        cmd,
        operation="build_word_highlight_overlay_video",
        context=f"frames={len(overlay_specs)} duration={clip_duration:.3f}",
        output_paths=[overlay_path],
        check=True,
        timeout=FFMPEG_RENDER_TIMEOUT,
        capture_output=True,
        text=True,
    )
    if not overlay_path.exists() or overlay_path.stat().st_size <= 0:
        raise RuntimeError("word_highlight overlay video missing or empty")
    return overlay_path, (left, top)


def _normalize_word_highlight_overlay_specs(
    overlay_specs: List[Dict[str, Any]],
    *,
    clip_duration: float,
    bridge_chunk_gap_seconds: float = 1.5,
    long_chunk_gap_hold_seconds: float = 0.2,
) -> List[Dict[str, Any]]:
    """Build the continuous, chunk-aware caption timeline used by the renderer.

    A chunk stays painted from its first word through its last word, including
    any pauses between those words.  At a chunk boundary, short silences keep
    the previous chunk visible; long silences get only a brief readability
    hold before the transparent frame resumes.  The final chunk is held to the
    end of the output clip.
    """
    duration = max(0.0, float(clip_duration or 0.0))
    ordered: List[Dict[str, Any]] = []
    for raw in overlay_specs:
        try:
            start = max(0.0, min(duration, float(raw["start"])))
            end = max(start, min(duration, float(raw["end"])))
        except (KeyError, TypeError, ValueError):
            continue
        if start >= duration or end <= start:
            continue
        ordered.append({**raw, "start": start, "end": end})
    ordered.sort(key=lambda item: (float(item["start"]), float(item["end"])))

    normalized: List[Dict[str, Any]] = []
    for current in ordered:
        start = float(current["start"])
        while normalized and float(normalized[-1]["end"]) > start:
            normalized[-1]["end"] = start
            if float(normalized[-1]["end"]) > float(normalized[-1]["start"]):
                break
            normalized.pop()
        if normalized:
            previous = normalized[-1]
            previous_chunk = previous.get("chunk_index")
            current_chunk = current.get("chunk_index")
            same_chunk = previous_chunk is not None and previous_chunk == current_chunk
            gap = start - float(previous["end"])
            if gap > 0.0:
                if same_chunk or gap <= float(bridge_chunk_gap_seconds):
                    previous["end"] = start
                else:
                    previous["end"] = min(
                        start,
                        float(previous["end"]) + float(long_chunk_gap_hold_seconds),
                    )
        normalized.append(current)

    if normalized:
        # The final raster frame otherwise survives the concat/fps conversion
        # after its positioning event expires, producing a one-frame jump.
        normalized[-1]["end"] = duration
    return normalized


def _build_word_highlight_caption_overlay(
    segments: List[Dict[str, Any]],
    clip_start: float,
    clip_end: float,
    *,
    subtitle_font_size: int,
    subtitle_margin: int,
    caption_anchor: str = "bottom",
    subtitle_preset: Optional[str],
    subtitle_font_key: Optional[str] = None,
    subtitle_text_color: Optional[str] = None,
    subtitle_highlight_color: Optional[str] = None,
    subtitle_effect: Optional[str] = None,
    subtitle_text_alpha: Optional[int] = None,
    subtitle_bg_color: Optional[str] = None,
    subtitle_bg_alpha: Optional[int] = None,
    caption_language: str = "",
    force_uppercase: Optional[bool] = None,
    target_width: int = _PILLOW_CAPTION_WIDTH,
    target_height: int = _PILLOW_CAPTION_HEIGHT,
    defer_overlay_video: bool = False,
) -> Tuple[Path | None, List[Path], Dict[str, Any]]:
    preset = _resolve_subtitle_preset(subtitle_preset)
    preset_key = str(subtitle_preset or DEFAULT_SUBTITLE_PRESET).strip() or DEFAULT_SUBTITLE_PRESET
    font_path, font_error = _pillow_subtitle_font_path(subtitle_font_key, preset_key)
    if not font_path:
        return None, [], dict(font_error or {"reason": "missing_font_file"})

    safe_target_width = max(2, int(target_width or _PILLOW_CAPTION_WIDTH))
    safe_target_height = max(2, int(target_height or _PILLOW_CAPTION_HEIGHT))
    render_scale = float(safe_target_width) / float(DESIGN_GEOMETRY["width"])
    temp_dir = Path(tempfile.mkdtemp(prefix="word_highlight_overlay_"))
    cleanup_paths: List[Path] = [temp_dir]
    subtitle_font_size = max(1, int(round(subtitle_font_size * DESIGN_GEOMETRY["font_scale"])))
    font = ImageFont.truetype(str(font_path), int(subtitle_font_size))
    try:
        active_font_size_delta = int(round(float(preset.get("active_font_size_delta", 0) or 0) * render_scale))
    except Exception:
        active_font_size_delta = 0
    active_font = (
        ImageFont.truetype(str(font_path), max(1, int(subtitle_font_size) + active_font_size_delta))
        if active_font_size_delta
        else font
    )
    active_outline = bool(preset.get("active_outline", False))
    force_uppercase = bool(preset.get("force_uppercase", False)) if force_uppercase is None else bool(force_uppercase)
    inactive_color = str(subtitle_text_color or preset.get("inactive_color") or "#FFFFFF").strip() or "#FFFFFF"
    inactive_alpha = _alpha_percent_to_byte(subtitle_text_alpha, DEFAULT_SUBTITLE_TEXT_ALPHA)
    active_color = str(subtitle_highlight_color or preset.get("active_color") or "#111827").strip() or "#111827"
    outline_color = str(preset.get("outline_color") or "#000000").strip() or "#000000"
    pill_color = str(preset.get("active_box_color") or "#FFD84D").strip() or "#FFD84D"
    draw_pill = bool(preset.get("draw_pill", True))
    effect_values = caption_effect_values(subtitle_effect, preset)
    shadow_color = str(effect_values.get("shadow_color") or "").strip()
    try:
        outline_width = max(0, int(effect_values.get("outline_width", 0) or 0))
    except Exception:
        outline_width = 3
    try:
        shadow_opacity = max(0.0, min(1.0, float(effect_values.get("shadow_opacity", 0.0) or 0.0)))
    except Exception:
        shadow_opacity = 0.0
    try:
        shadow_offset_x = int(effect_values.get("shadow_offset_x", 0) or 0)
    except Exception:
        shadow_offset_x = 0
    try:
        shadow_offset_y = int(effect_values.get("shadow_offset_y", 0) or 0)
    except Exception:
        shadow_offset_y = 0
    try:
        shadow_blur_radius = max(0, int(effect_values.get("shadow_blur_radius", 0) or 0))
    except Exception:
        shadow_blur_radius = 0

    overlay_specs: List[Dict[str, Any]] = []
    clip_duration = max(float(clip_end) - float(clip_start), 0.01)
    layout_cache: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    shadow_cache: Dict[Tuple[str, ...], Dict[str, Any] | None] = {}
    gradient_strip_cache: Dict[Tuple[int, str, str, str, str], Image.Image] = {}
    gradient_word_cache: Dict[Tuple[Tuple[str, ...], int, str], Dict[str, Any] | None] = {}
    gradient_ramp_build_count = 0
    gradient_word_build_count = 0
    fill_mode = str(preset.get("fill_mode") or "flat").strip().lower() or "flat"
    active_fill_mode = str(preset.get("active_fill_mode") or fill_mode).strip().lower() or fill_mode
    inactive_fill_mode = str(preset.get("inactive_fill_mode") or fill_mode).strip().lower() or fill_mode
    uses_gradient_layers = active_fill_mode == "gradient" or inactive_fill_mode == "gradient"
    active_gradient_top = str(preset.get("active_gradient_top") or active_color).strip() or active_color
    active_gradient_mid = str(preset.get("active_gradient_mid") or active_color).strip() or active_color
    active_gradient_bottom = str(preset.get("active_gradient_bottom") or active_color).strip() or active_color
    inactive_gradient_top = str(preset.get("inactive_gradient_top") or inactive_color).strip() or inactive_color
    inactive_gradient_mid = str(preset.get("inactive_gradient_mid") or inactive_color).strip() or inactive_color
    inactive_gradient_bottom = str(preset.get("inactive_gradient_bottom") or inactive_color).strip() or inactive_color
    outline_width = max(0, int(round(float(outline_width) * render_scale)))
    shadow_offset_x = int(round(float(shadow_offset_x) * render_scale))
    shadow_offset_y = int(round(float(shadow_offset_y) * render_scale))
    shadow_blur_radius = max(0, int(round(float(shadow_blur_radius) * render_scale)))
    render_margin_l = max(0, int(round(float(_ASS_MARGIN_L) * render_scale)))
    render_margin_r = max(0, int(round(float(_ASS_MARGIN_R) * render_scale)))
    safe_caption_width = max(80, safe_target_width - render_margin_l - render_margin_r)
    caption_chunk_index = 0

    caption_previous_end: Optional[float] = None
    for seg in segments:
        try:
            s = float(seg.get("start", 0.0) or 0.0)
        except Exception:
            continue
        try:
            e_val = seg.get("end")
            e = float(e_val) if e_val is not None else None
        except Exception:
            e = None
        if e is None:
            try:
                d = float(seg.get("duration") or 0.0)
            except Exception:
                d = 0.0
            e = s + max(d, 0.0)
        if e <= clip_start or s >= clip_end:
            continue

        overlap_start = max(s, clip_start)
        overlap_end = min(e, clip_end)
        overlap_duration = max(overlap_end - overlap_start, 0.0)
        if overlap_duration <= 0.0:
            continue

        words_raw = _display_timed_words(seg, merge_joined=True)
        karaoke_words: List[Dict[str, Any]] = []
        if isinstance(words_raw, list):
            for word in words_raw:
                if not isinstance(word, dict):
                    continue
                word_text = str(word.get("word") or "").strip()
                if not word_text:
                    continue
                try:
                    word_start = float(word.get("start"))
                    word_end = float(word.get("end"))
                except Exception:
                    continue
                if caption_previous_end is not None and word_start < caption_previous_end:
                    word_start = caption_previous_end
                word_end = max(word_start + 0.01, word_end)
                caption_previous_end = word_end
                if word_end <= clip_start or word_start >= clip_end:
                    continue
                karaoke_words.append(
                    {
                        "word": word_text,
                        "start": max(word_start, clip_start),
                        "end": min(word_end, clip_end),
                    }
                )
        if not karaoke_words:
            display_text = (seg.get("tr_text") or seg.get("text") or seg.get("ar_text") or "").strip()
            if display_text:
                if s < clip_start or e > clip_end:
                    display_text = _trim_text_to_segment_overlap(
                        display_text,
                        segment_start=s,
                        segment_end=e,
                        overlap_start=overlap_start,
                        overlap_end=overlap_end,
                    )
                tokens = [token for token in re.findall(r"\S+", display_text) if token]
                if tokens:
                    step = overlap_duration / len(tokens)
                    cursor = overlap_start
                    for index, token in enumerate(tokens):
                        word_start = cursor
                        word_end = overlap_end if index == len(tokens) - 1 else min(overlap_end, cursor + step)
                        karaoke_words.append(
                            {
                                "word": token,
                                "start": word_start,
                                "end": max(word_start + 0.01, word_end),
                            }
                        )
                        cursor = word_end
        if not karaoke_words:
            continue

        chunk_start = 0
        while chunk_start < len(karaoke_words):
            chunk_words = karaoke_words[chunk_start:chunk_start + KARAOKE_MAX_WORDS]
            chunk_start += KARAOKE_MAX_WORDS
            word_tokens = [str(item["word"]).strip() for item in chunk_words if str(item.get("word") or "").strip()]
            if not word_tokens:
                continue
            current_chunk_index = caption_chunk_index
            caption_chunk_index += 1
            chunk_key = tuple(word_tokens)
            precomputed_layout = None
            display_word_tokens = _caption_display_words(
                word_tokens,
                force_uppercase=force_uppercase,
                language=caption_language,
            )
            precomputed_layout = layout_cache.get(chunk_key)
            if precomputed_layout is None:
                precomputed_layout = _caption_frame_layout(
                    word_tokens,
                    active_index=0,
                    font=font,
                    active_font=active_font,
                    caption_language=caption_language,
                    subtitle_margin=subtitle_margin,
                    font_size=subtitle_font_size,
                    outline_width=outline_width,
                    force_uppercase=force_uppercase,
                    canvas_width=safe_target_width,
                    canvas_height=safe_target_height,
                    caption_anchor=caption_anchor,
                    draw_pill=draw_pill,
                    stable_highlight_geometry=True,
                )
                layout_cache[chunk_key] = precomputed_layout
            gradient_layers = None
            if uses_gradient_layers:
                layout_for_gradient = precomputed_layout or _layout_wrapped_caption(
                    display_word_tokens,
                    font=font,
                    subtitle_margin=subtitle_margin,
                    max_width=safe_caption_width,
                    canvas_width=safe_target_width,
                    canvas_height=safe_target_height,
                    caption_anchor=caption_anchor,
                )
                precomputed_layout = precomputed_layout or layout_for_gradient
                active_strip = None
                inactive_strip = None
                if active_fill_mode == "gradient":
                    active_ramp_key = (
                        int(layout_for_gradient["line_height"]),
                        "active",
                        active_gradient_top,
                        active_gradient_mid,
                        active_gradient_bottom,
                    )
                    active_strip = gradient_strip_cache.get(active_ramp_key)
                    if active_strip is None:
                        active_strip = _build_vertical_gradient_strip(
                            int(layout_for_gradient["line_height"]),
                            active_gradient_top,
                            active_gradient_mid,
                            active_gradient_bottom,
                        )
                        gradient_strip_cache[active_ramp_key] = active_strip
                        gradient_ramp_build_count += 1
                if inactive_fill_mode == "gradient":
                    inactive_ramp_key = (
                        int(layout_for_gradient["line_height"]),
                        "inactive",
                        inactive_gradient_top,
                        inactive_gradient_mid,
                        inactive_gradient_bottom,
                    )
                    inactive_strip = gradient_strip_cache.get(inactive_ramp_key)
                    if inactive_strip is None:
                        inactive_strip = _build_vertical_gradient_strip(
                            int(layout_for_gradient["line_height"]),
                            inactive_gradient_top,
                            inactive_gradient_mid,
                            inactive_gradient_bottom,
                        )
                        gradient_strip_cache[inactive_ramp_key] = inactive_strip
                        gradient_ramp_build_count += 1
                gradient_layers = {}
                for word in layout_for_gradient["words"]:
                    line_entry = layout_for_gradient["lines"][int(word["line_index"])]
                    active_layer = None
                    inactive_layer = None
                    if active_fill_mode == "gradient" and active_strip is not None:
                        active_layer_key = (chunk_key, int(word["global_index"]), "active")
                        active_layer = gradient_word_cache.get(active_layer_key)
                        if active_layer is None and active_layer_key not in gradient_word_cache:
                            active_layer = _build_gradient_word_layer(
                                word,
                                line_y=int(line_entry["y"]),
                                line_height=int(layout_for_gradient["line_height"]),
                                font=font,
                                gradient_strip=active_strip,
                            )
                            gradient_word_cache[active_layer_key] = active_layer
                            gradient_word_build_count += 1
                        else:
                            active_layer = gradient_word_cache.get(active_layer_key)
                    if inactive_fill_mode == "gradient" and inactive_strip is not None:
                        inactive_layer_key = (chunk_key, int(word["global_index"]), "inactive")
                        inactive_layer = gradient_word_cache.get(inactive_layer_key)
                        if inactive_layer is None and inactive_layer_key not in gradient_word_cache:
                            inactive_layer = _build_gradient_word_layer(
                                word,
                                line_y=int(line_entry["y"]),
                                line_height=int(layout_for_gradient["line_height"]),
                                font=font,
                                gradient_strip=inactive_strip,
                            )
                            gradient_word_cache[inactive_layer_key] = inactive_layer
                            gradient_word_build_count += 1
                        else:
                            inactive_layer = gradient_word_cache.get(inactive_layer_key)
                    gradient_layers[int(word["global_index"])] = {
                        "active": active_layer,
                        "inactive": inactive_layer,
                    }
            shadow_region = None
            if shadow_color and shadow_opacity > 0.0:
                shadow_region = shadow_cache.get(chunk_key)
                if chunk_key not in shadow_cache:
                    layout_for_shadow = precomputed_layout or _layout_wrapped_caption(
                        display_word_tokens,
                        font=font,
                        subtitle_margin=subtitle_margin,
                        max_width=safe_caption_width,
                        canvas_width=safe_target_width,
                        canvas_height=safe_target_height,
                        caption_anchor=caption_anchor,
                    )
                    shadow_region = _build_blurred_shadow_region(
                        layout_for_shadow,
                        font=font,
                        shadow_color=shadow_color,
                        shadow_opacity=shadow_opacity,
                        shadow_offset_x=shadow_offset_x,
                        shadow_offset_y=shadow_offset_y,
                        shadow_blur_radius=shadow_blur_radius,
                        canvas_width=safe_target_width,
                        canvas_height=safe_target_height,
                    )
                    shadow_cache[chunk_key] = shadow_region
                else:
                    shadow_region = shadow_cache[chunk_key]
            for index, item in enumerate(chunk_words):
                item_start = max(0.0, float(item["start"]) - clip_start)
                item_end = max(item_start + 0.01, float(item["end"]) - clip_start)
                frame_path = temp_dir / f"caption_{len(overlay_specs):04d}.png"
                metrics = _render_word_highlight_caption_frame(
                    word_tokens,
                    active_index=index,
                    font=font,
                    active_font=active_font,
                    caption_language=caption_language,
                    subtitle_margin=subtitle_margin,
                    caption_anchor=caption_anchor,
                    font_size=subtitle_font_size,
                    inactive_color=inactive_color,
                    active_color=active_color,
                    outline_color=outline_color,
                    outline_width=outline_width,
                    inactive_alpha=inactive_alpha,
                    active_outline=active_outline,
                    pill_color=pill_color,
                    caption_bg_color=subtitle_bg_color,
                    caption_bg_alpha=subtitle_bg_alpha,
                    draw_pill=draw_pill,
                    force_uppercase=force_uppercase,
                    precomputed_layout=precomputed_layout,
                    stable_highlight_geometry=True,
                    shadow_region=shadow_region,
                    fill_mode="gradient" if uses_gradient_layers else "flat",
                    gradient_layers=gradient_layers,
                    canvas_width=int(target_width),
                    canvas_height=int(target_height),
                    out_path=frame_path,
                )
                overlay_specs.append(
                    {
                        "path": frame_path,
                        "start": item_start,
                        "end": item_end,
                        "metrics": metrics,
                        "chunk_index": current_chunk_index,
                        "chunk_key": "\u241f".join(chunk_key),
                    }
                )

    overlay_specs = _normalize_word_highlight_overlay_specs(
        overlay_specs,
        clip_duration=clip_duration,
    )
    if not overlay_specs:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None, [], {"reason": "no_specs"}

    overlay_path: Path | None = None
    overlay_origin = (0, 0)
    if not defer_overlay_video:
        overlay_path, overlay_origin = _build_word_highlight_overlay_video(
            temp_dir=temp_dir,
            overlay_specs=overlay_specs,
            clip_duration=clip_duration,
            canvas_width=int(target_width),
            canvas_height=int(target_height),
        )
        cleanup_paths.append(overlay_path)
    return overlay_path, cleanup_paths, {
        # Keep the full-canvas frames available until the compositor knows the
        # active split/fill/fit geometry and can encode one final overlay video.
        "specs": overlay_specs,
        "frame_count": len(overlay_specs),
        "timeline_segments": len(overlay_specs),
        "gradient_fill_mode": "gradient" if uses_gradient_layers else fill_mode,
        "gradient_ramp_build_count": gradient_ramp_build_count,
        "gradient_word_build_count": gradient_word_build_count,
        "timing_events": [
            {
                "start": float(spec["start"]),
                "end": float(spec["end"]),
                "active_word": (((spec.get("metrics") or {}).get("active_word")) or {}).get("word"),
                "line_count": len((((spec.get("metrics") or {}).get("layout")) or {}).get("lines") or []),
                "metrics": spec.get("metrics") or {},
                "chunk_index": spec.get("chunk_index"),
                "chunk_key": spec.get("chunk_key"),
            }
            for spec in overlay_specs
        ],
        "temp_dir": str(temp_dir),
        "overlay_path": str(overlay_path) if overlay_path else None,
        "origin": overlay_origin,
        "overlay_video_deferred": bool(defer_overlay_video),
    }


def _build_srt_from_text(
    text: str,
    clip_start: float,
    clip_end: float,
    *,
    force_uppercase: bool = False,
    language: str = "",
) -> Path | None:
    """
    Build a temp SRT file using the provided text for the clip duration.
    """
    if not text:
        return None

    def fmt(ts: float) -> str:
        hrs = int(ts // 3600)
        ts -= hrs * 3600
        mins = int(ts // 60)
        ts -= mins * 60
        secs = int(ts)
        ms = int(round((ts - secs) * 1000))
        return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"

    duration = max((clip_end - clip_start), 0.1)
    lines = [
        "1",
        f"{fmt(0.0)} --> {fmt(duration)}",
        uppercase_text(text.strip(), language) if force_uppercase else text.strip(),
        "",
    ]
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".srt")
    tmp_path = Path(tmp.name)
    tmp.write("\n".join(lines).encode("utf-8"))
    tmp.close()
    return tmp_path


def build_transcript_for_range(segments: List[Dict[str, Any]], start: float, end: float, prefer_tr: bool = True) -> str:
    """
    Join segment texts that overlap [start, end]. Text preference:
    if prefer_tr: tr_text or text or ar_text; else: text (fallback ar_text).
    """
    if not segments:
        return ""
    try:
        start = float(start)
    except Exception:
        start = 0.0
    try:
        end = float(end)
    except Exception:
        end = start
    texts = []
    for seg in segments:
        try:
            seg_start = float(seg.get("start", 0.0) or 0.0)
        except Exception:
            continue
        seg_dur_val = seg.get("duration")
        seg_end_val = seg.get("end")
        try:
            seg_dur = float(seg_dur_val) if seg_dur_val is not None else None
        except Exception:
            seg_dur = None
        try:
            seg_end = float(seg_end_val) if seg_end_val is not None else None
        except Exception:
            seg_end = None
        if seg_end is None:
            seg_end = seg_start + max(seg_dur or 0.0, 0.0)
        if seg_end <= start or seg_start >= end:
            continue
        is_boundary_segment = seg_start < start or seg_end > end
        if is_boundary_segment:
            word_slice = _word_timed_text_for_overlap(seg, clip_start=start, clip_end=end)
            if word_slice is not None:
                txt = word_slice[0].strip()
                if txt:
                    texts.append(txt)
                continue
        if prefer_tr:
            txt = (seg.get("tr_text") or seg.get("text") or seg.get("ar_text") or "").strip()
        else:
            txt = (seg.get("text") or seg.get("ar_text") or "").strip()
        if txt:
            texts.append(txt)
    return " ".join(texts).strip()


def _prepare_audio_for_whisper(src: Path, size_limit_mb: int = 23) -> Path:
    """
    Whisper API has a 25MB file limit and only accepts certain audio/video containers.
    Convert to a small mono MP3 to avoid container/format rejections (e.g., TS mislabeled as MP4).
    """
    if not src.exists():
        raise FileNotFoundError(f"Source not found for whisper: {src}")
    resolved_ffmpeg = _resolve_ffmpeg()
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
    tmp_path = Path(tmp.name)
    tmp.close()
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-i",
        str(src),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "48k",
        str(tmp_path),
    ]
    run_media_subprocess(
        cmd,
        operation="prepare_audio_for_whisper",
        context=f"src={src.name}",
        output_paths=[tmp_path],
        check=True,
        timeout=FFMPEG_RENDER_TIMEOUT,
    )
    new_size_mb = tmp_path.stat().st_size / (1024 * 1024)
    if new_size_mb > size_limit_mb:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Converted audio still too large for whisper ({new_size_mb:.1f}MB)")
    return tmp_path


def _prepare_audio_chunks_for_whisper(
    src: Path, chunk_seconds: int = 1500, size_limit_mb: int = 23
) -> List[Tuple[Path, float]]:
    """
    Convert and split audio into Whisper-sized chunks.
    Returns list of (chunk_path, offset_seconds).
    """
    if not src.exists():
        raise FileNotFoundError(f"Source not found for whisper: {src}")
    resolved_ffmpeg = _resolve_ffmpeg()
    tmp_dir = Path(tempfile.mkdtemp(prefix="whisper_chunks_"))
    pattern = str(tmp_dir / "chunk_%03d.mp3")
    cmd = [
        resolved_ffmpeg,
        "-y",
        "-i",
        str(src),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "48k",
        "-f",
        "segment",
        "-segment_time",
        str(chunk_seconds),
        "-reset_timestamps",
        "1",
        pattern,
    ]
    run_media_subprocess(
        cmd,
        operation="prepare_audio_chunks_for_whisper",
        context=f"src={src.name}",
        output_paths=[tmp_dir],
        check=True,
        timeout=FFMPEG_RENDER_TIMEOUT,
    )
    chunks = sorted(tmp_dir.glob("chunk_*.mp3"))
    if not chunks:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError("Failed to create audio chunks for whisper.")
    max_size_mb = max((p.stat().st_size / (1024 * 1024) for p in chunks), default=0.0)
    if max_size_mb > size_limit_mb:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f"Audio chunk too large for whisper ({max_size_mb:.1f}MB)")
    return [(chunk, idx * float(chunk_seconds)) for idx, chunk in enumerate(chunks)]


def _split_segment_by_word_tags(seg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Given a Whisper segment with word timings, split into logical segments
    where each chunk has a homogeneous tag from classify_words_with_llm.
    If tagging fails or no words, return [seg] unchanged.
    """
    def _lang_from_tag(tag: str) -> str:
        if tag == "arabic_prayer_or_quran":
            return "ar"
        if tag == "mixed":
            return "mixed"
        return "tr"

    words = seg.get("words") or []
    if not isinstance(words, list) or not words:
        return [seg]
    word_texts = []
    word_spans = []
    for w in words:
        w_text = w.get("word") if isinstance(w, dict) else None
        if not w_text:
            continue
        try:
            w_start = float(w.get("start", seg.get("start", 0.0)))
            w_end = float(w.get("end", w_start))
        except Exception:
            continue
        word_texts.append(str(w_text).strip())
        word_spans.append((w_start, w_end))
    # Fallback: if Whisper didn't return word timings, synthesize from text.
    if (not word_texts or len(word_texts) != len(word_spans)) and seg.get("text"):
        word_texts = []
        word_spans = []
        tokens = str(seg.get("text") or "").strip().split()
        try:
            s0 = float(seg.get("start", 0.0) or 0.0)
            e0 = float(seg.get("end", s0) or s0)
            dur = max(e0 - s0, 0.0)
        except Exception:
            s0, e0, dur = 0.0, 0.0, 0.0
        step = dur / len(tokens) if tokens else 0.0
        for idx, tok in enumerate(tokens):
            w_start = s0 + idx * step
            w_end = w_start + step if step > 0 else w_start
            word_texts.append(tok)
            word_spans.append((w_start, w_end))
    if not word_texts or len(word_texts) != len(word_spans):
        return [seg]

    segment_text = seg.get("text") or seg.get("tr_text") or ""
    tags = classify_words_with_llm(word_texts, segment_text)
    if not isinstance(tags, list) or len(tags) != len(word_texts):
        seg_copy = dict(seg)
        seg_copy["word_tags"] = ["turkish_speech"] * len(word_texts)
        if not seg_copy.get("words"):
            seg_copy["words"] = [
                {"word": wt, "start": ws, "end": we}
                for wt, (ws, we) in zip(word_texts, word_spans)
            ]
        return [seg_copy]

    # --- Heuristic smoothing: no dictionary, just patterns & context ---
    def has_arabic_chars(w: str) -> bool:
        return any("\u0600" <= ch <= "\u06FF" for ch in w)

    def has_turkish_chars(w: str) -> bool:
        return any(ch in "çğıöşüÇĞİÖŞÜ" for ch in w)

    # 0) Script rule: if a token has Arabic script, force Arabic
    for i, w in enumerate(word_texts):
        if has_arabic_chars(w):
            tags[i] = "arabic_prayer_or_quran"

    # 1) Split into sentence-like groups by punctuation
    sentence_groups: List[List[int]] = []
    current_group: List[int] = []
    punct_chars = [".", ",", "?", "!", ";", ":", "…"]

    for idx, w in enumerate(word_texts):
        current_group.append(idx)
        if any(ch in w for ch in punct_chars):
            sentence_groups.append(current_group)
            current_group = []
    if current_group:
        sentence_groups.append(current_group)

    smoothed = tags[:]

    for group in sentence_groups:
        if not group:
            continue
        group_tags = [tags[i] for i in group]
        total = len(group_tags)
        ar_indices = [i for i in group if tags[i] == "arabic_prayer_or_quran"]
        ar_count = len(ar_indices)
        if total == 0:
            continue

        ar_ratio = ar_count / total

        # 2a) Single Arabic in an otherwise Turkish sentence (no Arabic script) -> demote
        if ar_count == 1:
            gi = ar_indices[0]
            w = word_texts[gi]
            if not has_arabic_chars(w):
                smoothed[gi] = "turkish_speech"
            continue

        # 2b) Small phrase with high Arabic ratio -> promote all to Arabic
        if 2 <= ar_count <= total and total <= 7 and ar_ratio >= 0.4:
            for gi in group:
                smoothed[gi] = "arabic_prayer_or_quran"
            continue

        # 2c) No Arabic tags but the phrase looks phonetic-Arabic (short block, no Turkish diacritics)
        if ar_count == 0 and total <= 6:
            has_turkish = any(has_turkish_chars(word_texts[i]) for i in group)
            if not has_turkish:
                for gi in group:
                    smoothed[gi] = "arabic_prayer_or_quran"

    # 3) Collapse runs of the same tag to produce contiguous segments
    segments: List[Dict[str, Any]] = []
    if not smoothed:
        return [seg]
    curr_tag = smoothed[0]
    curr_words = [word_texts[0]]
    curr_tags = [smoothed[0]]
    curr_start, curr_end = word_spans[0]
    for i in range(1, len(smoothed)):
        tag = smoothed[i]
        wtxt = word_texts[i]
        wstart, wend = word_spans[i]
        if tag == curr_tag:
            curr_words.append(wtxt)
            curr_tags.append(tag)
            curr_end = wend
        else:
            segments.append(
                {
                    "start": curr_start,
                    "end": curr_end,
                    "duration": max(curr_end - curr_start, 0.0),
                    "text": " ".join(curr_words).strip(),
                    "label": curr_tag,
                    "word_tags": curr_tags[:],
                    "words": [
                        {"word": wt, "start": ws, "end": we}
                        for wt, (ws, we) in zip(curr_words, [word_spans[j] for j in range(i - len(curr_words), i)])
                    ],
                }
            )
            curr_tag = tag
            curr_words = [wtxt]
            curr_tags = [tag]
            curr_start, curr_end = wstart, wend
    segments.append(
        {
            "start": curr_start,
            "end": curr_end,
            "duration": max(curr_end - curr_start, 0.0),
            "text": " ".join(curr_words).strip(),
            "label": curr_tag,
            "word_tags": curr_tags[:],
            "words": [
                {"word": wt, "start": ws, "end": we}
                for wt, (ws, we) in zip(curr_words, word_spans[-len(curr_words):])
            ],
        }
    )
    # Also attach full-length word_tags if no split happened
    if len(segments) == 1 and len(curr_words) == len(word_texts):
        segments[0]["word_tags"] = smoothed
    return segments


def classify_segments_with_llm(segments: List[Dict[str, Any]]) -> List[str]:
    """
    Classify segments as Turkish speech vs Arabic prayer/Quran.
    """
    if not segments:
        return []
    if not _openai_client:
        return ["turkish_speech"] * len(segments)

    prompt = {
        "role": "system",
        "content": (
            "You will classify Turkish lecture segments as either Turkish speech or Arabic/Quran recitation.\n"
            "Return a list of labels, same length as input, using only these labels:\n"
            "- turkish_speech\n"
            "- arabic_prayer_or_quran\n"
            "- other\n\n"
            "Be conservative: only use arabic_prayer_or_quran when the text clearly indicates Quran recitation or Arabic prayer words."
        ),
    }

    user_segments = []
    for seg in segments:
        txt = seg.get("text") or seg.get("tr_text") or seg.get("ar_text") or ""
        user_segments.append({"start": seg.get("start"), "text": txt})
    resp = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[prompt, {"role": "user", "content": json.dumps(user_segments)}],
        response_format={"type": "json_object"},
    )
    try:
        raw = resp.choices[0].message.content if resp.choices else ""
        data = json.loads(raw or "{}")
        labels = data.get("labels") or data.get("tags") or data.get("result") or []
        out = []
        for lbl in labels:
            if lbl in {"turkish_speech", "arabic_prayer_or_quran", "other"}:
                out.append(lbl)
            else:
                out.append("turkish_speech")
        if len(out) != len(segments):
            out = ["turkish_speech"] * len(segments)
        return out
    except Exception:
        return ["turkish_speech"] * len(segments)


def classify_words_with_llm(words: List[str], segment_text: str = "", batch_size: int = 80) -> List[str]:
    """
    Tag each word as Turkish vs Arabic prayer/Quran using an LLM classifier.
    """
    if not words:
        return []
    if not _openai_client:
        return ["turkish_speech"] * len(words)

    default_tags = ["turkish_speech"] * len(words)

    def looks_turkish_charwise(word: str) -> bool:
        turkish_chars = "çğıöşüÇĞİÖŞÜ"
        if any(ch in turkish_chars for ch in word):
            return True
        lower = word.lower().strip(".,!?;:\"'()[]")
        short_turkish = {"ve", "mi", "de", "da", "ki", "bu", "şu", "o", "ben", "sen", "biz", "siz"}
        if lower in short_turkish:
            return True
        return False

    def postprocess_labels(words_list: List[str], labels_list: List[str]) -> List[str]:
        """
        If LLM marked everything as turkish_speech but there is a run of 3+ long,
        non-Turkish-looking tokens, mark that block as arabic_prayer_or_quran.
        """
        n = len(words_list)
        if len(labels_list) != n:
            return labels_list
        labels_mut = list(labels_list)
        i = 0
        while i < n:
            if labels_mut[i] != "turkish_speech":
                i += 1
                continue
            j = i
            block_indices = []
            while j < n and labels_mut[j] == "turkish_speech":
                w = str(words_list[j] or "")
                if (not looks_turkish_charwise(w)) and len(w) >= 6:
                    block_indices.append(j)
                    j += 1
                else:
                    break
            if len(block_indices) >= 3:
                for k in block_indices:
                    labels_mut[k] = "arabic_prayer_or_quran"
                i = block_indices[-1] + 1
            else:
                i += 1
        return labels_mut

    def batch(iterable, size):
        for i in range(0, len(iterable), size):
            yield i, iterable[i:i + size]

    batch_default = ["turkish_speech"] * batch_size
    all_tags: List[str] = []
    for i, batch_words in batch(words, batch_size):
        prompt = {
            "role": "system",
            "content": (
                "You are a word-level language tagger for subtitles of Turkish religious lectures.\n"
                "\n"
                "Input:\n"
                "- JSON with two fields:\n"
                "  - 'segment_text': full transcript text of the segment (usually Turkish, sometimes contains Arabic Quran or duaa).\n"
                "  - 'words': array of token strings in the same order as in 'segment_text'.\n"
                "\n"
                "Your task:\n"
                "- For EACH word in 'words', output ONE label indicating what kind of content it is.\n"
                "- The output MUST be a JSON object with a single key 'labels', whose value is an array of strings.\n"
                "- The length of 'labels' MUST be exactly the same as the length of 'words'.\n"
                "\n"
                "Allowed labels:\n"
                "- 'turkish_speech'           : normal spoken Turkish words or Turkish sentences.\n"
                "- 'arabic_prayer_or_quran'   : Quran recitation or Arabic duaa words, even if written in Latin letters.\n"
                "- 'mixed'                    : a single token that clearly mixes Arabic and Turkish in one word.\n"
                "- 'other'                    : non speech tokens like sound effects, music markers, emojis, noise, etc.\n"
                "\n"
                "GENERAL PRINCIPLES:\n"
                "- Use 'turkish_speech' for normal Turkish sentences and common religious vocabulary used as Turkish speech.\n"
                "- Examples that are usually 'turkish_speech' when inside a Turkish sentence:\n"
                "  Allah, Rabb, peygamber, cennet, cehennem, namaz, dua, sabır, rahmet, ihlas, takva, imtihan, vb.\n"
                "- Never mark an entire clearly Turkish sentence as 'arabic_prayer_or_quran' just because it contains 'Allah'.\n"
                "\n"
                "EVERYDAY TURKISH EXPRESSIONS WITH ALLAH:\n"
                "- Short everyday phrases like:\n"
                "  'Allah esirgesin', 'Allah razı olsun', 'Allah yardımcımız olsun'\n"
                "  should be labeled word by word as 'turkish_speech' when used as normal Turkish speech.\n"
                "\n"
                "INVOCATIONS COMMONLY USED IN TURKISH:\n"
                "- Some Arabic-origin invocations are common in Turkish and may be spoken as part of normal Turkish speech.\n"
                "- When such an invocation appears once and the speaker immediately continues in Turkish,\n"
                "  you may still label that short phrase as 'turkish_speech' word by word so it stays in Turkish Latin script.\n"
                "- Only when a phrase is clearly part of a longer continuous Quran recitation or fully Arabic duaa block\n"
                "  together with several other Arabic-looking words, you should label those words as 'arabic_prayer_or_quran'.\n"
                "\n"
                "WHEN TO USE 'arabic_prayer_or_quran':\n"
                "- Use 'arabic_prayer_or_quran' when a sequence of several consecutive words:\n"
                "  * does not look like normal Turkish morphology,\n"
                "  * would not be grammatical Turkish if read as Turkish,\n"
                "  * sounds like flowing Arabic recitation or duaa when read together.\n"
                "- In such clearly Arabic-looking blocks, each token in that block should be 'arabic_prayer_or_quran'.\n"
                "- Turkish sentences before or after that block MUST stay 'turkish_speech'.\n"
                "\n"
                "MIXED CASES:\n"
                "- A Turkish sentence that quotes a short Arabic phrase should be split logically:\n"
                "  Arabic block inside the quote => 'arabic_prayer_or_quran'\n"
                "  Turkish words before or after => 'turkish_speech'.\n"
                "\n"
                "WHEN TO USE 'mixed':\n"
                "- Use 'mixed' only if a single token clearly combines Arabic and Turkish in one word.\n"
                "- If you are not sure, prefer 'turkish_speech' over 'mixed'.\n"
                "\n"
                "WHEN TO USE 'other':\n"
                "- Use 'other' for tokens that are not normal words in Turkish or Arabic speech\n"
                "  (for example: [music], [applause], pure emojis, raw URLs, editor notes).\n"
                "\n"
                "IMPORTANT CONSTRAINTS:\n"
                "- Do NOT translate, rewrite, or invent new words or sentences.\n"
                "- You only assign labels to the given 'words' array.\n"
                "- Use the surrounding 'segment_text' as context to decide if a token is part of Turkish speech\n"
                "  or part of an Arabic Quran or duaa phrase.\n"
                "- If three or more consecutive tokens are not normal Turkish words and together they form\n"
                "  a phrase that clearly does not follow Turkish grammar, you should strongly prefer\n"
                "  labeling that whole block as 'arabic_prayer_or_quran' instead of 'turkish_speech'.\n"
                "\n"
                "OUTPUT FORMAT:\n"
                "- Return ONLY a JSON object like:\n"
                "  {\"labels\": [\"turkish_speech\", \"turkish_speech\", \"arabic_prayer_or_quran\", ...]}\n"
                "  with no extra commentary.\n"
            ),
        }
        user_payload = {
            "segment_text": segment_text,
            "words": batch_words,
        }
        try:
            resp = _openai_client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    prompt,
                    {"role": "user", "content": json.dumps(user_payload)},
                ],
                response_format={"type": "json_object"},
            )
            raw = resp.choices[0].message.content if resp.choices else ""
            data = json.loads(raw or "{}")
            tags = data.get("labels") or data.get("tags") or data.get("result") or []
            cleaned = []
            for t in tags:
                t_str = str(t or "").strip()
                if t_str in {"turkish_speech", "arabic_prayer_or_quran", "mixed", "other"}:
                    cleaned.append(t_str)
                else:
                    cleaned.append("turkish_speech")
            all_tags.extend(cleaned)
        except Exception as e:
            try:
                current_app.logger.warning("LLM word classify batch failed (idx %s-%s): %s", i, i + len(batch_words), e)
            except Exception:
                pass
            all_tags.extend(batch_default)

    if len(all_tags) != len(words):
        try:
            current_app.logger.warning("[WORD_TAG] output length mismatch %s vs %s, using defaults", len(all_tags), len(words))
        except Exception:
            pass
        return default_tags

    all_tags = postprocess_labels(words, all_tags)
    return all_tags


def _normalize_segments_for_use(raw_segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    for seg in raw_segments or []:
        if not isinstance(seg, dict):
            continue
        text = seg.get("text") or ""
        tr_text = seg.get("tr_text") or text
        ar_text = seg.get("ar_text")
        label = seg.get("label")
        try:
            start = float(seg.get("start", 0.0))
        except Exception:
            start = 0.0
        end_val = seg.get("end")
        try:
            end = float(end_val) if end_val is not None else None
        except Exception:
            end = None
        dur_val = seg.get("duration")
        try:
            duration = float(dur_val) if dur_val is not None else None
        except Exception:
            duration = None
        if end is None and duration is not None:
            end = start + max(duration, 0.0)
        if duration is None and end is not None:
            duration = max(end - start, 0.0)
        lang = seg.get("lang") or seg.get("language")
        if label == "arabic_prayer_or_quran":
            lang = "ar"
        if not lang:
            lang = infer_lang_from_text(ar_text or tr_text or text)
        # If we already have an Arabic script text, trust that to mark Arabic.
        if ar_text:
            lang = "ar"
        normalized_segment = {
                "start": start,
                "end": end if end is not None else start + max(duration or 0.0, 0.0),
                "duration": duration if duration is not None else 0.0,
                "text": tr_text or text or ar_text or "",
                "tr_text": tr_text or text or ar_text or "",
                "ar_text": ar_text,
                "label": label,
                "lang": lang,
                "words": seg.get("words"),
                "word_tags": seg.get("word_tags"),
            }
        normalized_segment["display_words"] = _display_timed_words(normalized_segment)
        normalized.append(normalized_segment)
    return normalized


def _refine_arabic_segments_with_whisper(segments: List[Dict[str, Any]], video_path: Path) -> List[Dict[str, Any]]:
    """
    For segments tagged as Arabic, re-run Whisper with language='ar' on that time window to get Arabic script.
    """
    if not _openai_client:
        return segments
    updated = []
    for seg in segments:
        seg_copy = dict(seg)
        tr_txt = seg_copy.get("tr_text") or seg_copy.get("text") or ""
        lang_val = (seg_copy.get("lang") or "").lower()
        needs_ar_refine = lang_val == "ar" or bool(seg_copy.get("force_ar"))
        if not needs_ar_refine:
            updated.append(seg_copy)
            continue
        try:
            start = float(seg_copy.get("start", 0.0))
            end = seg_copy.get("end")
            dur = seg_copy.get("duration")
            if end is None:
                end = start + max(float(dur or 0.0), 0.0)
            else:
                end = float(end)
            if end <= start:
                raise ValueError("invalid segment timing")
        except Exception:
            updated.append(seg_copy)
            continue

        snippet_path = None
        try:
            snippet_path = _extract_audio_segment(video_path, start, end)
            with snippet_path.open("rb") as f:
                resp = _openai_client.audio.transcriptions.create(
                    model=WHISPER_MODEL,
                    file=f,
                    response_format="text",
                    language="ar",
                )
            refined_txt = ""
            if hasattr(resp, "text"):
                refined_txt = resp.text or ""
            else:
                refined_txt = str(resp or "")
            refined_txt = str(refined_txt or "").strip()
            if refined_txt:
                seg_copy["ar_text"] = refined_txt
                if not seg_copy.get("text"):
                    seg_copy["text"] = refined_txt
                seg_copy["lang"] = "ar"
        except Exception as e:
            try:
                current_app.logger.warning("Arabic refinement failed for segment %.2f-%.2f: %s", start, end, e)
            except Exception:
                pass
        finally:
            if snippet_path and snippet_path.exists():
                try:
                    snippet_path.unlink()
                except Exception:
                    pass
        updated.append(seg_copy)
    return updated


def _transcript_video_pk(conn, video_id, video_pk=None):
    from app.video_shorts.services.tenant_media import current_scope, TenantMediaConflict
    if video_pk is not None:
        row = conn.execute("SELECT id FROM youtube_videos WHERE id = ? AND video_id = ?",
                           [int(video_pk), video_id]).fetchone()
        if not row:
            raise TenantMediaConflict("Transcript does not belong to this video row")
        return int(row[0])
    owner, brand = current_scope()
    if not owner:
        return None  # Background ingestion reads the shared base explicitly.
    rows = conn.execute(
        "SELECT id FROM youtube_videos WHERE video_id = ? AND owner_user_id = ? AND brand_id IS NOT DISTINCT FROM ?",
        [video_id, owner, brand],
    ).fetchall()
    if len(rows) != 1:
        raise TenantMediaConflict("Transcript tenant is missing or ambiguous")
    return int(rows[0][0])


def save_transcript_override(conn, *, video_pk, video_id, full_text, segments):
    pk = _transcript_video_pk(conn, video_id, video_pk)
    conn.execute(
        """INSERT INTO shorts_transcript_overrides (video_pk, full_text, segments_json, updated_at)
           VALUES (?, ?, ?, CURRENT_TIMESTAMP)
           ON CONFLICT(video_pk) DO UPDATE SET full_text = excluded.full_text,
             segments_json = excluded.segments_json, updated_at = CURRENT_TIMESTAMP""",
        [pk, full_text, json.dumps(segments, ensure_ascii=False)],
    )


def _decode_transcript_segments(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, dict)]
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [dict(item) for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


def _translated_word_timings(text: str, start: Any, end: Any) -> List[Dict[str, Any]]:
    tokens = re.findall(r"\S+", str(text or "").strip())
    if not tokens:
        return []
    try:
        segment_start = float(start or 0.0)
        segment_end = float(end if end is not None else segment_start)
    except (TypeError, ValueError):
        segment_start, segment_end = 0.0, 0.0
    duration = max(segment_end - segment_start, 0.001)
    weights = [max(1, len(re.sub(r"\W+", "", token, flags=re.UNICODE))) for token in tokens]
    total_weight = float(sum(weights))
    elapsed = 0.0
    words: List[Dict[str, Any]] = []
    for index, (token, weight) in enumerate(zip(tokens, weights)):
        word_start = segment_start + duration * (elapsed / total_weight)
        elapsed += weight
        word_end = segment_end if index == len(tokens) - 1 else segment_start + duration * (elapsed / total_weight)
        words.append({"word": token, "start": round(word_start, 3), "end": round(word_end, 3)})
    return words


def _translate_segment_batch(batch: List[Dict[str, Any]], before: str, after: str) -> Dict[str, str]:
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY is missing; cannot translate captions.")
    items = [{"id": str(index), "text": str(segment.get("text") or segment.get("tr_text") or "").strip()} for index, segment in enumerate(batch)]
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": (
                    "Translate caption segments faithfully and naturally into English. Preserve every input id, "
                    "do not merge or split segments, do not add facts, and return JSON only as "
                    "{\"segments\":[{\"id\":\"0\",\"text\":\"...\"}]}. Neighboring context is for phrasing only."
                ),
            },
            {
                "role": "user",
                "content": json.dumps({"context_before": before, "segments": items, "context_after": after}, ensure_ascii=False),
            },
        ],
    )
    raw = response.choices[0].message.content if response.choices else ""
    parsed = json.loads(raw or "{}")
    translated = parsed.get("segments") if isinstance(parsed, dict) else None
    if not isinstance(translated, list):
        raise RuntimeError("Caption translation returned an invalid payload.")
    result = {
        str(item.get("id")): " ".join(str(item.get("text") or "").strip().split())
        for item in translated
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    }
    missing = [item["id"] for item in items if item["text"] and not result.get(item["id"])]
    if missing:
        raise RuntimeError(f"Caption translation omitted segment ids: {', '.join(missing)}")
    return result


def translate_segments_to_english(segments: List[Dict[str, Any]], *, batch_size: int = 40) -> Tuple[str, List[Dict[str, Any]]]:
    source = [dict(segment) for segment in segments or []]
    translated_segments: List[Dict[str, Any]] = []
    for batch_start in range(0, len(source), max(1, int(batch_size))):
        batch = source[batch_start:batch_start + max(1, int(batch_size))]
        before = " ".join(str(item.get("text") or item.get("tr_text") or "").strip() for item in source[max(0, batch_start - 2):batch_start])
        after_index = batch_start + len(batch)
        after = " ".join(str(item.get("text") or item.get("tr_text") or "").strip() for item in source[after_index:after_index + 2])
        translations = _translate_segment_batch(batch, before, after)
        for local_index, segment in enumerate(batch):
            english_text = translations.get(str(local_index), "")
            translated = dict(segment)
            translated["lang"] = "en"
            translated["text"] = english_text
            translated["en_text"] = english_text
            translated["tr_text"] = None
            translated["ar_text"] = None
            translated["words"] = _translated_word_timings(english_text, segment.get("start"), segment.get("end"))
            translated["word_tags"] = None
            translated_segments.append(translated)
    full_text = " ".join(str(segment.get("text") or "").strip() for segment in translated_segments if segment.get("text")).strip()
    return full_text, translated_segments


def load_cached_english_track(video_id: str) -> Tuple[str, List[Dict[str, Any]]]:
    conn = get_db_readonly()
    try:
        cols = table_columns(conn, "youtube_transcripts")
        if not {"segments_en_json", "full_text_en", "translated_to"}.issubset(cols):
            return "", []
        row = conn.execute(
            "SELECT full_text_en, segments_en_json FROM youtube_transcripts WHERE video_id = ? AND translated_to = 'en'",
            [video_id],
        ).fetchone()
        return ((row[0] or ""), _decode_transcript_segments(row[1])) if row else ("", [])
    finally:
        conn.close()


def _translate_audio_with_whisper(
    video_path: Path,
    *,
    progress_cb: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Translate speech directly to English with whisper-1, preserving segment intervals."""
    def _emit(stage: str, message: str, **extra: Any) -> None:
        if progress_cb:
            try:
                progress_cb(stage, message, extra)
            except Exception:
                pass

    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY is missing; cannot translate audio.")
    if not video_path.exists():
        raise FileNotFoundError(f"Video not found at {video_path}")

    audio_jobs: List[Tuple[Path, float]] = []
    cleanup_paths: List[Path] = []
    cleanup_dirs = set()
    try:
        _emit("prepare_audio", "Preparing audio for English translation.")
        try:
            audio_path = _prepare_audio_for_whisper(video_path)
            audio_jobs = [(audio_path, 0.0)]
            cleanup_paths.append(audio_path)
        except RuntimeError as exc:
            if "too large" not in str(exc).lower():
                raise
            audio_jobs = _prepare_audio_chunks_for_whisper(video_path)
            cleanup_paths.extend(path for path, _ in audio_jobs)
            cleanup_dirs.update(path.parent for path in cleanup_paths if path.parent.name.startswith("whisper_chunks_"))

        translated_segments: List[Dict[str, Any]] = []
        full_text_parts: List[str] = []
        for index, (audio_path, offset) in enumerate(audio_jobs, start=1):
            _emit(
                "whisper_translation_start",
                f"Translating audio chunk {index}/{len(audio_jobs)} to English.",
                chunk_index=index,
                chunk_count=len(audio_jobs),
            )
            with audio_path.open("rb") as handle:
                response = _openai_client.audio.translations.create(
                    model=WHISPER_MODEL,
                    file=handle,
                    response_format="verbose_json",
                )
            chunk_text, chunk_segments = _whisper_response_to_segments(response)
            _offset_segments(chunk_segments, offset)
            if chunk_text:
                full_text_parts.append(chunk_text)
            for segment in chunk_segments:
                start = float(_seg_val(segment, "start", 0.0) or 0.0)
                end_value = _seg_val(segment, "end")
                duration_value = _seg_val(segment, "duration")
                end = float(end_value) if end_value is not None else None
                duration = float(duration_value) if duration_value is not None else None
                if end is None and duration is not None:
                    end = start + max(duration, 0.0)
                if duration is None and end is not None:
                    duration = max(end - start, 0.0)
                english_text = str(_seg_val(segment, "text", "") or "").strip()
                translated_segments.append(
                    {
                        "start": start,
                        "end": end,
                        "duration": duration,
                        "lang": "en",
                        "label": "speech",
                        "tr_text": None,
                        "ar_text": None,
                        "text": english_text,
                        "en_text": english_text,
                        "words": _translated_word_timings(english_text, start, end),
                        "word_tags": None,
                    }
                )
        full_text = " ".join(part.strip() for part in full_text_parts if part.strip()).strip()
        return full_text, translated_segments
    finally:
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
        for directory in cleanup_dirs:
            shutil.rmtree(directory, ignore_errors=True)


def _record_transcription_engine_used(
    *,
    engine_used: str,
    video_id: str,
    owner_user_id: Optional[str],
    video_pk: Optional[int],
    job_id: Optional[str],
) -> None:
    if video_pk is None and not owner_user_id and not job_id:
        return
    conn = get_db()
    try:
        if video_pk is not None:
            conn.execute(
                "UPDATE youtube_videos SET engine_used = ? WHERE id = ?",
                [engine_used, int(video_pk)],
            )
        elif owner_user_id:
            conn.execute(
                """
                UPDATE youtube_videos
                   SET engine_used = ?
                 WHERE video_id = ? AND CAST(owner_user_id AS VARCHAR) = ?
                """,
                [engine_used, video_id, str(owner_user_id)],
            )
        if job_id:
            conn.execute(
                "UPDATE shorts_render_jobs SET engine_used = ? WHERE id = ?",
                [engine_used, str(job_id)],
            )
        conn.commit()
    finally:
        conn.close()


def _record_transcription_detected_language(*, job_id: Optional[str], detected_language: str) -> None:
    if not job_id or not str(detected_language or "").strip():
        return
    conn = get_db()
    try:
        conn.execute(
            "UPDATE shorts_render_jobs SET detected_language = ? WHERE id = ?",
            [str(detected_language).strip().lower(), str(job_id)],
        )
        conn.commit()
    finally:
        conn.close()


def _transcribe_with_word_timing_engine(
    video_path: Path,
    *,
    engine_name: str,
    progress_cb: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
    spoken_language: str = "auto",
) -> Tuple[str, List[Dict[str, Any]]]:
    def _emit(stage: str, message: str, **extra: Any) -> None:
        if progress_cb:
            try:
                progress_cb(stage, message, extra)
            except Exception:
                pass

    requested_language = _normalize_whisper_language(spoken_language)
    if engine_name in {"assemblyai", "deepinfra_v3"}:
        # These providers perform their own multilingual detection. Do not
        # spend a separate Whisper request probing a hint they do not need.
        transcription_mode = ""
        _emit("language_probe", f"Detecting primary audio language with {engine_name}.")
    elif requested_language and requested_language != "auto":
        transcription_mode = requested_language
        _emit("language_mode", f"Language configured: {transcription_mode}.")
    else:
        _emit("language_probe", "Detecting primary audio language.")
        transcription_mode = _detect_primary_audio_language(video_path)
        if transcription_mode:
            _emit("language_mode", f"Language detected: {transcription_mode}.")
        else:
            _emit("language_mode", "Language uncertain. Running auto mode.")

    _emit("transcription_start", f"Transcribing with {engine_name}.")
    timeline = create_engine(engine_name).build(
        video_path,
        padding_s=0,
        language_hint=transcription_mode or None,
    )
    detected_language = str(timeline.language or transcription_mode or "").strip().lower()
    segments: List[Dict[str, Any]] = []
    for segment in timeline.segments:
        segment_words = [
            {
                "word": word.text,
                "start": float(word.start),
                "end": float(word.end),
                "probability": word.confidence,
            }
            for word in segment.words
        ]
        segments.append(
            {
                "start": float(segment.start),
                "end": float(segment.end),
                "duration": max(0.0, float(segment.end) - float(segment.start)),
                "lang": detected_language,
                "label": "speech",
                "tr_text": segment.text if detected_language == "tr" else None,
                "ar_text": None,
                "text": segment.text,
                "words": segment_words,
                "word_tags": None,
            }
        )
    full_text = " ".join(str(segment.get("text") or "").strip() for segment in segments).strip()
    if detected_language == "tr":
        full_text, segments, _changed = transliterate_turkish_arabic_transcript(
            full_text,
            segments,
            language_hint="tr",
        )
    _emit("transcription_done", f"Transcription completed with {engine_name}.", segment_count=len(segments))
    return full_text, segments


def transcribe_for_brand(
    video_path: Path,
    *,
    video_id: str,
    brand_id: Optional[str],
    owner_user_id: Optional[str] = None,
    video_pk: Optional[int] = None,
    job_id: Optional[str] = None,
    job_origin: str = "",
    progress_cb: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    from app.video_shorts.services.brands import get_brand_language_settings

    conn = get_db_readonly()
    try:
        settings = get_brand_language_settings(conn, brand_id)
        selected_engine = resolve_transcription_engine(
            conn,
            owner_user_id,
            job_origin=job_origin,
        )
    finally:
        conn.close()
    direct_english_translation = (
        settings["caption_language"] == "en"
        and settings["spoken_language"] not in {"auto", "en"}
    )
    if direct_english_translation:
        engine_used = "whisper1"
        _record_transcription_engine_used(
            engine_used=engine_used,
            video_id=video_id,
            owner_user_id=owner_user_id,
            video_pk=video_pk,
            job_id=job_id,
        )
        full_text_en, segments_en = load_cached_english_track(video_id)
        if not segments_en:
            full_text_en, segments_en = _translate_audio_with_whisper(
                video_path,
                progress_cb=progress_cb,
            )
        return {
            # Keep the established caller contract: the effective transcript is
            # English, and persistence also receives it as the dedicated track.
            "full_text": full_text_en,
            "segments": segments_en,
            "detected_language": settings["spoken_language"],
            "full_text_en": full_text_en,
            "segments_en": segments_en,
            "engine_used": engine_used,
            **settings,
        }
    engine_used = selected_engine
    _record_transcription_engine_used(
        engine_used=engine_used,
        video_id=video_id,
        owner_user_id=owner_user_id,
        video_pk=video_pk,
        job_id=job_id,
    )
    if engine_used == "whisper1":
        full_text, segments = _transcribe_with_whisper(
            video_path,
            progress_cb=progress_cb,
            spoken_language=settings["spoken_language"],
        )
    else:
        full_text, segments = _transcribe_with_word_timing_engine(
            video_path,
            engine_name=engine_used,
            progress_cb=progress_cb,
            spoken_language=settings["spoken_language"],
        )
    detected_language = next(
        (str(segment.get("lang") or "").strip().lower() for segment in segments if segment.get("lang")),
        "",
    )
    _record_transcription_detected_language(
        job_id=job_id,
        detected_language=detected_language,
    )
    full_text_en = ""
    segments_en: List[Dict[str, Any]] = []
    if settings["caption_language"] == "en" and detected_language != "en":
        full_text_en, segments_en = load_cached_english_track(video_id)
        if not segments_en:
            full_text_en, segments_en = translate_segments_to_english(segments)
    return {
        "full_text": full_text,
        "segments": segments,
        "detected_language": detected_language,
        "full_text_en": full_text_en,
        "segments_en": segments_en,
        "engine_used": engine_used,
        **settings,
    }


def _caption_language_for_transcript(conn, video_id: str, video_pk: Optional[int]) -> str:
    if "caption_language" not in table_columns(conn, "shorts_brands"):
        return "same"
    params: List[Any] = []
    if video_pk is not None:
        where = "v.id = ?"
        params.append(int(video_pk))
    else:
        where = "v.video_id = ?"
        params.append(video_id)
    row = conn.execute(
        f"""
        SELECT COALESCE(b.caption_language, 'same')
        FROM youtube_videos v
        LEFT JOIN shorts_brands b ON CAST(b.id AS VARCHAR) = CAST(v.brand_id AS VARCHAR)
        WHERE {where} AND v.deleted_at IS NULL
        ORDER BY v.id DESC LIMIT 1
        """,
        params,
    ).fetchone()
    return str(row[0] or "same").strip().lower() if row else "same"


def _persist_lazy_arabic_transliteration(
    *,
    video_id: str,
    video_pk: Optional[int],
    full_text: str,
    segments: List[Dict[str, Any]],
) -> None:
    """Best-effort cache update; a failure must never block transcript use."""
    write_conn = None
    try:
        write_conn = get_db()
        serialized = json.dumps(segments, ensure_ascii=False)
        if video_pk is not None:
            write_conn.execute(
                """
                UPDATE shorts_transcript_overrides
                SET full_text = ?, segments_json = ?, updated_at = CURRENT_TIMESTAMP
                WHERE video_pk = ?
                """,
                [full_text, serialized, int(video_pk)],
            )
        else:
            write_conn.execute(
                """
                UPDATE youtube_transcripts
                SET full_text = ?, segments_json = ?, whisper_segments_json = ?
                WHERE video_id = ?
                """,
                [full_text, serialized, serialized, video_id],
            )
        write_conn.commit()
    except Exception as exc:
        if write_conn is not None:
            try:
                write_conn.rollback()
            except Exception:
                pass
        try:
            current_app.logger.warning(
                "Lazy Arabic transliteration cache update failed video_id=%s video_pk=%s: %s",
                video_id,
                video_pk,
                exc,
            )
        except Exception:
            pass
    finally:
        if write_conn is not None:
            write_conn.close()


def _fetch_transcript(conn, video_id: str, *, video_pk=None) -> Tuple[str, List[Dict[str, Any]]]:
    pk = _transcript_video_pk(conn, video_id, video_pk)
    if pk is not None:
        override = conn.execute(
            "SELECT full_text, segments_json FROM shorts_transcript_overrides WHERE video_pk = ?", [pk],
        ).fetchone()
        if override:
            full_text = override[0] or ""
            raw_segments = _decode_transcript_segments(override[1])
            full_text, raw_segments, changed = transliterate_turkish_arabic_transcript(full_text, raw_segments)
            if changed:
                _persist_lazy_arabic_transliteration(
                    video_id=video_id,
                    video_pk=pk,
                    full_text=full_text,
                    segments=raw_segments,
                )
            return full_text, _normalize_segments_for_use(raw_segments)
    cols = table_columns(conn, "youtube_transcripts")
    has_whisper_col = "whisper_segments_json" in cols
    has_english_track = {"segments_en_json", "full_text_en", "translated_to"}.issubset(cols)
    select_sql = f"""
        SELECT full_text, segments_json,
               {"whisper_segments_json" if has_whisper_col else "NULL"} AS whisper_segments_json,
               {"full_text_en" if has_english_track else "NULL"} AS full_text_en,
               {"segments_en_json" if has_english_track else "NULL"} AS segments_en_json,
               {"translated_to" if has_english_track else "NULL"} AS translated_to
        FROM youtube_transcripts WHERE video_id = ?
    """
    row = conn.execute(select_sql, [video_id]).fetchone()
    if not row:
        return "", []
    use_english_track = (
        _caption_language_for_transcript(conn, video_id, pk) == "en"
        and str(row[5] or "").strip().lower() == "en"
        and bool(row[4])
    )
    full_text = (row[3] if use_english_track else row[0]) or ""
    segments_raw_json = row[4] if use_english_track else (row[2] if has_whisper_col and row[2] else row[1])
    segments = _decode_transcript_segments(segments_raw_json)
    full_text, segments, changed = transliterate_turkish_arabic_transcript(full_text, segments)
    if changed:
        _persist_lazy_arabic_transliteration(
            video_id=video_id,
            video_pk=None,
            full_text=full_text,
            segments=segments,
        )
    return full_text, _normalize_segments_for_use(segments)


def _whisper_response_to_segments(resp: Any) -> Tuple[str, List[Dict[str, Any]]]:
    # Preserve Whisper's full text as-is
    try:
        full_text_raw = getattr(resp, "text", None)
    except Exception:
        full_text_raw = None
    full_text = str(full_text_raw or "").strip()

    def _word_to_dict(w):
        if isinstance(w, dict):
            return {
                "word": w.get("word"),
                "start": w.get("start"),
                "end": w.get("end"),
            }
        try:
            return {
                "word": getattr(w, "word", None),
                "start": getattr(w, "start", None),
                "end": getattr(w, "end", None),
            }
        except Exception:
            return {"word": None, "start": None, "end": None}

    top_level_words: List[Dict[str, Any]] = []
    try:
        response_words = getattr(resp, "words", None) or []
    except Exception:
        response_words = []
    if isinstance(response_words, (list, tuple)):
        for response_word in response_words:
            word_dict = _word_to_dict(response_word)
            try:
                word_start = float(word_dict.get("start"))
                word_end = float(word_dict.get("end"))
            except (TypeError, ValueError):
                continue
            if not str(word_dict.get("word") or "").strip() or word_end < word_start:
                continue
            word_dict["start"] = word_start
            word_dict["end"] = word_end
            word_dict["timing_source"] = "whisper_word"
            top_level_words.append(word_dict)

    def _segment_to_dict(seg: Any) -> Dict[str, Any]:
        words_raw = _seg_val(seg, "words") or []
        words_list = []
        if isinstance(words_raw, (list, tuple)):
            for w in words_raw:
                wd = _word_to_dict(w)
                if wd and wd.get("start") is not None and wd.get("end") is not None:
                    wd["timing_source"] = "whisper_word"
                    words_list.append(wd)
        start_val = _seg_val(seg, "start", 0.0) or 0.0
        end_val = _seg_val(seg, "end")
        dur_val = _seg_val(seg, "duration")
        text_val = _seg_val(seg, "text") or ""
        if not words_list and top_level_words:
            try:
                segment_start = float(start_val)
                segment_end = float(end_val) if end_val is not None else None
            except (TypeError, ValueError):
                segment_start, segment_end = 0.0, None
            if segment_end is None:
                try:
                    segment_end = segment_start + max(0.0, float(dur_val))
                except (TypeError, ValueError):
                    segment_end = segment_start
            # verbose_json exposes word timestamps on the response, not on each
            # segment. Assign every word exactly once by its midpoint.
            words_list = [
                dict(word)
                for word in top_level_words
                if segment_start - 0.001
                <= (float(word["start"]) + float(word["end"])) / 2.0
                < segment_end + 0.001
            ]
        # Synthesize word timings if missing but text exists
        if (not words_list) and text_val:
            tokens = [t for t in text_val.strip().split() if t]
            try:
                s0 = float(start_val)
            except Exception:
                s0 = 0.0
            try:
                e0 = float(end_val) if end_val is not None else None
            except Exception:
                e0 = None
            try:
                d0 = float(dur_val) if dur_val is not None else None
            except Exception:
                d0 = None
            if e0 is None and d0 is not None:
                e0 = s0 + max(d0, 0.0)
            if d0 is None and e0 is not None:
                d0 = max(e0 - s0, 0.0)
            if d0 is None:
                d0 = 0.0
            step = (d0 / len(tokens)) if tokens else 0.0
            cur = s0
            for tok in tokens:
                w_start = cur
                w_end = cur + step if step > 0 else cur
                words_list.append(
                    {
                        "word": tok,
                        "start": w_start,
                        "end": w_end,
                        "timing_source": "synthetic",
                    }
                )
                cur = w_end
        return {
            "start": start_val,
            "end": end_val,
            "duration": dur_val,
            "text": text_val,
            "words": words_list,
            "word_timing_source": (
                "synthetic"
                if words_list and all(word.get("timing_source") == "synthetic" for word in words_list)
                else "whisper_word"
                if words_list
                else "missing"
            ),
        }

    segments = []
    try:
        raw_segments = getattr(resp, "segments", None) or []
    except Exception:
        raw_segments = []
    for s in raw_segments:
        try:
            segments.append(_segment_to_dict(s))
        except Exception:
            continue
    return full_text, segments


def _offset_segments(segments: List[Dict[str, Any]], offset: float) -> None:
    if not offset:
        return
    for seg in segments:
        for key in ("start", "end"):
            if seg.get(key) is not None:
                try:
                    seg[key] = float(seg[key]) + offset
                except Exception:
                    pass
        words = seg.get("words")
        if isinstance(words, list):
            for w in words:
                if not isinstance(w, dict):
                    continue
                for key in ("start", "end"):
                    if w.get(key) is not None:
                        try:
                            w[key] = float(w[key]) + offset
                        except Exception:
                            pass


def _transcribe_with_whisper(
    video_path: Path,
    progress_cb: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
    *,
    spoken_language: str = "auto",
) -> Tuple[str, List[Dict[str, Any]]]:
    def _emit(stage: str, message: str, **extra: Any) -> None:
        if not progress_cb:
            return
        try:
            progress_cb(stage, message, extra)
        except Exception:
            pass

    _emit("start", "Transcription job started.")
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY is missing; cannot run Whisper.")
    if not video_path.exists():
        raise FileNotFoundError(f"Video not found at {video_path}")

    requested_language = _normalize_whisper_language(spoken_language)
    if requested_language and requested_language != "auto":
        transcription_mode = requested_language
        _emit("language_mode", f"Language configured: {transcription_mode}.")
    else:
        _emit("language_probe", "Detecting primary audio language.")
        transcription_mode = _detect_primary_audio_language(video_path)
        if transcription_mode:
            _emit("language_mode", f"Language detected: {transcription_mode}.")
        else:
            _emit("language_mode", "Language uncertain. Running auto mode.")

    audio_jobs: List[Tuple[Path, float]] = []
    cleanup_paths: List[Path] = []
    cleanup_dirs = set()
    audio_ref_path: Path = video_path

    try:
        _emit("prepare_audio", "Preparing audio for Whisper.")
        audio_path = _prepare_audio_for_whisper(video_path)
        audio_jobs = [(audio_path, 0.0)]
        cleanup_paths.append(audio_path)
        audio_ref_path = audio_path
        _emit("prepare_audio_done", "Audio prepared.")
    except RuntimeError as exc:
        if "too large" not in str(exc).lower():
            raise
        _emit("prepare_chunks", "Source is large; splitting into chunks.")
        audio_jobs = _prepare_audio_chunks_for_whisper(video_path)
        cleanup_paths.extend([p for p, _ in audio_jobs])
        for p in cleanup_paths:
            if p.parent.name.startswith("whisper_chunks_"):
                cleanup_dirs.add(p.parent)
        audio_ref_path = video_path
        _emit("prepare_chunks_done", "Chunking complete.", chunk_count=len(audio_jobs))

    full_text_parts: List[str] = []
    segments: List[Dict[str, Any]] = []
    chunk_languages: List[str] = []
    total_chunks = len(audio_jobs)
    _emit("whisper_start", "Sending audio to Whisper.", chunk_count=total_chunks)
    for index, (audio_path, offset) in enumerate(audio_jobs, start=1):
        _emit(
            "whisper_chunk_start",
            f"Transcribing chunk {index}/{total_chunks}.",
            chunk_index=index,
            chunk_count=total_chunks,
        )
        with audio_path.open("rb") as f:
            request_payload: Dict[str, Any] = {
                "model": WHISPER_MODEL,
                "file": f,
                "response_format": "verbose_json",
                "timestamp_granularities": ["segment", "word"],  # ensure segment + word timings
            }
            if transcription_mode:
                request_payload["language"] = transcription_mode
            resp = _openai_client.audio.transcriptions.create(
                **request_payload,
            )
        chunk_lang = _extract_transcription_language(resp)
        if chunk_lang:
            chunk_languages.append(chunk_lang)
        chunk_text, chunk_segments = _whisper_response_to_segments(resp)
        _offset_segments(chunk_segments, offset)
        if chunk_text:
            full_text_parts.append(chunk_text)
        segments.extend(chunk_segments)
        _emit(
            "whisper_chunk_done",
            f"Chunk {index}/{total_chunks} transcribed.",
            chunk_index=index,
            chunk_count=total_chunks,
            segment_count=len(chunk_segments),
        )

    full_text = " ".join(full_text_parts).strip()

    def _overlap(a, b):
        return a[0] < b[1] and b[0] < a[1]

    def _seg_bounds(seg):
        try:
            s = float(_seg_val(seg, "start", 0.0) or 0.0)
        except Exception:
            s = 0.0
        e_val = _seg_val(seg, "end")
        try:
            e = float(e_val) if e_val is not None else None
        except Exception:
            e = None
        d_val = _seg_val(seg, "duration")
        try:
            d = float(d_val) if d_val is not None else None
        except Exception:
            d = None
        if e is None:
            e = s + max(d or 0.0, 0.0)
        if d is None:
            d = max(e - s, 0.0)
        return s, e, d

    # Convert whisper segments to normal form (defensive against object or dict)
    normalized = []
    for seg in segments:
        try:
            start = float(_seg_val(seg, "start", 0.0) or 0.0)
        except Exception:
            start = 0.0
        dur_val = _seg_val(seg, "duration")
        try:
            duration = float(dur_val) if dur_val is not None else None
        except Exception:
            duration = None
        end_val = _seg_val(seg, "end")
        try:
            end = float(end_val) if end_val is not None else None
        except Exception:
            end = None
        if end is None and duration is not None:
            end = start + max(duration, 0.0)
        if duration is None and end is not None:
            duration = max(end - start, 0.0)
        normalized.append(
            {
                "start": start,
                "end": end,
                "duration": duration,
                "text": _seg_val(seg, "text") or "",
                "words": _seg_val(seg, "words") or [],
            }
        )

    # Keep Whisper transcripts exactly as produced for every language.
    # Downstream subtitle and clip flows expect normalized segments, but they do
    # not require the slower language-classification or Arabic refinement passes.
    detected_lang = transcription_mode
    if not detected_lang and chunk_languages:
        language_counts = {lang: chunk_languages.count(lang) for lang in set(chunk_languages) if lang}
        if language_counts:
            detected_lang = max(language_counts.items(), key=lambda item: item[1])[0]
    _emit("language_passthrough", "Preserving Whisper output.")
    segments: List[Dict[str, Any]] = []
    for seg in normalized:
        seg_text = (seg.get("text") or "").strip()
        segments.append(
            {
                "start": seg.get("start", 0.0),
                "end": seg.get("end"),
                "duration": seg.get("duration"),
                "lang": detected_lang,
                "label": "speech",
                "tr_text": seg_text if detected_lang == "tr" else None,
                "ar_text": None,
                "text": seg_text,
                "words": seg.get("words"),
                "word_tags": None,
            }
        )

    if detected_lang == "tr":
        _emit("arabic_transliteration", "Normalizing Arabic quotations for Turkish captions.")
        full_text, segments, transliterated = transliterate_turkish_arabic_transcript(
            str(full_text),
            segments,
            language_hint="tr",
        )
        if transliterated:
            _emit("arabic_transliteration_done", "Arabic quotations transliterated.")

    _emit("cleanup", "Cleaning temporary files.")
    # Cleanup temp audio if created
    if cleanup_paths:
        for path in cleanup_paths:
            try:
                path.unlink()
            except Exception:
                pass
        for tmp_dir in cleanup_dirs:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    _emit("done", "Transcription finished.", segment_count=len(segments))
    return str(full_text), segments
