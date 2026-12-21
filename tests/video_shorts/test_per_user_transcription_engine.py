from pathlib import Path
from types import SimpleNamespace

import pytest

from app.video_shorts.services import transcript_service
from app.video_shorts.services import transcription_engines


class _ResultConn:
    def __init__(self, value):
        self.value = value

    def execute(self, _sql, _params):
        return self

    def fetchone(self):
        return (self.value,) if self.value is not ... else None


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(None, "whisper1"), ("whisper1", "whisper1"), ("groq_v3", "groq_v3"), ("groq_turbo", "groq_turbo"), ("assemblyai", "assemblyai"), ("deepinfra_v3", "deepinfra_v3")],
)
def test_user_engine_override_resolves_and_null_uses_global(monkeypatch, stored, expected):
    monkeypatch.setattr(transcription_engines, "WORD_TIMING_ENGINE", "whisper1")
    assert transcription_engines.resolve_transcription_engine(
        _ResultConn(stored),
        "owner-1",
    ) == expected


def test_other_user_and_discovery_demo_are_unaffected(monkeypatch):
    monkeypatch.setattr(transcription_engines, "WORD_TIMING_ENGINE", "whisper1")
    assert transcription_engines.resolve_transcription_engine(_ResultConn(None), "other-user") == "whisper1"
    assert transcription_engines.resolve_transcription_engine(
        _ResultConn("groq_v3"),
        "discovery-owner",
        job_origin="discovery_demo",
    ) == "whisper1"


def test_assemblyai_uses_provider_language_detection(monkeypatch, tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    segment = SimpleNamespace(
        text="Merhaba.", start=0.0, end=1.0,
        words=[SimpleNamespace(text="Merhaba.", start=0.0, end=1.0, confidence=0.99)],
    )
    engine = SimpleNamespace(build=lambda *_args, **_kwargs: SimpleNamespace(
        language="tr",
        segments=[segment],
    ))
    monkeypatch.setattr(transcript_service, "create_engine", lambda name: engine)
    monkeypatch.setattr(
        transcript_service,
        "_detect_primary_audio_language",
        lambda _path: pytest.fail("AssemblyAI must perform automatic language detection"),
    )

    text, segments = transcript_service._transcribe_with_word_timing_engine(
        source,
        engine_name="assemblyai",
        spoken_language="auto",
    )

    assert text == "Merhaba."
    assert segments[0]["lang"] == "tr"


def test_transcribe_for_brand_uses_selected_engine_and_records_it(monkeypatch, tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")

    class _Conn:
        def close(self):
            pass

    recorded = []
    recorded_languages = []
    segment = {"start": 0.0, "end": 1.0, "lang": "en", "text": "hello", "words": []}
    monkeypatch.setattr(transcript_service, "get_db_readonly", lambda: _Conn())
    monkeypatch.setattr(
        "app.video_shorts.services.brands.get_brand_language_settings",
        lambda _conn, _brand_id: {"spoken_language": "en", "caption_language": "same"},
    )
    monkeypatch.setattr(transcript_service, "resolve_transcription_engine", lambda *_args, **_kwargs: "groq_v3")
    monkeypatch.setattr(
        transcript_service,
        "_record_transcription_engine_used",
        lambda **kwargs: recorded.append(kwargs),
    )
    monkeypatch.setattr(
        transcript_service,
        "_record_transcription_detected_language",
        lambda **kwargs: recorded_languages.append(kwargs),
    )
    monkeypatch.setattr(
        transcript_service,
        "_transcribe_with_word_timing_engine",
        lambda *_args, **_kwargs: ("hello", [segment]),
    )
    monkeypatch.setattr(
        transcript_service,
        "_transcribe_with_whisper",
        lambda *_args, **_kwargs: pytest.fail("whisper1 must not run for the selected Groq owner"),
    )

    tracks = transcript_service.transcribe_for_brand(
        Path(source),
        video_id="video-1",
        brand_id="brand-1",
        owner_user_id="owner-1",
        video_pk=123,
        job_id="job-1",
    )

    assert tracks["engine_used"] == "groq_v3"
    assert tracks["segments"] == [segment]
    assert recorded == [{
        "engine_used": "groq_v3",
        "video_id": "video-1",
        "owner_user_id": "owner-1",
        "video_pk": 123,
        "job_id": "job-1",
    }]
    assert recorded_languages == [{"job_id": "job-1", "detected_language": "en"}]


def test_engine_used_is_saved_on_video_and_job(monkeypatch):
    class _WriteConn:
        def __init__(self):
            self.statements = []
            self.committed = False
            self.closed = False

        def execute(self, sql, params):
            self.statements.append((" ".join(sql.split()), list(params)))
            return self

        def commit(self):
            self.committed = True

        def close(self):
            self.closed = True

    conn = _WriteConn()
    monkeypatch.setattr(transcript_service, "get_db", lambda: conn)

    transcript_service._record_transcription_engine_used(
        engine_used="groq_v3",
        video_id="video-1",
        owner_user_id="owner-1",
        video_pk=123,
        job_id="job-1",
    )

    assert any("UPDATE youtube_videos SET engine_used" in sql for sql, _params in conn.statements)
    assert any("UPDATE shorts_render_jobs SET engine_used" in sql for sql, _params in conn.statements)
    assert conn.committed and conn.closed


def test_detected_language_is_saved_on_job(monkeypatch):
    class _WriteConn:
        def __init__(self):
            self.statements = []
            self.committed = False

        def execute(self, sql, params):
            self.statements.append((" ".join(sql.split()), list(params)))
            return self

        def commit(self):
            self.committed = True

        def close(self):
            pass

    conn = _WriteConn()
    monkeypatch.setattr(transcript_service, "get_db", lambda: conn)

    transcript_service._record_transcription_detected_language(
        job_id="job-1",
        detected_language="TR",
    )

    assert conn.statements == [(
        "UPDATE shorts_render_jobs SET detected_language = ? WHERE id = ?",
        ["tr", "job-1"],
    )]
    assert conn.committed
