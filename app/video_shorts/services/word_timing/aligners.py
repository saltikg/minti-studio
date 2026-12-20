from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from pathlib import Path

from .models import Word


def audio_duration(path: str | Path) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return max(0.0, float(proc.stdout.strip()))


class Aligner(ABC):
    name = "aligner"

    def __init__(self) -> None:
        self.last_metrics: dict[str, float] = {}

    @abstractmethod
    def align(self, audio_path: str | Path, text: str, language: str) -> list[Word]:
        raise NotImplementedError


class WhisperXAligner(Aligner):
    """Lazy, CPU-only wav2vec2 alignment. whisperx is an optional lab dependency."""

    name = "whisperx"

    def align(self, audio_path: str | Path, text: str, language: str) -> list[Word]:
        return self._run_isolated(audio_path, text, language, self.name)

    def _run_isolated(self, audio_path: str | Path, text: str, language: str, engine: str) -> list[Word]:
        runner = Path(__file__).with_name("alignment_runner.py")
        python = os.getenv("WORD_TIMING_ALIGN_PYTHON", str(Path.cwd() / ".word-timing-venv" / "bin" / "python"))
        if not Path(python).is_file():
            raise RuntimeError("Alignment environment is missing; run scripts/install_transcription_lab_alignment.sh")
        proc = subprocess.run(
            [python, str(runner), engine, str(audio_path), language or "en"], input=text,
            capture_output=True, text=True, check=True,
        )
        marker = "WORD_TIMING_JSON="
        payload_line = next((line[len(marker):] for line in reversed(proc.stdout.splitlines()) if line.startswith(marker)), "")
        if not payload_line:
            raise RuntimeError(f"{engine} returned no alignment payload: {proc.stderr[-2000:]}")
        payload = json.loads(payload_line)
        self.last_metrics = payload.get("metrics") or {}
        return _aligned_words(payload.get("words") or [])


class CtcForcedAligner(Aligner):
    """MMS forced alignment, including Hindi, loaded only when this engine runs."""

    name = "mms_ctc"

    def align(self, audio_path: str | Path, text: str, language: str) -> list[Word]:
        return WhisperXAligner._run_isolated(self, audio_path, text, language, self.name)


def _aligned_words(items: list[dict]) -> list[Word]:
    words: list[Word] = []
    for item in items or []:
        try:
            token = str(item.get("word") or item.get("text") or item.get("label") or "").strip()
            if token:
                words.append(Word(token, float(item["start"]), float(item["end"]), item.get("score")))
        except (KeyError, TypeError, ValueError):
            continue
    return words
