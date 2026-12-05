from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import requests

from app.video_shorts import youtube_api
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.niche_identity import latest_niche_identity
from app.video_shorts.services.niche_judges import (
    JUDGE_CONCURRENCY,
    TOPIC_MODEL,
    _evaluate_channel,
    _judge,
    _save_judgment,
)
from app.video_shorts.services.youtube_quota import (
    YoutubeQuotaCapExceeded,
    record_youtube_data_api_call,
    research_youtube_api_key,
    require_youtube_quota_available,
)


FEATURE = "niche_candidate_builder_research_project"
SEARCH_UNIT_COST = 100
LIST_UNIT_COST = 1
JUDGE_COST_RESERVE = 0.06
MAX_PREFILTER_CANDIDATES = 400
BRAND_NAME_RE = re.compile(
    r"\b(clinic|hospital|health system|medical center|medical centre|wellness center|"
    r"wellness centre|center|centre|institute|foundation|association|society|collective|"
    r"network|telehealth|healthcare|pharmacy|laborator(?:y|ies))\b|\bhealth$",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


class CandidateDiscoveryError(RuntimeError):
    pass


class BuildBudgetExhausted(CandidateDiscoveryError):
    pass


def _json(value: Any, fallback: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return fallback
    return value if value is not None else fallback


def _duration_seconds(value: Any) -> int:
    match = _DURATION_RE.match(str(value or ""))
    if not match:
        return 0
    parts = {key: int(item or 0) for key, item in match.groupdict().items()}
    return parts["days"] * 86400 + parts["hours"] * 3600 + parts["minutes"] * 60 + parts["seconds"]


def _published(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _recent(value: Any, days: int = 60) -> bool:
    parsed = _published(value)
    return bool(parsed and parsed >= datetime.now(timezone.utc) - timedelta(days=days))


class BuildBudget:
    def __init__(self, *, youtube_limit: int, llm_limit: float) -> None:
        self.youtube_limit = max(0, int(youtube_limit or 0))
        self.llm_limit = max(0.0, float(llm_limit or 0))
        self.youtube_units = 0
        self.llm_cost = 0.0

    def reserve_youtube(self, units: int) -> None:
        if self.youtube_units + int(units) > self.youtube_limit:
            raise BuildBudgetExhausted("youtube_budget")
        self.youtube_units += int(units)

    def add_llm(self, cost: float) -> None:
        value = max(0.0, float(cost or 0))
        if self.llm_cost + value > self.llm_limit + 1e-9:
            raise BuildBudgetExhausted("llm_budget")
        self.llm_cost += value

    def can_judge(self, count: int = 1) -> bool:
        return self.llm_cost + JUDGE_COST_RESERVE * max(1, int(count)) <= self.llm_limit

    @property
    def youtube_remaining(self) -> int:
        return max(0, self.youtube_limit - self.youtube_units)


class YoutubeBuildClient:
    def __init__(self, budget: BuildBudget) -> None:
        self.budget = budget
        self.session = requests.Session()

    def close(self) -> None:
        self.session.close()

    def get(self, endpoint: str, method: str, params: dict[str, Any], *, units: int = LIST_UNIT_COST) -> dict[str, Any]:
        self.budget.reserve_youtube(units)
        require_youtube_quota_available(feature=FEATURE, method=method)
        response = self.session.get(
            f"{youtube_api.YOUTUBE_API_BASE}/{endpoint}",
            params={**params, "key": research_youtube_api_key()}, timeout=30,
        )
        record_youtube_data_api_call(feature=FEATURE, method=method)
        response.raise_for_status()
        return response.json() or {}


def _normal(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _query_has_core_term(query: str, core_terms: list[str]) -> bool:
    normalized = _normal(query)
    return any(_normal(term) in normalized for term in core_terms if _normal(term))


def _generate_queries(identity: dict[str, Any], budget: BuildBudget) -> list[str]:
    payload, cost = _judge(
        TOPIC_MODEL,
        "Generate 30 concise viewer-style YouTube search queries for the supplied generic creator niche. "
        "Each query must be 2-8 words and must contain at least one supplied core term verbatim. "
        "Cover the weighted topics and real viewer problems. Do not append creator-role words merely to find "
        "channels. Return JSON only as {\"queries\":[\"...\"]}.",
        {
            "summary": identity.get("summary"),
            "topics": identity.get("topics") or [],
            "core_terms": identity.get("core_terms") or [],
            "exclusions": identity.get("exclusions") or [],
            "language": identity.get("language"),
        },
        max_tokens=900,
    )
    budget.add_llm(cost)
    core_terms = [str(item) for item in identity.get("core_terms") or []]
    queries = []
    for item in payload.get("queries") or []:
        query = " ".join(str(item or "").split())[:120]
        if query and _query_has_core_term(query, core_terms):
            queries.append(query)
    queries = list(dict.fromkeys(queries))[:20]
    if len(queries) < 20:
        raise CandidateDiscoveryError(
            f"Keyword generator produced only {len(queries)} valid core-term queries; 20 are required."
        )
    return queries


def _extract_guest_names(member_evidence: list[dict[str, Any]], identity: dict[str, Any], budget: BuildBudget) -> list[str]:
    if not member_evidence:
        return []
    payload, cost = _judge(
        TOPIC_MODEL,
        "Extract names of identifiable guest experts who appear in the supplied YouTube titles or descriptions. "
        "Return only people likely to have their own creator channel and relevant to the supplied niche. Do not "
        "invent or infer names. Return JSON only as {\"names\":[\"Full Name\"]}.",
        {
            "niche": {"summary": identity.get("summary"), "topics": identity.get("topics") or []},
            "members": member_evidence,
        },
        max_tokens=700,
    )
    budget.add_llm(cost)
    names = [" ".join(str(item or "").split())[:100] for item in payload.get("names") or []]
    return list(dict.fromkeys(item for item in names if len(item.split()) >= 2))[:12]


def _add_candidate(
    candidates: dict[str, dict[str, Any]], channel_id: Any, source: str, source_detail: str = "",
) -> None:
    clean = str(channel_id or "").strip()
    if not clean.startswith("UC"):
        return
    item = candidates.setdefault(clean, {"channel_id": clean, "sources": [], "source_details": []})
    if source not in item["sources"]:
        item["sources"].append(source)
    if source_detail and source_detail not in item["source_details"]:
        item["source_details"].append(source_detail[:200])


def _search_keywords(
    client: YoutubeBuildClient, queries: list[str], candidates: dict[str, dict[str, Any]], report: dict[str, Any],
) -> None:
    for query in queries:
        payload = client.get(
            "search", "search.list",
            {"part": "snippet", "q": query, "type": "video", "maxResults": 50, "order": "relevance"},
            units=SEARCH_UNIT_COST,
        )
        before = len(candidates)
        for item in payload.get("items") or []:
            _add_candidate(candidates, (item.get("snippet") or {}).get("channelId"), "keywords", query)
        report["queries"].append({"query": query, "new_channels": len(candidates) - before})


def _featured_channels(
    client: YoutubeBuildClient, member_ids: list[str], candidates: dict[str, dict[str, Any]], report: dict[str, Any],
) -> None:
    for member_id in member_ids:
        try:
            payload = client.get(
                "channelSections", "channelSections.list",
                {"part": "snippet,contentDetails", "channelId": member_id},
            )
        except requests.RequestException:
            continue
        for item in payload.get("items") or []:
            snippet = item.get("snippet") or {}
            if str(snippet.get("type") or "") != "multipleChannels":
                continue
            for channel_id in (item.get("contentDetails") or {}).get("channels") or []:
                _add_candidate(candidates, channel_id, "snowball", member_id)


def _search_guests(
    client: YoutubeBuildClient, names: list[str], candidates: dict[str, dict[str, Any]], report: dict[str, Any],
) -> None:
    for name in names:
        # Keep enough build quota to batch-resolve and inspect several hundred candidates.
        if client.budget.youtube_remaining < SEARCH_UNIT_COST + 850:
            break
        try:
            payload = client.get(
                "search", "search.list",
                {"part": "snippet", "q": name, "type": "channel", "maxResults": 5},
                units=SEARCH_UNIT_COST,
            )
        except YoutubeQuotaCapExceeded:
            break
        before = len(candidates)
        for item in payload.get("items") or []:
            identifier = item.get("id") or {}
            _add_candidate(candidates, identifier.get("channelId"), "guests", name)
        report["guest_searches"].append({"name": name, "new_channels": len(candidates) - before})


def _channel_metadata(client: YoutubeBuildClient, channel_ids: list[str]) -> dict[str, dict[str, Any]]:
    output: dict[str, dict[str, Any]] = {}
    for start in range(0, len(channel_ids), 50):
        payload = client.get(
            "channels", "channels.list",
            {"part": "snippet,statistics,contentDetails", "id": ",".join(channel_ids[start:start + 50]), "maxResults": 50},
        )
        for item in payload.get("items") or []:
            output[str(item.get("id") or "")] = item
    return output


def _enrich_channel(client: YoutubeBuildClient, channel: dict[str, Any]) -> dict[str, Any]:
    channel_id = str(channel.get("id") or "")
    snippet = channel.get("snippet") or {}
    stats = channel.get("statistics") or {}
    uploads_id = (((channel.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads") or "")
    playlist = client.get(
        "playlistItems", "playlistItems.list",
        {"part": "contentDetails", "playlistId": uploads_id, "maxResults": 50},
    ) if uploads_id else {"items": []}
    ids = [
        str((item.get("contentDetails") or {}).get("videoId") or "")
        for item in playlist.get("items") or []
    ]
    ids = [item for item in ids if item]
    details = client.get(
        "videos", "videos.list",
        {"part": "snippet,contentDetails", "id": ",".join(ids), "maxResults": 50},
    ) if ids else {"items": []}
    videos: list[dict[str, Any]] = []
    shorts: list[dict[str, Any]] = []
    uploads: list[dict[str, Any]] = []
    observed_languages: set[str] = set()
    for item in details.get("items") or []:
        video_snippet = item.get("snippet") or {}
        evidence = {
            "title": " ".join(str(video_snippet.get("title") or "").split())[:300],
            "published_at": str(video_snippet.get("publishedAt") or ""),
            "description": " ".join(str(video_snippet.get("description") or "").split())[:1000],
            "duration_s": _duration_seconds((item.get("contentDetails") or {}).get("duration")),
        }
        language = str(video_snippet.get("defaultAudioLanguage") or video_snippet.get("defaultLanguage") or "").strip()
        if language:
            observed_languages.add(language.casefold())
        uploads.append(evidence)
        if evidence["duration_s"] > 180:
            videos.append(evidence)
        else:
            shorts.append(evidence)
    channel_language = str(snippet.get("defaultLanguage") or "").strip()
    if channel_language:
        observed_languages.add(channel_language.casefold())
    return {
        "channel_id": channel_id,
        "name": str(snippet.get("title") or channel_id),
        "description": " ".join(str(snippet.get("description") or "").split())[:3000],
        "subscribers": int(stats.get("subscriberCount") or 0),
        "country": str(snippet.get("country") or ""),
        "videos": videos[:30], "shorts": shorts[:15], "uploads": uploads,
        "observed_languages": sorted(observed_languages),
    }


def _language_ok(channel: dict[str, Any], expected: str) -> bool:
    target = _normal(expected).replace("english", "en").replace("turkish", "tr")
    target = target.split("-")[0]
    if not target:
        return True
    observed = [str(item).split("-")[0] for item in channel.get("observed_languages") or []]
    return not observed or target in observed


def _prefilter_reason(channel: dict[str, Any], settings: dict[str, Any], identity: dict[str, Any]) -> str:
    subscribers = int(channel.get("subscribers") or 0)
    identity_range = identity.get("subscriber_range") or {}
    minimum = settings.get("subscriber_min")
    maximum = settings.get("subscriber_max")
    minimum = identity_range.get("min") if minimum in (None, "") else minimum
    maximum = identity_range.get("max") if maximum in (None, "") else maximum
    if minimum not in (None, "") and subscribers < int(minimum):
        return "below_min_subscribers"
    if maximum not in (None, "") and subscribers > int(maximum):
        return "above_max_subscribers"
    if not any(_recent(item.get("published_at")) for item in channel.get("uploads") or []):
        return "inactive_60_days"
    if not _language_ok(channel, str(settings.get("language") or identity.get("language") or "")):
        return "language_mismatch"
    if BRAND_NAME_RE.search(str(channel.get("name") or "")):
        return "brand_or_clinic_name"
    return ""


def _fit_score(result: dict[str, Any]) -> int:
    if result.get("judge_c_verdict"):
        return int(result.get("judge_c_score") or 0)
    scores = [int(value) for value in (result.get("judge_a_score"), result.get("judge_b_score")) if value is not None]
    return round(sum(scores) / len(scores)) if scores else 0


def _primary_source(candidate: dict[str, Any]) -> str:
    for source in ("keywords", "snowball", "guests"):
        if source in candidate.get("sources", []):
            return source
    return str((candidate.get("sources") or ["keywords"])[0])


def _persist_candidate(
    niche_id: Any, run_id: str, candidate: dict[str, Any], *, status: str,
    channel: dict[str, Any] | None = None, reason: str = "", result: dict[str, Any] | None = None,
    judgment_id: Any = None,
) -> None:
    conn = get_db()
    try:
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        result = result or {}
        conn.execute(
            f"""INSERT INTO niche_growth_candidates
                (niche_id,youtube_channel_id,channel_name,subscriber_count,primary_source,sources_json,
                 growth_run_id,status,prefilter_reason,on_topic_share,fit_score,fit_reason,judgment_id,
                 created_at,updated_at)
               VALUES (?,?,?,?,?,{json_sql},?,?,?,?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
               ON CONFLICT(niche_id,youtube_channel_id) DO UPDATE SET
                 channel_name=COALESCE(EXCLUDED.channel_name,niche_growth_candidates.channel_name),
                 subscriber_count=COALESCE(EXCLUDED.subscriber_count,niche_growth_candidates.subscriber_count),
                 primary_source=EXCLUDED.primary_source,sources_json=EXCLUDED.sources_json,
                 growth_run_id=EXCLUDED.growth_run_id,status=EXCLUDED.status,
                 prefilter_reason=EXCLUDED.prefilter_reason,on_topic_share=EXCLUDED.on_topic_share,
                 fit_score=EXCLUDED.fit_score,fit_reason=EXCLUDED.fit_reason,
                 judgment_id=EXCLUDED.judgment_id,updated_at=CURRENT_TIMESTAMP""",
            [niche_id, candidate["channel_id"], (channel or {}).get("name"),
             (channel or {}).get("subscribers"), _primary_source(candidate),
             json.dumps(candidate.get("sources") or []), run_id, status, reason or None,
             result.get("on_topic_share"), _fit_score(result) if result else None,
             result.get("decision_reason") or None, judgment_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _insert_auto_channel(
    niche_id: Any, snapshot: Any, channel: dict[str, Any], candidate: dict[str, Any],
    result: dict[str, Any], identity_version: int,
) -> None:
    from app.video_shorts.services.brand_owned_niches import _default_channel_role

    conn = get_db()
    try:
        role = _default_channel_role(
            conn, niche_id=niche_id, snapshot=str(snapshot),
            subscribers=int(channel.get("subscribers") or 0), origin="auto",
        )
        score = _fit_score(result)
        source = _primary_source(candidate)
        conn.execute(
            """INSERT INTO niche_channels
                (niche_id,youtube_channel_id,snapshot_date,title,channel_url,credential,in_niche,
                 presenter,language,subscriber_count,longform_90d,shorts_90d,avg_views_long_90d,
                 avg_views_short_90d,source,replied,admin_note,updated_at,primary_niche,
                 on_topic_share,on_topic_count,entity,reclass_reason,views_90d,admin_exclude,
                 admin_include,exclude_reason,country,audience_language,primary_focus,
                 classification_status,classification_title_count,channel_type,added_by,
                 added_at,origin,role,fit_score,fit_reason,fit_model_version,pending_audit,discovery_source)
               VALUES (?,?,?,?,?,'none','yes','real_person','',?,0,0,NULL,NULL,?,FALSE,'',CURRENT_TIMESTAMP,
                       'customer',?,0,'individual',?,0,FALSE,TRUE,'',?,'','customer','classified',0,NULL,
                       'admin',CURRENT_TIMESTAMP,'auto',?,?,?,?,TRUE,?)
               ON CONFLICT(niche_id,youtube_channel_id,snapshot_date) DO UPDATE SET
                 title=EXCLUDED.title,subscriber_count=EXCLUDED.subscriber_count,source=EXCLUDED.source,
                 on_topic_share=EXCLUDED.on_topic_share,reclass_reason=EXCLUDED.reclass_reason,
                 origin='auto',role=EXCLUDED.role,fit_score=EXCLUDED.fit_score,
                 fit_reason=EXCLUDED.fit_reason,fit_model_version=EXCLUDED.fit_model_version,
                 pending_audit=TRUE,discovery_source=EXCLUDED.discovery_source,updated_at=CURRENT_TIMESTAMP""",
            [niche_id, channel["channel_id"], snapshot, channel["name"],
             f"https://youtube.com/channel/{channel['channel_id']}", channel["subscribers"],
             f"growth_{source}", result.get("on_topic_share"), result.get("decision_reason"),
             channel.get("country") or "", role, score, result.get("decision_reason"),
             f"identity-v{identity_version}:stage3", source],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _existing_exclusions(conn: Any, niche_id: Any) -> set[str]:
    output = {
        str(row[0]) for row in conn.execute(
            "SELECT DISTINCT youtube_channel_id FROM niche_channels WHERE niche_id=?", [niche_id]
        ).fetchall()
    }
    output.update(str(row[0]) for row in conn.execute(
        "SELECT DISTINCT youtube_channel_id FROM niche_channel_judgments WHERE niche_id=?", [niche_id]
    ).fetchall())
    output.update(str(row[0]) for row in conn.execute(
        "SELECT youtube_channel_id FROM niche_labels WHERE niche_id=?", [niche_id]
    ).fetchall())
    return output


def _reusable_candidates(conn: Any, niche_id: Any) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        """SELECT youtube_channel_id,sources_json FROM niche_growth_candidates
           WHERE niche_id=? ORDER BY created_at,youtube_channel_id""",
        [niche_id],
    ).fetchall()
    output: dict[str, dict[str, Any]] = {}
    for channel_id, sources in rows:
        for source in _json(sources, []):
            _add_candidate(output, channel_id, str(source))
    return output


def _member_context(conn: Any, niche_id: Any) -> tuple[Any, list[str], int]:
    snapshot_row = conn.execute(
        "SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?", [niche_id]
    ).fetchone()
    snapshot = snapshot_row[0] if snapshot_row else datetime.now(timezone.utc).date().isoformat()
    rows = conn.execute(
        """SELECT DISTINCT youtube_channel_id FROM niche_channels
           WHERE niche_id=? AND snapshot_date=? AND COALESCE(admin_exclude,FALSE)=FALSE
           ORDER BY youtube_channel_id""",
        [niche_id, snapshot],
    ).fetchall()
    ids = [str(row[0]) for row in rows]
    return snapshot, ids, len(ids)


def _new_runs(niche_id: Any, revision: int, identity_version: int) -> tuple[str, str]:
    growth_run_id, judge_run_id = str(uuid4()), str(uuid4())
    conn = get_db()
    try:
        conn.execute(
            """INSERT INTO niche_judge_runs
                (id,niche_id,identity_version,run_type,status,total_count,message,created_at,started_at)
               VALUES (?, ?, ?, 'discovery', 'running', 0, 'Candidate discovery judges running.',
                       CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            [judge_run_id, niche_id, identity_version],
        )
        conn.execute(
            """INSERT INTO niche_growth_runs
                (id,niche_id,revision,identity_version,judge_run_id,status,created_at)
               VALUES (?,?,?,?,?,'running',CURRENT_TIMESTAMP)""",
            [growth_run_id, niche_id, revision, identity_version, judge_run_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return growth_run_id, judge_run_id


def _finish_runs(
    growth_run_id: str, judge_run_id: str, report: dict[str, Any], budget: BuildBudget,
    duration: float, stop_reason: str,
) -> None:
    conn = get_db()
    try:
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""UPDATE niche_growth_runs SET status='completed',report_json={json_sql},youtube_units=?,
                      llm_cost_usd=?,duration_seconds=?,stop_reason=?,completed_at=CURRENT_TIMESTAMP
                 WHERE id=?""",
            [json.dumps(report), budget.youtube_units, budget.llm_cost, duration, stop_reason, growth_run_id],
        )
        conn.execute(
            f"""UPDATE niche_judge_runs SET status='completed',current_count=total_count,
                      summary_json={json_sql},total_cost_usd=?,duration_seconds=?,
                      message='Candidate judging complete.',completed_at=CURRENT_TIMESTAMP,
                      updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            [json.dumps({"accepted": len(report["accepted"]), "unsure": len(report["unsure"])}),
             budget.llm_cost, duration, judge_run_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _fail_runs(
    growth_run_id: str, judge_run_id: str, error: Exception,
    budget: BuildBudget | None = None, duration: float | None = None,
) -> None:
    message = " ".join(str(error or "Candidate discovery failed").split())[:1000]
    conn = get_db()
    try:
        conn.execute(
            """UPDATE niche_growth_runs SET status='failed',stop_reason=?,youtube_units=?,
                      llm_cost_usd=?,duration_seconds=?,completed_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            [message, int(budget.youtube_units if budget else 0),
             float(budget.llm_cost if budget else 0), duration, growth_run_id],
        )
        conn.execute(
            """UPDATE niche_judge_runs SET status='failed',last_error=?,message='Candidate judging failed.',
                      completed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            [message, judge_run_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def latest_growth_report(conn: Any, niche_id: Any) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT id,revision,status,report_json,youtube_units,llm_cost_usd,duration_seconds,
                  stop_reason,created_at,completed_at
           FROM niche_growth_runs WHERE niche_id=? ORDER BY created_at DESC LIMIT 1""",
        [niche_id],
    ).fetchone()
    if not row:
        return None
    return {
        "id": str(row[0]), "revision": int(row[1]), "status": str(row[2]),
        "report": _json(row[3], {}), "youtube_units": int(row[4] or 0),
        "llm_cost_usd": float(row[5] or 0), "duration_seconds": float(row[6] or 0),
        "stop_reason": str(row[7] or ""), "created_at": row[8], "completed_at": row[9],
    }


def run_candidate_discovery(
    niche_id: Any, revision: int, identity_record: dict[str, Any],
    progress: Any | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_record.get("payload") or {}
    identity_version = int(identity_record.get("version") or 0)
    conn = get_db_readonly()
    try:
        settings_row = conn.execute(
            """SELECT target_size,growth_subscriber_min,growth_subscriber_max,growth_language,
                      growth_youtube_units_budget,growth_llm_budget_usd,
                      judge_topic_out_threshold,judge_topic_c_threshold,judge_low_confidence_max
               FROM niches WHERE id=? AND COALESCE(growth_enabled,FALSE)=TRUE""",
            [niche_id],
        ).fetchone()
        if not settings_row:
            raise CandidateDiscoveryError("Growth-enabled niche not found.")
        settings = {
            "target_size": int(settings_row[0] or 100),
            "subscriber_min": settings_row[1], "subscriber_max": settings_row[2],
            "language": str(settings_row[3] or identity.get("language") or ""),
            "youtube_budget": int(settings_row[4] or 0), "llm_budget": float(settings_row[5] or 0),
            "topic_out_threshold": float(settings_row[6] or .25),
            "topic_c_threshold": float(settings_row[7] or .40),
            "low_confidence_max": int(settings_row[8] or 75),
        }
        snapshot, member_ids, member_count = _member_context(conn, niche_id)
        excluded = _existing_exclusions(conn, niche_id)
        reusable_candidates = _reusable_candidates(conn, niche_id)
        completed = conn.execute(
            """SELECT report_json FROM niche_growth_runs
               WHERE niche_id=? AND revision=? AND status='completed'
               ORDER BY created_at DESC LIMIT 1""",
            [niche_id, revision],
        ).fetchone()
        spent = conn.execute(
            """SELECT COALESCE(SUM(youtube_units),0),COALESCE(SUM(llm_cost_usd),0)
               FROM niche_growth_runs
               WHERE niche_id=? AND revision=? AND status='failed'""",
            [niche_id, revision],
        ).fetchone()
    finally:
        conn.close()
    if completed:
        return _json(completed[0], {})
    growth_run_id, judge_run_id = _new_runs(niche_id, revision, identity_version)
    prior_youtube = int((spent or [0, 0])[0] or 0)
    prior_llm = float((spent or [0, 0])[1] or 0)
    budget = BuildBudget(
        youtube_limit=max(0, settings["youtube_budget"] - prior_youtube),
        llm_limit=max(0.0, settings["llm_budget"] - prior_llm),
    )
    report: dict[str, Any] = {
        "sources": {source: {"found": 0, "prefiltered": 0, "judged": 0, "accepted": 0, "unsure": 0}
                    for source in ("keywords", "snowball", "guests")},
        "queries": [], "guest_searches": [], "accepted": [], "unsure": [],
        "prefilter_rejected": {}, "starting_members": member_count, "ending_members": member_count,
        "target_size": settings["target_size"], "reused_candidates": False,
        "prior_youtube_units": prior_youtube, "prior_llm_cost_usd": prior_llm,
    }
    stop_reason = "sources_exhausted"
    client = YoutubeBuildClient(budget)
    candidates: dict[str, dict[str, Any]] = {}
    enriched_members: list[dict[str, Any]] = []
    try:
        if member_count >= settings["target_size"]:
            stop_reason = "target_reached"
        else:
            queries = _generate_queries(identity, budget)
            if progress:
                progress(stage="candidates", current=0, total=0, message="Candidates (0 found / 0 prefiltered / 0 judged)")
            try:
                _search_keywords(client, queries, candidates, report)
            except YoutubeQuotaCapExceeded:
                if not reusable_candidates:
                    raise
                candidates.update(reusable_candidates)
                report["reused_candidates"] = True
            _featured_channels(client, member_ids, candidates, report)

            member_metadata = _channel_metadata(client, member_ids[:20]) if member_ids else {}
            for member_id in member_ids[:20]:
                item = member_metadata.get(member_id)
                if not item:
                    continue
                try:
                    enriched = _enrich_channel(client, item)
                except requests.RequestException:
                    continue
                enriched_members.append(enriched)
            guest_input = [
                {"channel": item["name"], "titles": [video["title"] for video in item["uploads"][:15]],
                 "descriptions": [video["description"] for video in item["uploads"][:5]]}
                for item in enriched_members
            ]
            guest_names = _extract_guest_names(guest_input, identity, budget)
            _search_guests(client, guest_names, candidates, report)

            for channel_id in list(candidates):
                if channel_id in excluded:
                    candidates.pop(channel_id, None)
            candidates = dict(list(candidates.items())[:MAX_PREFILTER_CANDIDATES])
            affordable = max(0, (budget.youtube_remaining - 10) // 2)
            candidates = dict(list(candidates.items())[:min(MAX_PREFILTER_CANDIDATES, affordable)])
            for item in candidates.values():
                for source in item.get("sources") or []:
                    report["sources"][source]["found"] += 1
                _persist_candidate(niche_id, growth_run_id, item, status="found")

            metadata = _channel_metadata(client, list(candidates)) if candidates else {}
            survivors: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for index, (channel_id, candidate) in enumerate(candidates.items(), start=1):
                if channel_id not in metadata:
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefilter_rejected", reason="channel_unavailable")
                    report["prefilter_rejected"]["channel_unavailable"] = report["prefilter_rejected"].get("channel_unavailable", 0) + 1
                    continue
                try:
                    channel = _enrich_channel(client, metadata[channel_id])
                except BuildBudgetExhausted:
                    stop_reason = "youtube_budget"
                    break
                except requests.RequestException:
                    _persist_candidate(
                        niche_id, growth_run_id, candidate,
                        status="prefilter_rejected", reason="youtube_unavailable",
                    )
                    report["prefilter_rejected"]["youtube_unavailable"] = (
                        report["prefilter_rejected"].get("youtube_unavailable", 0) + 1
                    )
                    continue
                reason = _prefilter_reason(channel, settings, identity)
                if reason:
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefilter_rejected", channel=channel, reason=reason)
                    report["prefilter_rejected"][reason] = report["prefilter_rejected"].get(reason, 0) + 1
                else:
                    survivors.append((candidate, channel))
                    report["sources"][_primary_source(candidate)]["prefiltered"] += 1
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefiltered", channel=channel)
                if progress and (index % 10 == 0 or index == len(candidates)):
                    progress(
                        stage="candidates", current=index, total=len(candidates),
                        message=f"Candidates ({len(candidates)} found / {len(survivors)} prefiltered / 0 judged)",
                    )

            decision_settings = {
                "topic_out_threshold": settings["topic_out_threshold"],
                "topic_c_threshold": settings["topic_c_threshold"],
                "low_confidence_max": settings["low_confidence_max"],
                "subscriber_min": settings["subscriber_min"],
                "subscriber_max": settings["subscriber_max"],
            }
            judged = 0
            for start in range(0, len(survivors), JUDGE_CONCURRENCY):
                if member_count >= settings["target_size"]:
                    stop_reason = "target_reached"
                    break
                batch = survivors[start:start + JUDGE_CONCURRENCY]
                if not budget.can_judge(len(batch)):
                    stop_reason = "llm_budget"
                    break
                if progress:
                    progress(
                        stage="judging", current=judged, total=len(survivors),
                        message=f"Judging ({judged}/{len(survivors)})",
                    )
                with ThreadPoolExecutor(max_workers=JUDGE_CONCURRENCY, thread_name_prefix="niche-candidate") as executor:
                    futures = {
                        executor.submit(
                            _evaluate_channel, channel["channel_id"], identity,
                            decision_settings, channel,
                        ): (candidate, channel)
                        for candidate, channel in batch
                    }
                    for future in as_completed(futures):
                        candidate, channel = futures[future]
                        evaluated_channel, result, size_ok, active_ok = future.result()
                        cost = float(result.get("cost_usd") or 0)
                        budget.add_llm(cost)
                        _save_judgment(
                            niche_id, judge_run_id, identity_version, None,
                            evaluated_channel, result, size_ok, active_ok,
                        )
                        conn = get_db_readonly()
                        try:
                            judgment = conn.execute(
                                "SELECT id FROM niche_channel_judgments WHERE run_id=? AND youtube_channel_id=?",
                                [judge_run_id, channel["channel_id"]],
                            ).fetchone()
                        finally:
                            conn.close()
                        judgment_id = judgment[0] if judgment else None
                        source = _primary_source(candidate)
                        report["sources"][source]["judged"] += 1
                        judged += 1
                        verdict = str(result.get("final_verdict") or "UNSURE")
                        if verdict == "IN":
                            _insert_auto_channel(
                                niche_id, snapshot, channel, candidate, result, identity_version,
                            )
                            member_count += 1
                            report["sources"][source]["accepted"] += 1
                            accepted = {
                                "channel_id": channel["channel_id"], "name": channel["name"],
                                "subscribers": channel["subscribers"], "share": result.get("on_topic_share"),
                                "score": _fit_score(result), "source": source,
                            }
                            report["accepted"].append(accepted)
                            _persist_candidate(
                                niche_id, growth_run_id, candidate, status="accepted", channel=channel,
                                result=result, judgment_id=judgment_id,
                            )
                        elif verdict == "UNSURE":
                            report["sources"][source]["unsure"] += 1
                            unsure = {
                                "channel_id": channel["channel_id"], "name": channel["name"],
                                "subscribers": channel["subscribers"], "share": result.get("on_topic_share"),
                                "score": _fit_score(result), "source": source,
                                "reason": result.get("decision_reason"),
                            }
                            report["unsure"].append(unsure)
                            _persist_candidate(
                                niche_id, growth_run_id, candidate, status="unsure", channel=channel,
                                result=result, judgment_id=judgment_id,
                            )
                        else:
                            _persist_candidate(
                                niche_id, growth_run_id, candidate, status="out", channel=channel,
                                result=result, judgment_id=judgment_id,
                            )
                conn = get_db()
                try:
                    conn.execute(
                        "UPDATE niche_judge_runs SET current_count=?,total_count=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        [judged, len(survivors), judge_run_id],
                    )
                    conn.commit()
                finally:
                    conn.close()
            report["ending_members"] = member_count
    except BuildBudgetExhausted as exc:
        stop_reason = str(exc)
    except Exception as exc:
        _fail_runs(growth_run_id, judge_run_id, exc, budget, time.monotonic() - started)
        raise
    finally:
        client.close()
    duration = time.monotonic() - started
    report["youtube_units"] = budget.youtube_units
    report["llm_cost_usd"] = budget.llm_cost
    report["duration_seconds"] = duration
    report["stop_reason"] = stop_reason
    _finish_runs(growth_run_id, judge_run_id, report, budget, duration, stop_reason)
    return report
