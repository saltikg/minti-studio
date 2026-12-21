from __future__ import annotations

import json
import os
import signal
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from app.video_shorts import worker
from app.video_shorts.services import discovery_health, media_utils


def test_scheduled_source_cache_eviction_is_lru_and_preserves_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(media_utils, "SOURCE_CACHE_DIR", tmp_path)
    monkeypatch.setattr(media_utils, "SOURCE_CACHE_MAX_GB", 1)
    monkeypatch.setattr(media_utils, "_SOURCE_CACHE_LOW_FREE_TARGET_BYTES", 0)
    monkeypatch.setattr(
        media_utils.shutil,
        "disk_usage",
        lambda _path: shutil._ntuple_diskusage(total=100, used=86, free=14),
    )
    old = tmp_path / "old.mp4"
    new = tmp_path / "new.mp4"
    leased = tmp_path / "leased.mp4"
    for path in (old, new, leased):
        path.write_bytes(path.name.encode())
    now = time.time()
    os.utime(old, (now - 300, now - 300))
    os.utime(new, (now - 200, now - 200))
    os.utime(leased, (now - 400, now - 400))
    leases = tmp_path / ".leases"
    leases.mkdir()
    (leases / "active.lease").write_text(
        json.dumps({"pid": os.getpid(), "path": str(leased), "created_at": now})
    )

    preview = media_utils.evict_source_cache(dry_run=True)
    assert preview["removed"] == [str(old), str(new)]
    assert preview["low_free_space"] is True
    assert preview["max_bytes"] == 0
    assert all(path.exists() for path in (old, new, leased))

    result = media_utils.evict_source_cache()
    assert result["removed"] == [str(old), str(new)]
    assert not old.exists()
    assert not new.exists()
    assert leased.exists()


def test_temp_janitor_dry_run_matches_only_old_minti_artifacts(monkeypatch):
    old_dir = Path(tempfile.mkdtemp(prefix="minti-split-smoke-test-", dir="/tmp"))
    recent_dir = Path(tempfile.mkdtemp(prefix="minti-split-smoke-test-", dir="/tmp"))
    try:
        (old_dir / "frame.jpg").write_bytes(b"old")
        (recent_dir / "frame.jpg").write_bytes(b"recent")
        old_time = time.time() - (49 * 3600)
        os.utime(old_dir / "frame.jpg", (old_time, old_time))
        os.utime(old_dir, (old_time, old_time))
        monkeypatch.setattr(worker, "_active_job_temp_refs", lambda: set())
        monkeypatch.setattr(worker, "_path_has_open_handle", lambda _path: False)
        result = worker.run_discovery_temp_janitor(force=True, dry_run=True)
        assert str(old_dir) in result["deleted"]
        assert str(recent_dir) not in result["deleted"]
        assert old_dir.exists()
    finally:
        shutil.rmtree(old_dir, ignore_errors=True)
        shutil.rmtree(recent_dir, ignore_errors=True)


def test_process_janitor_ignores_active_ffmpeg_and_services(monkeypatch):
    snapshot = {
        100: {
            "pid": 100,
            "ppid": 1,
            "age_seconds": 4000,
            "cmdline": "/venv/bin/python -m app.video_shorts.worker",
            "cgroup": "0::/system.slice/minti_studio_worker.service",
        },
        101: {
            "pid": 101,
            "ppid": 100,
            "age_seconds": 3900,
            "cmdline": "/usr/bin/ffmpeg -i active.mp4 active-out.mp4",
            "cgroup": "0::/system.slice/minti_studio_worker.service",
        },
        200: {
            "pid": 200,
            "ppid": 1,
            "age_seconds": 3900,
            "cmdline": "/usr/bin/ffmpeg -i orphan.mp4 orphan-out.mp4",
            "cgroup": "0::/user.slice/user-1000.slice/session-1.scope",
        },
        300: {
            "pid": 300,
            "ppid": 1,
            "age_seconds": 3900,
            "cmdline": "/usr/bin/python scripts/test_design_preview_smoke.py",
            "cgroup": "0::/user.slice/user-1000.slice/session-1.scope",
        },
        301: {
            "pid": 301,
            "ppid": 1,
            "age_seconds": 3900,
            "cmdline": "/usr/bin/python scripts/test_design_preview_smoke.py",
            "cgroup": "0::/system.slice/example.service",
        },
        400: {
            "pid": 400,
            "ppid": 1,
            "age_seconds": 3900,
            "cmdline": "/usr/bin/node /srv/bgutil-pot-provider/server/build/main.js",
            "cgroup": "0::/system.slice/bgutil-pot.service",
        },
    }
    killed = []
    monkeypatch.setattr(worker, "_proc_snapshot", lambda: snapshot)
    monkeypatch.setattr(worker, "_active_processing_worker_pids", lambda: {100})
    monkeypatch.setattr(worker.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    result = worker.run_orphan_process_janitor(force=True)

    assert killed == [(300, signal.SIGTERM), (200, signal.SIGTERM)]
    assert [item["reason"] for item in result["killed"]] == [
        "stale_test_browser",
        "ffmpeg_without_processing_job",
    ]


def test_process_janitor_fails_closed_for_ffmpeg_when_jobs_unavailable(monkeypatch):
    monkeypatch.setattr(
        worker,
        "_proc_snapshot",
        lambda: {
            200: {
                "pid": 200,
                "ppid": 1,
                "age_seconds": 3900,
                "cmdline": "/usr/bin/ffmpeg -i unknown.mp4 unknown-out.mp4",
                "cgroup": "0::/user.slice/user-1000.slice/session-1.scope",
            }
        },
    )
    monkeypatch.setattr(worker, "_active_processing_worker_pids", lambda: None)
    killed = []
    monkeypatch.setattr(worker.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    result = worker.run_orphan_process_janitor(force=True)

    assert result["killed"] == []
    assert killed == []


def test_health_dry_run_reports_disk_and_queue_conditions(monkeypatch):
    disk = shutil._ntuple_diskusage(total=100, used=72, free=28)
    monkeypatch.setattr(discovery_health.shutil, "disk_usage", lambda _path: disk)
    monkeypatch.setattr(
        discovery_health,
        "_queue_snapshot",
        lambda _now: {
            "queued_over_24h": 3,
            "oldest_queued_at": "old",
            "processing": 0,
            "last_activity_at": "2026-11-20T04:00:00+00:00",
        },
    )
    monkeypatch.setattr(discovery_health, "_generating_queue_stalls", lambda _now: [])
    monkeypatch.setattr(
        discovery_health,
        "_demo_ingest_success_snapshot",
        lambda _now: {"today": {"success_rate_pct": 80.0}, "last_7_days": {"success_rate_pct": 90.0}},
    )
    monkeypatch.setattr(discovery_health, "_load_alert_state", lambda _key: (None, {}))
    result = discovery_health.evaluate_discovery_health(
        gate_reason=None,
        in_night_window=False,
        dry_run=True,
        now=datetime(2026, 11, 20, 8, tzinfo=timezone.utc),
    )
    by_key = {item["alert_key"]: item for item in result["conditions"]}
    assert by_key["discovery_health:disk_70"]["would_alert"] is True
    assert by_key["discovery_health:queue_stall"]["would_alert"] is True
    assert by_key["discovery_health:gate:disk"]["would_alert"] is False


def test_customer_gate_alert_uses_active_jobs_and_includes_ids(monkeypatch):
    now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    disk = shutil._ntuple_diskusage(total=100, used=20, free=80)
    monkeypatch.setattr(discovery_health.shutil, "disk_usage", lambda _path: disk)
    monkeypatch.setattr(
        discovery_health,
        "_queue_snapshot",
        lambda _now: {"queued_over_24h": 0, "oldest_queued_at": None, "processing": 0, "last_activity_at": None},
    )
    monkeypatch.setattr(discovery_health, "_generating_queue_stalls", lambda _now: [])
    monkeypatch.setattr(
        discovery_health,
        "_demo_ingest_success_snapshot",
        lambda _now: {"today": {"success_rate_pct": 80.0}, "last_7_days": {"success_rate_pct": 90.0}},
    )
    monkeypatch.setattr(discovery_health, "_load_alert_state", lambda _key: (None, {}))
    monkeypatch.setattr(discovery_health, "get_db_readonly", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(
        discovery_health,
        "customer_media_gate_snapshot",
        lambda _conn: {
            "blocked": True,
            "job_ids": ["customer-job-1"],
            "jobs": [{"id": "customer-job-1", "active_since": now - timedelta(hours=3)}],
        },
    )

    result = discovery_health.evaluate_discovery_health(
        gate_reason="customer job queued/processing: customer-job-1",
        in_night_window=True,
        dry_run=True,
        now=now,
    )

    by_key = {item["alert_key"]: item for item in result["conditions"]}
    condition = by_key["discovery_health:gate:customer_queue"]
    assert condition["would_alert"] is True
    assert condition["summary"]["blocking_job_ids"] == ["customer-job-1"]
