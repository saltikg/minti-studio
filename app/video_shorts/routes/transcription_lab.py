from __future__ import annotations

import json

from flask import flash, g, redirect, render_template, request, url_for

from app.video_shorts import video_shorts_bp
from app.video_shorts.routes.auth import require_admin
from app.video_shorts.services.db import get_db
from app.video_shorts.services.media_access import media_url_for_authorized_asset
from app.video_shorts.services.transcription_lab import LAB_ENGINE_CHOICES, ensure_schema, enqueue_run


def _decoded(value):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or "null")
    except Exception:
        return None


@video_shorts_bp.route("/admin/transcription-lab", methods=["GET", "POST"])
@require_admin
def admin_transcription_lab():
    current_user = getattr(g, "vs_current_user", None) or {}
    if request.method == "POST":
        source = (request.form.get("source") or "").strip()
        engine_names = [
            name for name in request.form.getlist("engine_names")
            if name in LAB_ENGINE_CHOICES
        ]
        try:
            result = enqueue_run(
                source,
                str(current_user.get("id") or "admin"),
                engine_names or list(LAB_ENGINE_CHOICES),
            )
            flash(f"Lab run #{result['run_id']} queued for {result['clip_count']} clips.", "success")
        except Exception as exc:
            flash(str(exc), "danger")
        return redirect(url_for("video_shorts_bp.admin_transcription_lab"))
    conn = get_db()
    try:
        ensure_schema(conn)
        rows = conn.execute("""
            SELECT r.id,r.title,r.source_video_id,r.status,r.result_json,r.error,r.created_at,r.finished_at,
                   COALESCE(SUM(CASE WHEN v.verdict='left' THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN v.verdict='right' THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN v.verdict='same' THEN 1 ELSE 0 END),0),
                   yv.owner_user_id,yv.brand_id,
                   (SELECT yt.detected_language FROM youtube_transcripts yt
                    WHERE yt.video_id=r.source_video_id LIMIT 1)
            FROM transcription_lab_runs r
            JOIN youtube_videos yv ON yv.id=r.video_pk
            LEFT JOIN transcription_lab_verdicts v ON v.run_id=r.id
            WHERE r.source_video_id <> 'GG3DXuooheg'
            GROUP BY r.id,r.title,r.source_video_id,r.status,r.result_json,r.error,r.created_at,r.finished_at,
                     yv.owner_user_id,yv.brand_id
            ORDER BY r.created_at DESC LIMIT 50
        """).fetchall()
        runs = []
        metric_rows = []
        for row in rows:
            result = _decoded(row[4]) or {}
            stored_language = str(row[13] or "").strip().lower()
            if stored_language and stored_language not in {"en", "eng", "english"}:
                continue
            result_language = str((result.get("left") or {}).get("language") or "").strip().lower()
            if result_language and result_language not in {"en", "eng", "english"}:
                continue
            for clip in result.get("clips") or []:
                clip["media_url"] = media_url_for_authorized_asset(
                    clip.get("clip_filename") or "", row[11], row[12]
                )
            runs.append({"id":row[0],"title":row[1],"video_id":row[2],"status":row[3],"result":result,"error":row[5],"created_at":row[6],"finished_at":row[7],"left_count":row[8],"right_count":row[9],"same_count":row[10]})
            if str(row[3] or "").lower() == "done":
                metric_rows.extend([clip.get("metrics") or {} for clip in result.get("clips") or []])
        metric_keys = ("wer", "word_delta_mean_ms", "word_delta_p95_ms", "word_delta_max_ms", "snap_start_delta_ms", "snap_end_delta_ms")
        averages = {key: sum(float(row.get(key) or 0) for row in metric_rows) / max(1, len(metric_rows)) for key in metric_keys}
        conn.commit()
    finally:
        conn.close()
    return render_template(
        "transcription_lab.html",
        admin_title="Transcription Lab",
        runs=runs,
        averages=averages,
        metric_count=len(metric_rows),
        engine_choices=LAB_ENGINE_CHOICES,
    )


@video_shorts_bp.route("/admin/transcription-lab/<int:run_id>/verdict", methods=["POST"])
@require_admin
def admin_transcription_lab_verdict(run_id: int):
    verdict = (request.form.get("verdict") or "").strip().lower()
    if verdict not in {"left", "right", "same"}:
        flash("Invalid verdict.", "danger")
        return redirect(url_for("video_shorts_bp.admin_transcription_lab"))
    clip_index = int(request.form.get("clip_index") or 0)
    current_user = getattr(g, "vs_current_user", None) or {}
    conn = get_db()
    try:
        ensure_schema(conn)
        verdict_id = int(conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM transcription_lab_verdicts").fetchone()[0])
        conn.execute("""
            INSERT INTO transcription_lab_verdicts (id,run_id,clip_index,verdict,note,created_by)
            VALUES (?,?,?,?,?,?) ON CONFLICT (run_id,clip_index) DO UPDATE
            SET verdict=excluded.verdict,note=excluded.note,created_by=excluded.created_by,created_at=CURRENT_TIMESTAMP
        """, [verdict_id,run_id,clip_index,verdict,(request.form.get("note") or "").strip(),str(current_user.get("id") or "admin")])
        conn.commit()
    finally:
        conn.close()
    flash("Verdict saved.", "success")
    return redirect(url_for("video_shorts_bp.admin_transcription_lab", _anchor=f"run-{run_id}"))
