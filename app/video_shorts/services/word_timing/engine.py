from __future__ import annotations

import resource
import logging
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

from .aligners import Aligner, CtcForcedAligner, WhisperXAligner, audio_duration
from .models import Segment, Word, WordTimeline
from .transcribers import (
    AssemblyAITranscriber,
    DeepInfraOpenAIWhisperTranscriber,
    DeepInfraWhisperTranscriber,
    GroqWhisperTranscriber,
    GptTranscribeTranscriber,
    Transcriber,
    WhisperOneTranscriber,
)


logger = logging.getLogger(__name__)


LANGUAGE_CODES = {
    "english": "en", "hindi": "hi", "spanish": "es", "french": "fr", "german": "de",
    "italian": "it", "portuguese": "pt", "turkish": "tr", "arabic": "ar", "russian": "ru",
    "japanese": "ja", "korean": "ko", "chinese": "zh",
}


class WordTimingEngine:
    def __init__(self, transcriber: Transcriber, aligner: Aligner | None = None, *, name: str | None = None):
        self.transcriber, self.aligner = transcriber, aligner
        self.name = name or transcriber.name

    def build(
        self, audio_path: str | Path, clip_windows: Iterable[Any] | None = None,
        padding_s: float = 12, *, language_hint: str | None = None,
    ) -> WordTimeline:
        source = Path(audio_path)
        windows = _windows(clip_windows, audio_duration(source), padding_s)
        all_words: list[Word] = []
        all_segments: list[Segment] = []
        runtime = api_cost = audio_seconds = align_cpu = alignment_peak_ram = 0.0
        request_count = 0
        peak_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        cpu_before = _cpu_seconds()
        language = normalize_language(language_hint)
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="word_timing_") as temp_dir:
            for index, window in enumerate(windows):
                part = Path(temp_dir) / f"window_{index}.wav"
                subprocess.run([
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-ss", str(window["process_start"]),
                    "-to", str(window["process_end"]), "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-y", str(part),
                ], check=True)
                transcript = self.transcriber.transcribe(part, language or None)
                part_seconds = audio_duration(part)
                transcript.audio_seconds = part_seconds
                transcript.api_cost_usd = self.transcriber.estimated_cost(
                    part_seconds, transcript.request_count,
                )
                language = normalize_language(transcript.language or language)
                words = transcript.words
                if self.aligner:
                    words = self.aligner.align(part, transcript.text, language or "en")
                    align_cpu += self.aligner.last_metrics.get("cpu_seconds", 0.0)
                    alignment_peak_ram = max(alignment_peak_ram, self.aligner.last_metrics.get("peak_ram_kb", 0.0))
                offset = window["process_start"]
                all_words.extend(_offset_words(words, offset, window))
                all_segments.extend(_offset_segments(transcript.segments, offset, window))
                runtime += transcript.runtime_seconds
                api_cost += transcript.api_cost_usd
                audio_seconds += part_seconds
                request_count += int(transcript.request_count or 1)
        peak_after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        timeline = WordTimeline(
            words=all_words, segments=all_segments, language=language, engine_name=self.name,
            timings={"wall_seconds": time.monotonic() - started, "transcription_seconds": runtime, "audio_seconds": audio_seconds, "request_count": float(request_count)},
            costs={"api_usd": api_cost}, resources={"cpu_seconds": max(0.0, _cpu_seconds() - cpu_before), "alignment_cpu_seconds": align_cpu, "alignment_peak_ram_kb": alignment_peak_ram, "app_peak_ram_delta_kb": max(0.0, peak_after - peak_before)},
            windows=windows,
        )
        logger.info(
            "Word timing run engine=%s model=%s audio_minutes=%.3f wall_seconds=%.3f "
            "request_count=%s estimated_cost_usd=%.6f",
            self.name,
            getattr(self.transcriber, "model", self.transcriber.name),
            audio_seconds / 60.0,
            timeline.timings["wall_seconds"],
            request_count,
            api_cost,
        )
        return timeline


def create_engine(name: str, *, client: Any = None, aligner: str | None = None) -> WordTimingEngine:
    normalized = (name or "whisper1").strip().lower()
    if normalized == "whisper1":
        return WordTimingEngine(WhisperOneTranscriber(client), name="whisper1")
    if normalized in {"gpt_transcribe+align", "gpt-transcribe+align"}:
        selected: Aligner = CtcForcedAligner() if aligner == "mms_ctc" else WhisperXAligner()
        return WordTimingEngine(GptTranscribeTranscriber(client), selected, name="gpt_transcribe+align")
    if normalized == "groq_v3":
        return WordTimingEngine(
            GroqWhisperTranscriber(client, model="whisper-large-v3"),
            name="groq_v3",
        )
    if normalized == "groq_turbo":
        return WordTimingEngine(
            GroqWhisperTranscriber(client, model="whisper-large-v3-turbo"),
            name="groq_turbo",
        )
    if normalized == "assemblyai":
        return WordTimingEngine(AssemblyAITranscriber(client), name="assemblyai")
    if normalized == "deepinfra_v3":
        return WordTimingEngine(DeepInfraWhisperTranscriber(client), name="deepinfra_v3")
    if normalized == "deepinfra_v3_openai":
        return WordTimingEngine(
            DeepInfraOpenAIWhisperTranscriber(client),
            name="deepinfra_v3_openai",
        )
    raise ValueError(f"Unknown word timing engine: {name}")


def registered_engines() -> tuple[str, ...]:
    return (
        "whisper1", "gpt_transcribe+align", "groq_v3", "groq_turbo",
        "assemblyai", "deepinfra_v3", "deepinfra_v3_openai",
    )


def _cpu_seconds() -> float:
    own = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime


def normalize_language(value: str | None) -> str:
    normalized = str(value or "").strip().lower().replace("_", "-")
    return LANGUAGE_CODES.get(normalized, normalized.split("-")[0] if len(normalized) > 2 and "-" in normalized else normalized)


def _windows(raw: Iterable[Any] | None, duration: float, padding: float) -> list[dict[str, float]]:
    if not raw:
        raw = [{"start": 0.0, "end": duration}]
    result = []
    for item in raw:
        start = float(item.get("start", 0) if isinstance(item, dict) else item[0])
        end = float(item.get("end", 0) if isinstance(item, dict) else item[1])
        if end <= start:
            continue
        result.append({"start": start, "end": end, "process_start": max(0.0, start - padding), "process_end": min(duration, end + padding)})
    return result


def _offset_words(words: list[Word], offset: float, window: dict[str, float]) -> list[Word]:
    return [Word(w.text, w.start + offset, w.end + offset, w.confidence) for w in words if w.end + offset >= window["start"] and w.start + offset <= window["end"]]


def _offset_segments(segments: list[Segment], offset: float, window: dict[str, float]) -> list[Segment]:
    return [Segment(s.text, s.start + offset, s.end + offset, _offset_words(s.words, offset, window)) for s in segments if s.end + offset >= window["start"] and s.start + offset <= window["end"]]
