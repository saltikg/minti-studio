from __future__ import annotations

import os
import logging
import re
import subprocess
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import Segment, Transcript, Word


logger = logging.getLogger(__name__)
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_UPLOAD_LIMIT_BYTES = 25 * 1024 * 1024
GROQ_CHUNK_OVERLAP_SECONDS = 1.0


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

    def estimated_cost(self, audio_seconds: float, request_count: int = 1) -> float:
        return max(0.0, float(audio_seconds or 0.0)) / 60.0 * self.price_per_minute_usd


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


@dataclass(frozen=True)
class PreparedAudioChunk:
    path: Path
    start: float
    end: float


class GroqWhisperTranscriber(Transcriber):
    name = "groq-whisper"
    model_prices_per_hour = {
        "whisper-large-v3": 0.111,
        "whisper-large-v3-turbo": 0.04,
    }

    def __init__(
        self,
        client: Any = None,
        *,
        model: str = "whisper-large-v3",
        upload_limit_bytes: int = GROQ_UPLOAD_LIMIT_BYTES,
        sleep_fn: Any = time.sleep,
    ):
        if model not in self.model_prices_per_hour:
            raise ValueError(f"Unsupported Groq Whisper model: {model}")
        if client is None:
            from openai import OpenAI

            api_key = (os.getenv("GROQ_API_KEY") or "").strip()
            if not api_key:
                raise RuntimeError("GROQ_API_KEY is not configured")
            client = OpenAI(api_key=api_key, base_url=GROQ_BASE_URL)
        self.client = client
        self.model = model
        self.name = model
        self.price_per_minute_usd = self.model_prices_per_hour[model] / 60.0
        self.upload_limit_bytes = max(1, int(upload_limit_bytes))
        self.sleep_fn = sleep_fn

    def estimated_cost(self, audio_seconds: float, request_count: int = 1) -> float:
        # Groq bills at least ten seconds for each request.
        billed_seconds = max(float(audio_seconds or 0.0), max(1, int(request_count or 1)) * 10.0)
        return billed_seconds / 3600.0 * self.model_prices_per_hour[self.model]

    def transcribe(self, audio_path: str | Path, language_hint: str | None = None) -> Transcript:
        started = time.monotonic()
        request_count = 0
        with tempfile.TemporaryDirectory(prefix="groq_whisper_") as temp_dir:
            chunks = self._prepare_chunks(Path(audio_path), Path(temp_dir))
            chunk_results: list[tuple[PreparedAudioChunk, Transcript]] = []
            for chunk in chunks:
                response, attempts = self._request_chunk(chunk.path, language_hint)
                request_count += attempts
                segments = _segments(response)
                words = _words(_value(response, "words", [])) or [
                    word for segment in segments for word in segment.words
                ]
                chunk_results.append((
                    chunk,
                    Transcript(
                        text=str(_value(response, "text", "") or "").strip(),
                        segments=segments,
                        language=str(_value(response, "language", language_hint or "") or ""),
                        words=words,
                        model=self.model,
                    ),
                ))
            transcript = _merge_chunk_transcripts(chunk_results, model=self.model)
        audio_seconds = max((chunk.end for chunk, _result in chunk_results), default=0.0)
        wall_seconds = time.monotonic() - started
        transcript.runtime_seconds = wall_seconds
        transcript.audio_seconds = audio_seconds
        transcript.request_count = request_count
        transcript.api_cost_usd = self.estimated_cost(audio_seconds, request_count)
        logger.info(
            "Word timing transcription engine=groq model=%s audio_minutes=%.3f wall_seconds=%.3f "
            "request_count=%s estimated_cost_usd=%.6f",
            self.model,
            audio_seconds / 60.0,
            wall_seconds,
            request_count,
            transcript.api_cost_usd,
        )
        return transcript

    def _request_chunk(self, path: Path, language_hint: str | None) -> tuple[Any, int]:
        for attempt in range(1, 4):
            try:
                with path.open("rb") as audio:
                    payload: dict[str, Any] = {
                        "model": self.model,
                        "file": audio,
                        "response_format": "verbose_json",
                        "timestamp_granularities": ["word", "segment"],
                    }
                    if language_hint and language_hint != "auto":
                        payload["language"] = language_hint
                    return self.client.audio.transcriptions.create(**payload), attempt
            except Exception as exc:
                status = _http_status(exc)
                retryable = status == 429 or bool(status and status >= 500)
                if not retryable or attempt >= 3:
                    if status == 429:
                        reason = "groq rate limit"
                    elif status and status >= 500:
                        reason = f"groq service error ({status})"
                    else:
                        reason = f"groq transcription error ({status or 'unknown'})"
                    raise RuntimeError(
                        f"{reason}: model={self.model} attempts={attempt}"
                    ) from None
                self.sleep_fn(float(2 ** (attempt - 1)))
        raise RuntimeError(f"Groq transcription failed model={self.model} attempts=3")

    def _prepare_chunks(self, source: Path, temp_dir: Path) -> list[PreparedAudioChunk]:
        prepared = temp_dir / "audio.flac"
        _run_ffmpeg([
            "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(source),
            "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "flac",
            "-y", str(prepared),
        ])
        duration = _audio_duration(prepared)
        if prepared.stat().st_size <= self.upload_limit_bytes:
            return [PreparedAudioChunk(prepared, 0.0, duration)]
        silence_points = _silence_points(prepared)
        target_seconds = max(
            30.0,
            min(duration, duration * (self.upload_limit_bytes * 0.80 / prepared.stat().st_size)),
        )
        ranges = _chunk_ranges(duration, target_seconds, silence_points, GROQ_CHUNK_OVERLAP_SECONDS)
        chunks: list[PreparedAudioChunk] = []
        pending = list(ranges)
        while pending:
            start, end = pending.pop(0)
            chunk_path = temp_dir / f"chunk_{len(chunks):03d}_{int(start * 1000)}.flac"
            _run_ffmpeg([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-ss", str(start),
                "-to", str(end), "-i", str(prepared), "-vn", "-ac", "1", "-ar", "16000",
                "-c:a", "flac", "-y", str(chunk_path),
            ])
            if chunk_path.stat().st_size > self.upload_limit_bytes and end - start > 20.0:
                chunk_path.unlink(missing_ok=True)
                middle = (start + end) / 2.0
                split = min(silence_points, key=lambda point: abs(point - middle), default=middle)
                if split <= start + 5.0 or split >= end - 5.0:
                    split = middle
                pending[:0] = [
                    (start, min(end, split + GROQ_CHUNK_OVERLAP_SECONDS / 2.0)),
                    (max(start, split - GROQ_CHUNK_OVERLAP_SECONDS / 2.0), end),
                ]
                continue
            if chunk_path.stat().st_size > self.upload_limit_bytes:
                raise RuntimeError(
                    f"Groq prepared audio chunk exceeds {self.upload_limit_bytes} byte upload limit"
                )
            chunks.append(PreparedAudioChunk(chunk_path, start, end))
        return chunks


def _http_status(exc: Exception) -> int | None:
    raw = getattr(exc, "status_code", None)
    if raw is None:
        raw = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _run_ffmpeg(command: list[str]) -> None:
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)


def _audio_duration(path: Path) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        check=True, capture_output=True, text=True, timeout=60,
    )
    return max(0.0, float(proc.stdout.strip()))


def _silence_points(path: Path) -> list[float]:
    proc = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-i", str(path), "-af",
            "silencedetect=noise=-35dB:d=0.4", "-f", "null", "-",
        ],
        capture_output=True, text=True, timeout=900,
    )
    return [float(value) for value in re.findall(r"silence_end:\s*([0-9.]+)", proc.stderr or "")]


def _chunk_ranges(
    duration: float,
    target_seconds: float,
    silence_points: list[float],
    overlap_seconds: float = GROQ_CHUNK_OVERLAP_SECONDS,
) -> list[tuple[float, float]]:
    if duration <= target_seconds:
        return [(0.0, duration)]
    ranges: list[tuple[float, float]] = []
    start = 0.0
    while duration - start > target_seconds:
        desired = start + target_seconds
        candidates = [
            point for point in silence_points
            if start + 10.0 < point < duration and abs(point - desired) <= 15.0
        ]
        end = min(candidates, key=lambda point: abs(point - desired)) if candidates else desired
        end = min(duration, max(start + 10.0, end))
        ranges.append((start, end))
        start = max(start + 0.1, end - overlap_seconds)
    ranges.append((start, duration))
    return ranges


def _merge_chunk_transcripts(
    chunks: list[tuple[PreparedAudioChunk, Transcript]],
    *,
    model: str,
) -> Transcript:
    words: list[Word] = []
    segments: list[Segment] = []
    text_parts: list[str] = []
    language = ""
    for index, (chunk, transcript) in enumerate(chunks):
        language = transcript.language or language
        left_cutoff = float("-inf")
        right_cutoff = float("inf")
        if index > 0:
            previous = chunks[index - 1][0]
            left_cutoff = (previous.end + chunk.start) / 2.0
        if index + 1 < len(chunks):
            following = chunks[index + 1][0]
            right_cutoff = (chunk.end + following.start) / 2.0
        selected_words = []
        for word in transcript.words:
            shifted = Word(word.text, word.start + chunk.start, word.end + chunk.start, word.confidence)
            midpoint = (shifted.start + shifted.end) / 2.0
            if left_cutoff <= midpoint < right_cutoff:
                selected_words.append(shifted)
        words.extend(selected_words)
        for segment in transcript.segments:
            shifted_words = [
                Word(word.text, word.start + chunk.start, word.end + chunk.start, word.confidence)
                for word in segment.words
            ]
            shifted = Segment(
                segment.text,
                segment.start + chunk.start,
                segment.end + chunk.start,
                shifted_words,
            )
            midpoint = (shifted.start + shifted.end) / 2.0
            if left_cutoff <= midpoint < right_cutoff:
                segments.append(shifted)
        if transcript.text:
            text_parts.append(transcript.text)
    merged_text = " ".join(word.text for word in words).strip() or " ".join(text_parts).strip()
    return Transcript(
        text=merged_text,
        segments=segments,
        language=language,
        words=words,
        model=model,
        request_count=len(chunks),
    )
