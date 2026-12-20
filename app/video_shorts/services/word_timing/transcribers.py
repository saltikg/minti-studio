from __future__ import annotations

import os
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .models import Segment, Transcript, Word


def _value(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _words(items: Any) -> list[Word]:
    result: list[Word] = []
    for item in items or []:
        try:
            text = str(_value(item, "word", _value(item, "text", "")) or "").strip()
            start, end = float(_value(item, "start")), float(_value(item, "end"))
            confidence = _value(item, "probability", _value(item, "confidence"))
            if text and end >= start:
                result.append(Word(text, start, end, float(confidence) if confidence is not None else None))
        except (TypeError, ValueError):
            continue
    return result


def _segments(response: Any) -> list[Segment]:
    top_words = _words(_value(response, "words", []))
    result: list[Segment] = []
    for raw in _value(response, "segments", []) or []:
        try:
            start, end = float(_value(raw, "start", 0)), float(_value(raw, "end", 0))
        except (TypeError, ValueError):
            continue
        words = _words(_value(raw, "words", []))
        if not words and top_words:
            words = [word for word in top_words if start <= (word.start + word.end) / 2 <= end]
        result.append(Segment(str(_value(raw, "text", "") or "").strip(), start, end, words))
    return result


class Transcriber(ABC):
    name = "transcriber"
    price_per_minute_usd = 0.0

    def __init__(self, client: Any = None):
        if client is None:
            from openai import OpenAI

            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        self.client = client

    @abstractmethod
    def transcribe(self, audio_path: str | Path, language_hint: str | None = None) -> Transcript:
        raise NotImplementedError


class WhisperOneTranscriber(Transcriber):
    name = "whisper-1"
    price_per_minute_usd = 0.006

    def transcribe(self, audio_path: str | Path, language_hint: str | None = None) -> Transcript:
        started = time.monotonic()
        with Path(audio_path).open("rb") as audio:
            payload: dict[str, Any] = {
                "model": "whisper-1", "file": audio, "response_format": "verbose_json",
                "timestamp_granularities": ["segment", "word"],
            }
            if language_hint and language_hint != "auto":
                payload["language"] = language_hint
            response = self.client.audio.transcriptions.create(**payload)
        segments = _segments(response)
        words = _words(_value(response, "words", [])) or [word for segment in segments for word in segment.words]
        seconds = max([word.end for word in words] + [segment.end for segment in segments] + [0.0])
        return Transcript(
            text=str(_value(response, "text", "") or "").strip(), segments=segments,
            language=str(_value(response, "language", language_hint or "") or ""), words=words,
            model=self.name, runtime_seconds=time.monotonic() - started,
            api_cost_usd=(seconds / 60.0) * self.price_per_minute_usd, audio_seconds=seconds,
        )


class GptTranscribeTranscriber(Transcriber):
    name = "gpt-transcribe"
    price_per_minute_usd = 0.0045

    def transcribe(self, audio_path: str | Path, language_hint: str | None = None) -> Transcript:
        started = time.monotonic()
        with Path(audio_path).open("rb") as audio:
            payload: dict[str, Any] = {"model": self.name, "file": audio, "response_format": "json"}
            if language_hint and language_hint != "auto":
                payload["language"] = language_hint
            response = self.client.audio.transcriptions.create(**payload)
        segments = _segments(response)
        seconds = max([segment.end for segment in segments] + [0.0])
        return Transcript(
            text=str(_value(response, "text", "") or "").strip(), segments=segments,
            language=str(_value(response, "language", language_hint or "") or ""), model=self.name,
            runtime_seconds=time.monotonic() - started,
            api_cost_usd=(seconds / 60.0) * self.price_per_minute_usd, audio_seconds=seconds,
        )
