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
    assert captured["force_keyframes_at_cuts"] is True
    assert worker._demo_download_section_seconds("discovery_demo", 3600) == 900.0


def test_customer_download_is_unchanged(monkeypatch):
    captured = {}
    _fake_downloader(monkeypatch, captured)

    path = worker._download_youtube_video("https://youtube.test/watch?v=customer", "customer")

    assert path.is_file()
    assert "download_ranges" not in captured
    assert "force_keyframes_at_cuts" not in captured
    assert worker._demo_download_section_seconds("customer", 3600) is None
    assert worker._demo_download_section_seconds("discovery_demo", 14 * 60) is None


def test_demo_partial_failure_falls_back_to_full_download(monkeypatch, tmp_path):
    calls = []
    full_path = tmp_path / "full.mp4"
    full_path.write_bytes(b"full")

    def download(*_args, section_end_seconds=None, **_kwargs):
        calls.append(section_end_seconds)
        if section_end_seconds is not None:
            raise RuntimeError("section failed")
        return full_path

    monkeypatch.setattr(worker, "_download_youtube_video", download)
    app = SimpleNamespace(logger=SimpleNamespace(warning=lambda *_args, **_kwargs: None, info=lambda *_args, **_kwargs: None))

    path, partial_used, fallback_used = worker._download_youtube_video_for_ingest(
        app, "https://youtube.test/watch?v=fallback", "fallback", demo_section_seconds=900
    )

    assert path == full_path
    assert calls == [900, 900, None]
    assert partial_used is False
    assert fallback_used is True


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
