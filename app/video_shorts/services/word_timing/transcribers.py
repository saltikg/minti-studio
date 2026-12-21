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
ASSEMBLYAI_BASE_URL = "https://api.assemblyai.com"
ASSEMBLYAI_SPEECH_MODEL = "assemblyai-stt-3-7"
DEEPINFRA_ENDPOINT = "https://api.deepinfra.com/v1/inference/openai/whisper-large-v3"
DEEPINFRA_OPENAI_TRANSCRIPTIONS_ENDPOINT = (
    "https://api.deepinfra.com/v1/openai/audio/transcriptions"
)
DEEPINFRA_MODEL = "openai/whisper-large-v3"
# DeepInfra does not publish a Whisper-specific upload limit. Keep the proven
# Groq ceiling as a conservative client-side safety limit.
DEEPINFRA_UPLOAD_LIMIT_BYTES = 25 * 1024 * 1024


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


def _assemblyai_words(items: Any) -> list[Word]:
    result: list[Word] = []
    for item in items or []:
        try:
            text = str(_value(item, "text", _value(item, "word", "")) or "").strip()
            start = float(_value(item, "start")) / 1000.0
            end = float(_value(item, "end")) / 1000.0
            confidence = _value(item, "confidence")
            if text and end >= start:
                result.append(Word(
                    text,
                    start,
                    end,
                    float(confidence) if confidence is not None else None,
                ))
        except (TypeError, ValueError):
            continue
    return result


def _map_assemblyai_response(
    response: Any,
    sentences_response: Any,
    *,
    model: str = ASSEMBLYAI_SPEECH_MODEL,
) -> Transcript:
    segments: list[Segment] = []
    for raw in _value(sentences_response, "sentences", []) or []:
        words = _assemblyai_words(_value(raw, "words", []))
        try:
            start = float(_value(raw, "start")) / 1000.0
            end = float(_value(raw, "end")) / 1000.0
        except (TypeError, ValueError):
            if not words:
                continue
            start, end = words[0].start, words[-1].end
        segments.append(Segment(
            str(_value(raw, "text", "") or "").strip(),
            start,
            end,
            words,
        ))
    # Sentence words are canonical so the segment and flattened streams cannot
    # diverge. The completed transcript words are only a fallback if sentence
    # export is unexpectedly empty.
    words = [word for segment in segments for word in segment.words]
    if not words:
        words = _assemblyai_words(_value(response, "words", []))
    if not segments and words:
        segments = [Segment(
            str(_value(response, "text", "") or "").strip(),
            words[0].start,
            words[-1].end,
            words,
        )]
    return Transcript(
        text=str(_value(response, "text", "") or "").strip(),
        segments=segments,
        language=str(_value(response, "language_code", "") or "").strip().lower(),
        words=words,
        model=str(_value(response, "speech_model_used", model) or model),
    )


class AssemblyAITranscriber(Transcriber):
    name = "assemblyai"
    model = ASSEMBLYAI_SPEECH_MODEL
    price_per_minute_usd = 0.21 / 60.0

    def __init__(
        self,
        client: Any = None,
        *,
        sleep_fn: Any = time.sleep,
        poll_interval_seconds: float = 3.0,
        poll_timeout_seconds: float = 3600.0,
    ):
        api_key = (os.getenv("ASSEMBLYAI_API_KEY") or "").strip()
        if client is None:
            if not api_key:
                raise RuntimeError("ASSEMBLYAI_API_KEY is not configured")
            import requests

            client = requests.Session()
        self.client = client
        self.headers = {"authorization": api_key} if api_key else {}
        self.sleep_fn = sleep_fn
        self.poll_interval_seconds = max(1.1, float(poll_interval_seconds))
        self.poll_timeout_seconds = max(1.0, float(poll_timeout_seconds))
        self._request_count = 0

    def transcribe(self, audio_path: str | Path, language_hint: str | None = None) -> Transcript:
        del language_hint  # AssemblyAI language detection is deliberately always enabled.
        started = time.monotonic()
        transcript_id = ""
        self._request_count = 0
        with tempfile.TemporaryDirectory(prefix="assemblyai_") as temp_dir:
            prepared = Path(temp_dir) / "audio.flac"
            _run_ffmpeg([
                "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(audio_path),
                "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "flac",
                "-y", str(prepared),
            ])
            audio_seconds = _audio_duration(prepared)
            try:
                with prepared.open("rb") as audio:
                    uploaded = self._request("POST", "/v2/upload", data=audio).json()
                audio_url = str(uploaded.get("upload_url") or "").strip()
                if not audio_url:
                    raise RuntimeError("AssemblyAI upload did not return an audio URL")
                created = self._request(
                    "POST",
                    "/v2/transcript",
                    json={
                        "audio_url": audio_url,
                        "speech_models": [self.model],
                        "language_detection": True,
                    },
                ).json()
                transcript_id = str(created.get("id") or "").strip()
                if not transcript_id:
                    raise RuntimeError("AssemblyAI did not return a transcript id")
                completed = self._poll(transcript_id)
                sentences = self._request(
                    "GET", f"/v2/transcript/{transcript_id}/sentences",
                ).json()
                transcript = _map_assemblyai_response(completed, sentences, model=self.model)
            finally:
                if transcript_id:
                    self._request("DELETE", f"/v2/transcript/{transcript_id}")
        wall_seconds = time.monotonic() - started
        transcript.runtime_seconds = wall_seconds
        transcript.audio_seconds = audio_seconds
        transcript.request_count = self._request_count
        transcript.api_cost_usd = self.estimated_cost(audio_seconds)
        logger.info(
            "Word timing transcription engine=assemblyai model=%s audio_minutes=%.3f "
            "wall_seconds=%.3f request_count=%s estimated_cost_usd=%.6f detected_language=%s",
            transcript.model,
            audio_seconds / 60.0,
            wall_seconds,
            transcript.request_count,
            transcript.api_cost_usd,
            transcript.language or "unknown",
        )
        return transcript

    def _poll(self, transcript_id: str) -> Any:
        deadline = time.monotonic() + self.poll_timeout_seconds
        while True:
            result = self._request("GET", f"/v2/transcript/{transcript_id}").json()
            status = str(result.get("status") or "").strip().lower()
            if status == "completed":
                return result
            if status == "error":
                reason = str(result.get("error") or "transcription failed").strip()
                raise RuntimeError(f"AssemblyAI transcription failed: {reason}")
            if time.monotonic() >= deadline:
                raise RuntimeError("AssemblyAI transcription timed out")
            self.sleep_fn(self.poll_interval_seconds)

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        for attempt in range(1, 4):
            data = kwargs.get("data")
            if hasattr(data, "seek"):
                data.seek(0)
            try:
                self._request_count += 1
                response = self.client.request(
                    method,
                    f"{ASSEMBLYAI_BASE_URL}{path}",
                    headers=self.headers,
                    timeout=120,
                    **kwargs,
                )
                status = int(getattr(response, "status_code", 0) or 0)
            except Exception as exc:
                raise RuntimeError("AssemblyAI request failed: network error") from exc
            retryable = status == 429 or status >= 500
            if 200 <= status < 300:
                return response
            if retryable and attempt < 3:
                self.sleep_fn(float(2 ** (attempt - 1)))
                continue
            if status == 429:
                reason = "rate limit"
            elif status >= 500:
                reason = f"service error ({status})"
            else:
                reason = f"request error ({status or 'unknown'})"
            raise RuntimeError(f"AssemblyAI {reason}: attempts={attempt}")
        raise RuntimeError("AssemblyAI request failed: attempts=3")


@dataclass(frozen=True)
class PreparedAudioChunk:
    path: Path
    start: float
    end: float


class GroqWhisperTranscriber(Transcriber):
    name = "groq-whisper"
    provider_name = "Groq"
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
                    f"{self.provider_name} prepared audio chunk exceeds "
                    f"{self.upload_limit_bytes} byte upload limit"
                )
            chunks.append(PreparedAudioChunk(chunk_path, start, end))
        return chunks


def _canonicalize_timed_transcript(transcript: Transcript) -> Transcript:
    ordered_words: list[Word] = []
    previous_start = 0.0
    for word in sorted(transcript.words, key=lambda item: (item.start, item.end)):
        start = max(previous_start, float(word.start))
        end = max(start, float(word.end))
        ordered_words.append(Word(word.text, start, end, word.confidence))
        previous_start = start
    raw_segments = sorted(transcript.segments, key=lambda item: (item.start, item.end))
    ranges = []
    for segment in raw_segments:
        start = max(0.0, float(segment.start))
        ranges.append((start, max(start, float(segment.end))))
    word_buckets: list[list[Word]] = [[] for _segment in raw_segments]
    for word in ordered_words:
        midpoint = (word.start + word.end) / 2.0
        candidates = [
            index for index, (start, end) in enumerate(ranges)
            if start <= midpoint <= end
        ]
        if candidates:
            selected = min(
                candidates,
                key=lambda index: abs(midpoint - (ranges[index][0] + ranges[index][1]) / 2.0),
            )
            word_buckets[selected].append(word)
    segments: list[Segment] = []
    for index, segment in enumerate(raw_segments):
        start, end = ranges[index]
        words = word_buckets[index]
        text = str(segment.text or "").strip() or " ".join(word.text for word in words).strip()
        if text:
            segments.append(Segment(text, start, end, words))
    if not segments and ordered_words:
        segments = [Segment(
            str(transcript.text or "").strip() or " ".join(word.text for word in ordered_words),
            ordered_words[0].start,
            ordered_words[-1].end,
            ordered_words,
        )]
    canonical_text = " ".join(segment.text for segment in segments).strip()
    transcript.text = canonical_text or str(transcript.text or "").strip()
    transcript.words = ordered_words
    transcript.segments = segments
    return transcript


class DeepInfraWhisperTranscriber(GroqWhisperTranscriber):
    name = "deepinfra_v3"
    provider_name = "DeepInfra"
    model = DEEPINFRA_MODEL
    price_per_minute_usd = 0.00045

    def __init__(
        self,
        client: Any = None,
        *,
        upload_limit_bytes: int = DEEPINFRA_UPLOAD_LIMIT_BYTES,
        sleep_fn: Any = time.sleep,
    ):
        api_key = (os.getenv("DEEPINFRA_API_KEY") or "").strip()
        if client is None:
            if not api_key:
                raise RuntimeError("DEEPINFRA_API_KEY is not configured")
            import requests

            client = requests.Session()
        self.client = client
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.upload_limit_bytes = max(1, int(upload_limit_bytes))
        self.sleep_fn = sleep_fn

    def estimated_cost(self, audio_seconds: float, request_count: int = 1) -> float:
        return Transcriber.estimated_cost(self, audio_seconds, request_count)

    def transcribe(self, audio_path: str | Path, language_hint: str | None = None) -> Transcript:
        started = time.monotonic()
        request_count = 0
        with tempfile.TemporaryDirectory(prefix=f"{self.name}_") as temp_dir:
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
                    _canonicalize_timed_transcript(Transcript(
                        text=str(_value(response, "text", "") or "").strip(),
                        segments=segments,
                        language=str(_value(response, "language", language_hint or "") or ""),
                        words=words,
                        model=self.model,
                    )),
                ))
            transcript = _canonicalize_timed_transcript(
                _merge_chunk_transcripts(chunk_results, model=self.model)
            )
        audio_seconds = max((chunk.end for chunk, _result in chunk_results), default=0.0)
        wall_seconds = time.monotonic() - started
        transcript.runtime_seconds = wall_seconds
        transcript.audio_seconds = audio_seconds
        transcript.request_count = request_count
        transcript.api_cost_usd = self.estimated_cost(audio_seconds, request_count)
        logger.info(
            "Word timing transcription engine=%s model=%s audio_minutes=%.3f "
            "wall_seconds=%.3f request_count=%s estimated_cost_usd=%.6f detected_language=%s",
            self.name,
            self.model,
            audio_seconds / 60.0,
            wall_seconds,
            request_count,
            transcript.api_cost_usd,
            transcript.language or "unknown",
        )
        return transcript

    def _request_chunk(self, path: Path, language_hint: str | None) -> tuple[Any, int]:
        for attempt in range(1, 4):
            try:
                with path.open("rb") as audio:
                    data = {"task": "transcribe", "chunk_level": "word"}
                    if language_hint and language_hint != "auto":
                        data["language"] = language_hint
                    response = self.client.request(
                        "POST",
                        DEEPINFRA_ENDPOINT,
                        headers=self.headers,
                        files={"audio": (path.name, audio, "audio/flac")},
                        data=data,
                        timeout=900,
                    )
                status = int(getattr(response, "status_code", 0) or 0)
            except Exception as exc:
                raise RuntimeError("DeepInfra transcription error: network error") from exc
            if 200 <= status < 300:
                return response.json(), attempt
            if status == 402:
                raise RuntimeError("DeepInfra balance empty")
            retryable = status == 429 or status >= 500
            if retryable and attempt < 3:
                self.sleep_fn(float(2 ** (attempt - 1)))
                continue
            if status == 429:
                reason = "DeepInfra rate limit"
            elif status >= 500:
                reason = f"DeepInfra service error ({status})"
            else:
                reason = f"DeepInfra transcription error ({status or 'unknown'})"
            raise RuntimeError(f"{reason}: attempts={attempt}")
        raise RuntimeError("DeepInfra transcription failed: attempts=3")


class DeepInfraOpenAIWhisperTranscriber(DeepInfraWhisperTranscriber):
    """DeepInfra Whisper through its OpenAI-compatible speech endpoint."""

    name = "deepinfra_v3_openai"

    def _request_chunk(self, path: Path, language_hint: str | None) -> tuple[Any, int]:
        for attempt in range(1, 4):
            try:
                with path.open("rb") as audio:
                    data: list[tuple[str, str]] = [
                        ("model", self.model),
                        ("response_format", "verbose_json"),
                        ("timestamp_granularities[]", "word"),
                        ("timestamp_granularities[]", "segment"),
                    ]
                    if language_hint and language_hint != "auto":
                        data.append(("language", language_hint))
                    response = self.client.request(
                        "POST",
                        DEEPINFRA_OPENAI_TRANSCRIPTIONS_ENDPOINT,
                        headers=self.headers,
                        files={"file": (path.name, audio, "audio/flac")},
                        data=data,
                        timeout=900,
                    )
                status = int(getattr(response, "status_code", 0) or 0)
            except Exception as exc:
                raise RuntimeError("DeepInfra OpenAI transcription error: network error") from exc
            if 200 <= status < 300:
                return response.json(), attempt
            if status == 402:
                raise RuntimeError("DeepInfra balance empty")
            retryable = status == 429 or status >= 500
            if retryable and attempt < 3:
                self.sleep_fn(float(2 ** (attempt - 1)))
                continue
            if status == 429:
                reason = "DeepInfra OpenAI rate limit"
            elif status >= 500:
                reason = f"DeepInfra OpenAI service error ({status})"
            else:
                reason = f"DeepInfra OpenAI transcription error ({status or 'unknown'})"
            raise RuntimeError(f"{reason}: attempts={attempt}")
        raise RuntimeError("DeepInfra OpenAI transcription failed: attempts=3")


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
