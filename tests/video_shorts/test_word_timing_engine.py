from types import SimpleNamespace

import pytest

from app.video_shorts.services.transcription_lab import compare_words
from app.video_shorts.services.word_timing import Word
from app.video_shorts.services.word_timing.engine import _offset_words, _windows, create_engine, normalize_language
from app.video_shorts.services.word_timing.transcribers import GptTranscribeTranscriber, WhisperOneTranscriber


class _Transcriptions:
    def __init__(self, response):
        self.response = response
        self.payload = None

    def create(self, **payload):
        self.payload = payload
        return self.response


def _client(response):
    transcriptions = _Transcriptions(response)
    return SimpleNamespace(audio=SimpleNamespace(transcriptions=transcriptions)), transcriptions


def test_whisper_one_requests_real_word_and_segment_timestamps(tmp_path):
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"audio")
    response = SimpleNamespace(
        text="hello world", language="en",
        words=[SimpleNamespace(word="hello", start=1.0, end=1.4), SimpleNamespace(word="world", start=1.5, end=2.0)],
        segments=[SimpleNamespace(text="hello world", start=1.0, end=2.0, words=[])],
    )
    client, calls = _client(response)
    transcript = WhisperOneTranscriber(client).transcribe(audio, "en")
    assert calls.payload["model"] == "whisper-1"
    assert calls.payload["timestamp_granularities"] == ["segment", "word"]
    assert [word.text for word in transcript.words] == ["hello", "world"]


def test_gpt_transcribe_does_not_claim_word_timestamps(tmp_path):
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"audio")
    client, calls = _client(SimpleNamespace(text="hello", language="en"))
    transcript = GptTranscribeTranscriber(client).transcribe(audio)
    assert calls.payload["model"] == "gpt-transcribe"
    assert "timestamp_granularities" not in calls.payload
    assert transcript.words == []


def test_clip_windows_are_padded_clamped_and_mapped_to_source_time():
    windows = _windows([{"start": 5, "end": 10}, {"start": 90, "end": 99}], 100, 12)
    assert windows == [
        {"start": 5.0, "end": 10.0, "process_start": 0.0, "process_end": 22.0},
        {"start": 90.0, "end": 99.0, "process_start": 78.0, "process_end": 100},
    ]
    assert _offset_words([Word("inside", 13, 14), Word("outside", 25, 26)], 78, windows[1]) == [Word("inside", 91, 92, None)]


def test_factory_default_and_comparison_metrics():
    assert create_engine("whisper1", client=object()).name == "whisper1"
    metrics = compare_words([Word("hello", 1, 2)], [Word("hello", 1.1, 2.2)], {"start": 1, "end": 2})
    assert metrics["wer"] == 0
    assert metrics["word_delta_max_ms"] == pytest.approx(200)
    assert normalize_language("english") == "en"
    assert normalize_language("hi-IN") == "hi"
