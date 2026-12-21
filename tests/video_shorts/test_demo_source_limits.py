from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys

from app.video_shorts import worker
from app.video_shorts.routes import generation


def _fake_downloader(monkeypatch, captured):
    class YoutubeDL:
        def __init__(self, options):
            captured.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, _urls):
            Path(captured["outtmpl"].replace("%(ext)s", "mp4")).write_bytes(b"video")

    utils = ModuleType("yt_dlp.utils")
    utils.download_range_func = lambda _chapters, ranges: ("ranges", ranges)
    monkeypatch.setitem(sys.modules, "yt_dlp.utils", utils)
    monkeypatch.setattr(worker, "yt_dlp", SimpleNamespace(YoutubeDL=YoutubeDL))
    monkeypatch.delenv("INGEST_PROXY_URL", raising=False)
    monkeypatch.delenv("INGEST_PROXY_COOKIES", raising=False)


def test_demo_download_uses_first_fifteen_minutes(monkeypatch):
    captured = {}
    _fake_downloader(monkeypatch, captured)

    path = worker._download_youtube_video(
        "https://youtube.test/watch?v=demo123", "demo123", section_end_seconds=15 * 60
    )

    assert path.is_file()
    assert captured["download_ranges"] == ("ranges", [(0, 900.0)])
    assert captured["force_keyframes_at_cuts"] is False
    assert "http_headers" not in captured
    assert worker._demo_download_section_seconds("discovery_demo", 3600) == 900.0


def test_customer_download_is_unchanged(monkeypatch):
    captured = {}
    _fake_downloader(monkeypatch, captured)

    path = worker._download_youtube_video("https://youtube.test/watch?v=customer", "customer")

    assert path.is_file()
    assert "download_ranges" not in captured
    assert "force_keyframes_at_cuts" not in captured
    assert "http_headers" not in captured
    assert "external_downloader_args" not in captured
    assert worker._demo_download_section_seconds("customer", 3600) is None
    assert worker._demo_download_section_seconds("discovery_demo", 14 * 60) is None


def test_demo_partial_failure_falls_back_to_full_download(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "DEMO_PARTIAL_DOWNLOAD_ENABLED", True)
    calls = []
    full_path = tmp_path / "full.mp4"
    full_path.write_bytes(b"full")

    def download(*_args, section_end_seconds=None, **_kwargs):
        calls.append(section_end_seconds)
        if section_end_seconds is not None:
            raise RuntimeError("section failed")
        return full_path

    monkeypatch.setattr(worker, "_download_youtube_video", download)
    trimmed_path = tmp_path / "trimmed.mp4"
    trimmed_path.write_bytes(b"trimmed")
    monkeypatch.setattr(worker, "_trim_demo_source_stream_copy", lambda *_args, **_kwargs: trimmed_path)
    monkeypatch.setattr(worker, "_cleanup_download_path", lambda *_args, **_kwargs: None)
    app = SimpleNamespace(logger=SimpleNamespace(warning=lambda *_args, **_kwargs: None, info=lambda *_args, **_kwargs: None))

    path, partial_used, fallback_used, metrics = worker._download_youtube_video_for_ingest(
        app, "https://youtube.test/watch?v=fallback", "fallback", demo_section_seconds=900
    )

    assert path == trimmed_path
    assert calls == [900, 900, 900, 900, 900, None]
    assert partial_used is False
    assert fallback_used is True
    assert metrics["download_path"] == "full_fallback_trimmed"
    assert metrics["failure_reason"] == "runtimeerror"


def test_demo_partial_hardens_ffmpeg_inputs_without_exposing_proxy_arg(monkeypatch):
    captured = {}
    _fake_downloader(monkeypatch, captured)
    monkeypatch.setenv("INGEST_PROXY_URL", "http://proxy.test:8000")
    monkeypatch.setattr(worker, "_inject_sessid", lambda proxy_url, _session_id: proxy_url)
    monkeypatch.setattr(worker, "_log_exit_ip", lambda *_args, **_kwargs: None)

    worker._download_youtube_video(
        "https://youtube.test/watch?v=demo-proxy",
        "demo-proxy",
        section_end_seconds=900,
    )

    ffmpeg_args = captured["external_downloader_args"]
    assert ffmpeg_args["ffmpeg_i1"] == ["-http_persistent", "0"]
    assert ffmpeg_args["ffmpeg_i"] == [
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
    ]
    assert all("proxy" not in value for values in ffmpeg_args.values() for value in values)
    assert "http_headers" not in captured


def test_demo_partial_success_records_path_and_proxy_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "DEMO_PARTIAL_DOWNLOAD_ENABLED", True)
    partial_path = tmp_path / "partial.mp4"
    partial_path.write_bytes(b"partial")

    def download(*_args, section_end_seconds=None, metrics_out=None, **_kwargs):
        assert section_end_seconds == 900
        metrics_out["proxy_bytes_downloaded"] = 12345
        return partial_path

    monkeypatch.setattr(worker, "_download_youtube_video", download)
    app = SimpleNamespace(logger=SimpleNamespace(warning=lambda *_args, **_kwargs: None, info=lambda *_args, **_kwargs: None))

    path, partial_used, fallback_used, metrics = worker._download_youtube_video_for_ingest(
        app, "https://youtube.test/watch?v=partial", "partial", demo_section_seconds=900
    )

    assert path == partial_path
    assert partial_used is True
    assert fallback_used is False
    assert metrics["download_path"] == "partial"
    assert metrics["proxy_bytes_downloaded"] == 12345


def test_demo_defaults_to_full_download_then_trim_without_partial_attempt(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "DEMO_PARTIAL_DOWNLOAD_ENABLED", False)
    calls = []
    source_path = tmp_path / "full.mp4"
    source_path.write_bytes(b"full")
    trimmed_path = tmp_path / "trimmed.mp4"
    trimmed_path.write_bytes(b"trimmed")

    def download(*_args, section_end_seconds=None, metrics_out=None, **_kwargs):
        calls.append(section_end_seconds)
        metrics_out["proxy_bytes_downloaded"] = 45678
        return source_path

    trim_calls = []

    def trim(path, *, max_seconds, video_id):
        trim_calls.append((path, max_seconds, video_id))
        return trimmed_path

    monkeypatch.setattr(worker, "_download_youtube_video", download)
    monkeypatch.setattr(worker, "_trim_demo_source_stream_copy", trim)
    monkeypatch.setattr(worker, "_cleanup_download_path", lambda *_args, **_kwargs: None)
    app = SimpleNamespace(logger=SimpleNamespace(warning=lambda *_args, **_kwargs: None, info=lambda *_args, **_kwargs: None))

    path, partial_used, fallback_used, metrics = worker._download_youtube_video_for_ingest(
        app, "https://youtube.test/watch?v=full-only", "full-only", demo_section_seconds=900
    )

    assert path == trimmed_path
    assert calls == [None]
    assert trim_calls == [(source_path, 900.0, "full-only")]
    assert partial_used is False
    assert fallback_used is False
    assert metrics["download_path"] == "full_trimmed"
    assert metrics["proxy_bytes_downloaded"] == 45678


def test_demo_transcription_duration_is_capped_at_fifteen_minutes():
    assert worker._demo_effective_duration_seconds(901.5, 3600, 900) == 900.0
    assert worker._demo_effective_duration_seconds(840, 3600, 900) == 840.0
    assert worker._demo_effective_duration_seconds(None, 3600, 900) == 900.0
    assert worker._demo_effective_duration_seconds(3600, 3600, None) == 3600.0


def test_customer_ingest_bot_check_alerts_immediately(monkeypatch):
    sent = []
    monkeypatch.setattr(
        worker,
        "send_discovery_alert_once",
        lambda key, reason, summary: sent.append((key, reason, summary)) or True,
    )
    job = {
        "id": "customer-job-1",
        "type": worker.JOB_TYPE_INGEST_YOUTUBE,
        "attempts": 1,
        "payload": {
            "job_origin": worker.render_jobs.CUSTOMER_JOB_ORIGIN,
            "video_id": "safe-video-id",
            "video_pk": 123,
        },
    }

    assert worker._alert_customer_ingest_bot_check(
        job, RuntimeError("Sign in to confirm you're not a bot")
    ) is True
    assert sent[0][0] == "customer_ingest_bot_check:customer-job-1"
    assert sent[0][1] == "customer_ingest_youtube_bot_check"
    assert sent[0][2]["video_pk"] == "123"
    assert "error" not in sent[0][2]


def test_discovery_demo_bot_check_does_not_send_customer_alert(monkeypatch):
    monkeypatch.setattr(
        worker,
        "send_discovery_alert_once",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not alert")),
    )

    assert worker._alert_customer_ingest_bot_check(
        {
            "id": "demo-job",
            "type": worker.JOB_TYPE_INGEST_YOUTUBE,
            "payload": {"job_origin": "discovery_demo"},
        },
        RuntimeError("Sign in to confirm you're not a bot"),
    ) is False


def test_demo_fallback_trim_is_stream_copy(monkeypatch, tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    captured = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        Path(command[-1]).write_bytes(b"trimmed")

    monkeypatch.setattr(worker.subprocess, "run", run)
    output = worker._trim_demo_source_stream_copy(source, max_seconds=900, video_id="trim-test")

    assert output.read_bytes() == b"trimmed"
    assert captured["command"][captured["command"].index("-t") + 1] == "900.0"
    assert captured["command"][captured["command"].index("-c") + 1] == "copy"


def test_demo_planning_and_selection_are_capped_at_three(monkeypatch):
    entries = [
        {"plan_index": index, "origin": "ai", "status": "pending", "score": 100 - index}
        for index in range(1, 7)
    ]
    written = []
    monkeypatch.setattr(generation, "_load_plan_entries", lambda *_args, **_kwargs: entries)
    monkeypatch.setattr(generation, "_write_plan_entries", lambda *_args, **_kwargs: written.append(True))

    _all_entries, selected = generation._plan_entries_with_selection(
        "video", video_pk=1, owner_user_id="owner", brand_id="brand", limit=3
    )

    assert len(selected) == 3
    assert len([entry for entry in entries if entry.get("selected_for_generation")]) == 3
    assert generation._discovery_demo_plan_options() == {
        "suggestion_limit": 3,
        "target_clip_count": 3,
        "max_source_seconds": 900,
    }
    assert written == [True]
