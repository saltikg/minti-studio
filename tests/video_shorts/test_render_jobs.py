from __future__ import annotations

import errno
import inspect
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock, Thread
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from flask import g
from werkzeug.exceptions import NotFound

def _ensure_module(name: str) -> ModuleType:
    module = sys.modules.get(name)
    if isinstance(module, ModuleType):
        return module
    module = ModuleType(name)
    sys.modules[name] = module
    return module


dotenv_module = _ensure_module("dotenv")
dotenv_module.load_dotenv = lambda *args, **kwargs: None

google_auth_oauthlib_module = _ensure_module("google_auth_oauthlib")
google_auth_oauthlib_flow_module = _ensure_module("google_auth_oauthlib.flow")
google_auth_oauthlib_flow_module.Flow = type("Flow", (), {})
google_auth_oauthlib_module.flow = google_auth_oauthlib_flow_module

google_oauth2_module = _ensure_module("google.oauth2")
google_oauth2_id_token_module = _ensure_module("google.oauth2.id_token")
google_oauth2_id_token_module.verify_oauth2_token = lambda *args, **kwargs: {}
google_oauth2_credentials_module = _ensure_module("google.oauth2.credentials")
google_oauth2_credentials_module.Credentials = type("Credentials", (), {})
google_oauth2_module.id_token = google_oauth2_id_token_module
google_oauth2_module.credentials = google_oauth2_credentials_module

google_auth_module = _ensure_module("google.auth")
google_auth_exceptions_module = _ensure_module("google.auth.exceptions")
google_auth_exceptions_module.RefreshError = type("RefreshError", (Exception,), {})
google_auth_exceptions_module.TransportError = type("TransportError", (Exception,), {})
google_auth_transport_module = _ensure_module("google.auth.transport")
google_auth_transport_requests_module = _ensure_module("google.auth.transport.requests")
google_auth_transport_requests_module.Request = type("Request", (), {})
google_auth_module.exceptions = google_auth_exceptions_module
google_auth_module.transport = google_auth_transport_module
google_auth_transport_module.requests = google_auth_transport_requests_module

googleapiclient_module = _ensure_module("googleapiclient")
googleapiclient_discovery_module = _ensure_module("googleapiclient.discovery")
googleapiclient_discovery_module.build = lambda *args, **kwargs: None
googleapiclient_http_module = _ensure_module("googleapiclient.http")
googleapiclient_http_module.MediaFileUpload = type("MediaFileUpload", (), {})
googleapiclient_module.discovery = googleapiclient_discovery_module
googleapiclient_module.http = googleapiclient_http_module

stripe_module = _ensure_module("stripe")
stripe_module.Customer = type("Customer", (), {"create": staticmethod(lambda *args, **kwargs: None)})
stripe_module.Subscription = type(
    "Subscription",
    (),
    {
        "retrieve": staticmethod(lambda *args, **kwargs: None),
        "modify": staticmethod(lambda *args, **kwargs: None),
    },
)
stripe_module.checkout = SimpleNamespace(
    Session=type(
        "Session",
        (),
        {
            "create": staticmethod(lambda *args, **kwargs: None),
            "retrieve": staticmethod(lambda *args, **kwargs: None),
        },
    )
)
stripe_module.billing_portal = SimpleNamespace(
    Session=type("Session", (), {"create": staticmethod(lambda *args, **kwargs: None)})
)

requests_module = _ensure_module("requests")
requests_module.Response = type("Response", (), {})
requests_module.RequestException = type("RequestException", (Exception,), {})
requests_module.get = lambda *args, **kwargs: None
requests_module.post = lambda *args, **kwargs: None
requests_module.delete = lambda *args, **kwargs: None
requests_module.request = lambda *args, **kwargs: None

boto3_module = _ensure_module("boto3")
boto3_module.client = lambda *args, **kwargs: None
boto3_module.resource = lambda *args, **kwargs: None

botocore_module = _ensure_module("botocore")
botocore_exceptions_module = _ensure_module("botocore.exceptions")
botocore_exceptions_module.ClientError = type("ClientError", (Exception,), {})
botocore_module.exceptions = botocore_exceptions_module

from app import create_app
from app.video_shorts.routes import channels, generation, quick_short
from app.video_shorts.services import db as db_service
from app.video_shorts.services import compositor
from app.video_shorts.services import media_utils
from app.video_shorts.services.admin_operation_scope import admin_operation_job_metadata
from app.video_shorts.services import render_jobs, usage_metering, tenant_media
from app.video_shorts.services import youtube_scheduling
from app.video_shorts.services.media_utils import MediaSubprocessStartError, MediaSubprocessTimeoutError
from app.video_shorts import worker as worker_module
from app.video_shorts.worker import process_next_job


ROOT = Path(__file__).resolve().parents[2]


def test_render_worker_waits_for_overlapping_request_lease(monkeypatch):
    attempts = []
    sleeps = []

    def guard(video_pk, plan_index, *, state, raise_on_busy):
        attempts.append((video_pk, plan_index, state, raise_on_busy))
        if len(attempts) < 3:
            raise youtube_scheduling.ClipMutationLeaseBusy(
                "This clip is already being edited. Please try again shortly."
            )
        return None

    monkeypatch.setattr(generation, "_guard_youtube_clip_mutation", guard)
    monkeypatch.setattr(worker_module.time, "sleep", sleeps.append)

    assert worker_module._acquire_render_mutation_guard(559, 10) is None
    assert attempts == [(559, 10, "rendering", True)] * 3
    assert sleeps == [
        worker_module.RENDER_MUTATION_LEASE_POLL_SECONDS,
        worker_module.RENDER_MUTATION_LEASE_POLL_SECONDS,
    ]


def test_render_worker_keeps_persistent_edit_lease_retryable(monkeypatch):
    def busy(*args, **kwargs):
        raise youtube_scheduling.ClipMutationLeaseBusy(
            "This clip is already being edited. Please try again shortly."
        )

    monotonic_values = iter([100.0, 105.0])
    monkeypatch.setattr(generation, "_guard_youtube_clip_mutation", busy)
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: next(monotonic_values))

    with pytest.raises(RuntimeError, match="already being edited") as exc_info:
        worker_module._acquire_render_mutation_guard(559, 10)

    assert not isinstance(exc_info.value, worker_module.PermanentRenderJobError)


@pytest.fixture(autouse=True)
def isolated_media_paths(monkeypatch, tmp_path):
    # The shared key helper owns state paths; routes also use SHORTS_DIR for previews.
    monkeypatch.setattr(tenant_media, "SHORTS_DIR", tmp_path / "shorts")
    monkeypatch.setattr(generation, "SHORTS_DIR", tmp_path / "shorts")


def _configure_duckdb(monkeypatch, tmp_path, filename: str) -> None:
    db_path = tmp_path / filename
    monkeypatch.setattr(db_service, "VIDEO_SHORTS_DB_BACKEND", "duckdb")
    monkeypatch.setattr(db_service, "VIDEO_SHORTS_DB", str(db_path))


@pytest.mark.parametrize("second_job_type", [
    render_jobs.JOB_TYPE_AUTO_SUGGEST_RENDER,
    render_jobs.JOB_TYPE_PUBLISH_SHORT,
])
def test_worker_jobs_isolate_admin_scope_for_auto_suggest_and_deferred_publish(
    monkeypatch,
    second_job_type,
):
    app = create_app()
    jobs = iter([
        {
            "id": "admin-scope-job",
            "type": render_jobs.JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
            "user_id": "admin-1",
            "payload": {},
        },
        {
            "id": "customer-job",
            "type": second_job_type,
            "user_id": "owner-1",
            "payload": (
                {"youtube_schedule_id": "schedule-1", "brand_id": "brand-1"}
                if second_job_type == render_jobs.JOB_TYPE_PUBLISH_SHORT
                else {"brand_id": "brand-1"}
            ),
        },
    ])
    observed_scopes = []

    monkeypatch.setattr(worker_module, "_worker_should_wait_before_claim", lambda _app: False)
    monkeypatch.setattr(worker_module, "claim_next_job", lambda *_args, **_kwargs: next(jobs, None))
    monkeypatch.setattr(worker_module, "mark_job_done", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker_module, "_set_job_progress", lambda *_args, **_kwargs: None)

    def set_admin_scope(_payload):
        g.vs_admin_operation_scope = {
            "owner_user_id": "lead-owner",
            "brand_id": "lead-brand",
            "workspace_kind": "lead",
        }
        return {"success": True}

    def observe_scope(_payload):
        observed_scopes.append(g.get("vs_admin_operation_scope"))
        return {"success": True}

    monkeypatch.setattr(worker_module, "enrich_discovery_email_batch", set_admin_scope)
    monkeypatch.setattr(generation, "execute_auto_suggest_render_job", observe_scope)
    monkeypatch.setattr(
        worker_module,
        "_load_user_context",
        lambda *_args, **_kwargs: ({"id": "owner-1"}, {"id": "brand-1"}),
    )
    monkeypatch.setattr(
        worker_module.youtube_scheduling,
        "execute_scheduled_upload",
        lambda _schedule_id: observe_scope({}),
    )

    assert process_next_job(app, "same-worker") is True
    assert process_next_job(app, "same-worker") is True
    assert observed_scopes == [None]


def _insert_user(user_id: str, plan_id: str) -> None:
    conn = db_service.get_db()
    try:
        render_jobs.ensure_render_jobs_schema(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS youtube_videos (
                id BIGINT PRIMARY KEY,
                video_id VARCHAR,
                title VARCHAR,
                duration_seconds DOUBLE,
                owner_user_id VARCHAR,
                brand_id VARCHAR,
                video_url VARCHAR,
                download_status VARCHAR,
                transcript_status VARCHAR,
                fetch_transcript BOOLEAN,
                published_at TIMESTAMP,
                downloaded_at TIMESTAMP,
                last_checked_at TIMESTAMP,
                deleted_at TIMESTAMP
            )
            """
        )
        conn.execute("""CREATE TABLE IF NOT EXISTS shorts_generated_videos (
            id BIGINT, source_video_id VARCHAR, user_id VARCHAR, brand_id VARCHAR,
            clip_filename VARCHAR, output_filename VARCHAR, storage_file_key VARCHAR
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS shorts_video_legacy_owners (
            youtube_id VARCHAR PRIMARY KEY, video_pk BIGINT
        )""")
        conn.execute(
            """
            INSERT INTO shorts_users (id, name, email, username, role, plan_id)
            VALUES (?, ?, ?, ?, 'member', ?)
            """,
            [user_id, "Render User", f"{user_id}@example.com", f"user_{user_id[:8]}", plan_id],
        )
        conn.commit()
    finally:
        conn.close()


def _mark_user_signed_up(user_id: str) -> None:
    conn = db_service.get_db()
    try:
        conn.execute("UPDATE shorts_users SET password_hash = 'test-password-hash' WHERE id = ?", [user_id])
        conn.commit()
    finally:
        conn.close()


def _insert_video(
    video_pk: int,
    source_video_id: str,
    owner_user_id: str,
    *,
    brand_id: str | None = None,
    video_url: str = "",
    download_status: str = "",
) -> None:
    conn = db_service.get_db()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS youtube_videos (
                id BIGINT PRIMARY KEY,
                video_id VARCHAR,
                title VARCHAR,
                duration_seconds DOUBLE,
                owner_user_id VARCHAR,
                brand_id VARCHAR,
                video_url VARCHAR,
                download_status VARCHAR,
                transcript_status VARCHAR,
                fetch_transcript BOOLEAN,
                published_at TIMESTAMP,
                downloaded_at TIMESTAMP,
                last_checked_at TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            INSERT INTO youtube_videos (
                id,
                video_id,
                title,
                duration_seconds,
                owner_user_id,
                brand_id,
                video_url,
                download_status,
                transcript_status,
                fetch_transcript,
                published_at,
                downloaded_at,
                last_checked_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', FALSE, NULL, NULL, NULL)
            """,
            [
                video_pk,
                source_video_id,
                f"Video {source_video_id}",
                180.0,
                owner_user_id,
                brand_id,
                video_url,
                download_status,
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _write_plan(shorts_dir: Path, source_video_id: str, *, video_pk: int, plan_index: int = 1) -> None:
    shorts_dir.mkdir(parents=True, exist_ok=True)
    plan_path = shorts_dir / f"{video_pk}_plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "plan": [
                    {
                        "origin": "ai",
                        "plan_index": plan_index,
                        "clip_filename": f"{plan_index}_{source_video_id}_v{video_pk}.mp4",
                        "title": f"Clip {plan_index}",
                        "start": 10.0,
                        "end": 20.0,
                        "status": "queued",
                        "publish_status": "not_ready",
                    }
                ]
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def _payload(video_pk: int, source_video_id: str, plan_index: int = 1) -> dict:
    return {
        "video_pk": video_pk,
        "source_video_id": source_video_id,
        "brand_id": "brand-1",
        "plan_index": plan_index,
        "title": f"Clip {plan_index}",
        "start": 10.0,
        "end": 20.0,
        "options": {"plan_index": plan_index, "title": f"Clip {plan_index}"},
    }


def _input_hash(source_video_id: str, plan_index: int = 1) -> str:
    return render_jobs.build_input_hash(
        source_id=source_video_id,
        start=10.0,
        end=20.0,
        options={"plan_index": plan_index, "title": f"Clip {plan_index}"},
    )


def test_plan_entry_merge_preserves_newer_entries(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "merge.duckdb")
    monkeypatch.setattr(generation.youtube_scheduling, "sync_plan_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(generation.youtube_scheduling, "overlay_plan", lambda entries, **kwargs: entries)
    user_a, user_b = str(uuid4()), str(uuid4())
    video_id = "merge-plan-video"
    for pk, user, brand in [(41, user_a, "brand-a"), (42, user_b, "brand-b")]:
        _insert_user(user, "plan_10gb")
        _insert_video(pk, video_id, user, brand_id=brand)
    original_snapshot = [{"plan_index": 1, "title": "First", "status": "queued"}]
    generation._write_plan_entries(
        video_id, original_snapshot, video_pk=41, owner_user_id=user_a, brand_id="brand-a"
    )
    generation._write_plan_entries(video_id, [
        {"plan_index": 1, "title": "Other tenant", "status": "queued"},
    ], video_pk=42, owner_user_id=user_b, brand_id="brand-b")
    other_path = tenant_media.state_path(video_id, "plan", video_pk=42)
    other_before = other_path.read_bytes()
    generation._write_plan_entries(video_id, [
        {"plan_index": 2, "title": "Second", "status": "queued"},
        {"plan_index": 1, "title": "First", "status": "queued"},
    ], video_pk=41, owner_user_id=user_a, brand_id="brand-a")

    merged = generation._write_merged_plan_entry(
        video_id,
        {"plan_index": 1, "title": "First", "status": "created",
         "output_filename": "1_merge-plan-video_v41.mp4"},
        original_snapshot,
        video_pk=41,
        owner_user_id=user_a,
        brand_id="brand-a",
    )
    entries = generation._load_plan_entries(
        video_id, video_pk=41, owner_user_id=user_a, brand_id="brand-a"
    )

    assert merged is True
    assert [entry["plan_index"] for entry in entries] == [2, 1]
    assert entries[0]["title"] == "Second"
    assert entries[1]["status"] == "created"
    assert entries[1]["output_filename"] == "1_merge-plan-video_v41.mp4"
    assert [e["clip_filename"] for e in entries] == ["2_merge-plan-video_v41.mp4", "1_merge-plan-video_v41.mp4"]
    assert other_path.read_bytes() == other_before
    assert generation._load_plan_entries(
        video_id, video_pk=42, owner_user_id=user_b, brand_id="brand-b"
    )[0]["clip_filename"] == "1_merge-plan-video_v42.mp4"
    with pytest.raises(tenant_media.TenantMediaConflict, match="owner, brand, or video"):
        generation._load_plan_entries(
            video_id, video_pk=41, owner_user_id=user_a, brand_id="brand-b"
        )
    assert not (tmp_path / "shorts" / f"{video_id}_plan.json").exists()
    with pytest.raises(tenant_media.TenantMediaConflict, match="video_pk"):
        generation._load_plan_entries(video_id)


def test_preview_enqueue_is_tenant_scoped_and_idempotent(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "preview_enqueue.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    _insert_video(
        11,
        "preview-a",
        user_id,
        brand_id="brand-a",
        video_url="s3://videos/preview-a.mp4",
        download_status="downloaded",
    )
    _insert_video(
        12,
        "preview-b",
        user_id,
        brand_id="brand-b",
        video_url="s3://videos/preview-b.mp4",
        download_status="downloaded",
    )
    monkeypatch.setattr(generation, "SHORTS_DIR", tmp_path / "shorts")

    first = render_jobs.enqueue_preview_frame_job(
        owner_user_id=user_id,
        brand_id="brand-a",
        video_pk=11,
        source_key="videos/preview-a.mp4",
        duration_seconds=123,
    )
    duplicate = render_jobs.enqueue_preview_frame_job(
        owner_user_id=user_id,
        brand_id="brand-a",
        video_pk=11,
        source_key="videos/preview-a.mp4",
        duration_seconds=123,
    )
    second_brand = render_jobs.enqueue_preview_frame_job(
        owner_user_id=user_id,
        brand_id="brand-b",
        video_pk=12,
        source_key="videos/preview-b.mp4",
        duration_seconds=123,
    )

    assert first["kind"] == "queued"
    assert duplicate["kind"] == "existing"
    assert duplicate["job"]["id"] == first["job"]["id"]
    assert second_brand["kind"] == "queued"
    assert first["job"]["payload"]["brand_id"] == "brand-a"
    assert second_brand["job"]["payload"]["brand_id"] == "brand-b"
    assert generation._preview_frame_cache_path("preview-a") != generation._preview_frame_cache_path("preview-b")


def test_completed_preview_cache_requires_jpeg(monkeypatch, tmp_path):
    monkeypatch.setattr(generation, "SHORTS_DIR", tmp_path / "shorts")
    job = {"type": render_jobs.JOB_TYPE_PREVIEW_FRAME, "payload": {"video_id": "preview-cache"}}

    assert render_jobs.is_render_job_cache_valid(job) is False
    target = generation._preview_frame_cache_path("preview-cache")
    target.write_bytes(b"jpg")
    assert render_jobs.is_render_job_cache_valid(job) is True


def test_missing_completed_preview_is_requeued(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "preview_requeue.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    _insert_video(
        13,
        "preview-requeue",
        user_id,
        brand_id="brand-a",
        video_url="s3://videos/preview-requeue.mp4",
        download_status="downloaded",
    )
    monkeypatch.setattr(generation, "SHORTS_DIR", tmp_path / "shorts")
    first = render_jobs.enqueue_preview_frame_job(
        owner_user_id=user_id,
        brand_id="brand-a",
        video_pk=13,
        source_key="videos/preview-requeue.mp4",
        duration_seconds=123,
    )
    render_jobs.mark_job_done(first["job"]["id"], {"video_id": "preview-requeue"})

    second = render_jobs.enqueue_preview_frame_job(
        owner_user_id=user_id,
        brand_id="brand-a",
        video_pk=13,
        source_key="videos/preview-requeue.mp4",
        duration_seconds=123,
    )

    assert second["kind"] == "queued"
    assert second["job"]["id"] != first["job"]["id"]


def test_preview_enqueue_rejects_cross_tenant_and_source_mismatch(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "preview_scope_reject.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    _insert_video(
        21,
        "preview-owned",
        user_id,
        brand_id="brand-a",
        video_url="s3://videos/preview-owned.mp4",
        download_status="downloaded",
    )

    wrong_brand = render_jobs.enqueue_preview_frame_job(
        owner_user_id=user_id,
        brand_id="brand-b",
        video_pk=21,
        source_key="videos/preview-owned.mp4",
        duration_seconds=123,
    )
    wrong_source = render_jobs.enqueue_preview_frame_job(
        owner_user_id=user_id,
        brand_id="brand-a",
        video_pk=21,
        source_key="videos/other-video.mp4",
        duration_seconds=123,
    )

    assert wrong_brand["kind"] == "not_found"
    assert wrong_source["kind"] == "source_mismatch"


def test_preview_worker_processes_scoped_source(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "preview_worker.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    _insert_video(
        31,
        "preview-worker",
        user_id,
        brand_id="brand-a",
        video_url="s3://videos/preview-worker.mp4",
        download_status="downloaded",
    )
    source_path = tmp_path / "preview-worker-source.mp4"
    source_path.write_bytes(b"source")
    preview_dir = tmp_path / "shorts"
    calls = {}

    storage = SimpleNamespace(backend_name="s3")

    def fake_resolve_cached(video_id, source_key, *, storage):
        calls["source_key"] = source_key
        calls["source_scope"] = (video_id, storage)
        return source_path

    def fake_ensure_track(video_id, local_source_path, start, end, duration):
        calls["track"] = (video_id, Path(local_source_path), start, end, duration)
        return None

    def fake_apply_crop(**kwargs):
        calls["crop"] = kwargs
        return True

    def fake_ensure_preview(video_id, local_source_path, duration_seconds):
        calls["ensure"] = (video_id, Path(local_source_path), duration_seconds)
        target = generation._preview_frame_cache_path(video_id)
        target.write_bytes(b"jpg")
        generation._preview_frame_metadata_path(video_id).write_text(
            json.dumps({"selected_by": "detail"}),
            encoding="utf-8",
        )
        return target

    monkeypatch.setattr(generation, "SHORTS_DIR", preview_dir)
    monkeypatch.setattr(worker_module, "disk_guard_triggered", lambda **kwargs: False)
    monkeypatch.setattr(worker_module, "get_media_storage", lambda: storage)
    monkeypatch.setattr(worker_module, "resolve_s3_source_video_cached", fake_resolve_cached)
    monkeypatch.setattr(generation, "_ensure_preview_face_track", fake_ensure_track)
    monkeypatch.setattr(generation, "_ensure_preview_frame", fake_ensure_preview)
    monkeypatch.setattr(generation, "_maybe_apply_face_centered_default_crop", fake_apply_crop)

    queued = render_jobs.enqueue_preview_frame_job(
        owner_user_id=user_id,
        brand_id="brand-a",
        video_pk=31,
        source_key="videos/preview-worker.mp4",
        duration_seconds=180,
    )
    app = create_app()
    app.secret_key = "test-secret"

    processed = process_next_job(app, "preview-worker-test")
    job = render_jobs.get_job(queued["job"]["id"], user_id=user_id)

    assert processed is True
    assert job["status"] == "done"
    assert calls["source_key"] == "videos/preview-worker.mp4"
    assert calls["ensure"] == ("preview-worker", source_path, 180)
    assert calls["source_scope"] == ("preview-worker", storage)
    assert calls["track"] == ("preview-worker", source_path, None, None, 180)
    assert calls["crop"] == {
        "video_row_id": 31, "video_id": "preview-worker", "owner_user_id": user_id,
        "brand_id": "brand-a", "preview_metadata": {"selected_by": "detail"},
    }
    assert job["result"]["video_pk"] == 31
    assert job["result"]["crop_applied"] is True
    assert generation._preview_frame_cache_path("preview-worker").exists()


def test_preview_frame_extraction_scales_to_720_and_uses_scaled_face_ratios(monkeypatch, tmp_path):
    source_path = tmp_path / "source.mp4"
    source_path.write_bytes(b"source")
    shorts_dir = tmp_path / "shorts"
    commands = []

    class FakeImage:
        shape = (405, 720, 3)

    class FakeGray:
        pass

    class FakeLaplacian:
        def var(self):
            return 42.0

    detector_calls = []

    class FakeDetector:
        def detect(self, image):
            assert isinstance(image, FakeImage)
            return None, [[72, 40, 144, 80, 0.99]]

    def create_detector(model, config, size, score_threshold, nms_threshold, top_k):
        detector_calls.append((model, size, score_threshold))
        return FakeDetector()

    model_path = tmp_path / "yunet.onnx"
    model_path.write_bytes(b"test model")
    monkeypatch.setattr(generation, "_YUNET_FACE_MODEL_PATH", model_path)
    fake_cv2 = ModuleType("cv2")
    fake_cv2.FaceDetectorYN_create = create_detector
    fake_cv2.imread = lambda path: FakeImage()
    fake_cv2.cvtColor = lambda image, code: FakeGray()
    fake_cv2.Laplacian = lambda gray, code: FakeLaplacian()
    fake_cv2.COLOR_BGR2GRAY = 1
    fake_cv2.CV_64F = 64

    def fake_run_media_subprocess(cmd, **kwargs):
        commands.append(cmd)
        for output_path in kwargs.get("output_paths") or []:
            Path(output_path).write_bytes(b"candidate")
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)
    monkeypatch.setattr(generation, "SHORTS_DIR", shorts_dir)
    monkeypatch.setattr(generation, "_resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(generation, "run_media_subprocess", fake_run_media_subprocess)

    app = create_app()
    app.secret_key = "test-secret"
    with app.app_context():
        preview_path = generation._ensure_preview_frame("scaled-preview", source_path, 30)
        metadata = generation._load_preview_frame_metadata("scaled-preview")

    assert preview_path == generation._preview_frame_cache_path("scaled-preview")
    assert commands
    assert detector_calls == [(str(model_path), (720, 405), generation._YUNET_FACE_SCORE_THRESHOLD)] * len(commands)
    assert all("-vf" in command and "scale=720:-1" in command for command in commands)
    assert metadata["frame_width"] == 720
    assert metadata["frame_height"] == 405
    assert metadata["face_cx_ratio"] == (72 + 72) / 720
    assert metadata["face_cy_ratio"] == (40 + 40) / 405


def test_priority_claims_paid_before_free(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "priority_claims.duckdb")
    free_user = str(uuid4())
    paid_user = str(uuid4())
    _insert_user(free_user, "plan_free")
    _insert_user(paid_user, "plan_10gb")

    free_job = render_jobs.enqueue_render_job(
        user_id=free_user,
        payload=_payload(1, "free-video"),
        input_hash=_input_hash("free-video"),
    )
    paid_job = render_jobs.enqueue_render_job(
        user_id=paid_user,
        payload=_payload(2, "paid-video"),
        input_hash=_input_hash("paid-video"),
    )

    first = render_jobs.claim_next_job("worker-a")
    second = render_jobs.claim_next_job("worker-a")

    assert free_job["kind"] == "queued"
    assert paid_job["kind"] == "queued"
    assert first["user_id"] == paid_user
    assert second["user_id"] == free_user


def test_discovery_render_waits_behind_customer_job(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "discovery_waits_for_customer.duckdb")
    discovery_user = str(uuid4())
    customer_user = str(uuid4())
    _insert_user(discovery_user, "plan_100gb")
    _insert_user(customer_user, "plan_free")
    _mark_user_signed_up(customer_user)
    _insert_video(1, "discovery-video", discovery_user, brand_id="brand-1")
    _insert_video(2, "customer-video", customer_user, brand_id="brand-1")

    discovery_payload = {
        **_payload(1, "discovery-video"),
        "job_origin": render_jobs.DISCOVERY_JOB_ORIGIN,
    }
    discovery_job = render_jobs.enqueue_render_job(
        user_id=discovery_user,
        payload=discovery_payload,
        input_hash=_input_hash("discovery-video"),
        priority=render_jobs.DISCOVERY_JOB_PRIORITY,
    )
    customer_job = render_jobs.enqueue_render_job(
        user_id=customer_user,
        payload=_payload(2, "customer-video"),
        input_hash=_input_hash("customer-video"),
    )

    first = render_jobs.claim_next_job("worker-customer-first")
    render_jobs.mark_job_done(first["id"], {"status": "created"})
    second = render_jobs.claim_next_job("worker-discovery-second")

    assert discovery_job["job"]["priority"] == render_jobs.DISCOVERY_JOB_PRIORITY
    assert customer_job["job"]["priority"] == 0
    assert first["id"] == customer_job["job"]["id"]
    assert second["id"] == discovery_job["job"]["id"]


def test_customer_ingest_claimed_before_higher_priority_admin_render(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "customer_before_admin.duckdb")
    admin_user = str(uuid4())
    customer_user = str(uuid4())
    _insert_user(admin_user, "plan_100gb")
    _insert_user(customer_user, "plan_free")
    _insert_video(101, "admin-video", admin_user, brand_id="brand-1")

    admin_job = render_jobs.enqueue_render_job(
        user_id=admin_user,
        payload={
            **_payload(101, "admin-video"),
            "job_origin": render_jobs.ADMIN_JOB_ORIGIN,
            "made_by_admin": True,
        },
        input_hash=_input_hash("admin-video"),
        priority=20,
    )
    customer_job = render_jobs.enqueue_worker_job(
        user_id=customer_user,
        job_type=render_jobs.JOB_TYPE_INGEST_YOUTUBE,
        payload={"video_id": "customer-video", "ingest_source": "user_youtube_import"},
        input_hash="customer-ingest",
        priority=0,
    )

    first = render_jobs.claim_next_job("customer-worker")
    render_jobs.mark_job_done(first["id"], {"status": "test"})
    second = render_jobs.claim_next_job("customer-worker")

    assert first["id"] == customer_job["job"]["id"]
    assert second["id"] == admin_job["job"]["id"]


def test_admin_render_claimed_when_no_customer_job_is_queued(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "admin_when_customer_queue_empty.duckdb")
    admin_user = str(uuid4())
    _insert_user(admin_user, "plan_100gb")
    _insert_video(102, "admin-only-video", admin_user, brand_id="brand-1")
    admin_job = render_jobs.enqueue_render_job(
        user_id=admin_user,
        payload={
            **_payload(102, "admin-only-video"),
            "job_origin": render_jobs.ADMIN_JOB_ORIGIN,
            "made_by_admin": True,
        },
        input_hash=_input_hash("admin-only-video"),
        priority=20,
    )

    claimed = render_jobs.claim_next_job("customer-worker")

    assert claimed["id"] == admin_job["job"]["id"]


def test_regular_worker_excludes_publish_jobs_and_scheduler_can_claim_them(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "publish_worker_ownership.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    publish = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_PUBLISH_SHORT,
        payload={"youtube_schedule_id": "schedule-test"},
        input_hash="publish-owner-test",
    )
    ingest = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_INGEST_YOUTUBE,
        payload={"video_id": "test-only"},
        input_hash="ingest-owner-test",
    )

    regular_claim = render_jobs.claim_next_job(
        "customer-worker",
        exclude_job_types=(render_jobs.JOB_TYPE_PUBLISH_SHORT,),
    )
    render_jobs.mark_job_done(regular_claim["id"], {"status": "test"})
    scheduler_claim = render_jobs.claim_next_job(
        "scheduler-worker",
        job_type=render_jobs.JOB_TYPE_PUBLISH_SHORT,
    )

    assert regular_claim["id"] == ingest["job"]["id"]
    assert scheduler_claim["id"] == publish["job"]["id"]


def test_discovery_render_not_claimed_while_customer_processing(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "discovery_waits_while_customer_processing.duckdb")
    discovery_user = str(uuid4())
    customer_user = str(uuid4())
    _insert_user(discovery_user, "plan_100gb")
    _insert_user(customer_user, "plan_free")
    _mark_user_signed_up(customer_user)
    _insert_video(1, "customer-processing", customer_user, brand_id="brand-1")
    _insert_video(2, "discovery-waiting", discovery_user, brand_id="brand-1")

    customer_job = render_jobs.enqueue_render_job(
        user_id=customer_user,
        payload={**_payload(1, "customer-processing"), "job_origin": render_jobs.CUSTOMER_JOB_ORIGIN},
        input_hash=_input_hash("customer-processing"),
    )
    claimed_customer = render_jobs.claim_next_job("worker-customer-processing")
    discovery_job = render_jobs.enqueue_render_job(
        user_id=discovery_user,
        payload={
            **_payload(2, "discovery-waiting"),
            "job_origin": render_jobs.DISCOVERY_JOB_ORIGIN,
        },
        input_hash=_input_hash("discovery-waiting"),
        priority=render_jobs.DISCOVERY_JOB_PRIORITY,
    )
    claimed_discovery = render_jobs.claim_next_job("worker-should-wait")

    queued_discovery = render_jobs.get_job(discovery_job["job"]["id"], user_id=discovery_user)
    assert claimed_customer["id"] == customer_job["job"]["id"]
    assert claimed_discovery is None
    assert queued_discovery["status"] == "queued"
    assert queued_discovery["attempts"] == 0


def test_customer_media_blocks_discovery_media_but_not_enrichment(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "customer_blocks_media_only.duckdb")
    discovery_user = str(uuid4())
    customer_user = str(uuid4())
    _insert_user(discovery_user, "plan_100gb")
    _insert_user(customer_user, "plan_free")

    _mark_user_signed_up(customer_user)
    customer = render_jobs.enqueue_worker_job(
        user_id=customer_user,
        job_type=render_jobs.JOB_TYPE_INGEST_YOUTUBE,
        payload={"video_id": "customer-active", "job_origin": render_jobs.CUSTOMER_JOB_ORIGIN},
        input_hash="customer-active",
    )
    claimed_customer = render_jobs.claim_next_job("customer-worker", job_type=render_jobs.JOB_TYPE_INGEST_YOUTUBE)
    assert claimed_customer["id"] == customer["job"]["id"]

    ingest = render_jobs.enqueue_worker_job(
        user_id=discovery_user,
        job_type=render_jobs.JOB_TYPE_INGEST_YOUTUBE,
        payload={"video_id": "discovery-media", "job_origin": render_jobs.DISCOVERY_JOB_ORIGIN},
        input_hash="discovery-media",
    )
    enrichment = render_jobs.enqueue_worker_job(
        user_id="system",
        job_type=render_jobs.JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
        payload={"batch_size": 5, "job_origin": render_jobs.DISCOVERY_JOB_ORIGIN},
        input_hash="discovery-enrichment",
    )

    claimed_light = render_jobs.claim_next_job(
        "discovery-worker",
        job_type=render_jobs.JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
        discovery_only=True,
    )
    claimed_media = render_jobs.claim_next_job(
        "discovery-worker",
        job_type=render_jobs.JOB_TYPE_INGEST_YOUTUBE,
        discovery_only=True,
    )

    assert claimed_light["id"] == enrichment["job"]["id"]
    assert claimed_media is None
    assert render_jobs.get_job(ingest["job"]["id"])["status"] == "queued"


def test_blank_origin_media_warns_but_does_not_hold_customer_gate(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "blank_origin_not_customer_gate.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    _mark_user_signed_up(user_id)
    queued = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_INGEST_YOUTUBE,
        payload={"video_id": "missing-origin"},
        input_hash="missing-origin",
    )
    conn = db_service.get_db_readonly()
    try:
        snapshot = render_jobs.customer_media_gate_snapshot(conn)
    finally:
        conn.close()

    assert snapshot["blocked"] is False
    assert snapshot["blank_origin_job_ids"] == [queued["job"]["id"]]


def test_claim_is_atomic_under_concurrency(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "claim_atomic.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=_payload(1, "atomic-video"),
        input_hash=_input_hash("atomic-video"),
    )

    claimed = []
    errors = []
    lock = Lock()

    def _worker() -> None:
        try:
            job = render_jobs.claim_next_job(f"worker-{uuid4()}")
            with lock:
                claimed.append(job["id"] if job else None)
        except Exception as exc:  # pragma: no cover
            with lock:
                errors.append(str(exc))

    threads = [Thread(target=_worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    non_null = [job_id for job_id in claimed if job_id]
    assert not errors
    assert len(non_null) == 1
    assert len(set(non_null)) == 1


def test_user_can_queue_render_while_another_is_processing(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "render_queue_while_processing.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_free")

    first = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=_payload(1, "video-a", 1),
        input_hash=_input_hash("video-a", 1),
    )
    second = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=_payload(2, "video-b", 2),
        input_hash=_input_hash("video-b", 2),
    )
    claimed = render_jobs.claim_next_job("worker-free-cap")
    queued = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=_payload(3, "video-c", 3),
        input_hash=_input_hash("video-c", 3),
    )

    assert first["kind"] == "queued"
    assert second["kind"] == "queued"
    assert claimed["id"] == first["job"]["id"]
    assert queued["kind"] == "queued"
    assert queued["job"]["queue_position"] == 1


def test_global_processing_cap_keeps_next_job_queued_without_attempt(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "global_processing_cap.duckdb")
    user_a = str(uuid4())
    user_b = str(uuid4())
    _insert_user(user_a, "plan_free")
    _insert_user(user_b, "plan_free")
    monkeypatch.setattr(worker_module, "MAX_GLOBAL_CONCURRENT_JOBS", 1)
    monkeypatch.setattr(worker_module, "disk_guard_triggered", lambda **kwargs: False)

    first = render_jobs.enqueue_render_job(
        user_id=user_a,
        payload=_payload(1, "global-a", 1),
        input_hash=_input_hash("global-a", 1),
    )
    second = render_jobs.enqueue_render_job(
        user_id=user_b,
        payload=_payload(2, "global-b", 1),
        input_hash=_input_hash("global-b", 1),
    )
    claimed = render_jobs.claim_next_job("worker-global-cap")
    assert claimed["id"] == first["job"]["id"]

    app = create_app()
    app.secret_key = "test-secret"
    processed = process_next_job(app, "worker-global-cap")
    queued_job = render_jobs.get_job(second["job"]["id"], user_id=user_b)

    assert processed is False
    assert queued_job["status"] == "queued"
    assert queued_job["attempts"] == 0


def test_quota_deferred_job_is_not_claimed_until_due(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "quota_deferred_job.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_free")
    queued = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_NICHE_BUILD,
        payload={"niche_id": "8", "job_origin": "niche_build"},
        input_hash="quota-deferred-niche-build",
    )
    claimed = render_jobs.claim_next_job("quota-worker")
    assert claimed["attempts"] == 1

    future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    deferred = render_jobs.mark_job_deferred(claimed["id"], "quota full", future)

    assert deferred["status"] == render_jobs.JOB_STATUS_DEFERRED
    assert deferred["attempts"] == 0
    assert render_jobs.claim_next_job("quota-worker") is None

    conn = db_service.get_db()
    conn.execute(
        "UPDATE shorts_render_jobs SET deferred_until=? WHERE id=?",
        [datetime(2000, 1, 1), claimed["id"]],
    )
    conn.commit()
    conn.close()
    resumed = render_jobs.claim_next_job("quota-worker")
    assert resumed["id"] == claimed["id"]
    assert resumed["attempts"] == 1


def test_worker_defers_niche_quota_error_without_retry_or_alert(monkeypatch):
    resume_at = datetime(2026, 12, 17, 8, 30)
    job = {
        "id": "niche-quota-job", "user_id": "user-1",
        "type": render_jobs.JOB_TYPE_NICHE_BUILD,
        "status": "processing", "attempts": 1, "max_attempts": 3,
        "payload": {"niche_id": "8", "revision": 11},
    }
    deferred = []
    monkeypatch.setattr(worker_module, "_worker_should_wait_before_claim", lambda _app: False)
    monkeypatch.setattr(worker_module, "claim_next_job", lambda *_args, **_kwargs: job)
    monkeypatch.setattr(
        worker_module, "_execute_niche_build_job",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            worker_module.YoutubeQuotaCapExceeded("quota full")
        ),
    )
    monkeypatch.setattr(worker_module, "next_quota_resume_at", lambda: resume_at)
    monkeypatch.setattr(
        worker_module, "mark_job_deferred",
        lambda job_id, error, until: deferred.append((job_id, error, until)),
    )
    monkeypatch.setattr(
        worker_module, "requeue_job",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not retry")),
    )
    monkeypatch.setattr(
        worker_module, "_mark_job_terminal_failure",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not alert/fail")),
    )
    app = create_app()
    app.secret_key = "test-secret"

    assert process_next_job(app, "quota-worker") is True
    assert deferred == [("niche-quota-job", "quota full", resume_at)]


def test_worker_loop_uses_stale_job_timeout_config(monkeypatch):
    calls = []

    monkeypatch.setattr(worker_module, "STALE_JOB_TIMEOUT_SECONDS", 5400)
    monkeypatch.setattr(worker_module, "WORKER_CONCURRENCY", 1)
    monkeypatch.setattr(worker_module, "_worker_mode", lambda: "customer")
    monkeypatch.setattr(worker_module, "requeue_dead_local_worker_jobs", lambda: 0)
    monkeypatch.setattr(worker_module, "recover_stuck_render_jobs", lambda app, *, stale_seconds: {})
    monkeypatch.setattr(worker_module, "process_due_scheduled_outreach_email", lambda: False)
    for name in (
        "process_new_lead_autodownload", "process_downloaded_lead_autoplan",
        "process_planned_lead_autogenerate", "process_awaiting_approval_lead_autoapprove",
        "process_approved_lead_autoschedule", "process_due_youtube_publish_reconcile",
    ):
        monkeypatch.setattr(generation, name, lambda: False)
    processed_scopes = []

    def fake_process(app, worker_id, *, customer_only, discovery_only, exclude_job_types):
        processed_scopes.append((customer_only, discovery_only, exclude_job_types))
        return False

    monkeypatch.setattr(worker_module, "create_app", lambda: create_app())
    monkeypatch.setattr(
        worker_module,
        "requeue_timed_out_jobs",
        lambda *, timeout_seconds: calls.append(timeout_seconds),
    )
    monkeypatch.setattr(worker_module, "process_next_job", fake_process)

    def _stop(_seconds):
        raise RuntimeError("stop-loop")

    monkeypatch.setattr(worker_module.time, "sleep", _stop)

    try:
        worker_module.run_worker_loop()
    except RuntimeError as exc:
        assert str(exc) == "stop-loop"

    assert calls == [5400]
    assert processed_scopes == [(True, False, (render_jobs.JOB_TYPE_PUBLISH_SHORT,))]


class _AutopilotTestResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _AutopilotTestConnection:
    def __init__(self, rows=()):
        self.rows = rows
        self.committed = False
        self.closed = False

    def execute(self, *_args, **_kwargs):
        return _AutopilotTestResult(self.rows)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def test_downloading_autopilot_lead_advances_when_source_is_ready(monkeypatch):
    lead_id = str(uuid4())
    query_conn = _AutopilotTestConnection(
        [
            (
                lead_id,
                "creator@validcreator.tv",
                str(uuid4()),
                str(uuid4()),
                7730,
                "source-video",
                "https://www.youtube.com/watch?v=source-video",
                "downloaded",
                "done",
                "downloading",
            )
        ]
    )
    event_conn = _AutopilotTestConnection()
    connections = iter([query_conn, event_conn])
    events = []

    monkeypatch.setattr(generation, "get_db", lambda: next(connections))
    monkeypatch.setattr(generation, "lead_pipeline_available", lambda _conn: True)
    monkeypatch.setattr(generation, "_lead_source_video_ready_for_planning", lambda *_args: True)
    monkeypatch.setattr(
        generation,
        "record_lead_pipeline_event",
        lambda _conn, **kwargs: events.append(kwargs) or kwargs,
    )
    monkeypatch.setattr(
        generation,
        "_enqueue_lead_operation_ingest_youtube_job",
        lambda *_args: pytest.fail("ready downloading lead must not be enqueued again"),
    )

    assert generation.process_new_lead_autodownload() is True
    assert len(events) == 1
    assert events[0]["lead_id"] == lead_id
    assert events[0]["event_type"] == "auto_download_already_ready"
    assert events[0]["to_state"] == "downloaded"


def test_existing_ingest_that_finishes_during_enqueue_does_not_regress(monkeypatch):
    lead_id = str(uuid4())
    query_conn = _AutopilotTestConnection(
        [
            (
                lead_id,
                "creator@validcreator.tv",
                str(uuid4()),
                str(uuid4()),
                7730,
                "source-video",
                "https://www.youtube.com/watch?v=source-video",
                "downloading",
                "pending",
                "new",
            )
        ]
    )
    event_conn = _AutopilotTestConnection()
    connections = iter([query_conn, event_conn])
    readiness = iter([False, True])
    events = []

    monkeypatch.setattr(generation, "get_db", lambda: next(connections))
    monkeypatch.setattr(generation, "lead_pipeline_available", lambda _conn: True)
    monkeypatch.setattr(
        generation,
        "_lead_source_video_ready_for_planning",
        lambda *_args: next(readiness),
    )
    monkeypatch.setattr(
        generation,
        "_enqueue_lead_operation_ingest_youtube_job",
        lambda *_args: {"enqueue_kind": "existing_job", "job_id": "ingest-1"},
    )
    monkeypatch.setattr(
        generation,
        "record_lead_pipeline_event",
        lambda _conn, **kwargs: events.append(kwargs) or kwargs,
    )
    monkeypatch.setattr(generation, "current_app", SimpleNamespace(logger=logging.getLogger(__name__)))

    assert generation.process_new_lead_autodownload() is True
    assert len(events) == 1
    assert events[0]["lead_id"] == lead_id
    assert events[0]["event_type"] == "auto_download_enqueued"
    assert events[0]["to_state"] == "downloaded"
    assert events[0]["detail"]["source_ready_after_enqueue"] is True


def test_partial_render_failure_advances_lead_to_approval(monkeypatch):
    entries = [
        {"plan_index": 1, "selected_for_generation": True, "status": "created"},
        {"plan_index": 2, "selected_for_generation": True, "status": "failed"},
    ]
    conn = _AutopilotTestConnection()
    events = []

    monkeypatch.setattr(generation, "get_db", lambda: conn)
    monkeypatch.setattr(
        generation,
        "find_active_lead_for_scope",
        lambda *_args, **_kwargs: {"id": "lead-1"},
    )
    monkeypatch.setattr(generation, "_load_plan_entries", lambda *_args, **_kwargs: entries)
    monkeypatch.setattr(
        generation,
        "record_lead_pipeline_event",
        lambda _conn, **kwargs: events.append(kwargs) or kwargs,
    )

    result = generation._evaluate_lead_generation_approval_gate(
        owner_user_id="user-1",
        brand_id="brand-1",
        video_pk=7657,
        video_id="source-video",
    )

    assert result["to_state"] == "awaiting_approval"
    assert events[0]["event_type"] == "selected_generation_completed"
    assert events[0]["detail"]["partial_completion"] is True
    assert events[0]["detail"]["failed_plan_indexes"] == [2]
    assert generation._selected_entries_requiring_enqueue(entries) == []


def test_timed_out_processing_job_requeues_then_fails_and_releases_quota(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "timeout_requeue.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_free")

    queued = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=_payload(1, "timeout-video"),
        input_hash=_input_hash("timeout-video"),
    )
    job_id = queued["job"]["id"]
    usage_metering.reserve_export(user_id)
    processing = render_jobs.claim_next_job("worker-timeout")
    assert processing["id"] == job_id

    conn = db_service.get_db()
    try:
        stale_start = datetime.utcnow() - timedelta(seconds=900)
        conn.execute(
            "UPDATE shorts_render_jobs SET started_at = ? WHERE id = ?",
            [stale_start, job_id],
        )
        conn.commit()
    finally:
        conn.close()

    first_pass = render_jobs.requeue_timed_out_jobs(timeout_seconds=600)
    requeued = render_jobs.get_job(job_id, user_id=user_id)
    assert first_pass["requeued"] == 1
    assert requeued["status"] == "queued"

    render_jobs.claim_next_job("worker-timeout-2")
    conn = db_service.get_db()
    try:
        stale_start = datetime.utcnow() - timedelta(seconds=900)
        conn.execute(
            "UPDATE shorts_render_jobs SET started_at = ?, attempts = ?, max_attempts = ? WHERE id = ?",
            [stale_start, 3, 3, job_id],
        )
        conn.commit()
    finally:
        conn.close()

    second_pass = render_jobs.requeue_timed_out_jobs(timeout_seconds=600)
    failed = render_jobs.get_job(job_id, user_id=user_id)
    snapshot = usage_metering.get_usage_snapshot(user_id)
    assert second_pass["failed"] == 1
    assert failed["status"] == "failed"
    assert snapshot["exports"]["used"] == 0


def test_discovery_startup_recovery_requeues_first_processing_attempt(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "discovery_startup_requeue.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_free")
    payload = {**_payload(1, "discovery-requeue"), "job_origin": render_jobs.DISCOVERY_JOB_ORIGIN}
    queued = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=payload,
        input_hash=_input_hash("discovery-requeue"),
        priority=render_jobs.DISCOVERY_JOB_PRIORITY,
    )
    claimed = render_jobs.claim_next_job("worker-discovery-startup", discovery_only=True)

    result = render_jobs.recover_processing_discovery_jobs_on_startup()
    recovered = render_jobs.get_job(queued["job"]["id"], user_id=user_id)

    assert claimed["id"] == queued["job"]["id"]
    assert result == {"requeued": 1, "failed": 0}
    assert recovered["status"] == "queued"
    assert "Discovery worker restarted" in recovered["error"]


def test_discovery_email_requeue_restores_claimed_leads(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "discovery_email_restore.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_free")
    queued = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
        payload={"batch_size": 5},
        input_hash="discovery-email-restore",
        max_attempts=3,
    )
    job_id = queued["job"]["id"]
    conn = db_service.get_db()
    try:
        conn.execute(
            """
            CREATE TABLE discovery_leads (
                id BIGINT, status VARCHAR, email_enrichment_job_id VARCHAR,
                email_enrichment_error VARCHAR
            )
            """
        )
        conn.execute(
            "INSERT INTO discovery_leads VALUES (1, 'email_enriching', ?, NULL)",
            [job_id],
        )
        conn.commit()
    finally:
        conn.close()

    render_jobs.requeue_job(job_id, "worker exited")

    conn = db_service.get_db()
    try:
        row = conn.execute(
            "SELECT status, email_enrichment_job_id FROM discovery_leads WHERE id = 1"
        ).fetchone()
    finally:
        conn.close()
    assert row == ("icp_qualified", None)


def test_discovery_startup_recovery_fails_second_processing_attempt(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "discovery_startup_fail.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_free")
    payload = {**_payload(1, "discovery-fail"), "job_origin": render_jobs.DISCOVERY_JOB_ORIGIN}
    queued = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_RENDER_SHORT,
        payload=payload,
        input_hash=_input_hash("discovery-fail"),
        priority=render_jobs.DISCOVERY_JOB_PRIORITY,
    )
    claimed = render_jobs.claim_next_job("worker-discovery-startup", discovery_only=True)
    conn = db_service.get_db()
    try:
        conn.execute(
            "UPDATE shorts_render_jobs SET attempts = ?, max_attempts = ? WHERE id = ?",
            [2, 3, claimed["id"]],
        )
        conn.commit()
    finally:
        conn.close()

    result = render_jobs.recover_processing_discovery_jobs_on_startup()
    recovered = render_jobs.get_job(queued["job"]["id"], user_id=user_id)

    assert result == {"requeued": 0, "failed": 1}
    assert recovered["status"] == "failed"
    assert "retry already used" in recovered["error"]


def test_done_job_cache_returns_existing_result_without_new_job(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "idempotent_cache.duckdb")
    # DuckDB cannot mix read_only=True and writable connections to one file.
    # Cache validation opens a nested reader while enqueue holds a writer.
    monkeypatch.setattr(tenant_media, "get_db_readonly", db_service.get_db)

    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    _insert_video(1, "cache-video", user_id, brand_id="brand-1")
    _write_plan(tmp_path / "shorts", "cache-video", video_pk=1)
    plan_path = tmp_path / "shorts" / "1_plan.json"
    plan = json.loads(plan_path.read_text())
    plan["plan"][0].update(status="created", output_filename="1_cache-video_v1.mp4")
    plan_path.write_text(json.dumps(plan))
    (tmp_path / "shorts" / "1_cache-video_v1.mp4").write_bytes(b"rendered output")
    monkeypatch.setattr(generation, "get_media_storage", lambda: SimpleNamespace(backend_name="local"))
    other_user = str(uuid4())
    _insert_user(other_user, "plan_10gb")
    _insert_video(2, "cache-video", other_user, brand_id="brand-2")
    _write_plan(tmp_path / "shorts", "cache-video", video_pk=2)
    other_path = tmp_path / "shorts" / "2_plan.json"
    other_plan = json.loads(other_path.read_text())
    other_plan["plan"][0].update(status="created", output_filename="1_cache-video_v2.mp4")
    other_path.write_text(json.dumps(other_plan))
    other_before = other_path.read_bytes()
    other_output = tmp_path / "shorts" / "1_cache-video_v2.mp4"
    other_output.write_bytes(b"other tenant output")

    queued = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=_payload(1, "cache-video"),
        input_hash=_input_hash("cache-video"),
    )
    job_id = queued["job"]["id"]
    usage_metering.reserve_export(user_id)
    render_jobs.mark_job_done(job_id, {"clip_filename": "1_cache-video_v1.mp4", "status": "created"})
    render_jobs.finalize_job_success(job_id)

    cached = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=_payload(1, "cache-video"),
        input_hash=_input_hash("cache-video"),
    )
    snapshot = usage_metering.get_usage_snapshot(user_id)

    assert cached["kind"] == "cached"
    assert cached["job"]["id"] == job_id
    assert cached["job"]["result"]["clip_filename"] == "1_cache-video_v1.mp4"
    assert snapshot["exports"]["used"] == 1

    conn = db_service.get_db_readonly()
    try:
        assert conn.execute("SELECT COUNT(*) FROM shorts_render_jobs").fetchone()[0] == 1
    finally:
        conn.close()

    # A valid output for the same YouTube ID in another tenant is not a cache hit.
    (tmp_path / "shorts" / "1_cache-video_v1.mp4").unlink()
    uncached = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=_payload(1, "cache-video"),
        input_hash=_input_hash("cache-video"),
    )
    assert uncached["kind"] == "queued"
    assert uncached["job"]["id"] != job_id
    assert uncached["job"]["payload"]["video_pk"] == 1
    assert other_path.read_bytes() == other_before
    assert other_output.read_bytes() == b"other tenant output"


def test_force_render_skips_done_cache_but_keeps_active_dedupe(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "force_render_cache.duckdb")
    monkeypatch.setattr(tenant_media, "get_db_readonly", db_service.get_db)
    monkeypatch.setattr(render_jobs, "is_render_job_cache_valid", lambda job, *, conn=None: True)

    user_id = str(uuid4())
    _insert_user(user_id, "plan_10gb")
    _insert_video(1, "force-cache-video", user_id, brand_id="brand-1")
    _write_plan(tmp_path / "shorts", "force-cache-video", video_pk=1)
    plan_path = tmp_path / "shorts" / "1_plan.json"
    plan = json.loads(plan_path.read_text())
    plan["plan"][0].update(status="created", output_filename="1_force-cache-video_v1.mp4")
    plan_path.write_text(json.dumps(plan))
    (tmp_path / "shorts" / "1_force-cache-video_v1.mp4").write_bytes(b"rendered output")
    monkeypatch.setattr(generation, "get_media_storage", lambda: SimpleNamespace(backend_name="local"))

    payload = _payload(1, "force-cache-video")
    input_hash = _input_hash("force-cache-video")
    first = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=payload,
        input_hash=input_hash,
    )
    render_jobs.mark_job_done(
        first["job"]["id"],
        {"clip_filename": "1_force-cache-video_v1.mp4", "status": "created"},
    )

    normal = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=payload,
        input_hash=input_hash,
    )

    forced = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=payload,
        input_hash=input_hash,
        reuse_completed=False,
    )
    duplicate_force = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=payload,
        input_hash=input_hash,
        reuse_completed=False,
    )

    assert normal["kind"] == "cached"
    assert normal["job"]["id"] == first["job"]["id"]
    assert forced["kind"] == "queued"
    assert forced["job"]["id"] != first["job"]["id"]
    assert duplicate_force["kind"] == "existing"
    assert duplicate_force["job"]["id"] == forced["job"]["id"]

    conn = db_service.get_db_readonly()
    try:
        assert conn.execute("SELECT COUNT(*) FROM shorts_render_jobs").fetchone()[0] == 2
    finally:
        conn.close()


def test_regenerate_route_and_ui_wire_force_and_cached_semantics():
    route_source = inspect.getsource(generation.regenerate_clip_video)
    template = (ROOT / "app/video_shorts/templates/generate_short.html").read_text(encoding="utf-8")
    enqueue_start = template.index("const enqueueRegenerateClip")
    enqueue_end = template.index("const initGenerateV2RegenerateControls", enqueue_start)
    enqueue_source = template[enqueue_start:enqueue_end]

    assert "stored_hash in current_hash_aliases and not force_regenerate" in route_source
    assert "reuse_completed=not (force_regenerate or fresh_render_required)" in route_source
    assert 'cached=kind == "cached"' in route_source
    assert "if (payload.cached)" in enqueue_source
    assert enqueue_source.index("if (payload.cached)") < enqueue_source.index("pollClipJobUntilDone")


def test_regenerate_without_a_trusted_hash_forces_a_fresh_render_instead_of_blocking():
    route_source = inspect.getsource(generation.regenerate_clip_video)

    assert "fresh_render_required = not stored_hash" in route_source
    assert "reuse_completed=not (force_regenerate or fresh_render_required)" in route_source
    assert 'message="Fresh render job queued." if fresh_render_required' in route_source
    assert "fresh_render=fresh_render_required" in route_source
    assert "This Short needs one fresh render before it can be regenerated." not in route_source


def test_new_and_regenerate_use_the_same_scoped_video_design_loader():
    new_clip_source = inspect.getsource(generation.autoclip_video)
    regenerate_source = inspect.getsource(generation.regenerate_clip_video)

    for route_source in (new_clip_source, regenerate_source):
        assert "_load_video_design_mapping_for_render(" in route_source
        assert "_render_settings_options_for_plan_entry(" in route_source
    assert "owner_user_id=str(target_owner_user_id)" in regenerate_source
    assert "brand_id=brand_id" in regenerate_source
    assert "video_sql" not in regenerate_source
    assert "video_cols" not in regenerate_source


@pytest.mark.parametrize(
    ("caption_anchor", "subtitle_margin", "subtitle_margin_custom"),
    [
        ("top", 878, True),
        ("bottom", 310, True),
        ("bottom", 310, False),
    ],
)
def test_shared_video_design_snapshot_preserves_caption_fonts_layout_and_logo(
    monkeypatch,
    caption_anchor,
    subtitle_margin,
    subtitle_margin_custom,
):
    brand_id = str(uuid4())
    owner_id = str(uuid4())
    logo_asset_id = str(uuid4())
    video = {
        "id": 8212,
        "video_id": "target-lead-video",
        "owner_user_id": owner_id,
        "brand_id": brand_id,
        "title": "Target lead",
        "crop_aspect": "portrait",
        "layout_mode": "auto",
        "caption_anchor": caption_anchor,
        "subtitle_margin": subtitle_margin,
        "subtitle_margin_custom": subtitle_margin_custom,
        "title_font_key": "montserrat_black",
        "title_font_size": 72,
        "subtitle_font_key": "poppins_bold",
        "subtitle_font_size": 45,
        "overlay_shapes": [
            {
                "id": "target-logo",
                "type": "image",
                "asset_id": logo_asset_id,
                "x": 40,
                "y": 1000,
                "w": 240,
                "h": 120,
                "alpha": 100,
                "aspect_locked": True,
            }
        ],
    }
    monkeypatch.setattr(
        generation,
        "resolve_export_resolution",
        lambda *args: SimpleNamespace(resolution="720"),
    )
    monkeypatch.setattr(generation, "_load_subscribe_overlay_key", lambda *args, **kwargs: None)
    monkeypatch.setattr(generation, "choose_deterministic_system_subscribe", lambda *args, **kwargs: None)
    monkeypatch.setattr(generation, "load_background_preference", lambda *args, **kwargs: None)

    options = generation._render_settings_options_for_plan_entry(
        video_pk=8212,
        video=video,
        plan_entry={"plan_index": 1, "start": 0.0, "end": 30.0, "title": "Clip"},
        segments=[],
        brand_id=brand_id,
        fallback_title="Target lead",
    )

    assert options["brand_id"] == brand_id
    assert options["caption_anchor"] == caption_anchor
    assert options["subtitle_margin"] == subtitle_margin
    assert options["subtitle_margin_custom"] is subtitle_margin_custom
    assert options["layout_mode"] == "auto"
    assert options["title_font_key"] == "montserrat_black"
    assert options["subtitle_font_key"] == "poppins_bold"
    assert options["overlay_shapes"][0]["asset_id"] == logo_asset_id


def test_job_status_endpoint_is_owner_scoped(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "job_status_api.duckdb")
    owner_id = str(uuid4())
    other_id = str(uuid4())
    _insert_user(owner_id, "plan_10gb")
    _insert_user(other_id, "plan_free")

    queued = render_jobs.enqueue_render_job(
        user_id=owner_id,
        payload=_payload(1, "status-video"),
        input_hash=_input_hash("status-video"),
    )
    job_id = queued["job"]["id"]

    app = create_app()
    app.secret_key = "test-secret"

    owner_client = app.test_client()
    with owner_client.session_transaction() as session:
        session["vs_user_id"] = owner_id
    owner_response = owner_client.get(f"/api/jobs/{job_id}")
    owner_payload = owner_response.get_json()

    other_client = app.test_client()
    with other_client.session_transaction() as session:
        session["vs_user_id"] = other_id
    other_response = other_client.get(f"/api/jobs/{job_id}")

    assert owner_response.status_code == 200
    assert owner_payload["id"] == job_id
    assert owner_payload["status"] == "queued"
    assert owner_payload["queue_position"] == 0
    assert other_response.status_code == 404


def test_admin_customer_ingest_uses_shared_target_owned_flow(monkeypatch):
    admin_id = str(uuid4())
    owner_id = str(uuid4())
    brand_id = str(uuid4())
    captured = {}
    monkeypatch.setattr(
        generation,
        "_require_admin_operation_scope",
        lambda **kwargs: {
            "owner_user_id": owner_id,
            "brand_id": brand_id,
            "workspace_kind": "customer",
            "acting_admin_id": admin_id,
        },
    )
    monkeypatch.setattr(generation, "_require_active_customer_workspace", lambda scope: {"brand_id": brand_id})
    monkeypatch.setattr(
        quick_short,
        "fetch_video_metadata",
        lambda video_id: {"video_id": video_id, "title": "Customer source", "duration_seconds": 60},
    )

    def _capture_create(**kwargs):
        captured.update(kwargs)
        return {"session": {"id": "customer-session"}, "job_id": "customer-job", "cached": False}

    monkeypatch.setattr(quick_short, "create_youtube_ingest_session_for_user", _capture_create)
    monkeypatch.setattr(quick_short, "_build_session_payload", lambda session: session)

    app = create_app()
    handler = generation.admin_operation_ingest_customer_video
    while hasattr(handler, "__wrapped__"):
        handler = handler.__wrapped__

    with app.test_request_context(
        f"/video_shorts/admin/operation/customer/{brand_id}/ingest",
        method="POST",
        json={"video_url": "https://www.youtube.com/watch?v=customer12345"},
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
    ):
        response = handler(brand_id)

    assert response.status_code == 200
    assert response.get_json()["ok"] is True
    assert captured["user_id"] == owner_id
    assert captured["brand_id"] == brand_id
    assert captured["video_url"] == "https://www.youtube.com/watch?v=customer12345"
    assert captured["job_payload_extra"] == {
        "job_origin": "admin",
        "made_by_admin": True,
        "quota_exempt": True,
        "acting_admin_id": admin_id,
        "admin_operation_kind": "customer",
    }


def test_admin_customer_delete_rejects_video_outside_target_brand(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "admin_customer_delete_scope.duckdb")
    admin_id = str(uuid4())
    owner_id = str(uuid4())
    other_owner_id = str(uuid4())
    brand_id = str(uuid4())
    other_brand_id = str(uuid4())
    foreign_video_pk = 9302

    _insert_user(admin_id, "plan_10gb")
    _insert_user(owner_id, "plan_10gb")
    _insert_user(other_owner_id, "plan_10gb")
    _insert_video(
        foreign_video_pk,
        "foreign-customer-video",
        other_owner_id,
        brand_id=other_brand_id,
    )
    monkeypatch.setattr(
        generation,
        "resolve_admin_operation_request_scope",
        lambda *args, **kwargs: {
            "owner_user_id": owner_id,
            "brand_id": brand_id,
            "workspace_kind": "customer",
            "acting_admin_id": admin_id,
        },
    )
    monkeypatch.setattr(generation, "current_brand_id", lambda: hoca_brand_id)
    shared_delete_called = False

    def _unexpected_shared_delete(**kwargs):
        nonlocal shared_delete_called
        shared_delete_called = True

    monkeypatch.setattr(channels, "request_video_delete_response_for_user", _unexpected_shared_delete)

    app = create_app()
    handler = generation.admin_operation_delete_customer_video
    while hasattr(handler, "__wrapped__"):
        handler = handler.__wrapped__

    with app.test_request_context(
        f"/video_shorts/admin/operation/customer/{brand_id}/video/{foreign_video_pk}/delete",
        method="POST",
    ):
        with pytest.raises(NotFound):
            handler(brand_id, foreign_video_pk)

    assert shared_delete_called is False


def test_admin_save_editor_default_is_video_tenant_scoped(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "admin_save_editor_default_scope.duckdb")
    admin_id = "f97df4cb-93de-4761-9c39-62d303261b0a"
    owner_id = "4bd7e797-2c79-4882-9185-4dcfec47c31e"
    brand_id = "3dab32b8-a17a-4b96-a027-e49774813247"
    hoca_brand_id = "63f772f8-2d31-4416-9239-c546949bfa98"
    other_owner_id = str(uuid4())
    other_brand_id = str(uuid4())
    video_pk = 7902
    other_video_pk = 7923
    shelley_asset_id = "83bf4222-a5e4-46cf-8684-d1fe6fa884e5"
    hoca_asset_id = str(uuid4())

    _insert_user(admin_id, "plan_10gb")
    _insert_user(owner_id, "plan_10gb")
    _insert_user(other_owner_id, "plan_10gb")
    _insert_video(video_pk, "shelley-video", owner_id, brand_id=brand_id)
    _insert_video(other_video_pk, "other-video", other_owner_id, brand_id=other_brand_id)

    conn = db_service.get_db()
    try:
        db_service.ensure_auth_user_schema(conn)
        conn.execute("UPDATE shorts_users SET role = 'admin' WHERE id = ?", [admin_id])
        if "deleted_at" not in db_service.table_columns(conn, "youtube_videos"):
            conn.execute("ALTER TABLE youtube_videos ADD COLUMN deleted_at TIMESTAMP")
        db_service.ensure_static_images_schema(conn)
        db_service.ensure_user_preferences_schema(conn)
        conn.execute(
            """
            INSERT INTO shorts_static_images
              (id, user_id, brand_id, asset_kind, filename, is_active, updated_at)
            VALUES (?, ?, ?, 'overlay', ?, true, now()),
                   (?, ?, ?, 'overlay', ?, true, now())
            """,
            [
                shelley_asset_id,
                owner_id,
                brand_id,
                f"overlay_{shelley_asset_id}.png",
                hoca_asset_id,
                admin_id,
                hoca_brand_id,
                f"overlay_{hoca_asset_id}.png",
            ],
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(
        generation,
        "resolve_admin_operation_request_scope",
        lambda *args, **kwargs: {
            "owner_user_id": owner_id,
            "brand_id": brand_id,
            "workspace_kind": "customer",
            "acting_admin_id": admin_id,
        },
    )

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["vs_user_id"] = admin_id

    scope_query = f"admin_operation_brand={brand_id}&admin_operation_kind=customer"
    save_url = f"/video_shorts/generate/{video_pk}/settings/save-default?{scope_query}"
    valid_shapes = json.dumps(
        [{"id": "shelley-logo", "type": "image", "asset_id": shelley_asset_id, "x": 0, "y": 0, "w": 100, "h": 100}]
    )
    response = client.post(
        save_url,
        data={
            "font": "anton",
            "title_bg_color": "#FFFFFF",
            "title_bg_alpha": "100",
            "overlay_shapes": valid_shapes,
            "layout_mode": "auto",
            "split_enabled": "0",
            "crop_aspect": "portrait",
            "crop_locked": "0",
            "crop_x_ratio": "0.368880",
            "crop_y_ratio": "0",
            "crop_w_ratio": "0.316406",
            "crop_h_ratio": "1",
            "crop2_x_ratio": "0",
            "crop2_y_ratio": "0",
            "crop2_w_ratio": "1",
            "crop2_h_ratio": "1",
            "background_visual_key": "userbg:shelley-background",
        },
    )
    assert response.status_code == 200

    conn = db_service.get_db_readonly()
    try:
        stored = conn.execute(
            """
            SELECT preference_value FROM shorts_user_preferences
            WHERE user_id = ? AND preference_key = ?
            """,
            [owner_id, f"short_editor_defaults:{brand_id}"],
        ).fetchone()
        admin_rows = conn.execute(
            """
            SELECT COUNT(*) FROM shorts_user_preferences
            WHERE user_id = ? AND preference_key LIKE 'short_editor_defaults%'
            """,
            [admin_id],
        ).fetchone()[0]
    finally:
        conn.close()
    stored_defaults = json.loads(stored[0])
    assert shelley_asset_id in stored_defaults["overlay_shapes"][0]["asset_id"]
    assert stored_defaults["title_bg_color"] == "#FFFFFF"
    assert stored_defaults["title_bg_alpha"] == 100
    assert stored_defaults["layout_mode"] == "auto"
    assert stored_defaults["crop_aspect"] == "portrait"
    assert "crop_x_ratio" not in stored_defaults
    assert "crop_locked" not in stored_defaults
    assert stored_defaults["background_visual_key"] == "userbg:shelley-background"
    assert set(generation.SHORT_EDITOR_DEFAULT_FIELD_NAMES) <= set(stored_defaults)
    loaded_defaults = generation._load_short_editor_defaults(owner_id, brand_id)
    assert loaded_defaults["title_bg_color"] == "#FFFFFF"
    assert loaded_defaults["title_bg_alpha"] == 100
    assert admin_rows == 0

    foreign_shapes = json.dumps(
        [{"id": "hoca-logo", "type": "image", "asset_id": hoca_asset_id, "x": 0, "y": 0, "w": 100, "h": 100}]
    )
    foreign_asset_response = client.post(
        save_url,
        data={"font": "montserrat_black", "overlay_shapes": foreign_shapes},
    )
    assert foreign_asset_response.status_code == 422

    wrong_video_response = client.post(
        f"/video_shorts/generate/{other_video_pk}/settings/save-default?{scope_query}",
        data={"font": "montserrat_black", "overlay_shapes": "[]"},
    )
    assert wrong_video_response.status_code == 403

    old_route_response = client.post(
        f"/video_shorts/shorts/settings/save-default?{scope_query}&video_pk={video_pk}",
        data={"font": "montserrat_black", "overlay_shapes": valid_shapes},
    )
    assert old_route_response.status_code == 403

    dropped_scope_response = client.post(
        f"/video_shorts/generate/{video_pk}/settings/save-default",
        data={"font": "montserrat_black", "overlay_shapes": valid_shapes},
    )
    assert dropped_scope_response.status_code == 403


def test_admin_lead_design_save_updates_only_target_video_and_render_settings(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "admin_lead_design_scope.duckdb")
    admin_id = str(uuid4())
    target_owner_id = str(uuid4())
    target_brand_id = str(uuid4())
    admin_brand_id = str(uuid4())
    target_video_pk = 8212
    admin_video_pk = 8213
    target_asset_id = str(uuid4())

    _insert_user(admin_id, "plan_10gb")
    _insert_user(target_owner_id, "plan_10gb")
    _insert_video(target_video_pk, "target-lead-video", target_owner_id, brand_id=target_brand_id)
    _insert_video(admin_video_pk, "admin-video", admin_id, brand_id=admin_brand_id)

    conn = db_service.get_db()
    try:
        db_service.ensure_auth_user_schema(conn)
        db_service.ensure_user_preferences_schema(conn)
        conn.execute("UPDATE shorts_users SET role = 'admin' WHERE id = ?", [admin_id])
        db_service.ensure_static_images_schema(conn)
        conn.execute(
            """
            INSERT INTO shorts_static_images
              (id, user_id, brand_id, asset_kind, filename, is_active, updated_at)
            VALUES (?, ?, ?, 'overlay', ?, true, now())
            """,
            [
                target_asset_id,
                target_owner_id,
                target_brand_id,
                f"overlay_{target_asset_id}.png",
            ],
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(
        generation,
        "resolve_admin_operation_request_scope",
        lambda *args, **kwargs: {
            "owner_user_id": target_owner_id,
            "brand_id": target_brand_id,
            "workspace_kind": "lead",
            "acting_admin_id": admin_id,
        },
    )
    monkeypatch.setattr(generation, "_persist_current_clip_saved_settings", lambda **kwargs: [])
    monkeypatch.setattr(generation, "_load_plan_entries", lambda *args, **kwargs: [])

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["vs_user_id"] = admin_id

    shapes = [
        {
            "id": "target-logo",
            "type": "image",
            "asset_id": target_asset_id,
            "x": 37,
            "y": 1492,
            "w": 491,
            "h": 275,
            "alpha": 100,
        }
    ]
    scope_query = f"admin_operation_brand={target_brand_id}&admin_operation_kind=lead"
    response = client.post(
        f"/video_shorts/generate/{target_video_pk}/save_short_settings?{scope_query}",
        data={
            "caption_anchor": "top",
            "sub_margin": "886",
            "subtitle_margin_custom": "1",
            "overlay_shapes": json.dumps(shapes),
        },
    )
    assert response.status_code == 200

    conn = db_service.get_db_readonly()
    try:
        target = conn.execute(
            """
            SELECT owner_user_id, brand_id, caption_anchor, subtitle_margin,
                   subtitle_margin_custom, overlay_shapes
            FROM youtube_videos WHERE id = ?
            """,
            [target_video_pk],
        ).fetchone()
        admin_video = conn.execute(
            """
            SELECT caption_anchor, subtitle_margin, subtitle_margin_custom, overlay_shapes
            FROM youtube_videos WHERE id = ?
            """,
            [admin_video_pk],
        ).fetchone()
    finally:
        conn.close()

    assert target[:5] == (target_owner_id, target_brand_id, "top", 886, True)
    assert json.loads(target[5])[0]["asset_id"] == target_asset_id
    assert admin_video == ("top", 520, False, None)

    monkeypatch.setattr(generation, "_load_subscribe_overlay_key", lambda *args, **kwargs: None)
    monkeypatch.setattr(generation, "choose_deterministic_system_subscribe", lambda *args, **kwargs: None)
    monkeypatch.setattr(generation, "load_background_preference", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        generation,
        "resolve_export_resolution",
        lambda *args, **kwargs: SimpleNamespace(resolution="720"),
    )
    monkeypatch.setattr(generation, "_effective_layout_mode_for_owner", lambda *args, **kwargs: "manual")
    persisted_target_design = generation._load_video_design_mapping_for_render(
        video_pk=target_video_pk,
        owner_user_id=target_owner_id,
        brand_id=target_brand_id,
    )
    assert persisted_target_design is not None
    assert persisted_target_design["owner_user_id"] == target_owner_id
    assert persisted_target_design["brand_id"] == target_brand_id
    render_options = generation._render_settings_options_for_plan_entry(
        video_pk=target_video_pk,
        video=persisted_target_design,
        plan_entry={"plan_index": 1, "start": 0.0, "end": 30.0, "title": "Clip"},
        segments=[],
        brand_id=target_brand_id,
        fallback_title="Target lead",
    )
    assert render_options["brand_id"] == target_brand_id
    assert render_options["caption_anchor"] == "top"
    assert render_options["subtitle_margin"] == 886
    assert render_options["subtitle_margin_custom"] is True
    assert render_options["overlay_shapes"][0]["asset_id"] == target_asset_id

    # The ordinary customer path keeps using the signed-in customer's own
    # video/brand when no admin-operation scope is present.
    with client.session_transaction() as session:
        session["vs_user_id"] = target_owner_id
        session["vs_brand_id"] = target_brand_id
    customer_response = client.post(
        f"/video_shorts/generate/{target_video_pk}/save_short_settings",
        data={
            "caption_anchor": "top",
            "sub_margin": "842",
            "subtitle_margin_custom": "1",
            "overlay_shapes": json.dumps(shapes),
        },
    )
    assert customer_response.status_code == 200

    conn = db_service.get_db_readonly()
    try:
        customer_video = conn.execute(
            """
            SELECT owner_user_id, brand_id, caption_anchor, subtitle_margin,
                   subtitle_margin_custom
            FROM youtube_videos WHERE id = ?
            """,
            [target_video_pk],
        ).fetchone()
        admin_video_after_customer_save = conn.execute(
            """
            SELECT caption_anchor, subtitle_margin, subtitle_margin_custom, overlay_shapes
            FROM youtube_videos WHERE id = ?
            """,
            [admin_video_pk],
        ).fetchone()
    finally:
        conn.close()

    assert customer_video == (target_owner_id, target_brand_id, "top", 842, True)
    assert admin_video_after_customer_save == ("top", 520, False, None)


def test_admin_customer_delete_uses_shared_target_owned_flow(monkeypatch):
    admin_id = str(uuid4())
    owner_id = str(uuid4())
    brand_id = str(uuid4())
    video_pk = 9301
    captured = {}
    monkeypatch.setattr(
        generation,
        "_require_admin_operation_scope",
        lambda **kwargs: {
            "owner_user_id": owner_id,
            "brand_id": brand_id,
            "workspace_kind": "customer",
            "acting_admin_id": admin_id,
        },
    )
    monkeypatch.setattr(generation, "_require_active_customer_workspace", lambda scope: {"brand_id": brand_id})

    def _capture_shared_delete(**kwargs):
        captured.update(kwargs)
        return "shared-delete-response"

    monkeypatch.setattr(channels, "request_video_delete_response_for_user", _capture_shared_delete)

    app = create_app()
    handler = generation.admin_operation_delete_customer_video
    while hasattr(handler, "__wrapped__"):
        handler = handler.__wrapped__

    with app.test_request_context(
        f"/video_shorts/admin/operation/customer/{brand_id}/video/{video_pk}/delete",
        method="POST",
    ):
        response = handler(brand_id, video_pk)

    assert response == "shared-delete-response"
    assert captured["video_pk"] == video_pk
    assert captured["owner_user_id"] == owner_id
    assert captured["brand_id"] == brand_id
    assert captured["deleted_by"] == admin_id
    assert f"/admin/operation/customer/{brand_id}/workspace" in captured["redirect_url"]


def test_admin_lead_download_enqueues_only_scoped_brand_ingest_job(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "admin_lead_ingest_job.duckdb")
    admin_id = str(uuid4())
    owner_id = str(uuid4())
    other_owner_id = str(uuid4())
    brand_id = str(uuid4())
    other_brand_id = str(uuid4())
    video_pk = 9201
    other_video_pk = 9202

    _insert_user(admin_id, "plan_10gb")
    _insert_user(owner_id, "plan_10gb")
    _insert_user(other_owner_id, "plan_10gb")
    conn = db_service.get_db()
    try:
        conn.execute("UPDATE shorts_users SET role = 'admin' WHERE id = ?", [admin_id])
        conn.commit()
    finally:
        conn.close()
    _insert_video(
        video_pk,
        "local_lead_source",
        owner_id,
        brand_id=brand_id,
        video_url="https://www.youtube.com/watch?v=lead12345",
        download_status="audio_only",
    )
    _insert_video(
        other_video_pk,
        "local_other_lead_source",
        other_owner_id,
        brand_id=other_brand_id,
        video_url="https://www.youtube.com/watch?v=otherlead123",
        download_status="audio_only",
    )

    enqueued: list[dict] = []
    monkeypatch.setattr(
        generation,
        "_require_admin_operation_scope",
        lambda **kwargs: {
            "owner_user_id": owner_id,
            "brand_id": brand_id,
            "workspace_kind": "lead",
            "acting_admin_id": admin_id,
        },
    )
    monkeypatch.setattr(generation, "_require_active_lead_workspace", lambda scope: {"brand_id": brand_id})
    monkeypatch.setattr(generation, "track_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        generation,
        "enqueue_job",
        lambda **kwargs: enqueued.append(kwargs) or {"kind": "queued", "job": {"id": "lead-job"}},
    )

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["vs_user_id"] = admin_id

    response = client.post(f"/video_shorts/admin/operation/lead/{brand_id}/video/{video_pk}/download")
    cross_scope_response = client.post(f"/video_shorts/admin/operation/lead/{brand_id}/video/{other_video_pk}/download")

    assert response.status_code == 302
    assert cross_scope_response.status_code == 404
    assert len(enqueued) == 1
    job = enqueued[0]
    assert job["user_id"] == owner_id
    assert job["job_type"] == render_jobs.JOB_TYPE_INGEST_YOUTUBE
    assert job["payload"]["brand_id"] == brand_id
    assert job["payload"]["video_pk"] == video_pk
    assert job["payload"]["video_id"] == "local_lead_source"
    assert job["payload"]["video_url"] == "https://www.youtube.com/watch?v=lead12345"
    assert job["payload"]["brand_id"] != other_brand_id


def test_admin_lead_download_requeues_incomplete_downloaded_source(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "admin_lead_incomplete_downloaded.duckdb")
    admin_id = str(uuid4())
    owner_id = str(uuid4())
    brand_id = str(uuid4())
    video_pk = 9301

    _insert_user(admin_id, "plan_10gb")
    _insert_user(owner_id, "plan_10gb")
    conn = db_service.get_db()
    try:
        conn.execute("UPDATE shorts_users SET role = 'admin' WHERE id = ?", [admin_id])
        conn.commit()
    finally:
        conn.close()
    _insert_video(
        video_pk,
        "legacy_incomplete_source",
        owner_id,
        brand_id=brand_id,
        video_url="https://www.youtube.com/watch?v=legacy12345",
        download_status="downloaded",
    )

    enqueued: list[dict] = []
    monkeypatch.setattr(generation, "SHORTS_DIR", tmp_path / "shorts")
    monkeypatch.setattr(
        generation,
        "_require_admin_operation_scope",
        lambda **kwargs: {
            "owner_user_id": owner_id,
            "brand_id": brand_id,
            "workspace_kind": "lead",
            "acting_admin_id": admin_id,
        },
    )
    monkeypatch.setattr(generation, "_require_active_lead_workspace", lambda scope: {"brand_id": brand_id})
    monkeypatch.setattr(generation, "track_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        generation,
        "enqueue_job",
        lambda **kwargs: enqueued.append(kwargs) or {"kind": "queued", "job": {"id": "lead-refresh-job"}},
    )

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["vs_user_id"] = admin_id

    response = client.post(f"/video_shorts/admin/operation/lead/{brand_id}/video/{video_pk}/download")

    assert response.status_code == 302
    assert len(enqueued) == 1
    job = enqueued[0]
    assert job["user_id"] == owner_id
    assert job["job_type"] == render_jobs.JOB_TYPE_INGEST_YOUTUBE
    assert job["payload"]["brand_id"] == brand_id
    assert job["payload"]["video_pk"] == video_pk
    assert job["payload"]["video_url"] == "https://www.youtube.com/watch?v=legacy12345"


def test_transcribe_start_refuses_over_quota_before_source_resolution(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "transcribe_quota_guard.duckdb")
    user_id = str(uuid4())
    video_pk = 303
    source_video_id = "transcribe-quota-video"

    _insert_user(user_id, "plan_free")
    _insert_video(video_pk, source_video_id, user_id)
    usage_metering.add_transcription_minutes(user_id, 45, video_id=source_video_id, video_title="Quota Video")

    conn = db_service.get_db()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS youtube_transcripts (
                id BIGINT,
                video_id VARCHAR,
                full_text VARCHAR,
                segments_json VARCHAR,
                whisper_segments_json VARCHAR
            )
            """
        )
        conn.execute(
            "UPDATE youtube_videos SET duration_seconds = ? WHERE id = ?",
            [42 * 60, video_pk],
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(generation, "disk_guard_triggered", lambda **kwargs: False)
    monkeypatch.setattr(
        generation,
        "_resolve_source_video",
        lambda current_video_id: (_ for _ in ()).throw(AssertionError("source resolution should not run when transcription quota is exhausted")),
    )

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["vs_user_id"] = user_id

    response = client.post(f"/video_shorts/generate/{video_pk}/transcribe/start")
    payload = response.get_json()

    assert response.status_code == 403
    assert payload["ok"] is False
    assert payload["message"] == "This video is 42 minutes, but you have 15 minutes of transcription left this month."


def test_autoclip_refuses_over_export_quota_before_source_resolution(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "render_quota_guard.duckdb")
    user_id = str(uuid4())
    video_pk = 404
    source_video_id = "render-quota-video"
    shorts_dir = tmp_path / "shorts"

    _insert_user(user_id, "plan_free")
    _insert_video(video_pk, source_video_id, user_id)
    _write_plan(shorts_dir, source_video_id, video_pk=video_pk, plan_index=1)
    for _ in range(10):
        result = usage_metering.reserve_export(user_id)
        assert result["allowed"] is True

    monkeypatch.setattr(generation, "SHORTS_DIR", shorts_dir)
    monkeypatch.setattr(generation, "_get_user_storage_usage", lambda conn, current_user_id: {"used_bytes": 0, "limit_bytes": 10 * 1024**3})
    monkeypatch.setattr(generation, "_fetch_video_with_transcript", lambda current_video_pk: (source_video_id, "Render Quota Video", 180.0, "", []))
    monkeypatch.setattr(generation, "_resolve_brand_subscribe_overlay_path", lambda brand_id: None)
    monkeypatch.setattr(generation, "load_background_preference", lambda owner_user_id, brand_id=None: None)
    monkeypatch.setattr(generation, "disk_guard_triggered", lambda **kwargs: False)
    monkeypatch.setattr(
        generation,
        "_resolve_source_video",
        lambda current_video_id: (_ for _ in ()).throw(AssertionError("source resolution should not run when export quota is exhausted")),
    )

    app = create_app()
    app.secret_key = "test-secret"
    client = app.test_client()
    with client.session_transaction() as session:
        session["vs_user_id"] = user_id

    response = client.post(
        f"/video_shorts/generate/{video_pk}/autoclip",
        data={"plan_index": "1", "title": "Clip 1"},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    payload = response.get_json()

    assert response.status_code == 403
    assert payload["success"] is False
    assert payload["code"] == "export_limit_reached"
    assert payload["message"] == "Monthly export limit reached for your plan."


def test_worker_marks_render_job_failed_when_media_timeout_raises(monkeypatch, tmp_path, caplog):
    _configure_duckdb(monkeypatch, tmp_path, "worker_timeout_failure.duckdb")
    user_id = str(uuid4())
    video_pk = 101
    source_video_id = "timeout-video"
    plan_index = 1
    shorts_dir = tmp_path / "shorts"
    source_path = tmp_path / "timeout-video.mp4"
    source_path.write_bytes(b"not-a-real-video")

    _insert_user(user_id, "plan_free")
    _insert_video(video_pk, source_video_id, user_id)
    _write_plan(shorts_dir, source_video_id, video_pk=video_pk, plan_index=plan_index)

    monkeypatch.setattr(generation, "SHORTS_DIR", shorts_dir)
    monkeypatch.setattr(generation, "_get_user_storage_usage", lambda conn, current_user_id: {"used_bytes": 0, "limit_bytes": 10 * 1024**3})
    monkeypatch.setattr(generation, "_fetch_video_with_transcript", lambda current_video_pk: (source_video_id, "Timeout Video", 180.0, "", []))
    monkeypatch.setattr(generation, "_resolve_source_video", lambda current_video_id: (source_path, False))
    monkeypatch.setattr(generation, "_cleanup_resolved_source_video", lambda path, is_temp: None)
    monkeypatch.setattr(generation, "_resolve_brand_subscribe_overlay_path", lambda brand_id: None)
    monkeypatch.setattr(generation, "load_background_preference", lambda owner_user_id, brand_id=None: None)
    monkeypatch.setattr(generation, "disk_guard_triggered", lambda **kwargs: False)
    monkeypatch.setattr(worker_module, "disk_guard_triggered", lambda **kwargs: False)
    monkeypatch.setattr(compositor, "_resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(compositor, "_resolve_ffprobe", lambda: "ffprobe")

    def _raise_timeout(*args, **kwargs):
        logging.getLogger("app.video_shorts.services.media_utils").error(
            "Media subprocess timeout binary=ffmpeg timeout=3600s operation=compose_with_background context=output=1_timeout-video_v101.mp4"
        )
        raise MediaSubprocessTimeoutError(
            binary="ffmpeg",
            timeout_seconds=3600,
            operation="compose_with_background",
            context="output=1_timeout-video_v101.mp4",
        )

    monkeypatch.setattr(generation, "_compose_trimmed_with_background", _raise_timeout)
    monkeypatch.setattr(generation, "_cut_clip", _raise_timeout)

    payload = _payload(video_pk, source_video_id, plan_index)
    payload["brand_id"] = None
    payload["options"]["brand_id"] = None

    queued = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=payload,
        input_hash=_input_hash(source_video_id, plan_index),
    )
    job_id = queued["job"]["id"]

    before_snapshot = usage_metering.get_usage_snapshot(user_id)
    reserve_result = usage_metering.reserve_export(user_id)
    assert reserve_result["allowed"] is True
    reserved_snapshot = usage_metering.get_usage_snapshot(user_id)
    assert reserved_snapshot["exports"]["used"] == before_snapshot["exports"]["used"] + 1

    app = create_app()
    app.secret_key = "test-secret"

    with caplog.at_level(logging.ERROR):
        processed = process_next_job(app, "worker-timeout-test")

    assert processed is True

    failed_job = render_jobs.get_job(job_id, user_id=user_id)
    after_snapshot = usage_metering.get_usage_snapshot(user_id)
    plan_entries = generation._load_plan_entries(
        source_video_id, video_pk=video_pk, owner_user_id=user_id, brand_id=None
    )
    expected_error = (
        "This video took too long to process. Please try again. "
        "If it keeps happening, contact support."
    )

    assert failed_job["status"] == "failed"
    assert failed_job["error"] == expected_error
    assert failed_job["attempts"] == 1
    assert after_snapshot["exports"]["used"] == before_snapshot["exports"]["used"]
    assert plan_entries[0]["clip_filename"] == f"1_{source_video_id}_v{video_pk}.mp4"
    assert (shorts_dir / f"{video_pk}_plan.json").exists()
    assert not (shorts_dir / f"{source_video_id}_plan.json").exists()
    assert plan_entries[0]["status"] == "failed"
    assert plan_entries[0]["render_error"] == expected_error
    assert any(
        record.levelno == logging.ERROR
        and "Media subprocess timeout" in record.getMessage()
        and "binary=ffmpeg" in record.getMessage()
        for record in caplog.records
    )


def test_media_runner_uses_filter_scripts_and_cleans_them_up(monkeypatch):
    observed_paths = []

    def fake_run(cmd, **kwargs):
        assert "-vf" not in cmd
        assert "-filter_complex" not in cmd
        video_script = Path(cmd[cmd.index("-filter_script:v") + 1])
        complex_script = Path(cmd[cmd.index("-filter_complex_script") + 1])
        observed_paths.extend([video_script, complex_script])
        assert video_script.read_text(encoding="utf-8") == "scale=1080:1920"
        assert complex_script.read_text(encoding="utf-8") == "[0:v]null[v]"
        return __import__("subprocess").CompletedProcess(cmd, 0)

    monkeypatch.setattr(media_utils.subprocess, "run", fake_run)

    media_utils.run_media_subprocess(
        [
            "/usr/bin/ffmpeg",
            "-vf",
            "scale=1080:1920",
            "-filter_complex",
            "[0:v]null[v]",
            "output.mp4",
        ],
        timeout=30,
        operation="compose_trimmed_with_background",
    )

    assert observed_paths
    assert all(not path.exists() for path in observed_paths)


def test_media_runner_wraps_e2big_as_terminal_start_error(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise OSError(errno.E2BIG, "Argument list too long")

    monkeypatch.setattr(media_utils.subprocess, "run", fake_run)

    with pytest.raises(MediaSubprocessStartError) as exc_info:
        media_utils.run_media_subprocess(
            ["/usr/bin/ffmpeg", "-version"],
            timeout=30,
            operation="compose_trimmed_with_background",
        )

    assert exc_info.value.errno == errno.E2BIG


def test_worker_fails_media_start_error_without_retry(monkeypatch, tmp_path, caplog):
    _configure_duckdb(monkeypatch, tmp_path, "worker_start_error.duckdb")
    user_id = str(uuid4())
    video_pk = 151
    source_video_id = "start-error-video"
    plan_index = 1
    shorts_dir = tmp_path / "shorts"

    _insert_user(user_id, "plan_free")
    _insert_video(video_pk, source_video_id, user_id)
    _write_plan(shorts_dir, source_video_id, video_pk=video_pk, plan_index=plan_index)
    monkeypatch.setattr(generation, "SHORTS_DIR", shorts_dir)
    monkeypatch.setattr(worker_module, "disk_guard_triggered", lambda **kwargs: False)

    def raise_start_error(*args, **kwargs):
        raise MediaSubprocessStartError(
            binary="ffmpeg",
            errno_value=errno.E2BIG,
            operation="compose_trimmed_with_background",
        )

    monkeypatch.setattr(worker_module, "_execute_render_job", raise_start_error)
    payload = _payload(video_pk, source_video_id, plan_index)
    payload["brand_id"] = None
    payload["options"]["brand_id"] = None
    queued = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=payload,
        input_hash=_input_hash(source_video_id, plan_index),
    )

    app = create_app()
    app.secret_key = "test-secret"
    with caplog.at_level(logging.ERROR):
        assert process_next_job(app, "worker-start-error-test") is True

    failed_job = render_jobs.get_job(queued["job"]["id"], user_id=user_id)
    assert failed_job["status"] == "failed"
    assert failed_job["attempts"] == 1
    assert any("failing without retry" in record.getMessage() for record in caplog.records)


def test_worker_marks_render_job_failed_without_retry_when_disk_is_full(monkeypatch, tmp_path, caplog):
    _configure_duckdb(monkeypatch, tmp_path, "worker_enospc_failure.duckdb")
    user_id = str(uuid4())
    video_pk = 202
    source_video_id = "disk-full-video"
    plan_index = 1
    shorts_dir = tmp_path / "shorts"
    source_path = tmp_path / "disk-full-video.mp4"
    source_path.write_bytes(b"not-a-real-video")

    _insert_user(user_id, "plan_free")
    _insert_video(video_pk, source_video_id, user_id)
    _write_plan(shorts_dir, source_video_id, video_pk=video_pk, plan_index=plan_index)

    monkeypatch.setattr(generation, "SHORTS_DIR", shorts_dir)
    monkeypatch.setattr(generation, "_get_user_storage_usage", lambda conn, current_user_id: {"used_bytes": 0, "limit_bytes": 10 * 1024**3})
    monkeypatch.setattr(generation, "_fetch_video_with_transcript", lambda current_video_pk: (source_video_id, "Disk Full Video", 180.0, "", []))
    monkeypatch.setattr(generation, "_resolve_source_video", lambda current_video_id: (source_path, False))
    monkeypatch.setattr(generation, "_cleanup_resolved_source_video", lambda path, is_temp: None)
    monkeypatch.setattr(generation, "_resolve_brand_subscribe_overlay_path", lambda brand_id: None)
    monkeypatch.setattr(generation, "load_background_preference", lambda owner_user_id, brand_id=None: None)
    monkeypatch.setattr(generation, "disk_guard_triggered", lambda **kwargs: False)
    monkeypatch.setattr(worker_module, "disk_guard_triggered", lambda **kwargs: False)
    monkeypatch.setattr(compositor, "_resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(compositor, "_resolve_ffprobe", lambda: "ffprobe")

    def _raise_enospc(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(generation, "_compose_trimmed_with_background", _raise_enospc)
    monkeypatch.setattr(generation, "_cut_clip", _raise_enospc)

    payload = _payload(video_pk, source_video_id, plan_index)
    payload["brand_id"] = None
    payload["options"]["brand_id"] = None

    queued = render_jobs.enqueue_render_job(
        user_id=user_id,
        payload=payload,
        input_hash=_input_hash(source_video_id, plan_index),
    )
    job_id = queued["job"]["id"]

    before_snapshot = usage_metering.get_usage_snapshot(user_id)
    reserve_result = usage_metering.reserve_export(user_id)
    assert reserve_result["allowed"] is True

    app = create_app()
    app.secret_key = "test-secret"

    with caplog.at_level(logging.ERROR):
        processed = process_next_job(app, "worker-enospc-test")

    assert processed is True

    failed_job = render_jobs.get_job(job_id, user_id=user_id)
    after_snapshot = usage_metering.get_usage_snapshot(user_id)
    plan_entries = generation._load_plan_entries(
        source_video_id, video_pk=video_pk, owner_user_id=user_id, brand_id=None
    )
    expected_error = "The system is busy right now. Please try again in a few minutes."

    assert failed_job["status"] == "failed"
    assert failed_job["error"] == expected_error
    assert failed_job["attempts"] == 1
    assert after_snapshot["exports"]["used"] == before_snapshot["exports"]["used"]
    assert plan_entries[0]["clip_filename"] == f"1_{source_video_id}_v{video_pk}.mp4"
    assert (shorts_dir / f"{video_pk}_plan.json").exists()
    assert not (shorts_dir / f"{source_video_id}_plan.json").exists()
    assert plan_entries[0]["status"] == "failed"
    assert plan_entries[0]["render_error"] == expected_error
    assert any(
        record.levelno == logging.ERROR
        and "Job failed without retry" in record.getMessage()
        for record in caplog.records
    )


def test_admin_operation_jobs_are_distinguishable_and_quota_exempt():
    metadata = admin_operation_job_metadata(
        {
            "workspace_kind": "customer",
            "acting_admin_id": "admin-1",
        }
    )

    assert metadata == {
        "job_origin": "admin",
        "made_by_admin": True,
        "quota_exempt": True,
        "acting_admin_id": "admin-1",
        "admin_operation_kind": "customer",
    }
    assert admin_operation_job_metadata(
        {"workspace_kind": "lead", "acting_admin_id": "admin-1"}
    ) == {}


def test_youtube_worker_rechecks_exact_duration_before_transcription(monkeypatch, tmp_path):
    downloaded = tmp_path / "youtube-source.mp4"
    downloaded.write_bytes(b"source")
    quota_checks = []

    def _check_quota(user_id, duration_seconds):
        quota_checks.append(duration_seconds)
        if len(quota_checks) == 1:
            return {"allowed": True, "reason": None}
        return {
            "allowed": False,
            "reason": "monthly_transcription",
            "remaining_minutes": 5,
        }

    class _Storage:
        backend_name = "s3"

        def exists(self, key):
            return False

    monkeypatch.setattr(worker_module, "is_transcription_quota_exempt_user", lambda user_id: False)
    monkeypatch.setattr(worker_module, "_is_unconverted_discovery_demo_transcription", lambda **kwargs: False)
    monkeypatch.setattr(worker_module, "check_source_video_quota", _check_quota)
    monkeypatch.setattr(worker_module, "_set_quick_session_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_module, "_set_job_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_module, "get_media_storage", lambda: _Storage())
    monkeypatch.setattr(worker_module, "_download_youtube_video", lambda *args, **kwargs: downloaded)
    monkeypatch.setattr(worker_module, "probe_exact_media_duration_seconds", lambda *args, **kwargs: 20 * 60)
    monkeypatch.setattr(
        worker_module,
        "_transcribe_with_whisper",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("transcription must not start")),
    )

    app = create_app()
    job = {
        "id": "youtube-quota-job",
        "user_id": str(uuid4()),
        "payload": {
            "quick_session_id": "quick-session",
            "video_pk": 42,
            "video_id": "quota123456",
            "video_url": "https://www.youtube.com/watch?v=quota123456",
            "duration_seconds": 10 * 60,
            "brand_id": str(uuid4()),
        },
    }

    with pytest.raises(worker_module.PermanentRenderJobError, match="5 minutes of transcription left"):
        worker_module._execute_ingest_youtube_job(app, job)
    assert quota_checks == [10 * 60, 20 * 60]


def test_youtube_worker_blocks_changed_quota_before_download(monkeypatch):
    monkeypatch.setattr(worker_module, "is_transcription_quota_exempt_user", lambda user_id: False)
    monkeypatch.setattr(worker_module, "_is_unconverted_discovery_demo_transcription", lambda **kwargs: False)
    monkeypatch.setattr(
        worker_module,
        "check_source_video_quota",
        lambda user_id, duration_seconds: {
            "allowed": False,
            "reason": "monthly_transcription",
            "remaining_minutes": 2,
        },
    )
    monkeypatch.setattr(
        worker_module,
        "_download_youtube_video",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("download must not start")),
    )

    app = create_app()
    job = {
        "id": "youtube-pre-download-quota-job",
        "user_id": str(uuid4()),
        "payload": {
            "quick_session_id": "quick-session",
            "video_pk": 43,
            "video_id": "quota654321",
            "video_url": "https://www.youtube.com/watch?v=quota654321",
            "duration_seconds": 10 * 60,
            "brand_id": str(uuid4()),
        },
    }

    with pytest.raises(worker_module.PermanentRenderJobError, match="2 minutes of transcription left"):
        worker_module._execute_ingest_youtube_job(app, job)


def test_autopilot_customer_jobs_are_marked_customer_made_and_quota_exempt(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "autopilot_customer_job.duckdb")
    user_id = str(uuid4())
    _insert_user(user_id, "plan_free")
    conn = db_service.get_db()
    try:
        conn.execute("ALTER TABLE shorts_users ADD COLUMN service_mode VARCHAR")
        conn.execute("UPDATE shorts_users SET service_mode = 'autopilot' WHERE id = ?", [user_id])
        conn.commit()
    finally:
        conn.close()

    queued = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_TRANSCRIBE_UPLOAD,
        payload={"job_origin": render_jobs.CUSTOMER_JOB_ORIGIN},
        input_hash="autopilot-customer-job",
    )

    payload = queued["job"]["payload"]
    assert payload["job_origin"] == render_jobs.CUSTOMER_JOB_ORIGIN
    assert payload["made_by_customer"] is True
    assert payload["quota_exempt"] is True


def test_interactive_render_origin_keeps_customer_and_admin_actions_separate():
    common = {
        "owner_user_id": "owner-1",
        "brand_id": "brand-1",
        "video_pk": 1,
        "auto_render_job": False,
        "discovery_pipeline_job": False,
    }

    assert generation._interactive_render_origin(**common) == (render_jobs.CUSTOMER_JOB_ORIGIN, None)
    assert generation._interactive_render_origin(**common, admin_operation=True) == (
        render_jobs.ADMIN_JOB_ORIGIN,
        None,
    )


def test_failed_admin_render_does_not_release_customer_export(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "admin_quota_exempt_failure.duckdb")
    user_id = str(uuid4())
    video_pk = 303
    source_video_id = "admin-render-video"
    _insert_user(user_id, "plan_free")
    _insert_video(video_pk, source_video_id, user_id)
    payload = _payload(video_pk, source_video_id, 1)
    payload.update(
        {
            "job_origin": render_jobs.ADMIN_JOB_ORIGIN,
            "made_by_admin": True,
            "quota_exempt": True,
            "acting_admin_id": "admin-1",
        }
    )
    queued = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_RENDER_SHORT,
        payload=payload,
        input_hash=_input_hash(source_video_id, 1),
    )
    released = []
    monkeypatch.setattr(render_jobs, "release_export", lambda value: released.append(value))

    render_jobs.mark_job_failed(queued["job"]["id"], "failed")

    assert released == []


def test_failed_admin_render_sends_one_terminal_alert(monkeypatch, tmp_path):
    _configure_duckdb(monkeypatch, tmp_path, "admin_failure_alert.duckdb")
    user_id = str(uuid4())
    video_pk = 304
    source_video_id = "admin-alert-video"
    _insert_user(user_id, "plan_free")
    _insert_video(video_pk, source_video_id, user_id)
    payload = _payload(video_pk, source_video_id, 1)
    payload.update({"job_origin": render_jobs.ADMIN_JOB_ORIGIN, "brand_id": payload["brand_id"]})
    queued = render_jobs.enqueue_worker_job(
        user_id=user_id,
        job_type=render_jobs.JOB_TYPE_RENDER_SHORT,
        payload=payload,
        input_hash=_input_hash(source_video_id, 1),
    )
    sent = []
    monkeypatch.setattr(render_jobs, "send_resend_email", lambda **kwargs: sent.append(kwargs) or {"ok": True})

    render_jobs.mark_job_failed(queued["job"]["id"], "worker exited", notify_admin=True)
    render_jobs.mark_job_failed(queued["job"]["id"], "worker exited", notify_admin=True)

    assert len(sent) == 1
    assert f"Session: {video_pk}" in sent[0]["text"]
    assert "worker exited" in sent[0]["text"]


def test_oom_killed_ffmpeg_is_detected_through_wrapped_exception():
    killed = __import__("subprocess").CalledProcessError(-9, ["ffmpeg"])
    wrapped = RuntimeError("compose failed")
    wrapped.__cause__ = killed

    assert worker_module._is_oom_killed_media_process(wrapped) is True
    assert worker_module._is_oom_killed_media_process(RuntimeError("ordinary failure")) is False


def test_discovery_oom_fallback_is_available_exactly_once():
    job = {
        "type": render_jobs.JOB_TYPE_RENDER_SHORT,
        "attempts": 1,
        "max_attempts": 3,
        "payload": {"job_origin": render_jobs.DISCOVERY_JOB_ORIGIN},
    }

    assert worker_module._discovery_oom_fallback_available(job) is True

    job["payload"]["discovery_fill_fallback"] = True
    assert worker_module._discovery_oom_fallback_available(job) is False


def test_discovery_oom_fallback_does_not_apply_to_customer_render():
    job = {
        "type": render_jobs.JOB_TYPE_RENDER_SHORT,
        "attempts": 1,
        "max_attempts": 3,
        "payload": {"job_origin": render_jobs.CUSTOMER_JOB_ORIGIN},
    }

    assert worker_module._discovery_oom_fallback_available(job) is False


def test_read_cgroup_memory_snapshot_reads_v2_memory_files(tmp_path):
    proc_cgroup = tmp_path / "proc-self-cgroup"
    cgroup_root = tmp_path / "cgroup"
    worker_cgroup = cgroup_root / "system.slice" / "minti-discovery.service"
    worker_cgroup.mkdir(parents=True)
    proc_cgroup.write_text("0::/system.slice/minti-discovery.service\n")
    (worker_cgroup / "memory.peak").write_text(str(512 * 1024 * 1024))
    (worker_cgroup / "memory.current").write_text(str(192 * 1024 * 1024))

    snapshot = worker_module._read_cgroup_memory_snapshot(
        proc_cgroup_path=proc_cgroup,
        cgroup_root=cgroup_root,
    )

    assert snapshot == {
        "cgroup_memory_peak_mb": 512.0,
        "cgroup_memory_current_mb": 192.0,
    }


def test_read_cgroup_memory_snapshot_is_best_effort(tmp_path):
    assert worker_module._read_cgroup_memory_snapshot(
        proc_cgroup_path=tmp_path / "missing",
        cgroup_root=tmp_path / "cgroup",
    ) == {
        "cgroup_memory_peak_mb": None,
        "cgroup_memory_current_mb": None,
    }
