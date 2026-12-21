from app.video_shorts.config import WORD_TIMING_ENGINE

from .aligners import Aligner, CtcForcedAligner, WhisperXAligner
from .engine import WordTimingEngine, create_engine, registered_engines
from .models import Segment, Transcript, Word, WordTimeline
from .transcribers import AssemblyAITranscriber, DeepInfraWhisperTranscriber, GroqWhisperTranscriber, GptTranscribeTranscriber, Transcriber, WhisperOneTranscriber


def configured_engine(**kwargs):
    return create_engine(WORD_TIMING_ENGINE, **kwargs)


__all__ = [
    "Aligner", "AssemblyAITranscriber", "CtcForcedAligner", "DeepInfraWhisperTranscriber", "GroqWhisperTranscriber", "GptTranscribeTranscriber", "Segment", "Transcript",
    "Transcriber", "WhisperOneTranscriber", "WhisperXAligner", "Word", "WordTimeline",
    "WordTimingEngine", "configured_engine", "create_engine", "registered_engines",
]
