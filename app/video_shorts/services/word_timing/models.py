from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class Word:
    text: str
    start: float
    end: float
    confidence: Optional[float] = None


@dataclass(frozen=True)
class Segment:
    text: str
    start: float
    end: float
    words: list[Word] = field(default_factory=list)


@dataclass
class Transcript:
    text: str
    segments: list[Segment]
    language: str = ""
    words: list[Word] = field(default_factory=list)
    model: str = ""
    runtime_seconds: float = 0.0
    api_cost_usd: float = 0.0
    audio_seconds: float = 0.0
    request_count: int = 1


@dataclass
class WordTimeline:
    words: list[Word]
    segments: list[Segment]
    language: str
    engine_name: str
    timings: dict[str, float] = field(default_factory=dict)
    costs: dict[str, float] = field(default_factory=dict)
    resources: dict[str, float] = field(default_factory=dict)
    windows: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
