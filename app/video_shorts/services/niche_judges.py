from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import requests

from app.video_shorts import youtube_api
from app.video_shorts.config import _openai_client
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.niche_identity import _duration_seconds, _json_value
from app.video_shorts.services.render_jobs import JOB_TYPE_NICHE_JUDGE_TEST, enqueue_worker_job
from app.video_shorts.services.youtube_quota import (
    record_youtube_data_api_call,
    research_youtube_api_key,
    require_youtube_quota_available,
)


MODEL_A = "gpt-4.1-mini"
MODEL_B = "gpt-4.1"
MODEL_C = "gpt-4.1"
TOPIC_MODEL = "gpt-4.1-mini"
FEATURE = "niche_judge_test"
VERDICTS = {"IN", "OUT", "UNSURE"}


class NicheJudgeError(RuntimeError):
    pass


def _youtube_get(session: requests.Session, method: str, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    require_youtube_quota_available(feature=FEATURE, method=method)
    response = session.get(
        f"{youtube_api.YOUTUBE_API_BASE}/{endpoint}",
        params={**params, "key": research_youtube_api_key()}, timeout=30,
    )
    record_youtube_data_api_call(feature=FEATURE, method=method)
    response.raise_for_status()
    return response.json() or {}


def _channel_input(session: requests.Session, channel_id: str) -> dict[str, Any]:
    payload = _youtube_get(
        session, "channels.list", "channels",
        {"part": "snippet,statistics,contentDetails", "id": channel_id, "maxResults": 1},
    )
    channel = (payload.get("items") or [None])[0]
    if not channel:
        raise NicheJudgeError(f"YouTube channel not found: {channel_id}")
    snippet = channel.get("snippet") or {}
    statistics = channel.get("statistics") or {}
    uploads = (((channel.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads") or "")
    videos: list[dict[str, str]] = []
    page_token = ""
    for _ in range(6):
        params = {"part": "contentDetails", "playlistId": uploads, "maxResults": 50}
        if page_token:
            params["pageToken"] = page_token
        page = _youtube_get(session, "playlistItems.list", "playlistItems", params)
        ids = [
            str((item.get("contentDetails") or {}).get("videoId") or "")
            for item in page.get("items") or []
        ]
        ids = [item for item in ids if item]
        if ids:
            details = _youtube_get(
                session, "videos.list", "videos",
                {"part": "snippet,contentDetails", "id": ",".join(ids), "maxResults": 50},
            )
            by_id = {str(item.get("id") or ""): item for item in details.get("items") or []}
            for video_id in ids:
                item = by_id.get(video_id) or {}
                if _duration_seconds((item.get("contentDetails") or {}).get("duration")) <= 180:
                    continue
                video_snippet = item.get("snippet") or {}
                videos.append({
                    "title": " ".join(str(video_snippet.get("title") or "").split())[:300],
                    "published_at": str(video_snippet.get("publishedAt") or ""),
                    "description": " ".join(str(video_snippet.get("description") or "").split())[:1000],
                })
                if len(videos) >= 30:
                    break
        if len(videos) >= 30:
            break
        page_token = str(page.get("nextPageToken") or "")
        if not page_token:
            break
    return {
        "channel_id": channel_id,
        "name": str(snippet.get("title") or channel_id),
        "description": " ".join(str(snippet.get("description") or "").split())[:3000],
        "subscribers": int(statistics.get("subscriberCount") or 0),
        "videos": videos,
    }


def _identity_for_prompt(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: payload.get(key)
        for key in ("summary", "topics", "core_terms", "exclusions", "person_types", "language", "format")
    }


def _usage_cost(response: Any, model: str) -> float:
    usage = response.usage
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or getattr(usage, "output_tokens", 0) or 0)
    prices = {
        "gpt-4.1-mini": (0.40, 1.60),
        "gpt-4.1": (2.00, 8.00),
    }
    input_price, output_price = prices.get(model, (2.00, 8.00))
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000


def _judge(model: str, system: str, user: dict[str, Any], max_tokens: int = 500) -> tuple[dict[str, Any], float]:
    if _openai_client is None:
        raise NicheJudgeError("OpenAI is not configured.")
    response = _openai_client.chat.completions.create(
        model=model, temperature=0, max_tokens=max_tokens,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
        ],
    )
    try:
        result = json.loads(response.choices[0].message.content or "{}")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise NicheJudgeError(f"{model} returned invalid JSON.") from exc
    return result, _usage_cost(response, model)


def _clean_reason(value: Any) -> str:
    return " ".join(str(value or "").split())[:600]


def _verdict(value: Any, *, allow_unsure: bool = False) -> str:
    clean = str(value or "").strip().upper()
    allowed = VERDICTS if allow_unsure else {"IN", "OUT"}
    if clean not in allowed:
        raise NicheJudgeError(f"Judge returned invalid verdict: {clean or 'empty'}")
    return clean


def _bounded(value: Any, minimum: int, maximum: int) -> int:
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError):
        return minimum


def _classify_topic_share(channel: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any]:
    videos = list(channel.get("videos") or [])[:15]
    if not videos:
        return {"results": [], "share": 0.0, "model": TOPIC_MODEL, "cost_usd": 0.0}
    payload, cost = _judge(
        TOPIC_MODEL,
        "Classify each supplied video title as on-topic or off-topic for the supplied generic niche. "
        "Use only the niche topics and core terms. A title is on-topic when its main subject belongs to "
        "the niche, not merely because it mentions a related word. Return every index exactly once as JSON: "
        '{"results":[{"index":0,"on_topic":true,"reason":"concise reason"}]}.',
        {
            "niche": {"topics": identity.get("topics") or [], "core_terms": identity.get("core_terms") or []},
            "titles": [{"index": index, "title": item.get("title", "")} for index, item in enumerate(videos)],
        },
        max_tokens=1200,
    )
    by_index = {}
    for item in payload.get("results") or []:
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if 0 <= index < len(videos) and index not in by_index:
            by_index[index] = {
                "title": videos[index].get("title", ""),
                "published_at": videos[index].get("published_at", ""),
                "on_topic": bool(item.get("on_topic")),
                "reason": _clean_reason(item.get("reason")),
            }
    if len(by_index) != len(videos):
        raise NicheJudgeError("Topic-share classifier did not return every title.")
    results = [by_index[index] for index in range(len(videos))]
    return {
        "results": results,
        "share": sum(item["on_topic"] for item in results) / len(results),
        "model": TOPIC_MODEL,
        "cost_usd": cost,
    }


def _run_judges(
    channel: dict[str, Any], identity: dict[str, Any], *, on_topic_share: float = 1.0,
    topic_results: list[dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = settings or {}
    out_threshold = float(settings.get("topic_out_threshold", .25))
    c_threshold = float(settings.get("topic_c_threshold", .40))
    low_confidence_max = int(settings.get("low_confidence_max", 75))
    shared = {
        "niche_identity": _identity_for_prompt(identity),
        "channel": {
            "name": channel["name"], "description": channel["description"],
            "subscribers": channel["subscribers"],
            "recent_long_form_videos": [
                {"title": item["title"], "published_at": item["published_at"]}
                for item in channel["videos"][:15]
            ],
        },
    }
    a, cost_a = _judge(
        MODEL_A,
        "You are the holistic peer-fit judge for a generic YouTube niche. Decide whether the creator's "
        "primary, recurring content and creator format belong in the supplied niche as a peer creator. "
        "Use only the supplied niche identity and channel evidence. Incidental topic overlap is insufficient. "
        "Treat person_types exactly as supplied; do not require credentials, professional roles, or expertise "
        "unless the identity explicitly lists them. "
        "Do not judge subscriber size or posting recency. Return JSON only: "
        '{"score":0-100,"verdict":"IN|OUT","reason":"one concise line"}.',
        shared,
    )
    topic_prompt = (
        "You are an independent rubric judge for a generic YouTube creator niche. Score only supplied evidence. "
        "topic_match is 0-50 for sustained primary-topic overlap; person_format_match is 0-30; "
        "exclusion_hit is -50 to 0; language is exactly 0 or 20. Do not consider subscriber size or activity. "
        "Treat person_types exactly as supplied; do not require credentials, professional roles, or expertise "
        "unless the identity explicitly lists them. "
        "Return JSON only with topic_match, person_format_match, exclusion_hit, language, verdict IN or OUT, "
        "and a one-line reason. Treat a computed total of 60 or more as IN, otherwise OUT."
    )
    b, cost_b = _judge(MODEL_B, topic_prompt, shared)
    a_score = _bounded(a.get("score"), 0, 100)
    a_verdict = _verdict(a.get("verdict"))
    topic_score = _bounded(b.get("topic_match"), 0, 50)
    format_score = _bounded(b.get("person_format_match"), 0, 30)
    exclusion_score = _bounded(b.get("exclusion_hit"), -50, 0)
    language_score = 20 if _bounded(b.get("language"), 0, 20) >= 20 else 0
    b_score = max(0, min(100, topic_score + format_score + exclusion_score + language_score))
    b_verdict = "IN" if b_score >= 60 else "OUT"
    result = {
        "judge_a_score": a_score, "judge_a_verdict": a_verdict,
        "judge_a_reason": _clean_reason(a.get("reason")),
        "judge_b_topic_score": topic_score, "judge_b_format_score": format_score,
        "judge_b_exclusion_score": exclusion_score, "judge_b_language_score": language_score,
        "judge_b_score": b_score, "judge_b_verdict": b_verdict,
        "judge_b_reason": _clean_reason(b.get("reason")),
        "judge_c_score": None, "judge_c_verdict": None, "judge_c_reason": None,
        "model_a": MODEL_A, "model_b": MODEL_B, "model_c": None,
        "on_topic_share": on_topic_share, "title_topic_results": topic_results or [],
        "decision_reason": "", "cost_usd": cost_a + cost_b,
    }
    if on_topic_share < out_threshold:
        result["final_verdict"] = "OUT"
        result["decision_reason"] = f"Forced OUT: on-topic share {on_topic_share:.0%} is below {out_threshold:.0%}."
        return result
    in_review_band = out_threshold <= on_topic_share < c_threshold
    low_confidence_in = (
        a_verdict == b_verdict == "IN"
        and (60 <= a_score <= low_confidence_max or 60 <= b_score <= low_confidence_max)
    )
    needs_c = a_verdict != b_verdict or in_review_band or low_confidence_in
    if not needs_c:
        result["final_verdict"] = a_verdict
        result["decision_reason"] = "Judge A and B agreed outside the mandatory review rules."
        return result
    c_input = {
        "niche_identity": _identity_for_prompt(identity),
        "channel": {
            "name": channel["name"], "description": channel["description"],
            "subscribers": channel["subscribers"],
            "last_30_long_form_titles": [
                {"title": item["title"], "published_at": item["published_at"]}
                for item in channel["videos"][:30]
            ],
            "descriptions_of_last_5": [item["description"] for item in channel["videos"][:5]],
        },
        "prior_judges": {
            "judge_a": {"score": a_score, "verdict": a_verdict, "reason": result["judge_a_reason"]},
            "judge_b": {"score": b_score, "verdict": b_verdict, "reason": result["judge_b_reason"]},
        },
        "topic_share": {"share": on_topic_share, "title_results": topic_results or []},
    }
    c, cost_c = _judge(
        MODEL_C,
        "You are the final reviewer for a generic YouTube peer niche. The decision rules require your review. "
        "Use the richer evidence and niche identity to decide whether the channel's primary recurring content "
        "and creator format belong. Treat person_types exactly as supplied; do not require credentials, "
        "professional roles, or expertise unless the identity explicitly lists them. Do not consider subscriber "
        "size or activity. Use UNSURE when evidence is "
        "genuinely mixed or insufficient. Return JSON only: "
        '{"score":0-100,"verdict":"IN|OUT|UNSURE","reason":"one concise line"}.',
        c_input, max_tokens=600,
    )
    result.update({
        "judge_c_score": _bounded(c.get("score"), 0, 100),
        "judge_c_verdict": _verdict(c.get("verdict"), allow_unsure=True),
        "judge_c_reason": _clean_reason(c.get("reason")),
        "model_c": MODEL_C, "cost_usd": result["cost_usd"] + cost_c,
    })
    result["final_verdict"] = result["judge_c_verdict"]
    result["decision_reason"] = result["judge_c_reason"]
    return result


def _deterministic_checks(channel: dict[str, Any], identity: dict[str, Any]) -> tuple[bool, bool]:
    subscriber_range = identity.get("subscriber_range") or {}
    minimum = subscriber_range.get("min")
    maximum = subscriber_range.get("max")
    subscribers = int(channel.get("subscribers") or 0)
    size_ok = (minimum in (None, "") or subscribers >= int(minimum)) and (
        maximum in (None, "") or subscribers <= int(maximum)
    )
    latest = None
    for item in channel.get("videos") or []:
        try:
            published = datetime.fromisoformat(str(item.get("published_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        latest = published if latest is None or published > latest else latest
    active_ok = bool(latest and (datetime.now(timezone.utc) - latest).days <= 60)
    return size_ok, active_ok


def enqueue_judge_test(niche_id: Any, user_id: str) -> dict[str, Any]:
    conn = get_db()
    try:
        identity = conn.execute(
            "SELECT version FROM niche_identity WHERE niche_id=? ORDER BY version DESC LIMIT 1", [niche_id]
        ).fetchone()
        if not identity:
            raise NicheJudgeError("Build the niche identity before running judge tests.")
        total = int((conn.execute(
            "SELECT COUNT(*) FROM niche_labels WHERE niche_id=?", [niche_id]
        ).fetchone() or [0])[0] or 0)
        if not total:
            raise NicheJudgeError("Import at least one test label first.")
        active = conn.execute(
            "SELECT id,status FROM niche_judge_runs WHERE niche_id=? AND status IN ('queued','running') LIMIT 1",
            [niche_id],
        ).fetchone()
        if active:
            conn.commit()
            return {"kind": "existing", "run_id": str(active[0]), "status": str(active[1])}
        run_id = str(uuid4())
        niche_settings = conn.execute(
            """SELECT COALESCE(judge_topic_out_threshold,.25),
                      COALESCE(judge_topic_c_threshold,.40),COALESCE(judge_low_confidence_max,75)
               FROM niches WHERE id=?""", [niche_id],
        ).fetchone()
        decision_settings = {
            "topic_out_threshold": float(niche_settings[0]),
            "topic_c_threshold": float(niche_settings[1]),
            "low_confidence_max": int(niche_settings[2]),
        }
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""INSERT INTO niche_judge_runs
                (id,niche_id,identity_version,status,total_count,message,created_by_user_id,decision_settings_json)
               VALUES (?,?,?,'queued',?,'Waiting for the judge worker.',?,{json_sql})""",
            [run_id, niche_id, int(identity[0]), total, user_id or None, json.dumps(decision_settings)],
        )
        owner = conn.execute(
            """SELECT CAST(b.owner_user_id AS VARCHAR) FROM niches n
               JOIN shorts_brands b ON CAST(b.id AS VARCHAR)=CAST(n.owner_brand_id AS VARCHAR)
               WHERE n.id=? LIMIT 1""", [niche_id],
        ).fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    try:
        job = enqueue_worker_job(
            user_id=str((owner or [user_id])[0] or user_id), job_type=JOB_TYPE_NICHE_JUDGE_TEST,
            payload={"niche_id": str(niche_id), "run_id": run_id, "job_origin": "niche_judge_test"},
            input_hash=hashlib.sha256(f"niche-judge:{run_id}".encode()).hexdigest(),
            priority=5,
        )
    except Exception as exc:
        mark_judge_test_failed(run_id, exc)
        raise
    return {"kind": job.get("kind"), "run_id": run_id, "job": job.get("job")}


def _save_judgment(niche_id: Any, run_id: str, identity_version: int, expected_label: str, channel: dict[str, Any], result: dict[str, Any], size_ok: bool, active_ok: bool) -> None:
    conn = get_db()
    try:
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""INSERT INTO niche_channel_judgments
                (niche_id,youtube_channel_id,channel_name,expected_label,identity_version,run_id,
                 judge_a_score,judge_a_verdict,judge_a_reason,
                 judge_b_topic_score,judge_b_format_score,judge_b_exclusion_score,
                 judge_b_language_score,judge_b_score,judge_b_verdict,judge_b_reason,
                 judge_c_score,judge_c_verdict,judge_c_reason,final_verdict,size_ok,active_ok,
                 model_a,model_b,model_c,cost_usd,title_topic_results_json,on_topic_share,
                 topic_model,topic_cost_usd,decision_reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,{json_sql},?,?,?,?)""",
            [niche_id, channel["channel_id"], channel["name"], expected_label, identity_version, run_id,
             result.get("judge_a_score"), result.get("judge_a_verdict"), result.get("judge_a_reason"),
             result.get("judge_b_topic_score"), result.get("judge_b_format_score"),
             result.get("judge_b_exclusion_score"), result.get("judge_b_language_score"),
             result.get("judge_b_score"), result.get("judge_b_verdict"), result.get("judge_b_reason"),
             result.get("judge_c_score"), result.get("judge_c_verdict"), result.get("judge_c_reason"),
             result["final_verdict"], size_ok, active_ok, result.get("model_a") or MODEL_A,
             result.get("model_b") or MODEL_B, result.get("model_c"), float(result.get("cost_usd") or 0),
             json.dumps(result.get("title_topic_results") or []), result.get("on_topic_share"),
             result.get("topic_model"), float(result.get("topic_cost_usd") or 0),
             result.get("decision_reason")],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def execute_judge_test(niche_id: Any, run_id: str) -> dict[str, Any]:
    started = time.monotonic()
    conn = get_db()
    try:
        run = conn.execute(
            "SELECT identity_version,decision_settings_json FROM niche_judge_runs WHERE id=? AND niche_id=?", [run_id, niche_id]
        ).fetchone()
        if not run:
            raise NicheJudgeError("Judge run not found.")
        identity_version = int(run[0])
        decision_settings = _json_value(run[1], {})
        identity_row = conn.execute(
            "SELECT payload_json FROM niche_identity WHERE niche_id=? AND version=?",
            [niche_id, identity_version],
        ).fetchone()
        if not identity_row:
            raise NicheJudgeError("The judge run identity version no longer exists.")
        identity = _json_value(identity_row[0], {})
        labels = conn.execute(
            "SELECT youtube_channel_id,label FROM niche_labels WHERE niche_id=? ORDER BY youtube_channel_id",
            [niche_id],
        ).fetchall()
        conn.execute(
            """UPDATE niche_judge_runs SET status='running',started_at=CURRENT_TIMESTAMP,
                      current_count=0,total_count=?,message='Fetching channel evidence and running judges.',
                      last_error=NULL WHERE id=?""", [len(labels), run_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    label_by_channel = {str(row[0]): str(row[1]) for row in labels}
    session = requests.Session()
    try:
        for index, channel_id in enumerate(label_by_channel, start=1):
            try:
                channel = _channel_input(session, channel_id)
                size_ok, active_ok = _deterministic_checks(channel, identity)
                topic = _classify_topic_share(channel, identity)
                result = _run_judges(
                    channel, identity, on_topic_share=topic["share"],
                    topic_results=topic["results"], settings=decision_settings,
                )
                result.update({
                    "topic_model": topic["model"], "topic_cost_usd": topic["cost_usd"],
                    "cost_usd": float(result.get("cost_usd") or 0) + float(topic["cost_usd"]),
                })
            except Exception as exc:
                channel = {"channel_id": channel_id, "name": channel_id, "subscribers": 0, "videos": []}
                size_ok, active_ok = False, False
                result = {
                    "judge_a_score": None, "judge_a_verdict": None,
                    "judge_a_reason": f"Evaluation error: {_clean_reason(exc)}",
                    "judge_b_topic_score": None, "judge_b_format_score": None,
                    "judge_b_exclusion_score": None, "judge_b_language_score": None,
                    "judge_b_score": None, "judge_b_verdict": None,
                    "judge_b_reason": f"Evaluation error: {_clean_reason(exc)}",
                    "judge_c_score": None, "judge_c_verdict": "UNSURE",
                    "judge_c_reason": f"Evaluation error: {_clean_reason(exc)}",
                    "final_verdict": "UNSURE", "model_a": MODEL_A, "model_b": MODEL_B,
                    "model_c": None, "topic_model": TOPIC_MODEL, "topic_cost_usd": 0,
                    "title_topic_results": [], "on_topic_share": None,
                    "decision_reason": f"Evaluation error: {_clean_reason(exc)}", "cost_usd": 0,
                }
            _save_judgment(
                niche_id, run_id, identity_version, label_by_channel[channel_id],
                channel, result, size_ok, active_ok,
            )
            progress = get_db()
            try:
                progress.execute(
                    "UPDATE niche_judge_runs SET current_count=?,message=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    [index, f"Judged {index} of {len(labels)} labeled channels.", run_id],
                )
                progress.commit()
            finally:
                progress.close()
    finally:
        session.close()
    conn = get_db()
    try:
        rows = conn.execute(
            """SELECT j.youtube_channel_id,j.channel_name,j.expected_label,j.final_verdict,
                      j.judge_a_verdict,j.judge_b_verdict,j.cost_usd,j.judge_c_verdict
               FROM niche_channel_judgments j WHERE j.run_id=?""", [run_id],
        ).fetchall()
        decided = [row for row in rows if str(row[3]) in {"IN", "OUT"}]
        correct = sum(str(row[2]) == str(row[3]) for row in decided)
        false_in = [{"channel_id": str(row[0]), "name": str(row[1])} for row in rows if str(row[2]) == "OUT" and str(row[3]) == "IN"]
        false_out = [{"channel_id": str(row[0]), "name": str(row[1])} for row in rows if str(row[2]) == "IN" and str(row[3]) == "OUT"]
        unsure = [{"channel_id": str(row[0]), "name": str(row[1])} for row in rows if str(row[3]) == "UNSURE"]
        agreement_rows = [row for row in rows if str(row[4]) in {"IN", "OUT"} and str(row[5]) in {"IN", "OUT"}]
        agreement = sum(str(row[4]) == str(row[5]) for row in agreement_rows)
        duration = time.monotonic() - started
        total_cost = sum(float(row[6] or 0) for row in rows)
        c_count = sum(str(row[7] or "") in VERDICTS for row in rows)
        summary = {
            "accuracy": (correct / len(decided)) if decided else 0,
            "decided": len(decided), "correct": correct,
            "false_in": false_in, "false_out": false_out, "unsure": unsure,
            "agreement_rate": (agreement / len(agreement_rows)) if agreement_rows else 0,
            "agreement_count": agreement, "agreement_total": len(agreement_rows),
            "c_count": c_count,
            "target_met": bool(decided and correct / len(decided) >= .90 and len(false_in) <= 3 and len(unsure) <= 10),
        }
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""UPDATE niche_judge_runs SET status='completed',summary_json={json_sql},
                      total_cost_usd=?,duration_seconds=?,completed_at=CURRENT_TIMESTAMP,
                      message='Judge test complete.' WHERE id=?""",
            [json.dumps(summary), total_cost, duration, run_id],
        )
        conn.commit()
        return {**summary, "run_id": run_id, "cost_usd": total_cost, "duration_seconds": duration}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def mark_judge_test_failed(run_id: str, error: Exception) -> None:
    conn = get_db()
    try:
        conn.execute(
            """UPDATE niche_judge_runs SET status='failed',last_error=?,message='Judge test failed.',
                      completed_at=CURRENT_TIMESTAMP WHERE id=?""",
            [_clean_reason(error), run_id],
        )
        conn.commit()
    finally:
        conn.close()


def load_judge_dashboard(conn: Any, niche_id: Any, requested_run_id: str = "") -> dict[str, Any]:
    runs = conn.execute(
        """SELECT id,identity_version,status,current_count,total_count,message,summary_json,
                  total_cost_usd,duration_seconds,started_at,completed_at,created_at,last_error
           FROM niche_judge_runs WHERE niche_id=? ORDER BY created_at DESC LIMIT 20""",
        [niche_id],
    ).fetchall()
    run_items = [
        {"id": str(row[0]), "identity_version": int(row[1]), "status": str(row[2]),
         "current": int(row[3] or 0), "total": int(row[4] or 0), "message": str(row[5] or ""),
         "summary": _json_value(row[6], {}), "cost_usd": float(row[7] or 0),
         "duration_seconds": float(row[8] or 0), "started_at": row[9], "completed_at": row[10],
         "created_at": row[11], "last_error": str(row[12] or "")}
        for row in runs
    ]
    selected = next((item for item in run_items if item["id"] == requested_run_id), None)
    if selected is None and run_items:
        selected = run_items[0]
    judgments = []
    if selected:
        rows = conn.execute(
            """SELECT j.youtube_channel_id,j.channel_name,j.expected_label,j.final_verdict,
                      j.judge_a_score,j.judge_a_verdict,j.judge_a_reason,
                      j.judge_b_score,j.judge_b_verdict,j.judge_b_reason,
                      j.judge_c_score,j.judge_c_verdict,j.judge_c_reason,j.size_ok,j.active_ok,
                      j.on_topic_share,j.decision_reason
               FROM niche_channel_judgments j
               WHERE j.run_id=? ORDER BY lower(j.channel_name)""", [selected["id"]],
        ).fetchall()
        judgments = [
            {"channel_id": str(row[0]), "channel_name": str(row[1]), "label": str(row[2] or ""),
             "final_verdict": str(row[3]), "a_score": row[4], "a_verdict": str(row[5] or ""),
             "a_reason": str(row[6] or ""), "b_score": row[7], "b_verdict": str(row[8] or ""),
             "b_reason": str(row[9] or ""), "c_score": row[10], "c_verdict": str(row[11] or ""),
             "c_reason": str(row[12] or ""), "size_ok": bool(row[13]), "active_ok": bool(row[14]),
             "on_topic_share": float(row[15]) if row[15] is not None else None,
             "decision_reason": str(row[16] or ""),
             "correct": str(row[2] or "") == str(row[3]),}
            for row in rows
        ]
    return {"runs": run_items, "selected": selected, "judgments": judgments,
            "active": any(item["status"] in {"queued", "running"} for item in run_items)}
