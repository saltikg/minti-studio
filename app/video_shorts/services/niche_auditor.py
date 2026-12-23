from __future__ import annotations

import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import requests

from app.video_shorts.config import OUTREACH_MAX_SUBS
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.niche_identity import _json_value, latest_niche_identity
from app.video_shorts.services.niche_judges import (
    MODEL_C,
    RATE_LIMIT_RETRIES,
    _channel_input,
    _clean_reason,
    _identity_for_prompt,
    _is_recent,
    _judge,
    recent_admin_decisions,
)
from app.video_shorts.services.render_jobs import JOB_TYPE_NICHE_AUDIT, enqueue_worker_job


AUDIT_MODEL = MODEL_C
AUDIT_CONCURRENCY = 5
AUDIT_FAIL_ALARM_RATE = 0.10
AUDIT_VERDICTS = {"PASS", "FAIL", "UNSURE"}
AUDIT_CHECKS = {"primary_focus", "exclusion", "language", "evidence", "none"}
_BRAND_OR_CLINIC_RE = re.compile(
    r"\b(clinic|center|centre|hospital|health system|medical group|wellness|network|media|podcast|team)\b",
    re.IGNORECASE,
)
_CREATOR_TYPE_EXCLUSION_RE = re.compile(
    r"\b(individual|organization|organisation|clinic|hospital|brand|company|team|media|"
    r"podcast|network|journalist|credential|clinician|non-clinician|doctor|physician|presenter|"
    r"faceless|supplement compan(?:y|ies))\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s<>()\[\]{}\"']+", re.IGNORECASE)


class NicheAuditError(RuntimeError):
    pass


def _published_at(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _audit_evidence(channel: dict[str, Any]) -> dict[str, Any]:
    long_form = list(channel.get("videos") or [])[:30]
    shorts = list(channel.get("shorts") or [])[:30]
    use_long_form = len(long_form) >= 5
    selected = long_form if use_long_form else shorts
    uploads = list(channel.get("uploads") or long_form + shorts)
    dated = [(item, _published_at(item.get("published_at"))) for item in uploads]
    last_upload = max((date for _, date in dated if date is not None), default=None)
    return {
        "format": "long_form" if use_long_form else "shorts_only",
        "titles": [
            {"title": item.get("title", ""), "published_at": item.get("published_at", "")}
            for item in selected[:30]
        ],
        "last_five_descriptions": [item.get("description", "") for item in selected[:5]],
        "about_links": _URL_RE.findall(str(channel.get("description") or ""))[:20],
        "last_upload_at": last_upload,
        "active": any(_is_recent(item) for item in uploads),
    }


def _audit_identity(identity: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Keep creator/entity restrictions out of niche membership evidence."""
    prompt_identity = dict(_identity_for_prompt(identity))
    exclusions = [str(item) for item in prompt_identity.get("exclusions") or []]
    creator_exclusions = [item for item in exclusions if _CREATOR_TYPE_EXCLUSION_RE.search(item)]
    prompt_identity["exclusions"] = [item for item in exclusions if item not in creator_exclusions]
    return prompt_identity, creator_exclusions


def _audit_channel(
    channel_id: str, identity: dict[str, Any], *, policy_version: str = "text_v1",
    admin_examples: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    session = requests.Session()
    try:
        channel = _channel_input(session, channel_id)
    finally:
        session.close()
    evidence = _audit_evidence(channel)
    membership_identity, creator_exclusions = _audit_identity(identity)
    human_review = str(policy_version or "text_v1") == "human_v2"
    visual = {"summary": {}, "model": None, "cost_usd": 0.0, "cached": True}
    if human_review:
        from app.video_shorts.services.niche_visual_evidence import visual_evidence
        visual = visual_evidence(channel)
    human_rule = (
        " Use the anchor-derived audience in the identity as the primary audience definition. Ask: Does this "
        "channel regularly speak to the anchor's audience about the niche's core topics? Content aimed mainly "
        "at a different age, life stage, or need must FAIL even when some topics overlap. Membership requires "
        "all four conditions: the channel's audience matches the identity audience; "
        "the identity topics are a recurring central theme rather than occasional mentions; the channel is "
        "not primarily product or brand marketing; and no content exclusion applies. Topic frequency is only "
        "one signal: low explicit frequency cannot force FAIL when description, banner, visuals, and content "
        "meaning clearly establish audience and centrality, while high frequency cannot force PASS when the "
        "audience mismatches or the channel primarily markets products. Product or brand marketing channels "
        "must FAIL membership even when their content is topically relevant. Use the supplied same-niche admin "
        "decisions only as calibration examples, never as evidence about this channel."
        if human_review else ""
    )
    payload, cost = _judge(
        AUDIT_MODEL,
        "You are the final, independent quality auditor for a generic YouTube content niche. Be stricter "
        "than a discovery classifier and do not rely on any earlier judge decision. Membership is based ONLY "
        "on whether the channel's primary recurring focus matches the identity, every supplied exclusion, "
        "and content language. Organizations, clinics, brands, teams, journalists, podcasts, and non-clinician "
        "creators may all be niche members when their content is primarily on-topic. Separately assess outreach "
        "fit: whether this is an individual creator and whether the person type matches the identity. Those "
        "outreach checks must never change the membership verdict. If an identity exclusion describes creator "
        "type, organization/brand/clinic status, credentials, person type, or presentation format, apply it only "
        "to outreach and NEVER to membership. Only exclusions about the subject/content itself can fail niche "
        "membership. Upload activity is checked separately. "
        "Shorts-only channels are valid peer "
        "members and must not fail merely because they lack long-form videos; use the supplied Shorts as the "
        "content evidence in that case. Do not create additional checks from the identity format field. "
        + human_rule + " Independently set brand_channel=true only when the channel itself is presented as a "
        "product, app, program, clinic, course, or company brand rather than a person-led creator. A person-led "
        "creator who sells a program, book, clinic service, or course on the side is not a brand channel. This "
        "flag is informational and must not override the ordinary membership verdict; apply any commercial "
        "exclusion in the supplied niche identity normally. Use PASS only when all checks pass, "
        "FAIL when a check clearly fails, and UNSURE when the evidence is genuinely insufficient or mixed. "
        "Return JSON only: {\"verdict\":\"PASS|FAIL|UNSURE\",\"failed_check\":"
        "\"primary_focus|exclusion|language|evidence|none\",\"reason\":\"one concise line\","
        "\"brand_channel\":true|false,\"brand_reason\":\"one concise line\","
        "\"outreach\":{\"individual_creator\":true|false|null,\"person_type_ok\":true|false|null,"
        "\"reason\":\"one concise line\"}}.",
        {
            "niche_identity": membership_identity,
            "outreach_only_creator_exclusions": creator_exclusions,
            "channel": {
                "name": channel.get("name"),
                "description": channel.get("description"),
                "about_links": evidence["about_links"],
                "subscribers": channel.get("subscribers"),
                "evidence_format": evidence["format"],
                "last_upload_at": evidence["last_upload_at"].isoformat() if evidence["last_upload_at"] else None,
                "last_30_titles": evidence["titles"],
                "last_5_video_descriptions": evidence["last_five_descriptions"],
                "visual_evidence": visual.get("summary") or {},
            },
            "recent_admin_decisions_for_this_niche": ([
                item for item in (admin_examples or [])
                if str(item.get("channel_id") or "") != str(channel_id)
            ][:12] if human_review else []),
        },
        max_tokens=550,
    )
    verdict = str(payload.get("verdict") or "").strip().upper()
    if verdict not in AUDIT_VERDICTS:
        raise NicheAuditError(f"Auditor returned invalid verdict: {verdict or 'empty'}")
    brand_channel = bool(payload.get("brand_channel") is True)
    brand_reason = _clean_reason(payload.get("brand_reason")) if brand_channel else ""
    failed_check = str(payload.get("failed_check") or "none").strip().lower()[:80]
    if failed_check not in AUDIT_CHECKS:
        raise NicheAuditError(f"Auditor returned invalid failed_check: {failed_check or 'empty'}")
    if verdict == "PASS":
        failed_check = "none"
    outreach_payload = payload.get("outreach") if isinstance(payload.get("outreach"), dict) else {}
    individual_creator = outreach_payload.get("individual_creator")
    person_type_ok = outreach_payload.get("person_type_ok")
    size_ok = 1000 <= int(channel.get("subscribers") or 0) <= OUTREACH_MAX_SUBS
    brand_or_clinic = bool(_BRAND_OR_CLINIC_RE.search(str(channel.get("name") or "")))
    outreach_eligible = bool(
        verdict == "PASS" and individual_creator is True and person_type_ok is True
        and size_ok and not brand_or_clinic and evidence["active"]
    )
    return {
        "channel": channel, "verdict": verdict, "failed_check": failed_check,
        "reason": _clean_reason(payload.get("reason")), "evidence": evidence,
        "activity_ok": bool(evidence["active"]),
        "model": AUDIT_MODEL, "cost_usd": cost + float(visual.get("cost_usd") or 0),
        "visual_evidence": visual.get("summary") or {},
        "visual_model": visual.get("model"),
        "visual_cost_usd": float(visual.get("cost_usd") or 0),
        "brand_channel": brand_channel, "brand_channel_reason": brand_reason,
        "latency_seconds": time.monotonic() - started,
        "outreach": {
            "individual_creator": individual_creator if isinstance(individual_creator, bool) else None,
            "person_type_ok": person_type_ok if isinstance(person_type_ok, bool) else None,
            "size_ok": size_ok, "brand_or_clinic": brand_or_clinic,
            "eligible": outreach_eligible,
            "reason": _clean_reason(outreach_payload.get("reason")),
        },
    }


def _new_run(
    niche_id: Any, identity_version: int, scope: str, total: int,
    *, growth_revision: int | None = None, user_id: str | None = None, status: str = "running",
    policy_override: str | None = None,
) -> str:
    run_id = str(uuid4())
    conn = get_db()
    try:
        policy_row = conn.execute(
            "SELECT COALESCE(review_policy_version,'text_v1') FROM niches WHERE id=?", [niche_id]
        ).fetchone()
        policy_version = str(policy_override or (policy_row[0] if policy_row else "text_v1") or "text_v1")
        conn.execute(
            """INSERT INTO niche_audit_runs
               (id,niche_id,identity_version,growth_revision,scope,status,total_count,model,message,
                created_by_user_id,policy_version)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [run_id, niche_id, identity_version, growth_revision, scope, status, total,
             AUDIT_MODEL, "Waiting for the audit worker." if status == "queued" else "Auditing channels.",
             user_id, policy_version],
        )
        conn.commit()
    finally:
        conn.close()
    return run_id


def _save_result(run_id: str, niche_id: Any, expected_label: str | None, result: dict[str, Any]) -> None:
    channel = result["channel"]
    evidence = result["evidence"]
    conn = get_db()
    try:
        outreach = result.get("outreach") or {}
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""INSERT INTO niche_channel_audits
               (run_id,niche_id,youtube_channel_id,channel_name,expected_label,verdict,failed_check,
                reason,evidence_format,subscriber_count,last_upload_at,model,cost_usd,latency_seconds,
                outreach_individual_creator,outreach_person_type_ok,outreach_size_ok,
                outreach_brand_or_clinic,outreach_eligible,outreach_reason,
                visual_evidence_json,visual_model,visual_cost_usd,activity_ok,
                brand_channel,brand_channel_reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,{json_sql},?,?,?,?,?)""",
            [run_id, niche_id, channel["channel_id"], channel["name"], expected_label,
             result["verdict"], result["failed_check"], result["reason"], evidence["format"],
             channel.get("subscribers"), evidence.get("last_upload_at"), result["model"],
             float(result.get("cost_usd") or 0), float(result.get("latency_seconds") or 0),
             outreach.get("individual_creator"), outreach.get("person_type_ok"), outreach.get("size_ok"),
             outreach.get("brand_or_clinic"), outreach.get("eligible"), outreach.get("reason"),
             json.dumps(result.get("visual_evidence") or {}), result.get("visual_model"),
             float(result.get("visual_cost_usd") or 0), bool(result.get("activity_ok")),
             bool(result.get("brand_channel")), result.get("brand_channel_reason") or None],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _member_audit_rows(
    conn: Any, niche_id: Any, identity_version: int,
    growth_revision: int | None,
) -> list[tuple[Any, Any]]:
    if growth_revision is None:
        return conn.execute(
            """SELECT DISTINCT youtube_channel_id,NULL FROM niche_channels
               WHERE niche_id=? AND COALESCE(pending_audit,FALSE)=TRUE
                 AND COALESCE(audit_override,FALSE)=FALSE ORDER BY youtube_channel_id""",
            [niche_id],
        ).fetchall()
    return conn.execute(
        """SELECT DISTINCT nc.youtube_channel_id,NULL
             FROM niche_channels nc
             LEFT JOIN niche_audit_runs prior ON prior.id=nc.audit_run_id
            WHERE nc.niche_id=? AND COALESCE(nc.pending_audit,FALSE)=TRUE
              AND COALESCE(nc.audit_override,FALSE)=FALSE
              AND (
                  (
                      (nc.audit_run_id IS NULL OR nc.audit_status='pending')
                      AND EXISTS (
                          SELECT 1 FROM niche_growth_runs growth
                          JOIN niche_channel_judgments judgment
                            ON judgment.run_id=growth.judge_run_id
                          WHERE growth.niche_id=nc.niche_id
                            AND judgment.youtube_channel_id=nc.youtube_channel_id
                            AND COALESCE(judgment.niche_member,
                                         judgment.final_verdict='IN')=TRUE
                            AND growth.revision=?
                      )
                  )
                  OR (nc.audit_run_id IS NOT NULL
                      AND COALESCE(prior.identity_version,0)<>?)
              )
            ORDER BY nc.youtube_channel_id""",
        [niche_id, growth_revision, identity_version],
    ).fetchall()


def _execute(niche_id: Any, run_id: str, scope: str, growth_revision: int | None = None) -> dict[str, Any]:
    started = time.monotonic()
    conn = get_db()
    try:
        run = conn.execute(
            "SELECT identity_version,COALESCE(policy_version,'text_v1') FROM niche_audit_runs WHERE id=? AND niche_id=? AND scope=?",
            [run_id, niche_id, scope],
        ).fetchone()
        if not run:
            raise NicheAuditError("Audit run not found.")
        identity_version = int(run[0])
        policy_version = str(run[1] or "text_v1")
        identity_row = conn.execute(
            "SELECT payload_json FROM niche_identity WHERE niche_id=? AND version=?",
            [niche_id, identity_version],
        ).fetchone()
        if not identity_row:
            raise NicheAuditError("Audit identity version not found.")
        identity = _json_value(identity_row[0], {})
        if scope == "test":
            rows = conn.execute(
                "SELECT youtube_channel_id,label FROM niche_labels WHERE niche_id=? ORDER BY youtube_channel_id",
                [niche_id],
            ).fetchall()
        else:
            rows = _member_audit_rows(conn, niche_id, identity_version, growth_revision)
        admin_examples = recent_admin_decisions(conn, niche_id, limit=20)
        conn.execute(
            """UPDATE niche_audit_runs SET status='running',total_count=?,current_count=0,
                      message='Auditing channel evidence.',last_error=NULL WHERE id=?""",
            [len(rows), run_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    labels = {str(row[0]): (str(row[1]) if row[1] is not None else None) for row in rows}
    failures: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=AUDIT_CONCURRENCY, thread_name_prefix="niche-audit") as executor:
        futures = {
            executor.submit(
                _audit_channel, channel_id, identity, policy_version=policy_version,
                admin_examples=admin_examples,
            ): channel_id
            for channel_id in labels
        }
        for current, future in enumerate(as_completed(futures), start=1):
            channel_id = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = {
                    "channel": {"channel_id": channel_id, "name": channel_id, "subscribers": 0},
                    "verdict": "UNSURE", "failed_check": "evidence",
                    "reason": _clean_reason(exc),
                    "evidence": {"format": "unknown", "last_upload_at": None},
                    "model": AUDIT_MODEL, "cost_usd": 0.0, "latency_seconds": 0.0,
                    "visual_evidence": {}, "visual_model": None, "visual_cost_usd": 0.0,
                    "activity_ok": False,
                    "outreach": {"individual_creator": None, "person_type_ok": None, "size_ok": False,
                                 "brand_or_clinic": False, "eligible": False, "reason": "Evidence error."},
                }
                failures.append({"channel_id": channel_id, "error": _clean_reason(exc)})
            _save_result(run_id, niche_id, labels[channel_id], result)
            progress = get_db()
            try:
                progress.execute(
                    "UPDATE niche_audit_runs SET current_count=?,message=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    [current, f"Audited {current} of {len(labels)} channels.", run_id],
                )
                progress.commit()
            finally:
                progress.close()

    conn = get_db()
    try:
        counts = {str(row[0]): int(row[1]) for row in conn.execute(
            "SELECT verdict,COUNT(*) FROM niche_channel_audits WHERE run_id=? GROUP BY verdict", [run_id]
        ).fetchall()}
        passed, failed, unsure = counts.get("PASS", 0), counts.get("FAIL", 0), counts.get("UNSURE", 0)
        total = passed + failed + unsure
        quality_alert = bool(scope == "members" and total and failed / total > AUDIT_FAIL_ALARM_RATE)
        if scope == "members":
            niche_settings = conn.execute(
                "SELECT COALESCE(auto_publish,FALSE) FROM niches WHERE id=?", [niche_id]
            ).fetchone()
            auto_publish = bool(niche_settings and niche_settings[0])
            result_rows = conn.execute(
                """SELECT youtube_channel_id,verdict,failed_check,reason,
                          outreach_individual_creator,outreach_person_type_ok,outreach_size_ok,
                          outreach_brand_or_clinic,outreach_eligible,brand_channel,brand_channel_reason
                   FROM niche_channel_audits WHERE run_id=?""",
                [run_id],
            ).fetchall()
            for (channel_id, verdict, failed_check, reason, individual_creator, person_type_ok,
                 outreach_size_ok, brand_or_clinic, outreach_eligible, brand_channel,
                 brand_channel_reason) in result_rows:
                outreach_values = [individual_creator, person_type_ok, outreach_size_ok,
                                   brand_or_clinic, outreach_eligible]
                conn.execute(
                    """UPDATE niche_channels SET brand_channel=?,brand_channel_reason=?
                       WHERE niche_id=? AND youtube_channel_id=?""",
                    [bool(brand_channel), brand_channel_reason, niche_id, channel_id],
                )
                approval = conn.execute(
                    "SELECT COALESCE(approval_status,'') FROM niche_channels WHERE niche_id=? AND youtube_channel_id=? LIMIT 1",
                    [niche_id, channel_id],
                ).fetchone()
                already_approved = bool(approval and str(approval[0]) == "approved")
                if str(verdict) == "PASS":
                    if already_approved:
                        conn.execute(
                            """UPDATE niche_channels SET audit_status='passed',audit_failed_check=NULL,
                                      audit_reason=?,audit_run_id=?,audited_at=CURRENT_TIMESTAMP,
                                      pending_audit=FALSE,outreach_individual_creator=?,
                                      outreach_person_type_ok=?,outreach_size_ok=?,outreach_brand_or_clinic=?,
                                      outreach_eligible=?
                               WHERE niche_id=? AND youtube_channel_id=?""",
                            [reason, run_id, *outreach_values, niche_id, channel_id],
                        )
                        continue
                    conn.execute(
                        """UPDATE niche_channels SET audit_status='passed',audit_failed_check=NULL,audit_reason=?,
                                  audit_run_id=?,audited_at=CURRENT_TIMESTAMP,
                                  pending_audit=CASE WHEN ? OR NOT ? THEN TRUE ELSE FALSE END,
                                  approval_status=CASE WHEN ? AND NOT ? THEN 'approved' ELSE 'pending' END,
                                  outreach_individual_creator=?,outreach_person_type_ok=?,outreach_size_ok=?,
                                  outreach_brand_or_clinic=?,outreach_eligible=?
                           WHERE niche_id=? AND youtube_channel_id=? AND COALESCE(audit_override,FALSE)=FALSE""",
                        [reason, run_id, quality_alert, auto_publish, auto_publish, quality_alert,
                         *outreach_values, niche_id, channel_id],
                    )
                elif str(verdict) == "FAIL":
                    if already_approved:
                        conn.execute(
                            """UPDATE niche_channels SET audit_reason=?,audit_failed_check=?,audit_run_id=?,
                                      audited_at=CURRENT_TIMESTAMP,outreach_individual_creator=?,
                                      outreach_person_type_ok=?,outreach_size_ok=?,outreach_brand_or_clinic=?,
                                      outreach_eligible=?
                               WHERE niche_id=? AND youtube_channel_id=?""",
                            [f"Review: new auditor disagrees — {reason}", failed_check, run_id,
                             *outreach_values, niche_id, channel_id],
                        )
                        continue
                    conn.execute(
                        """UPDATE niche_channels SET audit_status='failed',audit_failed_check=?,audit_reason=?,
                                  audit_run_id=?,audited_at=CURRENT_TIMESTAMP,pending_audit=FALSE,
                                  approval_status='rejected',admin_exclude=TRUE,admin_include=FALSE,exclude_reason=?,
                                  outreach_individual_creator=?,outreach_person_type_ok=?,outreach_size_ok=?,
                                  outreach_brand_or_clinic=?,outreach_eligible=?
                           WHERE niche_id=? AND youtube_channel_id=? AND COALESCE(audit_override,FALSE)=FALSE""",
                        [failed_check, reason, run_id, f"Audit failed ({failed_check}): {reason}",
                         *outreach_values, niche_id, channel_id],
                    )
                else:
                    if already_approved:
                        conn.execute(
                            """UPDATE niche_channels SET audit_reason=?,audit_failed_check=?,audit_run_id=?,
                                      audited_at=CURRENT_TIMESTAMP,outreach_individual_creator=?,
                                      outreach_person_type_ok=?,outreach_size_ok=?,outreach_brand_or_clinic=?,
                                      outreach_eligible=?
                               WHERE niche_id=? AND youtube_channel_id=?""",
                            [f"Review: new auditor disagrees — {reason}", failed_check, run_id,
                             *outreach_values, niche_id, channel_id],
                        )
                        continue
                    conn.execute(
                        """UPDATE niche_channels SET audit_status='unsure',audit_failed_check=?,audit_reason=?,
                                  audit_run_id=?,audited_at=CURRENT_TIMESTAMP,pending_audit=TRUE
                                  ,approval_status='pending',outreach_individual_creator=?,
                                  outreach_person_type_ok=?,outreach_size_ok=?,outreach_brand_or_clinic=?,
                                  outreach_eligible=?
                           WHERE niche_id=? AND youtube_channel_id=? AND COALESCE(audit_override,FALSE)=FALSE""",
                        [failed_check, reason, run_id, *outreach_values, niche_id, channel_id],
                    )
            conn.execute(
                "UPDATE niches SET quality_alert=?,quality_alert_audit_run_id=? WHERE id=?",
                [quality_alert, run_id if quality_alert else None, niche_id],
            )
            if growth_revision is not None:
                conn.execute(
                    """UPDATE niche_growth_runs SET quality_alert=?,audit_run_id=?
                       WHERE niche_id=? AND revision=?""",
                    [quality_alert, run_id, niche_id, growth_revision],
                )
        newly_passed = passed
        if scope == "members" and growth_revision is not None:
            newly_passed = int((conn.execute(
                """SELECT COUNT(DISTINCT audited.youtube_channel_id)
                     FROM niche_channel_audits audited
                    WHERE audited.run_id=? AND audited.verdict='PASS'
                      AND EXISTS (
                          SELECT 1 FROM niche_growth_runs growth
                          JOIN niche_channel_judgments judgment
                            ON judgment.run_id=growth.judge_run_id
                          WHERE growth.niche_id=audited.niche_id
                            AND judgment.youtube_channel_id=audited.youtube_channel_id
                            AND COALESCE(judgment.niche_member,
                                         judgment.final_verdict='IN')=TRUE
                            AND growth.revision=?
                      )""",
                [run_id, growth_revision],
            ).fetchone() or [0])[0] or 0)
        duration = time.monotonic() - started
        total_cost = float((conn.execute(
            "SELECT COALESCE(SUM(cost_usd),0) FROM niche_channel_audits WHERE run_id=?", [run_id]
        ).fetchone() or [0])[0] or 0)
        conn.execute(
            """UPDATE niche_audit_runs SET status='completed',current_count=?,pass_count=?,fail_count=?,
                      unsure_count=?,quality_alert=?,publish_blocked=?,total_cost_usd=?,duration_seconds=?,
                      message='Audit complete.',completed_at=CURRENT_TIMESTAMP WHERE id=?""",
            [total, passed, failed, unsure, quality_alert, quality_alert, total_cost, duration, run_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "run_id": run_id, "scope": scope, "pass": passed, "fail": failed, "unsure": unsure,
        "new_pass": newly_passed,
        "quality_alert": quality_alert, "publish_blocked": quality_alert,
        "cost_usd": total_cost, "duration_seconds": duration, "evidence_errors": failures,
    }


def run_pending_audit(niche_id: Any, *, growth_revision: int | None = None) -> dict[str, Any]:
    conn = get_db_readonly()
    try:
        identity = latest_niche_identity(conn, niche_id)
        total = len(_member_audit_rows(
            conn, niche_id, int(identity["version"]), growth_revision,
        )) if identity else 0
    finally:
        conn.close()
    if not identity:
        raise NicheAuditError("Build the niche identity before auditing channels.")
    run_id = _new_run(niche_id, int(identity["version"]), "members", total, growth_revision=growth_revision)
    return _execute(niche_id, run_id, "members", growth_revision)


def run_label_audit(niche_id: Any, *, policy_override: str | None = None) -> dict[str, Any]:
    conn = get_db_readonly()
    try:
        identity = latest_niche_identity(conn, niche_id)
        total = int((conn.execute(
            "SELECT COUNT(*) FROM niche_labels WHERE niche_id=?", [niche_id]
        ).fetchone() or [0])[0] or 0)
    finally:
        conn.close()
    if not identity or not total:
        raise NicheAuditError("Identity and test labels are required for an auditor test.")
    run_id = _new_run(
        niche_id, int(identity["version"]), "test", total, policy_override=policy_override,
    )
    return _execute(niche_id, run_id, "test")


def enqueue_audit(niche_id: Any, user_id: str, *, include_test: bool = True) -> dict[str, Any]:
    conn = get_db_readonly()
    try:
        active = conn.execute(
            "SELECT id,status FROM niche_audit_runs WHERE niche_id=? AND status IN ('queued','running') LIMIT 1",
            [niche_id],
        ).fetchone()
        identity = latest_niche_identity(conn, niche_id)
        owner = conn.execute(
            """SELECT CAST(b.owner_user_id AS VARCHAR) FROM niches n
               JOIN shorts_brands b ON CAST(b.id AS VARCHAR)=CAST(n.owner_brand_id AS VARCHAR)
               WHERE n.id=? LIMIT 1""", [niche_id],
        ).fetchone()
        total = int((conn.execute(
            "SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels WHERE niche_id=? AND COALESCE(pending_audit,FALSE)=TRUE",
            [niche_id],
        ).fetchone() or [0])[0] or 0)
    finally:
        conn.close()
    if active:
        return {"kind": "existing", "run_id": str(active[0]), "status": str(active[1])}
    if not identity:
        raise NicheAuditError("Build the niche identity before auditing channels.")
    run_id = _new_run(niche_id, int(identity["version"]), "members", total, user_id=user_id, status="queued")
    job = enqueue_worker_job(
        user_id=str((owner or [user_id])[0] or user_id), job_type=JOB_TYPE_NICHE_AUDIT,
        payload={"niche_id": str(niche_id), "run_id": run_id, "include_test": bool(include_test),
                 "job_origin": "niche_audit"},
        input_hash=hashlib.sha256(f"niche-audit:{run_id}".encode()).hexdigest(), priority=5,
    )
    return {"kind": job.get("kind"), "run_id": run_id, "job": job.get("job")}


def execute_queued_audit(niche_id: Any, run_id: str, *, include_test: bool = True) -> dict[str, Any]:
    members = _execute(niche_id, run_id, "members")
    test = run_label_audit(niche_id) if include_test else None
    return {"members": members, "test": test}


def mark_audit_failed(run_id: str, error: Exception) -> None:
    conn = get_db()
    try:
        conn.execute(
            """UPDATE niche_audit_runs SET status='failed',last_error=?,message='Audit failed.',
                      completed_at=CURRENT_TIMESTAMP WHERE id=?""",
            [_clean_reason(error), run_id],
        )
        conn.commit()
    finally:
        conn.close()


def publish_blocked_audit(niche_id: Any, run_id: str) -> int:
    conn = get_db()
    try:
        run = conn.execute(
            "SELECT publish_blocked FROM niche_audit_runs WHERE id=? AND niche_id=? AND scope='members'",
            [run_id, niche_id],
        ).fetchone()
        if not run or not bool(run[0]):
            raise NicheAuditError("This audit has no blocked PASS results to publish.")
        auto_publish_row = conn.execute(
            "SELECT COALESCE(auto_publish,FALSE) FROM niches WHERE id=?", [niche_id]
        ).fetchone()
        auto_publish = bool(auto_publish_row and auto_publish_row[0])
        result = conn.execute(
            """UPDATE niche_channels nc SET
                    pending_audit=CASE WHEN ? THEN FALSE ELSE TRUE END,
                    approval_status=CASE WHEN ? THEN 'approved' ELSE 'pending' END,
                    updated_at=CURRENT_TIMESTAMP
               FROM niche_channel_audits a WHERE a.run_id=? AND a.niche_id=? AND a.verdict='PASS'
                 AND nc.niche_id=a.niche_id AND nc.youtube_channel_id=a.youtube_channel_id
                 AND nc.audit_run_id=? AND COALESCE(nc.audit_override,FALSE)=FALSE""",
            [auto_publish, auto_publish, run_id, niche_id, run_id],
        )
        conn.execute("UPDATE niche_audit_runs SET publish_blocked=FALSE WHERE id=?", [run_id])
        conn.execute(
            "UPDATE niches SET quality_alert=FALSE,quality_alert_audit_run_id=NULL WHERE id=?", [niche_id]
        )
        conn.execute(
            "UPDATE niche_growth_runs SET quality_alert=FALSE WHERE niche_id=? AND audit_run_id=?",
            [niche_id, run_id],
        )
        conn.commit()
        return int(result.rowcount or 0)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def approval_recommendation(
    judge_verdict: str, audit_status: str, *, audit_is_stale: bool = False,
    prior_admin_reject: bool = False,
) -> str:
    """Return the admin action recommended by the newest available evidence."""
    if prior_admin_reject:
        return "needs_decision"
    verdict = str(judge_verdict or "").strip().upper()
    audit = str(audit_status or "").strip().lower()
    if verdict == "OUT":
        return "reject"
    if verdict == "UNSURE":
        return "needs_decision"
    if verdict == "IN":
        return "approve" if audit == "passed" else "needs_decision"
    if audit_is_stale:
        return "needs_decision"
    return "approve" if audit == "passed" else "needs_decision"


def _approval_override_values(
    decision: str, recommendation: str, *, override: bool = False,
    override_reason: str = "",
) -> tuple[bool, str | None]:
    """Require an explicit, explained override before approving a reject recommendation."""
    if decision != "approve" or recommendation != "reject":
        return False, None
    reason = _clean_reason(override_reason)
    if not override or not reason:
        raise NicheAuditError(
            "Approving a Recommend: Reject channel requires an explicit override and reason."
        )
    return True, reason


def _latest_channel_recommendation(conn: Any, niche_id: Any, channel_id: str) -> str:
    row = conn.execute(
        """SELECT judgment.final_verdict,nc.audit_status,
                  EXISTS(SELECT 1 FROM niche_labels prior_reject
                         WHERE prior_reject.niche_id=nc.niche_id
                           AND prior_reject.youtube_channel_id=nc.youtube_channel_id
                           AND prior_reject.label='OUT')
             FROM niche_channels nc
             LEFT JOIN niche_channel_judgments judgment ON judgment.id=(
                  SELECT newer.id FROM niche_channel_judgments newer
                  LEFT JOIN niche_judge_runs judge_run ON judge_run.id=newer.run_id
                  WHERE newer.niche_id=nc.niche_id
                    AND newer.youtube_channel_id=nc.youtube_channel_id
                    AND COALESCE(judge_run.run_type,'')<>'test'
                  ORDER BY newer.identity_version DESC,newer.created_at DESC,newer.id DESC LIMIT 1)
            WHERE nc.niche_id=? AND nc.youtube_channel_id=?
            ORDER BY nc.snapshot_date DESC LIMIT 1""",
        [niche_id, channel_id],
    ).fetchone()
    if not row:
        return "needs_decision"
    return approval_recommendation(
        str(row[0] or ""), str(row[1] or ""), prior_admin_reject=bool(row[2]),
    )


def recommended_approval_rows(rows: list[dict[str, Any]], decision: str) -> list[dict[str, Any]]:
    expected = "approve" if decision == "approve" else "reject"
    return [row for row in rows if str(row.get("recommendation") or "") == expected]


def load_approval_queue(conn: Any, niche_id: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT nc.youtube_channel_id,nc.title,nc.subscriber_count,nc.shorts_90d,nc.size_tier,
                  nc.on_topic_share,nc.fit_score,nc.audit_status,nc.audit_reason,
                  nc.outreach_individual_creator,nc.outreach_person_type_ok,
                  nc.outreach_size_ok,nc.outreach_brand_or_clinic,nc.outreach_eligible,
                  audit_run.identity_version,
                  judgment.identity_version,judgment.final_verdict,
                  COALESCE(NULLIF(judgment.judge_c_reason,''),NULLIF(judgment.judge_b_reason,''),
                           NULLIF(judgment.judge_a_reason,''),NULLIF(judgment.decision_reason,''),''),
                  (SELECT MAX(ni.version) FROM niche_identity ni
                    WHERE ni.niche_id=nc.niche_id),COALESCE(nc.brand_channel,FALSE),
                  COALESCE(nc.brand_channel_reason,''),
                  EXISTS(SELECT 1 FROM niche_labels prior_reject
                         WHERE prior_reject.niche_id=nc.niche_id
                           AND prior_reject.youtube_channel_id=nc.youtube_channel_id
                           AND prior_reject.label='OUT'),
                  COALESCE((SELECT prior_reject.note FROM niche_labels prior_reject
                            WHERE prior_reject.niche_id=nc.niche_id
                              AND prior_reject.youtube_channel_id=nc.youtube_channel_id
                              AND prior_reject.label='OUT'
                            ORDER BY prior_reject.created_at DESC LIMIT 1),''),
                  COALESCE((SELECT prior_reject.source FROM niche_labels prior_reject
                            WHERE prior_reject.niche_id=nc.niche_id
                              AND prior_reject.youtube_channel_id=nc.youtube_channel_id
                              AND prior_reject.label='OUT'
                            ORDER BY prior_reject.created_at DESC LIMIT 1),'')
           FROM niche_channels nc
           LEFT JOIN niche_audit_runs audit_run ON audit_run.id=nc.audit_run_id
           LEFT JOIN niche_channel_judgments judgment ON judgment.id=(
                SELECT newer.id FROM niche_channel_judgments newer
                LEFT JOIN niche_judge_runs judge_run ON judge_run.id=newer.run_id
                WHERE newer.niche_id=nc.niche_id
                  AND newer.youtube_channel_id=nc.youtube_channel_id
                  AND COALESCE(judge_run.run_type,'')<>'test'
                ORDER BY newer.identity_version DESC,newer.created_at DESC,newer.id DESC LIMIT 1)
           WHERE nc.niche_id=? AND nc.snapshot_date=(
                 SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=nc.niche_id)
             AND nc.origin='auto' AND nc.approval_status='pending'
             AND nc.audit_status IN ('passed','unsure')
           ORDER BY nc.subscriber_count DESC NULLS LAST,lower(nc.title)""",
        [niche_id],
    ).fetchall()
    queue = []
    for row in rows:
        audit_version = int(row[14]) if row[14] is not None else None
        judge_version = int(row[15]) if row[15] is not None else None
        latest_version = int(row[18]) if row[18] is not None else None
        audit_is_stale = bool(
            latest_version is not None
            and (audit_version is None or audit_version < latest_version)
        )
        judge_verdict = str(row[16] or "").upper()
        recommendation = approval_recommendation(
            judge_verdict, str(row[7] or ""), audit_is_stale=audit_is_stale,
            prior_admin_reject=bool(row[21]),
        )
        queue.append({
            "channel_id": str(row[0]), "name": str(row[1] or row[0]),
            "subscribers": int(row[2] or 0), "shorts_90d": int(row[3] or 0), "tier": str(row[4] or ""),
            "topic_share": float(row[5]) if row[5] is not None else None,
            "fit_score": int(row[6]) if row[6] is not None else None,
            "audit_status": str(row[7] or ""), "audit_reason": str(row[8] or ""),
            "outreach_individual_creator": row[9], "outreach_person_type_ok": row[10],
            "outreach_size_ok": row[11], "outreach_brand_or_clinic": row[12],
            "outreach_eligible": bool(row[13]), "audit_identity_version": audit_version,
            "judge_identity_version": judge_version, "judge_verdict": judge_verdict,
            "judge_reason": str(row[17] or ""), "latest_identity_version": latest_version,
            "audit_is_stale": audit_is_stale, "recommendation": recommendation,
            "brand_channel": bool(row[19]), "brand_channel_reason": str(row[20] or ""),
            "prior_admin_reject": bool(row[21]),
            "prior_admin_reject_reason": str(row[22] or ""),
            "prior_admin_reject_source": str(row[23] or ""),
        })
    return queue


def decide_approval(
    niche_id: Any, channel_ids: list[str], decision: str, user_id: str, *, reason: str = "",
    override: bool = False, override_reason: str = "",
) -> int:
    if decision not in {"approve", "reject"}:
        raise NicheAuditError("Unknown approval decision.")
    channel_ids = sorted({str(value).strip() for value in channel_ids if str(value).strip()})
    if not channel_ids:
        return 0
    conn = get_db()
    try:
        count = 0
        for channel_id in channel_ids:
            row = conn.execute(
                """SELECT title FROM niche_channels WHERE niche_id=? AND youtube_channel_id=?
                   AND origin='auto' AND approval_status='pending' LIMIT 1""",
                [niche_id, channel_id],
            ).fetchone()
            if not row:
                continue
            approved = decision == "approve"
            recommendation = _latest_channel_recommendation(conn, niche_id, channel_id)
            did_override, stored_override_reason = _approval_override_values(
                decision, recommendation, override=override, override_reason=override_reason,
            )
            conn.execute(
                """UPDATE niche_channels SET approval_status=?,approval_decided_at=CURRENT_TIMESTAMP,
                          approval_decided_by_user_id=?,pending_audit=FALSE,admin_exclude=?,admin_include=?,
                          approval_override=?,approval_override_reason=?,
                          exclude_reason=CASE WHEN ? THEN '' ELSE 'Rejected in niche approval' END,
                          updated_at=CURRENT_TIMESTAMP
                   WHERE niche_id=? AND youtube_channel_id=?""",
                ["approved" if approved else "rejected", user_id, not approved, approved,
                 did_override, stored_override_reason, approved, niche_id, channel_id],
            )
            review_reason = _clean_reason(reason) or (
                "Approved by admin" if approved else "Rejected by admin"
            )
            conn.execute(
                """INSERT INTO niche_labels
                    (niche_id,youtube_channel_id,label,source,note,created_at,updated_at)
                   VALUES (?,?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
                   ON CONFLICT(niche_id,youtube_channel_id) DO UPDATE SET label=EXCLUDED.label,
                     source=EXCLUDED.source,note=EXCLUDED.note,updated_at=CURRENT_TIMESTAMP""",
                [niche_id, channel_id, "IN" if approved else "OUT", "admin_review", review_reason],
            )
            count += 1
        conn.commit()
        return count
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def apply_admin_review(
    niche_id: Any, channel_id: str, decision: str, reason: str, user_id: str,
    *, source: str = "admin_review", override: bool = False, override_reason: str = "",
) -> bool:
    """Record an explicit admin decision even when the channel is no longer pending."""
    if decision not in {"approve", "reject"}:
        raise NicheAuditError("Unknown approval decision.")
    channel_id = str(channel_id or "").strip()
    if not channel_id:
        return False
    conn = get_db()
    try:
        exists = conn.execute(
            "SELECT 1 FROM niche_channels WHERE niche_id=? AND youtube_channel_id=? LIMIT 1",
            [niche_id, channel_id],
        ).fetchone()
        if not exists:
            return False
        approved = decision == "approve"
        recommendation = _latest_channel_recommendation(conn, niche_id, channel_id)
        did_override, stored_override_reason = _approval_override_values(
            decision, recommendation, override=override, override_reason=override_reason,
        )
        conn.execute(
            """UPDATE niche_channels SET approval_status=?,approval_decided_at=CURRENT_TIMESTAMP,
                      approval_decided_by_user_id=?,pending_audit=FALSE,admin_exclude=?,admin_include=?,
                      approval_override=?,approval_override_reason=?,
                      exclude_reason=CASE WHEN ? THEN '' ELSE 'Rejected in niche approval' END,
                      updated_at=CURRENT_TIMESTAMP
               WHERE niche_id=? AND youtube_channel_id=?""",
            ["approved" if approved else "rejected", user_id, not approved, approved,
             did_override, stored_override_reason, approved, niche_id, channel_id],
        )
        conn.execute(
            """INSERT INTO niche_labels
                (niche_id,youtube_channel_id,label,source,note,created_at,updated_at)
               VALUES (?,?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
               ON CONFLICT(niche_id,youtube_channel_id) DO UPDATE SET label=EXCLUDED.label,
                 source=EXCLUDED.source,note=EXCLUDED.note,updated_at=CURRENT_TIMESTAMP""",
            [niche_id, channel_id, "IN" if approved else "OUT", source,
             _clean_reason(reason) or ("Approved by admin" if approved else "Rejected by admin")],
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def load_audit_dashboard(conn: Any, niche_id: Any) -> dict[str, Any]:
    runs = conn.execute(
        """SELECT id,scope,status,total_count,current_count,pass_count,fail_count,unsure_count,
                  quality_alert,publish_blocked,total_cost_usd,duration_seconds,model,created_at,
                  completed_at,last_error
           FROM niche_audit_runs WHERE niche_id=? ORDER BY created_at DESC LIMIT 20""", [niche_id]
    ).fetchall()
    items = [{
        "id": str(row[0]), "scope": str(row[1]), "status": str(row[2]), "total": int(row[3] or 0),
        "current": int(row[4] or 0), "pass": int(row[5] or 0), "fail": int(row[6] or 0),
        "unsure": int(row[7] or 0), "quality_alert": bool(row[8]), "publish_blocked": bool(row[9]),
        "cost_usd": float(row[10] or 0), "duration_seconds": float(row[11] or 0),
        "model": str(row[12] or ""), "created_at": row[13], "completed_at": row[14],
        "last_error": str(row[15] or ""),
    } for row in runs]
    latest_members = next((item for item in items if item["scope"] == "members"), None)
    latest_test = next((item for item in items if item["scope"] == "test" and item["status"] == "completed"), None)
    test_accuracy = None
    false_in: list[dict[str, Any]] = []
    false_out: list[dict[str, Any]] = []
    if latest_test:
        rows = conn.execute(
            "SELECT youtube_channel_id,channel_name,expected_label,verdict,failed_check,reason,activity_ok FROM niche_channel_audits WHERE run_id=?",
            [latest_test["id"]],
        ).fetchall()
        decided = [row for row in rows if str(row[3]) in {"PASS", "FAIL"}]
        correct = sum((str(row[2]) == "IN") == (str(row[3]) == "PASS") for row in decided)
        test_accuracy = (correct / len(decided)) if decided else None
        false_in = [{"channel_id": str(row[0]), "name": str(row[1]), "reason": str(row[5])}
                    for row in decided if str(row[2]) == "OUT" and str(row[3]) == "PASS"]
        false_out = [{"channel_id": str(row[0]), "name": str(row[1]), "reason": str(row[5])}
                     for row in decided if str(row[2]) == "IN" and str(row[3]) == "FAIL"]
        test_activity = {
            "active": sum(row[6] is True for row in rows),
            "inactive": sum(row[6] is False for row in rows),
            "unknown": sum(row[6] is None for row in rows),
        }
    else:
        test_activity = {"active": 0, "inactive": 0, "unknown": 0}
    results = []
    if latest_members:
        rows = conn.execute(
            """SELECT youtube_channel_id,channel_name,verdict,failed_check,reason,subscriber_count,
                      evidence_format,cost_usd,latency_seconds FROM niche_channel_audits
               WHERE run_id=? ORDER BY verdict,lower(channel_name)""", [latest_members["id"]]
        ).fetchall()
        results = [{"channel_id": str(row[0]), "name": str(row[1]), "verdict": str(row[2]),
                    "failed_check": str(row[3] or ""), "reason": str(row[4] or ""),
                    "subscribers": int(row[5] or 0), "format": str(row[6] or ""),
                    "cost_usd": float(row[7] or 0), "latency_seconds": float(row[8] or 0)} for row in rows]
    judge_run = conn.execute(
        """SELECT summary_json FROM niche_judge_runs WHERE niche_id=? AND COALESCE(run_type,'test')='test'
           AND status='completed' ORDER BY created_at DESC LIMIT 1""", [niche_id]
    ).fetchone()
    return {
        "runs": items, "latest_members": latest_members, "results": results,
        "latest_test": latest_test, "test_accuracy": test_accuracy,
        "false_in": false_in, "false_out": false_out,
        "test_activity": test_activity,
        "judge_summary": _json_value(judge_run[0], {}) if judge_run else {},
        "active": any(item["status"] in {"queued", "running"} for item in items),
    }
