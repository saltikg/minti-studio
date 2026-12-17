from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import requests

from app.video_shorts import youtube_api
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.niche_identity import latest_niche_identity
from app.video_shorts.services.outreach_reporting import outreach_account_filter_sql
from app.video_shorts.services.niche_judges import (
    JUDGE_CONCURRENCY,
    TOPIC_MODEL,
    _evaluate_channel,
    _judge,
    _save_judgment,
    recent_admin_decisions,
)
from app.video_shorts.services.youtube_quota import (
    YoutubeQuotaCapExceeded,
    record_youtube_data_api_call,
    research_youtube_api_key,
    require_youtube_quota_available,
    today_pt,
)


FEATURE = "niche_candidate_builder_research_project"
SEARCH_UNIT_COST = 100
LIST_UNIT_COST = 1
JUDGE_COST_RESERVE = 0.06
MAX_PREFILTER_CANDIDATES = 400
MAX_CANDIDATES_PER_ROUND = 150
MAX_KEYWORD_ROUNDS = 3
MAX_OUTREACH_DB_CANDIDATES = 150
OUTREACH_ACTIVITY_FRESH_DAYS = 14
DEFAULT_NICHE_DAILY_YOUTUBE_CAP = 4000
BRAND_NAME_RE = re.compile(
    r"\b(clinic|hospital|health system|medical center|medical centre|wellness center|"
    r"wellness centre|center|centre|institute|foundation|association|society|collective|"
    r"network|telehealth|healthcare|pharmacy|laborator(?:y|ies))\b|\bhealth$",
    re.IGNORECASE,
)


def _json_default(value: Any) -> str:
    """Encode temporal values in persisted run reports without losing timezone data."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, default=_json_default)


_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


class CandidateDiscoveryError(RuntimeError):
    pass


class BuildBudgetExhausted(CandidateDiscoveryError):
    pass


class NicheDailyBudgetExhausted(BuildBudgetExhausted):
    pass


def niche_daily_youtube_cap() -> int:
    try:
        return max(0, int(os.getenv("NICHE_BUILDS_YOUTUBE_DAILY_CAP", "4000") or 0))
    except (TypeError, ValueError):
        return DEFAULT_NICHE_DAILY_YOUTUBE_CAP


def niche_daily_youtube_used() -> int:
    conn = get_db_readonly()
    try:
        row = conn.execute(
            """SELECT COALESCE(SUM(units),0) FROM youtube_data_api_unit_usage
               WHERE date_pt=? AND feature=?""",
            [today_pt(), FEATURE],
        ).fetchone()
        return int((row or [0])[0] or 0)
    except Exception:
        return 0
    finally:
        conn.close()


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
        daily_cap = niche_daily_youtube_cap()
        daily_used = niche_daily_youtube_used()
        if daily_used + int(units) > daily_cap:
            raise NicheDailyBudgetExhausted("niche_daily_youtube_budget")
        self.budget.reserve_youtube(units)
        require_youtube_quota_available(feature=FEATURE, method=method)
        response = self.session.get(
            f"{youtube_api.YOUTUBE_API_BASE}/{endpoint}",
            params={**params, "key": research_youtube_api_key()}, timeout=30,
        )
        record_youtube_data_api_call(feature=FEATURE, method=method, units_per_call=units)
        response.raise_for_status()
        return response.json() or {}


def _normal(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _as_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _outreach_identity_text(row: dict[str, Any]) -> str:
    raw = _json(row.get("raw_json"), {})
    titles = raw.get("recent_video_titles") or [] if isinstance(raw, dict) else []
    return _normal(" ".join([
        str(row.get("channel_title") or ""), str(row.get("channel_description") or ""),
        str(row.get("category") or ""), str(row.get("matched_keyword") or ""),
        " ".join(str(item or "") for item in titles if str(item or "").strip()),
    ]))


def _outreach_identity_matches(row: dict[str, Any], identity: dict[str, Any]) -> bool:
    text = _outreach_identity_text(row)
    return bool(text) and any(
        _normal(term) in text for term in identity.get("core_terms") or [] if _normal(term)
    )


def _stored_outreach_channel(row: dict[str, Any]) -> dict[str, Any]:
    raw = _json(row.get("raw_json"), {})
    raw = raw if isinstance(raw, dict) else {}
    last_upload = row.get("last_upload_at") or raw.get("last_upload_at")
    titles = raw.get("recent_video_titles") or []
    samples = raw.get("face_check_video_samples") or []
    videos = []
    for index, title in enumerate(titles[:30]):
        sample = samples[index] if index < len(samples) and isinstance(samples[index], dict) else {}
        videos.append({
            "title": str(title or sample.get("title") or "").strip(),
            "description": "",
            "published_at": sample.get("published_at") or last_upload,
            "duration_s": int(sample.get("duration_seconds") or 600),
            "thumbnail_url": str(sample.get("thumbnail_url") or ""),
        })
    if not videos and last_upload:
        videos = [{"title": str(row.get("channel_title") or "Recent upload"),
                   "description": "", "published_at": last_upload, "duration_s": 600}]
    observed_languages = raw.get("observed_languages") or []
    for key in ("language", "lang", "default_language"):
        if raw.get(key):
            observed_languages.append(raw[key])
    return {
        "channel_id": str(row.get("youtube_channel_id") or ""),
        "name": str(row.get("channel_title") or row.get("youtube_channel_id") or ""),
        "description": str(row.get("channel_description") or ""),
        "subscribers": int(row.get("subscriber_count") or 0),
        "country": str(raw.get("country") or ""),
        "videos": videos if int(row.get("longform_last_60d") or 0) > 0 else [],
        "shorts": [], "uploads": videos,
        "observed_languages": [str(item).casefold() for item in observed_languages if str(item).strip()],
    }


def _load_outreach_db_candidates(
    conn: Any, niche_id: Any, identity: dict[str, Any], *,
    limit: int = MAX_OUTREACH_DB_CANDIDATES, now: datetime | None = None,
    prefilter_settings: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return fresh/stale discovery rows without changing outreach state."""
    terms = list(dict.fromkeys(_normal(term) for term in identity.get("core_terms") or [] if _normal(term)))
    if not terms or limit <= 0:
        return []
    searchable = (
        "lower(concat_ws(' ',COALESCE(d.channel_title,''),COALESCE(d.channel_description,''),"
        "COALESCE(d.category,''),COALESCE(d.matched_keyword,''),COALESCE(CAST(d.raw_json AS VARCHAR),'')))"
    )
    term_sql = " OR ".join(f"{searchable} LIKE ?" for _ in terms)
    account_filter = outreach_account_filter_sql(
        "d", email_column="creator_email", name_column="channel_title",
    )
    rows = conn.execute(
        f"""
        SELECT d.youtube_channel_id,d.channel_title,d.channel_description,d.subscriber_count,
               d.longform_last_60d,d.last_upload_at,d.last_discovered_at,d.category,
               d.matched_keyword,d.raw_json
          FROM discovery_leads d
         WHERE ({term_sql})
           AND COALESCE(d.is_blocklisted,FALSE)=FALSE
           AND lower(COALESCE(d.status,'')) NOT IN ('dismissed','converted','archived')
           AND ({account_filter})
           AND NOT EXISTS (SELECT 1 FROM niche_channels nc
                            WHERE nc.niche_id=? AND nc.youtube_channel_id=d.youtube_channel_id)
           AND NOT EXISTS (
               SELECT 1 FROM niche_growth_candidates ngc
               LEFT JOIN niche_growth_runs ngr ON ngr.id=ngc.growth_run_id
               WHERE ngc.niche_id=? AND ngc.youtube_channel_id=d.youtube_channel_id
                 AND NOT (
                     ngc.judgment_id IS NULL
                     AND lower(COALESCE(ngr.status,''))='failed'
                 )
           )
           AND NOT EXISTS (SELECT 1 FROM niche_channel_judgments ncj
                            WHERE ncj.niche_id=? AND ncj.youtube_channel_id=d.youtube_channel_id)
           AND NOT EXISTS (SELECT 1 FROM niche_labels nl
                            WHERE nl.niche_id=? AND nl.youtube_channel_id=d.youtube_channel_id)
           AND NOT EXISTS (
               SELECT 1 FROM autopilot_leads al
               LEFT JOIN shorts_users su ON CAST(su.id AS VARCHAR)=CAST(al.user_id AS VARCHAR)
               WHERE al.youtube_channel_id=d.youtube_channel_id
                 AND (al.user_id IS NOT NULL OR al.brand_id IS NOT NULL OR al.converted_at IS NOT NULL
                      OR lower(COALESCE(su.role,''))='admin'
                      OR (lower(COALESCE(su.subscription_status,''))='active'
                          AND COALESCE(su.stripe_subscription_id,'')<>''))
           )
           AND NOT EXISTS (
               SELECT 1 FROM shorts_users su
                WHERE lower(COALESCE(su.email,''))=lower(COALESCE(d.creator_email,''))
                  AND COALESCE(d.creator_email,'')<>''
                  AND (lower(COALESCE(su.role,''))='admin'
                       OR COALESCE(su.password_hash,'')<>'' OR COALESCE(su.google_sub,'')<>''
                       OR su.last_login_at IS NOT NULL
                       OR (lower(COALESCE(su.subscription_status,''))='active'
                           AND COALESCE(su.stripe_subscription_id,'')<>''))
           )
           AND NOT EXISTS (
               SELECT 1 FROM short_share_links sl
                WHERE lower(trim(COALESCE(sl.recipient_email,'')))=
                      lower(trim(COALESCE(d.creator_email,'')))
                  AND COALESCE(sl.declined,FALSE)=TRUE
           )
           AND NOT EXISTS (
               SELECT 1 FROM email_subscriptions es
                WHERE lower(COALESCE(es.email_normalized,''))=lower(COALESCE(d.creator_email,''))
                  AND (lower(COALESCE(es.status,''))='unsubscribed'
                       OR COALESCE(es.global_unsubscribed,FALSE)=TRUE)
           )
         ORDER BY d.last_discovered_at DESC NULLS LAST,d.id DESC
        """,
        [*[f"%{term}%" for term in terms], niche_id, niche_id, niche_id, niche_id],
    ).fetchall()
    names = ["youtube_channel_id", "channel_title", "channel_description", "subscriber_count",
             "longform_last_60d", "last_upload_at", "last_discovered_at", "category",
             "matched_keyword", "raw_json"]
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=OUTREACH_ACTIVITY_FRESH_DAYS)
    output: list[dict[str, Any]] = []
    seen: set[str] = set()
    for values in rows:
        row = dict(zip(names, values))
        channel_id = str(row.get("youtube_channel_id") or "").strip()
        if not channel_id or channel_id in seen or not _outreach_identity_matches(row, identity):
            continue
        channel = _stored_outreach_channel(row)
        if prefilter_settings and _prefilter_reason(channel, prefilter_settings, identity):
            continue
        seen.add(channel_id)
        output.append({
            "candidate": {
                "channel_id": channel_id, "sources": ["outreach_db"],
                "source_details": ["stored discovery match"],
                "attributions": [{"round": 0, "source": "outreach_db", "detail": "stored discovery match"}],
            },
            "channel": channel,
            "needs_refresh": (_as_utc(row.get("last_discovered_at")) or datetime.min.replace(tzinfo=timezone.utc)) < cutoff,
        })
        if len(output) >= min(MAX_OUTREACH_DB_CANDIDATES, int(limit)):
            break
    return output


def _query_has_core_term(query: str, core_terms: list[str]) -> bool:
    normalized = _normal(query)
    return any(_normal(term) in normalized for term in core_terms if _normal(term))


def _generate_queries(
    identity: dict[str, Any], budget: BuildBudget, *, round_number: int = 1,
    used_queries: list[str] | None = None, dense_topics: list[str] | None = None,
    best_queries: list[dict[str, Any]] | None = None,
    rejected_patterns: list[str] | None = None, count: int = 8,
) -> list[str]:
    payload, cost = _judge(
        TOPIC_MODEL,
        f"Generate {max(count + 4, 12)} concise viewer-style YouTube search queries for round {round_number}. "
        "Each query must be 2-8 words and must contain at least one supplied core term verbatim. "
        "Cover the weighted topics and real viewer problems. Favor dense accepted-member topics and imitate "
        "the structure, not the wording, of high-yield examples. Never repeat used queries or low-yield "
        "patterns. Do not append creator-role words merely to find channels. Return JSON only as "
        "{\"queries\":[\"...\"]}.",
        {
            "summary": identity.get("summary"),
            "topics": identity.get("topics") or [],
            "core_terms": identity.get("core_terms") or [],
            "exclusions": identity.get("exclusions") or [],
            "language": identity.get("language"),
            "dense_accepted_topics": dense_topics or [],
            "best_yield_examples": best_queries or [],
            "used_queries": used_queries or [],
            "low_yield_patterns_to_avoid": rejected_patterns or [],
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
    used = {_normal(item) for item in (used_queries or [])}
    queries = [item for item in dict.fromkeys(queries) if _normal(item) not in used][:count]
    if len(queries) < min(3, count):
        raise CandidateDiscoveryError(
            f"Keyword generator produced only {len(queries)} new core-term queries."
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
    round_number: int = 1,
) -> None:
    clean = str(channel_id or "").strip()
    if not clean.startswith("UC"):
        return
    item = candidates.setdefault(clean, {"channel_id": clean, "sources": [], "source_details": [], "attributions": []})
    if source not in item["sources"]:
        item["sources"].append(source)
    if source_detail and source_detail not in item["source_details"]:
        item["source_details"].append(source_detail[:200])
    attribution = {"round": int(round_number), "source": source, "detail": source_detail[:200] or source}
    if attribution not in item["attributions"]:
        item["attributions"].append(attribution)


def _metric(
    performance: dict[tuple[int, str, str], dict[str, Any]], round_number: int,
    source: str, detail: str,
) -> dict[str, Any]:
    key = (int(round_number), str(source), str(detail or source))
    return performance.setdefault(key, {
        "round": key[0], "source": key[1], "keyword": key[2],
        "found": 0, "prefiltered": 0, "judged": 0, "accepted": 0,
        "unsure": 0, "out": 0, "youtube_units": 0, "llm_cost_usd": 0.0,
    })


def _credit_candidate(
    performance: dict[tuple[int, str, str], dict[str, Any]], candidate: dict[str, Any],
    field: str, amount: float = 1,
) -> None:
    attributions = candidate.get("attributions") or [{
        "round": 1, "source": _primary_source(candidate),
        "detail": (candidate.get("source_details") or [_primary_source(candidate)])[0],
    }]
    share = float(amount) / max(1, len(attributions)) if field in {"youtube_units", "llm_cost_usd"} else amount
    for item in attributions:
        row = _metric(performance, item["round"], item["source"], item["detail"])
        row[field] = float(row.get(field) or 0) + share


def _search_keywords(
    client: YoutubeBuildClient, queries: list[str], candidates: dict[str, dict[str, Any]], report: dict[str, Any],
    *, round_number: int = 1, performance: dict | None = None,
) -> None:
    for query in queries:
        payload = client.get(
            "search", "search.list",
            {"part": "snippet", "q": query, "type": "video", "maxResults": 50, "order": "relevance"},
            units=SEARCH_UNIT_COST,
        )
        before = len(candidates)
        for item in payload.get("items") or []:
            channel_id = (item.get("snippet") or {}).get("channelId")
            _add_candidate(candidates, channel_id, "keywords", query, round_number)
        found = len({str((item.get("snippet") or {}).get("channelId") or "") for item in payload.get("items") or [] if (item.get("snippet") or {}).get("channelId")})
        if performance is not None:
            metric = _metric(performance, round_number, "keywords", query)
            metric["found"] += found
            metric["youtube_units"] += SEARCH_UNIT_COST
        report["queries"].append({"round": round_number, "query": query, "found": found, "new_channels": len(candidates) - before})


def _featured_channels(
    client: YoutubeBuildClient, member_ids: list[str], candidates: dict[str, dict[str, Any]], report: dict[str, Any],
    *, round_number: int = 1, performance: dict | None = None,
) -> dict[str, int]:
    stats = {"members_checked": 0, "members_with_featured": 0, "channels_found": 0}
    for member_id in member_ids:
        stats["members_checked"] += 1
        if performance is not None:
            _metric(performance, round_number, "snowball", "featured_channels")["youtube_units"] += LIST_UNIT_COST
        try:
            payload = client.get(
                "channelSections", "channelSections.list",
                {"part": "snippet,contentDetails", "channelId": member_id},
            )
        except requests.RequestException:
            continue
        member_found = 0
        for item in payload.get("items") or []:
            snippet = item.get("snippet") or {}
            if str(snippet.get("type") or "") != "multipleChannels":
                continue
            for channel_id in (item.get("contentDetails") or {}).get("channels") or []:
                _add_candidate(candidates, channel_id, "snowball", "featured_channels", round_number)
                member_found += 1
        if member_found:
            stats["members_with_featured"] += 1
            stats["channels_found"] += member_found
            if performance is not None:
                _metric(performance, round_number, "snowball", "featured_channels")["found"] += member_found
    return stats


_CHANNEL_LINK_RE = re.compile(r"(?:youtube\.com/(?:channel/)?|youtu\.be/)(UC[\w-]{20,30})", re.I)
_CHANNEL_ID_RE = re.compile(r"\bUC[\w-]{20,30}\b")
_HANDLE_RE = re.compile(r"(?<![\w.])@([A-Za-z0-9_.-]{3,30})")


def _description_collaborators(
    client: YoutubeBuildClient, members: list[dict[str, Any]], candidates: dict[str, dict[str, Any]],
    *, round_number: int, performance: dict,
) -> dict[str, int]:
    stats = {"members_checked": len(members), "direct_links": 0, "handles_resolved": 0, "handle_lookups": 0}
    handles: list[str] = []
    for member in members:
        text = "\n".join(
            [str(member.get("description") or "")]
            + [str(item.get("description") or "") for item in member.get("uploads") or []]
        )
        direct = list(dict.fromkeys(_CHANNEL_LINK_RE.findall(text) + _CHANNEL_ID_RE.findall(text)))
        for channel_id in direct[:20]:
            _add_candidate(candidates, channel_id, "snowball", "description_links", round_number)
            stats["direct_links"] += 1
        handles.extend(_HANDLE_RE.findall(text))
    for handle in list(dict.fromkeys(handles))[:10]:
        if client.budget.youtube_remaining < 1:
            break
        try:
            payload = client.get("channels", "channels.list", {"part": "id", "forHandle": handle})
            stats["handle_lookups"] += 1
        except (requests.RequestException, BuildBudgetExhausted):
            continue
        for item in payload.get("items") or []:
            _add_candidate(candidates, item.get("id"), "snowball", "description_mentions", round_number)
            stats["handles_resolved"] += 1
    if stats["direct_links"]:
        _metric(performance, round_number, "snowball", "description_links")["found"] += stats["direct_links"]
    if stats["handles_resolved"]:
        row = _metric(performance, round_number, "snowball", "description_mentions")
        row["found"] += stats["handles_resolved"]
    if stats["handle_lookups"]:
        _metric(performance, round_number, "snowball", "description_mentions")["youtube_units"] += stats["handle_lookups"] * LIST_UNIT_COST
    return stats


def _search_guests(
    client: YoutubeBuildClient, names: list[str], candidates: dict[str, dict[str, Any]], report: dict[str, Any],
    *, round_number: int = 1, performance: dict | None = None, max_names: int = 12,
) -> None:
    for name in names[:max_names]:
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
            _add_candidate(candidates, identifier.get("channelId"), "guests", name, round_number)
        found = len(candidates) - before
        if performance is not None:
            metric = _metric(performance, round_number, "guests", name)
            metric["found"] += found
            metric["youtube_units"] += SEARCH_UNIT_COST
        report["guest_searches"].append({"round": round_number, "name": name, "new_channels": found})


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
    minimum = 1000 if minimum in (None, "") else minimum
    if minimum not in (None, "") and subscribers < int(minimum):
        return "below_min_subscribers"
    if not any(_recent(item.get("published_at")) for item in channel.get("uploads") or []):
        return "inactive_60_days"
    if not _language_ok(channel, str(settings.get("language") or identity.get("language") or "")):
        return "language_mismatch"
    return ""


def _outreach_brand_or_clinic(channel: dict[str, Any]) -> bool:
    """Cheap name heuristic is outreach metadata, never a niche-membership filter."""
    return bool(BRAND_NAME_RE.search(str(channel.get("name") or "")))


def size_tier(subscribers: Any) -> str | None:
    count = int(subscribers or 0)
    if count >= 1_000_000:
        return "mega"
    if count >= 100_000:
        return "large"
    if count >= 10_000:
        return "mid"
    if count >= 1_000:
        return "small"
    return None


def _fit_score(result: dict[str, Any]) -> int:
    if result.get("judge_c_verdict"):
        return int(result.get("judge_c_score") or 0)
    scores = [int(value) for value in (result.get("judge_a_score"), result.get("judge_b_score")) if value is not None]
    return round(sum(scores) / len(scores)) if scores else 0


def _primary_source(candidate: dict[str, Any]) -> str:
    if candidate.get("primary_source_override"):
        return str(candidate["primary_source_override"])
    for source in ("outreach_db", "keywords", "snowball", "guests"):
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
    conn = get_db()
    try:
        tier = size_tier(channel.get("subscribers"))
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
                 added_at,origin,role,size_tier,fit_score,fit_reason,fit_model_version,pending_audit,discovery_source,
                 audit_status,audit_failed_check,audit_reason,audit_run_id,audit_override,approval_status,
                 outreach_brand_or_clinic,brand_channel,brand_channel_reason)
               VALUES (?,?,?,?,?,'none','yes','real_person','',?,0,0,NULL,NULL,?,FALSE,'',CURRENT_TIMESTAMP,
                       'customer',?,0,'individual',?,0,FALSE,TRUE,'',?,'','customer','classified',0,NULL,
                       'admin',CURRENT_TIMESTAMP,'auto',NULL,?,?,?,?,TRUE,?,'pending',NULL,NULL,NULL,FALSE,
                       'pending',?,?,?)
               ON CONFLICT(niche_id,youtube_channel_id,snapshot_date) DO UPDATE SET
                 title=EXCLUDED.title,subscriber_count=EXCLUDED.subscriber_count,source=EXCLUDED.source,
                 on_topic_share=EXCLUDED.on_topic_share,reclass_reason=EXCLUDED.reclass_reason,
                 origin='auto',role=NULL,size_tier=EXCLUDED.size_tier,fit_score=EXCLUDED.fit_score,
                 fit_reason=EXCLUDED.fit_reason,fit_model_version=EXCLUDED.fit_model_version,
                 pending_audit=TRUE,discovery_source=EXCLUDED.discovery_source,audit_status='pending',
                 approval_status='pending',outreach_brand_or_clinic=EXCLUDED.outreach_brand_or_clinic,
                 brand_channel=EXCLUDED.brand_channel,brand_channel_reason=EXCLUDED.brand_channel_reason,
                 audit_failed_check=NULL,audit_reason=NULL,audit_run_id=NULL,
                 updated_at=CURRENT_TIMESTAMP""",
            [niche_id, channel["channel_id"], snapshot, channel["name"],
             f"https://youtube.com/channel/{channel['channel_id']}", channel["subscribers"],
             f"growth_{source}", result.get("on_topic_share"), result.get("decision_reason"),
             channel.get("country") or "", tier, score, result.get("decision_reason"),
             f"identity-v{identity_version}:stage3", source, _outreach_brand_or_clinic(channel),
             bool(result.get("brand_channel")), result.get("brand_channel_reason") or None],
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


def _size_recheck_candidates(conn: Any, niche_id: Any) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        """SELECT youtube_channel_id,sources_json FROM niche_growth_candidates
           WHERE niche_id=? AND status='prefilter_rejected'
             AND prefilter_reason='above_max_subscribers'
           ORDER BY subscriber_count ASC NULLS LAST,created_at""", [niche_id],
    ).fetchall()
    output: dict[str, dict[str, Any]] = {}
    for channel_id, sources in rows:
        for source in _json(sources, []):
            _add_candidate(output, str(channel_id), str(source))
        _add_candidate(output, str(channel_id), "reevaluation", "previous size rejection", round_number=0)
        output[str(channel_id)]["primary_source_override"] = "reevaluation"
    return output


def _current_large_members(conn: Any, niche_id: Any, snapshot: Any) -> int:
    row = conn.execute(
        """SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels
           WHERE niche_id=? AND snapshot_date=? AND COALESCE(admin_exclude,FALSE)=FALSE
             AND COALESCE(subscriber_count,0)>=100000""", [niche_id, snapshot],
    ).fetchone()
    return int((row or [0])[0] or 0)


def _input_member_count(conn: Any, niche_id: Any, snapshot: Any) -> int:
    row = conn.execute(
        """SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels
           WHERE niche_id=? AND snapshot_date=? AND COALESCE(admin_exclude,FALSE)=FALSE
             AND COALESCE(origin,'seed') IN ('customer_channel','seed')""", [niche_id, snapshot],
    ).fetchone()
    return int((row or [0])[0] or 0)


def _historical_keyword_context(conn: Any, niche_id: Any) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    try:
        rows = conn.execute(
            """SELECT keyword,SUM(found),SUM(accepted) FROM niche_growth_yields
               WHERE niche_id=? AND source='keywords' AND keyword<>'Source total' GROUP BY keyword""",
            [niche_id],
        ).fetchall()
    except Exception:
        rows = []
    used = [str(row[0]) for row in rows]
    scored = [
        {"query": str(row[0]), "found": int(row[1] or 0), "accepted": int(row[2] or 0),
         "yield": float(row[2] or 0) / max(1, int(row[1] or 0))}
        for row in rows
    ]
    best = sorted(scored, key=lambda item: (item["yield"], item["accepted"]), reverse=True)[:10]
    rejected = [item["query"] for item in scored if item["found"] and item["yield"] < .10]
    return used, best, rejected


def _dense_accepted_topics(conn: Any, niche_id: Any) -> list[str]:
    try:
        rows = conn.execute(
            """SELECT j.title_topic_results_json FROM niche_channel_judgments j
               JOIN niche_growth_candidates c ON c.judgment_id=j.id
               WHERE c.niche_id=? AND c.status='accepted'
               ORDER BY j.created_at DESC LIMIT 100""",
            [niche_id],
        ).fetchall()
    except Exception:
        return []
    counts: dict[str, int] = {}
    for row in rows:
        for item in _json(row[0], []):
            if not bool(item.get("on_topic")):
                continue
            topic = " ".join(str(item.get("topic") or item.get("reason") or "").split())[:100]
            if topic:
                counts[topic] = counts.get(topic, 0) + 1
    return [item[0] for item in sorted(counts.items(), key=lambda pair: pair[1], reverse=True)[:12]]


def _persist_performance(
    growth_run_id: str, niche_id: Any,
    performance: dict[tuple[int, str, str], dict[str, Any]],
) -> None:
    if not performance:
        return
    conn = get_db()
    try:
        for row in _performance_with_totals(performance):
            conn.execute(
                """INSERT INTO niche_growth_yields
                   (growth_run_id,niche_id,round_number,source,keyword,found,prefiltered,judged,
                    accepted,unsure,out_count,youtube_units,llm_cost_usd)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(growth_run_id,round_number,source,keyword) DO UPDATE SET
                     found=EXCLUDED.found,prefiltered=EXCLUDED.prefiltered,judged=EXCLUDED.judged,
                     accepted=EXCLUDED.accepted,unsure=EXCLUDED.unsure,out_count=EXCLUDED.out_count,
                     youtube_units=EXCLUDED.youtube_units,llm_cost_usd=EXCLUDED.llm_cost_usd""",
                [growth_run_id, niche_id, row["round"], row["source"], row["keyword"],
                 int(row["found"]), int(row["prefiltered"]), int(row["judged"]),
                 int(row["accepted"]), int(row["unsure"]), int(row["out"]),
                 float(row["youtube_units"]), float(row["llm_cost_usd"])],
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _performance_with_totals(
    performance: dict[tuple[int, str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    rows = [dict(item) for item in performance.values()]
    totals: dict[tuple[int, str], dict[str, Any]] = {}
    numeric = ("found", "prefiltered", "judged", "accepted", "unsure", "out", "youtube_units", "llm_cost_usd")
    for row in rows:
        key = (int(row["round"]), str(row["source"]))
        total = totals.setdefault(key, {"round": key[0], "source": key[1], "keyword": "Source total",
                                        **{field: 0 for field in numeric}})
        for field in numeric:
            total[field] += row.get(field) or 0
    return list(totals.values()) + rows


def _member_context(conn: Any, niche_id: Any) -> tuple[Any, list[str], int]:
    snapshot_row = conn.execute(
        "SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?", [niche_id]
    ).fetchone()
    snapshot = snapshot_row[0] if snapshot_row else datetime.now(timezone.utc).date().isoformat()
    rows = conn.execute(
        """SELECT DISTINCT youtube_channel_id FROM niche_channels
           WHERE niche_id=? AND snapshot_date=? AND COALESCE(admin_exclude,FALSE)=FALSE
             AND (
                 COALESCE(approval_status,'approved')='approved'
                 OR (approval_status='pending' AND audit_status IN ('passed','unsure'))
             )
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
            [_json_dumps(report), budget.youtube_units, budget.llm_cost, duration, stop_reason, growth_run_id],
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
    report: dict[str, Any] | None = None,
) -> None:
    message = " ".join(str(error or "Candidate discovery failed").split())[:1000]
    deferred = isinstance(error, YoutubeQuotaCapExceeded)
    run_status = "deferred" if deferred else "failed"
    judge_message = "Candidate judging deferred for YouTube quota." if deferred else "Candidate judging failed."
    conn = get_db()
    try:
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""UPDATE niche_growth_runs SET status=?,stop_reason=?,youtube_units=?,
                      llm_cost_usd=?,duration_seconds=?,completed_at=CURRENT_TIMESTAMP
                      ,report_json={json_sql} WHERE id=?""",
            [run_status, message, int(budget.youtube_units if budget else 0),
             float(budget.llm_cost if budget else 0), duration, _json_dumps(report or {}), growth_run_id],
        )
        conn.execute(
            """UPDATE niche_judge_runs SET status=?,last_error=?,message=?,
                      completed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            [run_status, message, judge_message, judge_run_id],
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
    output = {
        "id": str(row[0]), "revision": int(row[1]), "status": str(row[2]),
        "report": _json(row[3], {}), "youtube_units": int(row[4] or 0),
        "llm_cost_usd": float(row[5] or 0), "duration_seconds": float(row[6] or 0),
        "stop_reason": str(row[7] or ""), "created_at": row[8], "completed_at": row[9],
    }
    attempts = conn.execute(
        """SELECT report_json,youtube_units,llm_cost_usd,duration_seconds,status
           FROM niche_growth_runs WHERE niche_id=? AND revision=? ORDER BY created_at""",
        [niche_id, output["revision"]],
    ).fetchall()
    reports = [_json(item[0], {}) for item in attempts]
    if reports:
        merged: dict[str, Any] = {}
        for report in reports:
            if report.get("starting_members") is not None and "starting_members" not in merged:
                merged["starting_members"] = report["starting_members"]
            if report.get("ending_members") is not None:
                merged["ending_members"] = report["ending_members"]
            for key in ("accepted", "unsure", "rounds", "queries", "guest_searches"):
                merged.setdefault(key, []).extend(report.get(key) or [])
            for key in ("sources", "flow"):
                target = merged.setdefault(key, {})
                for name, values in (report.get(key) or {}).items():
                    bucket = target.setdefault(name, {})
                    for field, value in values.items():
                        if isinstance(value, (int, float)):
                            bucket[field] = bucket.get(field, 0) + value
                        else:
                            bucket[field] = value
            for key in ("reevaluation", "size_cap"):
                target = merged.setdefault(key, {})
                for field, value in (report.get(key) or {}).items():
                    if field in {"percent", "limit"}:
                        target[field] = value
                    elif isinstance(value, (int, float)):
                        target[field] = target.get(field, 0) + value
            for key in ("target_size", "snowball", "prefilter_rejected"):
                if key in report:
                    merged[key] = report[key]
        merged["stop_reason"] = output["stop_reason"]
        output["report"] = merged
        output["youtube_units"] = sum(int(item[1] or 0) for item in attempts)
        output["llm_cost_usd"] = sum(float(item[2] or 0) for item in attempts)
        output["duration_seconds"] = sum(float(item[3] or 0) for item in attempts)
    try:
        yield_rows = conn.execute(
            """SELECT round_number,source,keyword,found,prefiltered,judged,accepted,unsure,
                      out_count,youtube_units,llm_cost_usd
               FROM niche_growth_yields WHERE growth_run_id=?
               ORDER BY round_number,source,keyword""",
            [output["id"]],
        ).fetchall()
    except Exception:
        yield_rows = []
    output["performance"] = [
        {"round": int(item[0]), "source": str(item[1]), "keyword": str(item[2]),
         "found": int(item[3]), "prefiltered": int(item[4]), "judged": int(item[5]),
         "accepted": int(item[6]), "unsure": int(item[7]), "out": int(item[8]),
         "youtube_units": float(item[9]), "llm_cost_usd": float(item[10]),
         "yield": float(item[6]) / max(1, int(item[3]))}
        for item in yield_rows
    ]
    history_rows = conn.execute(
        """SELECT revision,created_at,report_json,youtube_units,llm_cost_usd,stop_reason
           FROM niche_growth_runs WHERE niche_id=?
           ORDER BY created_at DESC LIMIT 30""", [niche_id],
    ).fetchall()
    output["history"] = []
    by_revision: dict[int, dict[str, Any]] = {}
    for item in history_rows:
        revision = int(item[0])
        report = _json(item[2], {})
        entry = by_revision.setdefault(revision, {
            "created_at": item[1], "before": int(report.get("starting_members") or 0),
            "after": int(report.get("ending_members") or 0), "youtube_units": 0,
            "llm_cost_usd": 0.0, "stop_reason": str(item[5] or ""),
            "outreach_found": 0, "outreach_accepted": 0,
        })
        entry["youtube_units"] += int(item[3] or 0)
        entry["llm_cost_usd"] += float(item[4] or 0)
        outreach = (report.get("sources") or {}).get("outreach_db") or {}
        entry["outreach_found"] += int(outreach.get("found") or 0)
        entry["outreach_accepted"] += int(outreach.get("accepted") or 0)
        if report.get("starting_members") is not None:
            entry["before"] = min(entry["before"] or int(report["starting_members"]), int(report["starting_members"]))
        if report.get("ending_members") is not None:
            entry["after"] = max(entry["after"], int(report["ending_members"]))
    output["history"] = list(by_revision.values())[:5]
    output["daily_cap"] = niche_daily_youtube_cap()
    output["daily_used"] = niche_daily_youtube_used()
    settings = conn.execute(
        """SELECT target_size,growth_youtube_units_budget,growth_llm_budget_usd
           FROM niches WHERE id=?""", [niche_id],
    ).fetchone()
    target, unit_cap, cost_cap = settings or (100, 3000, 5.0)
    remaining_ratio = min(1.0, max(0.0, (int(target or 100) - int(output["report"].get("ending_members") or 0))
                                         / max(1, int(target or 100))))
    last_ratio = max(.15, remaining_ratio)
    output["estimate"] = {
        "youtube_units": min(int(unit_cap or 3000), max(0, round(output["youtube_units"] * last_ratio))),
        "llm_cost_usd": min(float(cost_cap or 5.0), max(0.0, output["llm_cost_usd"] * last_ratio)),
    }
    return output


def update_growth_run_flow(niche_id: Any, revision: int, updates: dict[str, dict[str, Any]]) -> None:
    conn = get_db()
    try:
        row = conn.execute(
            """SELECT id,report_json FROM niche_growth_runs
               WHERE niche_id=? AND revision=? AND status='completed'
               ORDER BY created_at DESC LIMIT 1""", [niche_id, revision],
        ).fetchone()
        if not row:
            return
        report = _json(row[1], {})
        flow = report.setdefault("flow", {})
        for key, values in updates.items():
            flow.setdefault(key, {}).update(values)
        value_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(f"UPDATE niche_growth_runs SET report_json={value_sql} WHERE id=?",
                     [_json_dumps(report), row[0]])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _run_candidate_discovery_stage4(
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
                      judge_topic_out_threshold,judge_topic_c_threshold,judge_low_confidence_max,
                      growth_large_channel_percent,COALESCE(review_policy_version,'text_v1')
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
            "large_percent": int(settings_row[9] if settings_row[9] is not None else 20),
            "review_policy_version": str(
                settings_row[10] if len(settings_row) > 10 and settings_row[10] else "text_v1"
            ),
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
        if completed:
            return _json(completed[0], {})
        admin_examples = recent_admin_decisions(conn, niche_id, limit=20)
        spent = conn.execute(
            """SELECT COALESCE(SUM(youtube_units),0),COALESCE(SUM(llm_cost_usd),0)
               FROM niche_growth_runs
               WHERE niche_id=? AND revision=? AND status='failed'""",
            [niche_id, revision],
        ).fetchone()
    finally:
        conn.close()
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
                "review_policy_version": settings["review_policy_version"],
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
                            decision_settings, channel, admin_examples,
                        ): (candidate, channel)
                        for candidate, channel in batch
                    }
                    for future in as_completed(futures):
                        candidate, channel = futures[future]
                        evaluated_channel, result, size_ok, active_ok = future.result()
                        cost = float(result.get("cost_usd") or 0)
                        budget.add_llm(cost)
                        judgment_id, inserted = _save_judgment(
                            niche_id, judge_run_id, identity_version, None,
                            evaluated_channel, result, size_ok, active_ok,
                        )
                        if not inserted:
                            continue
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
        _fail_runs(growth_run_id, judge_run_id, exc, budget, time.monotonic() - started, report)
        raise
    finally:
        client.close()
    duration = time.monotonic() - started
    report["youtube_units"] = budget.youtube_units
    report["llm_cost_usd"] = budget.llm_cost
    report["duration_seconds"] = duration
    report["stop_reason"] = stop_reason
    report["run_status"] = "completed"
    _finish_runs(growth_run_id, judge_run_id, report, budget, duration, stop_reason)
    return report


def run_candidate_discovery(
    niche_id: Any, revision: int, identity_record: dict[str, Any],
    progress: Any | None = None,
) -> dict[str, Any]:
    """Run up to three learning rounds while preserving one hard build budget."""
    started = time.monotonic()
    identity = identity_record.get("payload") or {}
    identity_version = int(identity_record.get("version") or 0)
    conn = get_db_readonly()
    try:
        settings_row = conn.execute(
            """SELECT target_size,growth_subscriber_min,growth_subscriber_max,growth_language,
                      growth_youtube_units_budget,growth_llm_budget_usd,
                      judge_topic_out_threshold,judge_topic_c_threshold,judge_low_confidence_max,
                      growth_large_channel_percent,COALESCE(review_policy_version,'text_v1')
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
            "large_percent": int(settings_row[9] if settings_row[9] is not None else 20),
            "review_policy_version": str(
                settings_row[10] if len(settings_row) > 10 and settings_row[10] else "text_v1"
            ),
        }
        snapshot, member_ids, member_count = _member_context(conn, niche_id)
        excluded = _existing_exclusions(conn, niche_id)
        completed = conn.execute(
            """SELECT report_json FROM niche_growth_runs
               WHERE niche_id=? AND revision=? AND status='completed'
               ORDER BY created_at DESC LIMIT 1""", [niche_id, revision],
        ).fetchone()
        if completed:
            return _json(completed[0], {})
        admin_examples = recent_admin_decisions(conn, niche_id, limit=20)
        spent = conn.execute(
            """SELECT COALESCE(SUM(youtube_units),0),COALESCE(SUM(llm_cost_usd),0)
               FROM niche_growth_runs WHERE niche_id=? AND revision=? AND status='failed'""",
            [niche_id, revision],
        ).fetchone()
        used_queries, best_queries, rejected_patterns = _historical_keyword_context(conn, niche_id)
        dense_topics = _dense_accepted_topics(conn, niche_id)
    finally:
        conn.close()
    conn = get_db_readonly()
    try:
        size_rechecks = _size_recheck_candidates(conn, niche_id)
        current_large = _current_large_members(conn, niche_id, snapshot)
        input_count = _input_member_count(conn, niche_id, snapshot)
    finally:
        conn.close()

    growth_run_id, judge_run_id = _new_runs(niche_id, revision, identity_version)
    prior_youtube = int((spent or [0, 0])[0] or 0)
    prior_llm = float((spent or [0, 0])[1] or 0)
    budget = BuildBudget(
        youtube_limit=max(0, settings["youtube_budget"] - prior_youtube),
        llm_limit=max(0.0, settings["llm_budget"] - prior_llm),
    )
    performance: dict[tuple[int, str, str], dict[str, Any]] = {}
    report: dict[str, Any] = {
        "sources": {source: {"found": 0, "prefiltered": 0, "judged": 0, "accepted": 0, "unsure": 0, "out": 0}
                    for source in ("outreach_db", "reevaluation", "keywords", "snowball", "guests")},
        "rounds": [], "queries": [], "guest_searches": [], "accepted": [], "unsure": [],
        "prefilter_rejected": {}, "snowball": {"featured_members_checked": 0,
        "featured_members_hit": 0, "featured_channels": 0, "fallback_channels": 0},
        "starting_members": member_count, "ending_members": member_count,
        "target_size": settings["target_size"], "prior_youtube_units": prior_youtube,
        "prior_llm_cost_usd": prior_llm,
        "size_cap": {"percent": settings["large_percent"], "limit": settings["target_size"] * settings["large_percent"] // 100,
                     "skipped": 0, "large_added": 0},
        "flow": {
            "input": {"in": input_count, "out": input_count, "youtube_units": 0, "llm_cost_usd": 0, "duration_seconds": 0},
            "identity": {"in": 0, "out": 1, "youtube_units": 0, "llm_cost_usd": 0, "duration_seconds": 0},
            "keywords": {"in": len(identity.get("topics") or []), "out": 0, "youtube_units": 0, "llm_cost_usd": 0, "duration_seconds": 0},
            "search": {"in": 0, "out": 0, "youtube_units": 0, "llm_cost_usd": 0, "duration_seconds": 0},
            "prefilter": {"in": 0, "out": 0, "youtube_units": 0, "llm_cost_usd": 0, "duration_seconds": 0},
            "judges": {"in": 0, "out": 0, "youtube_units": 0, "llm_cost_usd": 0, "duration_seconds": 0},
            "added": {"in": 0, "out": 0, "youtube_units": 0, "llm_cost_usd": 0, "duration_seconds": 0},
        }, "reevaluation": {"found": 0, "prefiltered": 0, "judged": 0, "accepted": 0},
    }
    stop_reason = "sources_exhausted"
    client = YoutubeBuildClient(budget)
    newly_accepted_for_snowball = list(member_ids)
    decision_settings = {
        "topic_out_threshold": settings["topic_out_threshold"],
        "topic_c_threshold": settings["topic_c_threshold"],
        "low_confidence_max": settings["low_confidence_max"],
        "subscriber_min": 1000,
        "subscriber_max": 100000,
        "review_policy_version": settings["review_policy_version"],
    }
    try:
        outreach_rows: list[dict[str, Any]] = []
        outreach_prefilter_settings = {
            **settings,
            "subscriber_min": max(1000, int(settings.get("subscriber_min") or 1000)),
        }
        if member_count < settings["target_size"]:
            read = get_db_readonly()
            try:
                outreach_rows = _load_outreach_db_candidates(
                    read, niche_id, identity, prefilter_settings=outreach_prefilter_settings,
                )
            finally:
                read.close()
        if outreach_rows:
            source_metric = _metric(performance, 0, "outreach_db", "stored discovery match")
            source_metric["found"] += len(outreach_rows)
            report["sources"]["outreach_db"]["found"] += len(outreach_rows)
            if progress:
                progress(stage="candidates", current=0, total=len(outreach_rows),
                         message=f"Outreach DB candidates ({len(outreach_rows)} matched)")
            for item in outreach_rows:
                _persist_candidate(niche_id, growth_run_id, item["candidate"], status="found")

            fresh_rows = [item for item in outreach_rows if not item["needs_refresh"]]
            stale_rows = [item for item in outreach_rows if item["needs_refresh"]]
            refreshed: dict[str, dict[str, Any]] = {}
            refresh_units_before = budget.youtube_units
            credited_refresh_units = 0
            if stale_rows:
                stale_ids = [item["candidate"]["channel_id"] for item in stale_rows]
                try:
                    metadata = _channel_metadata(client, stale_ids)
                except (BuildBudgetExhausted, YoutubeQuotaCapExceeded):
                    metadata = {}
                for item in stale_rows:
                    channel_id = item["candidate"]["channel_id"]
                    metadata_row = metadata.get(channel_id)
                    if not metadata_row:
                        continue
                    units_before = budget.youtube_units
                    try:
                        refreshed[channel_id] = _enrich_channel(client, metadata_row)
                    except (BuildBudgetExhausted, YoutubeQuotaCapExceeded, requests.RequestException):
                        continue
                    _credit_candidate(
                        performance, item["candidate"], "youtube_units",
                        budget.youtube_units - units_before,
                    )
                    credited_refresh_units += budget.youtube_units - units_before
                metadata_units = max(
                    0, budget.youtube_units - refresh_units_before - credited_refresh_units,
                )
                if metadata_units:
                    source_metric["youtube_units"] += metadata_units

            outreach_survivors: list[tuple[dict[str, Any], dict[str, Any]]] = []
            fresh_ids = {item["candidate"]["channel_id"] for item in fresh_rows}
            for index, item in enumerate(outreach_rows, start=1):
                candidate = item["candidate"]
                channel_id = candidate["channel_id"]
                channel = item["channel"] if channel_id in fresh_ids else refreshed.get(channel_id)
                if not channel:
                    reason = "stale_activity_refresh_unavailable"
                    _persist_candidate(
                        niche_id, growth_run_id, candidate,
                        status="prefilter_rejected", reason=reason,
                    )
                    report["prefilter_rejected"][reason] = report["prefilter_rejected"].get(reason, 0) + 1
                    continue
                reason = _prefilter_reason(channel, outreach_prefilter_settings, identity)
                if reason:
                    _persist_candidate(
                        niche_id, growth_run_id, candidate, status="prefilter_rejected",
                        channel=channel, reason=reason,
                    )
                    report["prefilter_rejected"][reason] = report["prefilter_rejected"].get(reason, 0) + 1
                else:
                    outreach_survivors.append((candidate, channel))
                    report["sources"]["outreach_db"]["prefiltered"] += 1
                    _credit_candidate(performance, candidate, "prefiltered")
                    _persist_candidate(
                        niche_id, growth_run_id, candidate, status="prefiltered", channel=channel,
                    )
                if progress and (index % 10 == 0 or index == len(outreach_rows)):
                    progress(
                        stage="candidates", current=index, total=len(outreach_rows),
                        message=(f"Outreach DB: {len(outreach_rows)} found / "
                                 f"{len(outreach_survivors)} prefiltered"),
                    )

            report["flow"]["prefilter"]["in"] += len(outreach_rows)
            report["flow"]["prefilter"]["out"] += len(outreach_survivors)
            report["flow"]["prefilter"]["youtube_units"] += budget.youtube_units - refresh_units_before
            outreach_survivors.sort(key=lambda pair: int(pair[1].get("subscribers") or 0))
            outreach_judged = 0
            outreach_accepted = 0
            outreach_judge_started = time.monotonic()
            outreach_judge_cost_before = budget.llm_cost
            for candidate, channel in outreach_survivors:
                if member_count >= settings["target_size"]:
                    stop_reason = "target_reached"
                    break
                is_large = int(channel.get("subscribers") or 0) >= 100000
                if is_large and current_large >= report["size_cap"]["limit"]:
                    report["size_cap"]["skipped"] += 1
                    _persist_candidate(
                        niche_id, growth_run_id, candidate, status="skipped_size_cap",
                        channel=channel, reason="large_channel_balance_cap",
                    )
                    continue
                if not budget.can_judge(1):
                    stop_reason = "llm_budget"
                    break
                evaluated_channel, result, size_ok, active_ok = _evaluate_channel(
                    channel["channel_id"], identity, decision_settings, channel, admin_examples,
                )
                cost = float(result.get("cost_usd") or 0)
                budget.add_llm(cost)
                _credit_candidate(performance, candidate, "llm_cost_usd", cost)
                judgment_id, inserted = _save_judgment(
                    niche_id, judge_run_id, identity_version, None,
                    evaluated_channel, result, size_ok, active_ok,
                )
                if not inserted:
                    excluded.add(channel["channel_id"])
                    continue
                outreach_judged += 1
                report["sources"]["outreach_db"]["judged"] += 1
                _credit_candidate(performance, candidate, "judged")
                verdict = str(result.get("final_verdict") or "UNSURE")
                if verdict == "IN":
                    _insert_auto_channel(
                        niche_id, snapshot, channel, candidate, result, identity_version,
                    )
                    member_count += 1
                    current_large += int(is_large)
                    report["size_cap"]["large_added"] += int(is_large)
                    outreach_accepted += 1
                    report["sources"]["outreach_db"]["accepted"] += 1
                    _credit_candidate(performance, candidate, "accepted")
                    excluded.add(channel["channel_id"])
                    newly_accepted_for_snowball.append(channel["channel_id"])
                    report["accepted"].append({
                        "round": 0, "channel_id": channel["channel_id"], "name": channel["name"],
                        "subscribers": channel["subscribers"], "tier": size_tier(channel["subscribers"]),
                        "share": result.get("on_topic_share"), "score": _fit_score(result),
                        "source": "outreach_db",
                    })
                    _persist_candidate(
                        niche_id, growth_run_id, candidate, status="accepted", channel=channel,
                        result=result, judgment_id=judgment_id,
                    )
                elif verdict == "UNSURE":
                    report["sources"]["outreach_db"]["unsure"] += 1
                    _credit_candidate(performance, candidate, "unsure")
                    report["unsure"].append({
                        "round": 0, "channel_id": channel["channel_id"], "name": channel["name"],
                        "subscribers": channel["subscribers"], "share": result.get("on_topic_share"),
                        "score": _fit_score(result), "source": "outreach_db",
                        "reason": result.get("decision_reason"),
                    })
                    _persist_candidate(
                        niche_id, growth_run_id, candidate, status="unsure", channel=channel,
                        result=result, judgment_id=judgment_id,
                    )
                else:
                    report["sources"]["outreach_db"]["out"] += 1
                    _credit_candidate(performance, candidate, "out")
                    _persist_candidate(
                        niche_id, growth_run_id, candidate, status="out", channel=channel,
                        result=result, judgment_id=judgment_id,
                    )
            report["rounds"].append({
                "round": 0, "source": "outreach_db", "queries": 0,
                "found": len(outreach_rows), "prefiltered": len(outreach_survivors),
                "judged": outreach_judged, "accepted": outreach_accepted,
                "unsure": report["sources"]["outreach_db"]["unsure"],
                "members_before": report["starting_members"], "members_after": member_count,
            })
            report["flow"]["judges"]["in"] += outreach_judged
            report["flow"]["judges"]["out"] += outreach_judged
            report["flow"]["judges"]["llm_cost_usd"] += budget.llm_cost - outreach_judge_cost_before
            report["flow"]["judges"]["duration_seconds"] += time.monotonic() - outreach_judge_started
            report["flow"]["added"]["in"] += outreach_accepted
            report["flow"]["added"]["out"] += outreach_accepted
            report["ending_members"] = member_count

        if member_count >= settings["target_size"]:
            stop_reason = "target_reached"
        elif size_rechecks and stop_reason == "sources_exhausted":
            recheck_started = time.monotonic()
            recheck_units_before = budget.youtube_units
            recheck_llm_before = budget.llm_cost
            if progress:
                progress(stage="candidates", current=0, total=len(size_rechecks),
                         message=f"Re-evaluating {len(size_rechecks)} previous size-only rejections")
            report["reevaluation"]["found"] = len(size_rechecks)
            report["sources"]["reevaluation"]["found"] = len(size_rechecks)
            metadata = _channel_metadata(client, list(size_rechecks))
            survivors: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for index, (channel_id, candidate) in enumerate(size_rechecks.items(), start=1):
                item = metadata.get(channel_id)
                if not item:
                    continue
                try:
                    channel = _enrich_channel(client, item)
                except requests.RequestException:
                    continue
                reason = _prefilter_reason(channel, settings, identity)
                if reason:
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefilter_rejected", channel=channel, reason=reason)
                    report["prefilter_rejected"][reason] = report["prefilter_rejected"].get(reason, 0) + 1
                else:
                    survivors.append((candidate, channel))
                    report["reevaluation"]["prefiltered"] += 1
                    report["sources"]["reevaluation"]["prefiltered"] += 1
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefiltered", channel=channel)
                if progress and (index % 10 == 0 or index == len(size_rechecks)):
                    progress(stage="candidates", current=index, total=len(size_rechecks),
                             message=f"Size re-evaluation: {index}/{len(size_rechecks)} checked")
            survivors.sort(key=lambda pair: int(pair[1].get("subscribers") or 0))
            for candidate, channel in survivors:
                if member_count >= settings["target_size"]:
                    stop_reason = "target_reached"
                    break
                is_large = int(channel.get("subscribers") or 0) >= 100000
                if is_large and current_large >= report["size_cap"]["limit"]:
                    report["size_cap"]["skipped"] += 1
                    _persist_candidate(niche_id, growth_run_id, candidate, status="skipped_size_cap", channel=channel,
                                       reason="large_channel_balance_cap")
                    continue
                if not budget.can_judge(1):
                    stop_reason = "llm_budget"
                    break
                if progress:
                    progress(stage="judging", current=report["reevaluation"]["judged"], total=len(survivors),
                             message="Judging size re-evaluation candidates")
                evaluated_channel, result, size_ok, active_ok = _evaluate_channel(
                    channel["channel_id"], identity, decision_settings, channel, admin_examples,
                )
                cost = float(result.get("cost_usd") or 0)
                budget.add_llm(cost)
                _judgment_id, inserted = _save_judgment(
                    niche_id, judge_run_id, identity_version, None,
                    evaluated_channel, result, size_ok, active_ok,
                )
                if not inserted:
                    excluded.add(channel["channel_id"])
                    continue
                report["reevaluation"]["judged"] += 1
                report["sources"]["reevaluation"]["judged"] += 1
                # A candidate judged during the size-only pass must not be judged again
                # if keyword/snowball discovery finds it later in this same build.
                excluded.add(channel["channel_id"])
                verdict = str(result.get("final_verdict") or "UNSURE")
                if verdict == "IN":
                    _insert_auto_channel(niche_id, snapshot, channel, candidate, result, identity_version)
                    member_count += 1
                    current_large += int(is_large)
                    report["size_cap"]["large_added"] += int(is_large)
                    report["reevaluation"]["accepted"] += 1
                    report["sources"]["reevaluation"]["accepted"] += 1
                    newly_accepted_for_snowball.append(channel["channel_id"])
                    accepted = {"round": 0, "channel_id": channel["channel_id"], "name": channel["name"],
                                "subscribers": channel["subscribers"], "tier": size_tier(channel["subscribers"]),
                                "share": result.get("on_topic_share"), "score": _fit_score(result),
                                "source": "reevaluation"}
                    report["accepted"].append(accepted)
                    _persist_candidate(niche_id, growth_run_id, candidate, status="accepted", channel=channel, result=result)
                elif verdict == "UNSURE":
                    report["sources"]["reevaluation"]["unsure"] += 1
                    report["unsure"].append({"round": 0, "channel_id": channel["channel_id"],
                                             "name": channel["name"], "subscribers": channel["subscribers"],
                                             "share": result.get("on_topic_share"), "score": _fit_score(result),
                                             "source": "reevaluation", "reason": result.get("decision_reason")})
                    _persist_candidate(niche_id, growth_run_id, candidate, status="unsure", channel=channel, result=result)
                else:
                    report["sources"]["reevaluation"]["out"] += 1
                    _persist_candidate(niche_id, growth_run_id, candidate, status="out", channel=channel, result=result)
            report["ending_members"] = member_count
            report["flow"]["prefilter"]["in"] += len(size_rechecks)
            report["flow"]["prefilter"]["out"] += report["reevaluation"]["prefiltered"]
            report["flow"]["prefilter"]["youtube_units"] += budget.youtube_units - recheck_units_before
            report["flow"]["prefilter"]["duration_seconds"] += time.monotonic() - recheck_started
            report["flow"]["judges"]["in"] += report["reevaluation"]["judged"]
            report["flow"]["judges"]["out"] += report["reevaluation"]["judged"]
            report["flow"]["judges"]["llm_cost_usd"] += budget.llm_cost - recheck_llm_before
            report["flow"]["added"]["in"] += report["reevaluation"]["accepted"]
            report["flow"]["added"]["out"] += report["reevaluation"]["accepted"]
        for round_number in range(1, MAX_KEYWORD_ROUNDS + 1):
            if stop_reason in {"target_reached", "youtube_budget", "llm_budget", "niche_daily_youtube_budget"}:
                break
            if member_count >= settings["target_size"]:
                stop_reason = "target_reached"
                break
            daily_remaining = max(0, niche_daily_youtube_cap() - niche_daily_youtube_used())
            available = min(budget.youtube_remaining, daily_remaining)
            planned_queries = {1: 6, 2: 4, 3: 3}[round_number]
            query_count = min(planned_queries, max(0, (available - 450) // SEARCH_UNIT_COST))
            if query_count < 3:
                stop_reason = "niche_daily_youtube_budget" if daily_remaining < 300 else "youtube_budget"
                break
            llm_before = budget.llm_cost
            generation_started = time.monotonic()
            queries = _generate_queries(
                identity, budget, round_number=round_number, used_queries=used_queries,
                dense_topics=dense_topics, best_queries=best_queries,
                rejected_patterns=rejected_patterns, count=query_count,
            )
            generation_cost = budget.llm_cost - llm_before
            report["flow"]["keywords"]["out"] += len(queries)
            report["flow"]["keywords"]["llm_cost_usd"] += generation_cost
            report["flow"]["keywords"]["duration_seconds"] += time.monotonic() - generation_started
            for query in queries:
                _metric(performance, round_number, "keywords", query)["llm_cost_usd"] += generation_cost / max(1, len(queries))
            used_queries.extend(queries)
            candidates: dict[str, dict[str, Any]] = {}
            round_start_members = member_count
            if progress:
                progress(stage="candidates", current=round_number, total=MAX_KEYWORD_ROUNDS,
                         message=f"Candidates round {round_number} (searching {len(queries)} keywords)")
            search_started = time.monotonic()
            search_units_before = budget.youtube_units
            _search_keywords(
                client, queries, candidates, report,
                round_number=round_number, performance=performance,
            )

            scan_ids = newly_accepted_for_snowball[:20]
            newly_accepted_for_snowball = []
            featured = _featured_channels(
                client, scan_ids, candidates, report,
                round_number=round_number, performance=performance,
            )
            report["snowball"]["featured_members_checked"] += featured["members_checked"]
            report["snowball"]["featured_members_hit"] += featured["members_with_featured"]
            report["snowball"]["featured_channels"] += featured["channels_found"]

            member_units_before = budget.youtube_units
            member_metadata = _channel_metadata(client, scan_ids[:20]) if scan_ids else {}
            enriched_members: list[dict[str, Any]] = []
            for member_id in scan_ids[:20]:
                item = member_metadata.get(member_id)
                if not item:
                    continue
                try:
                    enriched_members.append(_enrich_channel(client, item))
                except requests.RequestException:
                    continue
            _metric(performance, round_number, "snowball", "member_evidence")["youtube_units"] += (
                budget.youtube_units - member_units_before
            )
            fallback = _description_collaborators(
                client, enriched_members, candidates,
                round_number=round_number, performance=performance,
            )
            report["snowball"]["fallback_channels"] += fallback["direct_links"] + fallback["handles_resolved"]
            guest_input = [
                {"channel": item["name"], "titles": [video["title"] for video in item["uploads"][:15]],
                 "descriptions": [video["description"] for video in item["uploads"][:5]]}
                for item in enriched_members
            ]
            guest_llm_before = budget.llm_cost
            guest_names = _extract_guest_names(guest_input, identity, budget)
            _metric(performance, round_number, "guests", "guest_extraction")["llm_cost_usd"] += (
                budget.llm_cost - guest_llm_before
            )
            _search_guests(
                client, guest_names, candidates, report,
                round_number=round_number, performance=performance, max_names=1,
            )
            report["flow"]["search"]["in"] += len(queries)
            report["flow"]["search"]["out"] += len(candidates)
            report["flow"]["search"]["youtube_units"] += budget.youtube_units - search_units_before
            report["flow"]["search"]["duration_seconds"] += time.monotonic() - search_started

            candidates = {channel_id: item for channel_id, item in candidates.items() if channel_id not in excluded}
            affordable = max(0, (budget.youtube_remaining - 10) // 2)
            candidates = dict(list(candidates.items())[:min(MAX_CANDIDATES_PER_ROUND, affordable)])
            for item in candidates.values():
                for source in item.get("sources") or []:
                    report["sources"][source]["found"] += 1
                _persist_candidate(niche_id, growth_run_id, item, status="found")

            prefilter_started = time.monotonic()
            prefilter_units_before = budget.youtube_units
            metadata = _channel_metadata(client, list(candidates)) if candidates else {}
            survivors: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for index, (channel_id, candidate) in enumerate(candidates.items(), start=1):
                if channel_id not in metadata:
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefilter_rejected", reason="channel_unavailable")
                    report["prefilter_rejected"]["channel_unavailable"] = report["prefilter_rejected"].get("channel_unavailable", 0) + 1
                    continue
                units_before = budget.youtube_units
                try:
                    channel = _enrich_channel(client, metadata[channel_id])
                except requests.RequestException:
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefilter_rejected", reason="youtube_unavailable")
                    report["prefilter_rejected"]["youtube_unavailable"] = report["prefilter_rejected"].get("youtube_unavailable", 0) + 1
                    continue
                _credit_candidate(performance, candidate, "youtube_units", budget.youtube_units - units_before)
                reason = _prefilter_reason(channel, settings, identity)
                if reason:
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefilter_rejected", channel=channel, reason=reason)
                    report["prefilter_rejected"][reason] = report["prefilter_rejected"].get(reason, 0) + 1
                else:
                    survivors.append((candidate, channel))
                    source = _primary_source(candidate)
                    report["sources"][source]["prefiltered"] += 1
                    _credit_candidate(performance, candidate, "prefiltered")
                    _persist_candidate(niche_id, growth_run_id, candidate, status="prefiltered", channel=channel)
                if progress and (index % 10 == 0 or index == len(candidates)):
                    progress(stage="candidates", current=index, total=len(candidates),
                             message=f"Round {round_number}: {len(candidates)} found / {len(survivors)} prefiltered")
            report["flow"]["prefilter"]["in"] += len(candidates)
            report["flow"]["prefilter"]["out"] += len(survivors)
            report["flow"]["prefilter"]["youtube_units"] += budget.youtube_units - prefilter_units_before
            report["flow"]["prefilter"]["duration_seconds"] += time.monotonic() - prefilter_started

            judged = 0
            round_accepted = 0
            round_unsure = 0
            judge_started = time.monotonic()
            judge_cost_before = budget.llm_cost
            survivors.sort(key=lambda pair: int(pair[1].get("subscribers") or 0))
            start_index = 0
            first_large = next((index for index, pair in enumerate(survivors)
                                if int(pair[1].get("subscribers") or 0) >= 100000), len(survivors))
            while start_index < len(survivors):
                if member_count >= settings["target_size"]:
                    stop_reason = "target_reached"
                    break
                if start_index >= first_large:
                    if current_large >= report["size_cap"]["limit"]:
                        for candidate, channel in survivors[start_index:]:
                            report["size_cap"]["skipped"] += 1
                            _persist_candidate(niche_id, growth_run_id, candidate, status="skipped_size_cap",
                                               channel=channel, reason="large_channel_balance_cap")
                        break
                    batch = survivors[start_index:start_index + 1]
                else:
                    batch = survivors[start_index:min(first_large, start_index + JUDGE_CONCURRENCY)]
                start_index += len(batch)
                if not budget.can_judge(len(batch)):
                    stop_reason = "llm_budget"
                    break
                if progress:
                    progress(stage="judging", current=judged, total=len(survivors),
                             message=f"Round {round_number}: judging {judged}/{len(survivors)}")
                with ThreadPoolExecutor(max_workers=JUDGE_CONCURRENCY, thread_name_prefix="niche-candidate") as executor:
                    futures = {executor.submit(_evaluate_channel, channel["channel_id"], identity,
                                               decision_settings, channel, admin_examples): (candidate, channel)
                               for candidate, channel in batch}
                    for future in as_completed(futures):
                        candidate, channel = futures[future]
                        evaluated_channel, result, size_ok, active_ok = future.result()
                        cost = float(result.get("cost_usd") or 0)
                        budget.add_llm(cost)
                        _credit_candidate(performance, candidate, "llm_cost_usd", cost)
                        judgment_id, inserted = _save_judgment(
                            niche_id, judge_run_id, identity_version, None,
                            evaluated_channel, result, size_ok, active_ok,
                        )
                        if not inserted:
                            excluded.add(channel["channel_id"])
                            continue
                        source = _primary_source(candidate)
                        report["sources"][source]["judged"] += 1
                        _credit_candidate(performance, candidate, "judged")
                        judged += 1
                        verdict = str(result.get("final_verdict") or "UNSURE")
                        if verdict == "IN":
                            _insert_auto_channel(niche_id, snapshot, channel, candidate, result, identity_version)
                            member_count += 1
                            is_large = int(channel.get("subscribers") or 0) >= 100000
                            current_large += int(is_large)
                            report["size_cap"]["large_added"] += int(is_large)
                            round_accepted += 1
                            excluded.add(channel["channel_id"])
                            newly_accepted_for_snowball.append(channel["channel_id"])
                            report["sources"][source]["accepted"] += 1
                            _credit_candidate(performance, candidate, "accepted")
                            accepted = {"round": round_number, "channel_id": channel["channel_id"],
                                        "name": channel["name"], "subscribers": channel["subscribers"],
                                        "tier": size_tier(channel["subscribers"]),
                                        "share": result.get("on_topic_share"), "score": _fit_score(result),
                                        "source": source}
                            report["accepted"].append(accepted)
                            _persist_candidate(niche_id, growth_run_id, candidate, status="accepted", channel=channel,
                                               result=result, judgment_id=judgment_id)
                        elif verdict == "UNSURE":
                            round_unsure += 1
                            report["sources"][source]["unsure"] += 1
                            _credit_candidate(performance, candidate, "unsure")
                            unsure = {"round": round_number, "channel_id": channel["channel_id"],
                                      "name": channel["name"], "subscribers": channel["subscribers"],
                                      "share": result.get("on_topic_share"), "score": _fit_score(result),
                                      "source": source, "reason": result.get("decision_reason")}
                            report["unsure"].append(unsure)
                            _persist_candidate(niche_id, growth_run_id, candidate, status="unsure", channel=channel,
                                               result=result, judgment_id=judgment_id)
                        else:
                            report["sources"][source]["out"] += 1
                            _credit_candidate(performance, candidate, "out")
                            _persist_candidate(niche_id, growth_run_id, candidate, status="out", channel=channel,
                                               result=result, judgment_id=judgment_id)
                write = get_db()
                try:
                    write.execute("UPDATE niche_judge_runs SET current_count=?,total_count=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                  [sum(item["judged"] for item in report["sources"].values()),
                                   sum(item["judged"] for item in report["sources"].values()) + len(survivors) - judged,
                                   judge_run_id])
                    write.commit()
                finally:
                    write.close()

            report["rounds"].append({
                "round": round_number, "queries": len(queries), "found": len(candidates),
                "prefiltered": len(survivors), "judged": judged,
                "accepted": round_accepted, "unsure": round_unsure,
                "members_before": round_start_members, "members_after": member_count,
            })
            report["flow"]["judges"]["in"] += judged
            report["flow"]["judges"]["out"] += judged
            report["flow"]["judges"]["llm_cost_usd"] += budget.llm_cost - judge_cost_before
            report["flow"]["judges"]["duration_seconds"] += time.monotonic() - judge_started
            report["flow"]["added"]["in"] += round_accepted
            report["flow"]["added"]["out"] += round_accepted
            report["ending_members"] = member_count
            current_keyword_rows = [row for row in performance.values() if row["source"] == "keywords"]
            scored = [{"query": row["keyword"], "found": row["found"], "accepted": row["accepted"],
                       "yield": row["accepted"] / max(1, row["found"])} for row in current_keyword_rows]
            best_queries = sorted(best_queries + scored, key=lambda item: (item["yield"], item["accepted"]), reverse=True)[:10]
            rejected_patterns.extend(item["query"] for item in scored if item["found"] and item["yield"] < .10)
            if stop_reason in {"target_reached", "youtube_budget", "llm_budget", "niche_daily_youtube_budget"}:
                break
        if member_count < settings["target_size"] and stop_reason == "sources_exhausted":
            stop_reason = "sources_exhausted"
    except BuildBudgetExhausted as exc:
        stop_reason = str(exc)
    except Exception as exc:
        try:
            _persist_performance(growth_run_id, niche_id, performance)
        except Exception:
            pass
        _fail_runs(growth_run_id, judge_run_id, exc, budget, time.monotonic() - started, report)
        raise
    finally:
        client.close()

    duration = time.monotonic() - started
    performance_rows = _performance_with_totals(performance)
    for row in performance_rows:
        row["yield"] = float(row["accepted"]) / max(1, int(row["found"]))
    report.update({
        "performance": performance_rows,
        "youtube_units": budget.youtube_units,
        "llm_cost_usd": budget.llm_cost,
        "duration_seconds": duration,
        "stop_reason": stop_reason,
        "daily_youtube_cap": niche_daily_youtube_cap(),
        "daily_youtube_remaining": max(0, niche_daily_youtube_cap() - niche_daily_youtube_used()),
        "ending_members": member_count,
    })
    _persist_performance(growth_run_id, niche_id, performance)
    report["run_status"] = "completed"
    _finish_runs(growth_run_id, judge_run_id, report, budget, duration, stop_reason)
    return report
