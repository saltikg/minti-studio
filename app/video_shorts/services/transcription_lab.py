from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from app.video_shorts.services.brands import get_brand_language_settings, normalize_spoken_language
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.media_utils import _cleanup_resolved_source_video, _resolve_source_video
from app.video_shorts.services.render_jobs import enqueue_worker_job
from app.video_shorts.services.word_timing import create_engine


LAB_JOB_TYPE = "transcription_lab"
LAB_JOB_PRIORITY = -120


def ensure_schema(conn) -> None:
    json_type = "JSONB" if getattr(conn, "backend_name", "") == "postgres" else "TEXT"
    id_type = "BIGSERIAL" if getattr(conn, "backend_name", "") == "postgres" else "BIGINT"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS transcription_lab_runs (
            id {id_type} PRIMARY KEY, video_pk BIGINT NOT NULL, source_input TEXT,
            source_video_id TEXT, title TEXT, status TEXT NOT NULL DEFAULT 'queued',
            job_id TEXT, result_json {json_type}, error TEXT, created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, finished_at TIMESTAMP
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS transcription_lab_verdicts (
            id {id_type} PRIMARY KEY, run_id BIGINT NOT NULL, clip_index INTEGER NOT NULL,
            verdict TEXT NOT NULL, note TEXT, created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(run_id, clip_index)
        )
    """)


def _json_value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _parse_json(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or "null")
    except Exception:
        return None


def resolve_video(conn, source: str) -> dict[str, Any] | None:
    value = str(source or "").strip()
    token_match = re.search(r"/(?:s|share)/([^/?#]+)", value)
    if token_match:
        row = conn.execute("""
            SELECT yv.id, yv.video_id, yv.title, yv.owner_user_id, yv.brand_id
            FROM short_share_links sl
            JOIN shorts_generated_videos gv ON CAST(gv.id AS VARCHAR)=CAST(sl.generated_video_id AS VARCHAR)
            JOIN youtube_videos yv ON CAST(yv.video_id AS VARCHAR)=CAST(gv.source_video_id AS VARCHAR)
            WHERE sl.token=? ORDER BY yv.id DESC LIMIT 1
        """, [token_match.group(1)]).fetchone()
    else:
        youtube_id = ""
        for pattern in (r"[?&]v=([\w-]{6,})", r"youtu\.be/([\w-]{6,})", r"/shorts/([\w-]{6,})"):
            match = re.search(pattern, value)
            if match:
                youtube_id = match.group(1)
                break
        if value.isdigit():
            row = conn.execute("SELECT id,video_id,title,owner_user_id,brand_id FROM youtube_videos WHERE id=? LIMIT 1", [int(value)]).fetchone()
        elif youtube_id:
            row = conn.execute("SELECT id,video_id,title,owner_user_id,brand_id FROM youtube_videos WHERE video_id=? ORDER BY id DESC LIMIT 1", [youtube_id]).fetchone()
        else:
            row = conn.execute("SELECT id,video_id,title,owner_user_id,brand_id FROM youtube_videos WHERE video_url=? ORDER BY id DESC LIMIT 1", [value]).fetchone()
    if not row:
        return None
    return {"video_pk": int(row[0]), "video_id": str(row[1]), "title": str(row[2] or ""), "owner_user_id": str(row[3] or ""), "brand_id": str(row[4] or "")}


def selected_clips(conn, video: dict[str, Any]) -> list[dict[str, Any]]:
    rows = conn.execute("""
        SELECT id, clip_filename, raw_plan_entry_json
        FROM shorts_generated_videos
        WHERE CAST(source_video_id AS VARCHAR)=? AND NULLIF(TRIM(COALESCE(clip_filename,'')),'') IS NOT NULL
        ORDER BY created_at ASC, id ASC
    """, [video["video_id"]]).fetchall()
    clips: list[dict[str, Any]] = []
    seen: set[tuple[float, float]] = set()
    for row in rows:
        raw = _parse_json(row[2]) or {}
        try:
            start = float(raw.get("start", raw.get("start_time")))
            end = float(raw.get("end", raw.get("end_time")))
        except (TypeError, ValueError):
            continue
        if end <= start or (start, end) in seen:
            continue
        seen.add((start, end))
        clips.append({"index": len(clips) + 1, "generated_video_id": str(row[0]), "clip_filename": str(row[1]), "title": str(raw.get("title") or f"Clip {len(clips)+1}"), "start": start, "end": end})
    return clips


def enqueue_run(source: str, created_by: str) -> dict[str, Any]:
    conn = get_db()
    try:
        ensure_schema(conn)
        video = resolve_video(conn, source)
        if not video:
            raise ValueError("No already-ingested video matched that input")
        configured_language = get_brand_language_settings(conn, video.get("brand_id"))["spoken_language"]
        transcript_row = conn.execute(
            "SELECT detected_language FROM youtube_transcripts WHERE video_id=? LIMIT 1",
            [video["video_id"]],
        ).fetchone()
        detected_language = normalize_spoken_language(transcript_row[0] if transcript_row else None)
        known_language = detected_language if detected_language != "auto" else configured_language
        if known_language not in {"auto", "en"}:
            raise ValueError("Transcription Lab is English-only for now")
        clips = selected_clips(conn, video)
        if not clips:
            raise ValueError("That video has no selected/rendered clips")
        run_id = int(conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM transcription_lab_runs").fetchone()[0])
        conn.execute("""
            INSERT INTO transcription_lab_runs (id,video_pk,source_input,source_video_id,title,status,created_by)
            VALUES (?,?,?,?,?, 'queued',?)
        """, [run_id, video["video_pk"], source, video["video_id"], video["title"], created_by])
        conn.commit()
        digest = hashlib.sha256(f"transcription-lab:{run_id}".encode()).hexdigest()
        queued = enqueue_worker_job(
            user_id=video["owner_user_id"] or created_by, job_type=LAB_JOB_TYPE,
            payload={"run_id": run_id, "video_pk": video["video_pk"], "video_id": video["video_id"], "job_origin": "discovery_demo"},
            input_hash=digest, max_attempts=1, priority=LAB_JOB_PRIORITY,
        )
        job_id = str((queued.get("job") or {}).get("id") or "")
        conn.execute("UPDATE transcription_lab_runs SET job_id=? WHERE id=?", [job_id, run_id])
        conn.commit()
        return {"run_id": run_id, "job_id": job_id, "clip_count": len(clips)}
    finally:
        conn.close()


def customer_work_active() -> bool:
    conn = get_db_readonly()
    try:
        origin = "COALESCE(payload_json->>'job_origin','')" if getattr(conn, "backend_name", "") == "postgres" else "COALESCE(json_extract_string(payload_json,'$.job_origin'),'')"
        return bool(conn.execute(f"SELECT 1 FROM shorts_render_jobs WHERE status IN ('queued','processing') AND {origin} NOT IN ('discovery_demo','admin') AND type<>? LIMIT 1", [LAB_JOB_TYPE]).fetchone())
    finally:
        conn.close()


def execute_run(payload: dict[str, Any]) -> dict[str, Any]:
    run_id = int(payload["run_id"])
    conn = get_db()
    source_path: Path | None = None
    is_temp = False
    try:
        ensure_schema(conn)
        video = resolve_video(conn, str(payload["video_pk"]))
        if not video:
            raise RuntimeError("Lab source video disappeared")
        clips = selected_clips(conn, video)
        conn.close()
        conn = None
        source_path, is_temp = _resolve_source_video(video["video_id"], video_pk=video["video_pk"])
        if not source_path:
            raise RuntimeError("Source media is not available in storage")
        windows = [{"start": clip["start"], "end": clip["end"]} for clip in clips]
        left = create_engine("whisper1").build(source_path, windows)
        language = (left.language or "").lower()
        if language not in {"en", "eng", "english"}:
            raise RuntimeError(f"Transcription Lab is English-only; detected {language or 'unknown'}")
        aligner = "whisperx"
        right = create_engine("gpt_transcribe+align", aligner=aligner).build(
            source_path, windows, language_hint=language,
        )
        result_clips = []
        for clip in clips:
            lw = [word for word in left.words if word.end >= clip["start"] and word.start <= clip["end"]]
            rw = [word for word in right.words if word.end >= clip["start"] and word.start <= clip["end"]]
            result_clips.append({**clip, "left_words": [word.__dict__ for word in lw], "right_words": [word.__dict__ for word in rw], "metrics": compare_words(lw, rw, clip)})
        result = {"left": left.to_dict(), "right": right.to_dict(), "clips": result_clips, "aligner": aligner}
        conn = get_db()
        conn.execute("UPDATE transcription_lab_runs SET status='done',result_json=?,finished_at=CURRENT_TIMESTAMP,error=NULL WHERE id=?", [_json_value(result), run_id])
        conn.commit()
        return {"run_id": run_id, "clip_count": len(result_clips)}
    except Exception as exc:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        conn = get_db()
        conn.execute("UPDATE transcription_lab_runs SET status='failed',error=?,finished_at=CURRENT_TIMESTAMP WHERE id=?", [str(exc), run_id])
        conn.commit()
        raise
    finally:
        _cleanup_resolved_source_video(source_path, is_temp)
        if conn is not None:
            conn.close()


def compare_words(left: list[Any], right: list[Any], clip: dict[str, Any]) -> dict[str, float]:
    a, b = [_norm(w.text) for w in left], [_norm(w.text) for w in right]
    wer = _edit_distance(a, b) / max(1, len(a))
    pairs = [(x, y) for x, y in zip(left, right) if _norm(x.text) == _norm(y.text)]
    deltas = sorted([max(abs(x.start-y.start), abs(x.end-y.end)) * 1000 for x, y in pairs])
    snap_left = (left[0].start, left[-1].end) if left else (clip["start"], clip["end"])
    snap_right = (right[0].start, right[-1].end) if right else (clip["start"], clip["end"])
    return {"wer": wer, "word_delta_mean_ms": sum(deltas)/max(1,len(deltas)), "word_delta_p95_ms": _percentile(deltas, .95), "word_delta_max_ms": max(deltas or [0]), "snap_start_delta_ms": abs(snap_left[0]-snap_right[0])*1000, "snap_end_delta_ms": abs(snap_left[1]-snap_right[1])*1000}


def _norm(value: str) -> str:
    return re.sub(r"[^\w']+", "", value.lower())


def _edit_distance(a: list[str], b: list[str]) -> int:
    row = list(range(len(b)+1))
    for i, left in enumerate(a, 1):
        nxt = [i]
        for j, right in enumerate(b, 1):
            nxt.append(min(nxt[-1]+1, row[j]+1, row[j-1]+(left != right)))
        row = nxt
    return row[-1]


def _percentile(values: list[float], fraction: float) -> float:
    return values[min(len(values)-1, max(0, int(round((len(values)-1)*fraction))))] if values else 0.0
