from pathlib import Path
from types import SimpleNamespace

import pytest

from app.video_shorts.services.transcription_lab import compare_words
from app.video_shorts.config import WORD_TIMING_ENGINE
from app.video_shorts.services.word_timing import Word
from app.video_shorts.services.word_timing.engine import (
    _offset_words, _windows, create_engine, normalize_language, registered_engines,
)
from app.video_shorts.services.word_timing.models import Segment, Transcript
from app.video_shorts.services.word_timing.transcribers import (
    ASSEMBLYAI_SPEECH_MODEL,
    AssemblyAITranscriber,
    DEEPINFRA_ENDPOINT,
    DEEPINFRA_OPENAI_TRANSCRIPTIONS_ENDPOINT,
    DeepInfraOpenAIWhisperTranscriber,
    DeepInfraWhisperTranscriber,
    GroqWhisperTranscriber,
    GptTranscribeTranscriber,
    PreparedAudioChunk,
    WhisperOneTranscriber,
    _map_assemblyai_response,
    _merge_chunk_transcripts,
)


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


def test_assemblyai_mapping_converts_ms_and_keeps_sentence_words_canonical():
    response = {
        "text": "Hello, World!",
        "language_code": "en",
        "speech_model_used": ASSEMBLYAI_SPEECH_MODEL,
        "words": [
            {"text": "WRONG", "start": 0, "end": 100, "confidence": 0.1},
        ],
    }
    sentences = {
        "sentences": [{
            "text": "Hello, World!",
            "start": 125,
            "end": 1425,
            "words": [
                {"text": "Hello,", "start": 125, "end": 625, "confidence": 0.98},
                {"text": "World!", "start": 700, "end": 1425, "confidence": 0.97},
            ],
        }],
    }

    transcript = _map_assemblyai_response(response, sentences)

    assert transcript.language == "en"
    assert transcript.model == "assemblyai-stt-3-7"
    assert transcript.words == [
        Word("Hello,", 0.125, 0.625, 0.98),
        Word("World!", 0.7, 1.425, 0.97),
    ]
    assert transcript.segments[0].text == "Hello, World!"
    assert transcript.segments[0].words == transcript.words


def test_assemblyai_async_flow_detects_language_and_deletes_transcript(tmp_path, monkeypatch):
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"audio")

    class Response:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class Session:
        def __init__(self):
            self.calls = []

        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            if url.endswith("/v2/upload"):
                return Response({"upload_url": "https://upload.example/audio"})
            if method == "POST" and url.endswith("/v2/transcript"):
                return Response({"id": "transcript-1"})
            if method == "GET" and url.endswith("/sentences"):
                return Response({"sentences": [{
                    "text": "Merhaba.", "start": 0, "end": 1000,
                    "words": [{"text": "Merhaba.", "start": 0, "end": 1000, "confidence": 0.99}],
                }]})
            if method == "GET":
                return Response({
                    "status": "completed", "text": "Merhaba.", "language_code": "tr",
                    "speech_model_used": ASSEMBLYAI_SPEECH_MODEL,
                })
            return Response({"status": "deleted"})

    session = Session()
    monkeypatch.setattr(
        "app.video_shorts.services.word_timing.transcribers._run_ffmpeg",
        lambda command: Path(command[-1]).write_bytes(b"flac"),
    )
    monkeypatch.setattr(
        "app.video_shorts.services.word_timing.transcribers._audio_duration",
        lambda _path: 60.0,
    )
    transcript = AssemblyAITranscriber(session, sleep_fn=lambda _seconds: None).transcribe(audio, "en")

    create_call = next(call for call in session.calls if call[0] == "POST" and call[1].endswith("/v2/transcript"))
    assert create_call[2]["json"] == {
        "audio_url": "https://upload.example/audio",
        "speech_models": ["assemblyai-stt-3-7"],
        "language_detection": True,
    }
    assert transcript.language == "tr"
    assert transcript.api_cost_usd == pytest.approx(0.21 / 60.0)
    assert any(method == "DELETE" and url.endswith("/v2/transcript/transcript-1") for method, url, _ in session.calls)


def test_groq_verbose_response_parses_words_and_segments(tmp_path, monkeypatch):
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"audio")
    response = SimpleNamespace(
        text="hello world",
        language="en",
        words=[
            SimpleNamespace(word="hello", start=0.1, end=0.4),
            SimpleNamespace(word="world", start=0.5, end=0.9),
        ],
        segments=[SimpleNamespace(text="hello world", start=0.1, end=0.9, words=[])],
    )
    client, calls = _client(response)
    transcriber = GroqWhisperTranscriber(client, model="whisper-large-v3", sleep_fn=lambda _seconds: None)
    monkeypatch.setattr(
        transcriber,
        "_prepare_chunks",
        lambda _source, _temp: [PreparedAudioChunk(audio, 0.0, 1.0)],
    )

    transcript = transcriber.transcribe(audio, "en")

    assert calls.payload["model"] == "whisper-large-v3"
    assert calls.payload["response_format"] == "verbose_json"
    assert calls.payload["timestamp_granularities"] == ["word", "segment"]
    assert transcript.words == [Word("hello", 0.1, 0.4), Word("world", 0.5, 0.9)]
    assert transcript.segments[0].words == transcript.words
    assert transcript.request_count == 1


def test_groq_chunk_merge_offsets_and_deduplicates_overlap(tmp_path):
    first = PreparedAudioChunk(tmp_path / "one.flac", 0.0, 11.0)
    second = PreparedAudioChunk(tmp_path / "two.flac", 10.0, 20.0)
    merged = _merge_chunk_transcripts(
        [
            (
                first,
                Transcript(
                    text="alpha join",
                    segments=[Segment("alpha join", 9.0, 10.9)],
                    language="en",
                    words=[Word("alpha", 9.0, 9.4), Word("join", 10.6, 10.9)],
                ),
            ),
            (
                second,
                Transcript(
                    text="join omega",
                    segments=[Segment("join omega", 0.6, 2.0)],
                    language="en",
                    words=[Word("join", 0.6, 0.9), Word("omega", 1.4, 2.0)],
                ),
            ),
        ],
        model="whisper-large-v3",
    )

    assert [word.text for word in merged.words] == ["alpha", "join", "omega"]
    assert merged.words[1].start == pytest.approx(10.6)
    assert merged.words[2].start == pytest.approx(11.4)


def test_deepinfra_native_response_mapping_and_chunk_merge(tmp_path, monkeypatch):
    first_path = tmp_path / "one.flac"
    second_path = tmp_path / "two.flac"
    first_path.write_bytes(b"one")
    second_path.write_bytes(b"two")

    class Response:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class Session:
        def __init__(self):
            self.calls = []
            self.responses = [
                {
                    "text": "Alpha join.", "language": "en",
                    "segments": [{"text": "Alpha join.", "start": 9.0, "end": 10.9}],
                    "words": [
                        {"text": "Alpha", "start": 9.0, "end": 9.4},
                        {"text": "join.", "start": 10.6, "end": 10.9},
                    ],
                },
                {
                    "text": "Join omega.", "language": "en",
                    "segments": [{"text": "Join omega.", "start": 0.6, "end": 2.0}],
                    "words": [
                        {"text": "Join", "start": 0.6, "end": 0.9},
                        {"text": "omega.", "start": 1.4, "end": 2.0},
                    ],
                },
            ]

        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            return Response(self.responses.pop(0))

    session = Session()
    transcriber = DeepInfraWhisperTranscriber(session, sleep_fn=lambda _seconds: None)
    monkeypatch.setattr(
        transcriber,
        "_prepare_chunks",
        lambda _source, _temp: [
            PreparedAudioChunk(first_path, 0.0, 11.0),
            PreparedAudioChunk(second_path, 10.0, 20.0),
        ],
    )

    transcript = transcriber.transcribe(first_path)

    assert all(method == "POST" and url == DEEPINFRA_ENDPOINT for method, url, _ in session.calls)
    assert session.calls[0][2]["files"]["audio"][2] == "audio/flac"
    assert session.calls[0][2]["data"]["chunk_level"] == "word"
    assert transcript.text == "Alpha join. Join omega."
    assert [word.text for word in transcript.words] == ["Alpha", "Join", "omega."]
    assert [word.start for word in transcript.words] == pytest.approx([9.0, 10.6, 11.4])
    assert sum(len(segment.words) for segment in transcript.segments) == len(transcript.words)
    assert transcript.api_cost_usd == pytest.approx(20.0 / 60.0 * 0.00045)


def test_deepinfra_openai_requests_verbose_word_and_segment_timestamps(tmp_path):
    audio = tmp_path / "clip.flac"
    audio.write_bytes(b"audio")

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {
                "text": "Hello world.",
                "language": "en",
                "segments": [{"text": "Hello world.", "start": 0.0, "end": 1.0}],
                "words": [
                    {"word": "Hello", "start": 0.0, "end": 0.4},
                    {"word": "world.", "start": 0.5, "end": 1.0},
                ],
            }

    class Session:
        def __init__(self):
            self.call = None

        def request(self, method, url, **kwargs):
            self.call = (method, url, kwargs)
            return Response()

    session = Session()
    transcriber = DeepInfraOpenAIWhisperTranscriber(
        session, sleep_fn=lambda _seconds: None,
    )
    response, attempts = transcriber._request_chunk(audio, "en")

    assert attempts == 1
    assert response["words"][1]["end"] == 1.0
    method, url, kwargs = session.call
    assert method == "POST"
    assert url == DEEPINFRA_OPENAI_TRANSCRIPTIONS_ENDPOINT
    assert kwargs["files"]["file"][2] == "audio/flac"
    assert ("response_format", "verbose_json") in kwargs["data"]
    assert kwargs["data"].count(("timestamp_granularities[]", "word")) == 1
    assert kwargs["data"].count(("timestamp_granularities[]", "segment")) == 1


def test_deepinfra_balance_error_is_clear(tmp_path):
    audio = tmp_path / "clip.flac"
    audio.write_bytes(b"audio")

    class Session:
        def request(self, *_args, **_kwargs):
            return SimpleNamespace(status_code=402)

    transcriber = DeepInfraWhisperTranscriber(Session(), sleep_fn=lambda _seconds: None)
    with pytest.raises(RuntimeError, match="DeepInfra balance empty"):
        transcriber._request_chunk(audio, None)


def test_deepinfra_retries_429_and_5xx(tmp_path):
    audio = tmp_path / "clip.flac"
    audio.write_bytes(b"audio")

    class Response:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self.payload = payload or {}

        def json(self):
            return self.payload

    class Session:
        def __init__(self):
            self.responses = [Response(429), Response(503), Response(200, {"text": "ok"})]

        def request(self, *_args, **_kwargs):
            return self.responses.pop(0)

    sleeps = []
    transcriber = DeepInfraWhisperTranscriber(
        Session(), sleep_fn=lambda seconds: sleeps.append(seconds),
    )
    response, attempts = transcriber._request_chunk(audio, None)

    assert response["text"] == "ok"
    assert attempts == 3
    assert sleeps == [1.0, 2.0]


def test_groq_retries_429_up_to_three_requests(tmp_path):
    audio = tmp_path / "clip.flac"
    audio.write_bytes(b"audio")
    response = SimpleNamespace(text="ok", language="en", words=[], segments=[])

    class RateLimitError(Exception):
        status_code = 429

    class RetryTranscriptions:
        calls = 0

        def create(self, **_payload):
            self.calls += 1
            if self.calls < 3:
                raise RateLimitError()
            return response

    api = RetryTranscriptions()
    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=api))
    sleeps = []
    transcriber = GroqWhisperTranscriber(
        client,
        model="whisper-large-v3-turbo",
        sleep_fn=lambda seconds: sleeps.append(seconds),
    )

    result, attempts = transcriber._request_chunk(audio, "en")

    assert result is response
    assert attempts == 3
    assert api.calls == 3
    assert sleeps == [1.0, 2.0]


def test_groq_final_rate_limit_error_is_clear(tmp_path):
    audio = tmp_path / "clip.flac"
    audio.write_bytes(b"audio")

    class RateLimitError(Exception):
        status_code = 429

    class AlwaysLimited:
        calls = 0

        def create(self, **_payload):
            self.calls += 1
            raise RateLimitError()

    api = AlwaysLimited()
    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=api))
    transcriber = GroqWhisperTranscriber(
        client,
        model="whisper-large-v3",
        sleep_fn=lambda _seconds: None,
    )

    with pytest.raises(RuntimeError, match="groq rate limit.*attempts=3"):
        transcriber._request_chunk(audio, "en")
    assert api.calls == 3


def test_clip_windows_are_padded_clamped_and_mapped_to_source_time():
    windows = _windows([{"start": 5, "end": 10}, {"start": 90, "end": 99}], 100, 12)
    assert windows == [
        {"start": 5.0, "end": 10.0, "process_start": 0.0, "process_end": 22.0},
        {"start": 90.0, "end": 99.0, "process_start": 78.0, "process_end": 100},
    ]
    assert _offset_words([Word("inside", 13, 14), Word("outside", 25, 26)], 78, windows[1]) == [Word("inside", 91, 92, None)]


def test_factory_default_and_comparison_metrics():
    assert create_engine("whisper1", client=object()).name == "whisper1"
    assert create_engine("groq_v3", client=object()).name == "groq_v3"
    assert create_engine("groq_turbo", client=object()).name == "groq_turbo"
    assert create_engine("assemblyai", client=object()).name == "assemblyai"
    assert create_engine("deepinfra_v3", client=object()).name == "deepinfra_v3"
    assert create_engine("deepinfra_v3_openai", client=object()).name == "deepinfra_v3_openai"
    assert {"groq_v3", "groq_turbo", "assemblyai", "deepinfra_v3", "deepinfra_v3_openai"}.issubset(set(registered_engines()))
    assert WORD_TIMING_ENGINE == "whisper1"
    metrics = compare_words([Word("hello", 1, 2)], [Word("hello", 1.1, 2.2)], {"start": 1, "end": 2})
    assert metrics["wer"] == 0
    assert metrics["word_delta_max_ms"] == pytest.approx(100)
    assert normalize_language("english") == "en"
    assert normalize_language("hi-IN") == "hi"
