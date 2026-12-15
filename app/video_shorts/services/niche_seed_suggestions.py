from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from app.video_shorts.services.db import get_db_readonly
from app.video_shorts.services.niche_candidate_discovery import (
    BuildBudget,
    SEARCH_UNIT_COST,
    YoutubeBuildClient,
    _channel_metadata,
    _enrich_channel,
    _load_outreach_db_candidates,
    _normal,
    _outreach_brand_or_clinic,
    _prefilter_reason,
)
from app.video_shorts.services.niche_judges import TOPIC_MODEL, _judge


MAX_SHORTLIST = 40
MAX_RESULTS = 10
MAX_YOUTUBE_UNITS = 500
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'-]{3,}", re.I)
_COMPANY_RE = re.compile(
    r"\b(company|corporation|corp|inc|llc|clinic|hospital|center|centre|institute|"
    r"foundation|association|society|network|official brand|health system)\b",
    re.I,
)
_STOP_WORDS = {
    "about", "after", "again", "against", "being", "channel", "could", "every",
    "first", "from", "have", "into", "more", "other", "their", "there", "these",
    "this", "those", "through", "video", "what", "when", "where", "which", "with",
    "would", "your", "youtube",
}


class SeedSuggestionError(RuntimeError):
    pass


def _json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _published(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _recent(value: Any, days: int) -> bool:
    parsed = _published(value)
    return bool(parsed and parsed >= datetime.now(timezone.utc) - timedelta(days=days))


def _topic_words(*values: Any) -> list[str]:
    counts: Counter[str] = Counter()
    for value in values:
        for word in _WORD_RE.findall(str(value or "").casefold()):
            if word not in _STOP_WORDS and not word.isdigit():
                counts[word] += 1
    return [word for word, _count in counts.most_common(12)]


def _anchor_terms(anchor: dict[str, Any]) -> list[str]:
    terms = []
    for value in (anchor.get("category"), anchor.get("matched_keyword")):
        clean = " ".join(str(value or "").split())
        if clean:
            terms.append(clean)
    terms.extend(_topic_words(
        anchor.get("title"), anchor.get("description"), " ".join(anchor.get("recent_titles") or []),
    ))
    return list(dict.fromkeys(term for term in terms if len(term) >= 4))[:12]


def _lexical_score(anchor: dict[str, Any], candidate: dict[str, Any]) -> float:
    anchor_words = set(_topic_words(
        anchor.get("title"), anchor.get("description"), anchor.get("category"),
        anchor.get("matched_keyword"), " ".join(anchor.get("recent_titles") or []),
    ))
    candidate_words = set(_topic_words(
        candidate.get("name"), candidate.get("description"),
        " ".join(item.get("title") or "" for item in candidate.get("uploads") or []),
    ))
    overlap = len(anchor_words & candidate_words) / max(1, len(anchor_words))
    return overlap


def _looks_like_company(channel: dict[str, Any]) -> bool:
    return _outreach_brand_or_clinic(channel) or bool(
        _COMPANY_RE.search(f"{channel.get('name') or ''} {channel.get('description') or ''}")
    )


def _anchor_evidence(conn: Any, niche_id: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    row = conn.execute(
        """SELECT n.slug,n.anchor_channel_id,n.growth_language,n.growth_subscriber_min,
                  nc.title,nc.channel_url,nc.subscriber_count,nc.language,
                  d.channel_title,d.channel_description,d.category,d.matched_keyword,d.raw_json,
                  al.creator_name
             FROM niches n
             LEFT JOIN niche_channels nc ON nc.niche_id=n.id
                  AND nc.youtube_channel_id=n.anchor_channel_id
                  AND nc.snapshot_date=(SELECT MAX(nc2.snapshot_date) FROM niche_channels nc2
                                         WHERE nc2.niche_id=n.id)
             LEFT JOIN discovery_leads d ON d.youtube_channel_id=n.anchor_channel_id
             LEFT JOIN autopilot_leads al ON al.youtube_channel_id=n.anchor_channel_id
            WHERE n.id=? LIMIT 1""",
        [niche_id],
    ).fetchone()
    if not row or not str(row[1] or "").strip():
        raise SeedSuggestionError("Set an anchor channel before suggesting seeds.")
    raw = _json(row[12])
    anchor = {
        "channel_id": str(row[1]),
        "title": str(row[8] or row[4] or row[13] or row[1]),
        "description": str(row[9] or ""),
        "category": str(row[10] or raw.get("category") or ""),
        "matched_keyword": str(row[11] or raw.get("matched_keyword") or ""),
        "recent_titles": [str(item) for item in raw.get("recent_video_titles") or [] if str(item).strip()][:10],
    }
    settings = {
        "slug": str(row[0]),
        "subscriber_min": max(1000, int(row[3] or 1000)),
        "language": str(row[2] or row[7] or ""),
    }
    return anchor, settings


def _refresh_channels(
    client: YoutubeBuildClient, candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    ids = [item["candidate"]["channel_id"] for item in candidates]
    if not ids:
        return []
    try:
        metadata = _channel_metadata(client, ids)
    except Exception:
        return []
    output = []
    for item in candidates:
        channel_id = item["candidate"]["channel_id"]
        if channel_id not in metadata:
            continue
        try:
            channel = _enrich_channel(client, metadata[channel_id])
        except Exception:
            continue
        if _looks_like_company(channel):
            continue
        output.append({**item, "channel": channel})
    return output


def _search_top_up(
    client: YoutubeBuildClient, terms: list[str], excluded: set[str],
) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for query in terms[:3]:
        if client.budget.youtube_remaining < SEARCH_UNIT_COST + 25:
            break
        payload = client.get(
            "search", "search.list",
            {"part": "snippet", "q": query, "type": "video", "maxResults": 25, "order": "relevance"},
            units=SEARCH_UNIT_COST,
        )
        for item in payload.get("items") or []:
            channel_id = str((item.get("snippet") or {}).get("channelId") or "")
            if channel_id and channel_id not in excluded:
                found.setdefault(channel_id, {
                    "candidate": {"channel_id": channel_id, "sources": ["youtube_top_up"]},
                    "channel": {}, "needs_refresh": True,
                })
    affordable = max(0, (client.budget.youtube_remaining - 1) // 2)
    return list(found.values())[:min(MAX_SHORTLIST, affordable)]


def _known_channel_ids(conn: Any, channel_ids: list[str]) -> set[str]:
    """Keep YouTube top-ups from bypassing stored customer/DNC exclusions."""
    ids = list(dict.fromkeys(str(item) for item in channel_ids if str(item).strip()))
    if not ids:
        return set()
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""SELECT youtube_channel_id FROM discovery_leads
             WHERE youtube_channel_id IN ({placeholders})
           UNION
           SELECT youtube_channel_id FROM autopilot_leads
             WHERE youtube_channel_id IN ({placeholders})
           UNION
           SELECT youtube_channel_id FROM niche_channels
             WHERE youtube_channel_id IN ({placeholders})""",
        [*ids, *ids, *ids],
    ).fetchall()
    return {str(row[0]) for row in rows if row and str(row[0] or "").strip()}


def _candidate_view(channel: dict[str, Any], *, source: str) -> dict[str, Any]:
    uploads = list(channel.get("uploads") or [])
    last_upload = max(
        (_published(item.get("published_at")) for item in uploads if _published(item.get("published_at"))),
        default=None,
    )
    shorts_90d = sum(
        int(int(item.get("duration_s") or 0) <= 180 and _recent(item.get("published_at"), 90))
        for item in uploads
    )
    titles = [str(item.get("title") or "").strip() for item in uploads if str(item.get("title") or "").strip()]
    return {
        "channel_id": str(channel.get("channel_id") or ""),
        "name": str(channel.get("name") or channel.get("channel_id") or ""),
        "subscribers": int(channel.get("subscribers") or 0),
        "last_upload_at": last_upload,
        "shorts_90d": shorts_90d,
        "recent_titles": titles[:5],
        "description": str(channel.get("description") or ""),
        "source": source,
    }


def _rank_with_llm(anchor: dict[str, Any], rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float]:
    if not rows:
        return [], 0.0
    payload, cost = _judge(
        TOPIC_MODEL,
        "Rank candidate YouTube creators by similarity to the anchor's audience and recurring topics. "
        "Reject companies/brands and incidental topic matches. Return JSON only as "
        '{"ranked":[{"channel_id":"...","score":0-100,"why":"one concise line"}]}. '
        "Return each supplied channel exactly once.",
        {
            "anchor": anchor,
            "candidates": [
                {"channel_id": row["channel_id"], "name": row["name"],
                 "description": row["description"][:700], "recent_titles": row["recent_titles"]}
                for row in rows[:MAX_SHORTLIST]
            ],
        },
        max_tokens=1800,
    )
    ranked = {}
    for item in payload.get("ranked") or []:
        channel_id = str(item.get("channel_id") or "")
        if channel_id:
            ranked[channel_id] = {
                "score": max(0, min(100, int(item.get("score") or 0))),
                "why": " ".join(str(item.get("why") or "").split())[:220],
            }
    for row in rows:
        result = ranked.get(row["channel_id"]) or {"score": 0, "why": "Related stored topics."}
        row.update(result)
    rows.sort(key=lambda item: (int(item["score"]), int(item["subscribers"])), reverse=True)
    return rows[:MAX_RESULTS], cost


def suggest_niche_seeds(niche_id: Any) -> dict[str, Any]:
    conn = get_db_readonly()
    try:
        anchor, settings = _anchor_evidence(conn, niche_id)
        terms = _anchor_terms(anchor)
        if not terms:
            raise SeedSuggestionError("The anchor has too little stored topic evidence to suggest seeds.")
        identity = {"core_terms": terms, "language": settings["language"]}
        candidates = _load_outreach_db_candidates(
            conn, niche_id, identity, limit=150,
            prefilter_settings={"subscriber_min": settings["subscriber_min"], "language": settings["language"]},
        )
        excluded = {anchor["channel_id"]}
        excluded.update(item["candidate"]["channel_id"] for item in candidates)
        candidates = [item for item in candidates if not _looks_like_company(item["channel"])]
        candidates.sort(key=lambda item: _lexical_score(anchor, item["channel"]), reverse=True)
        candidates = candidates[:MAX_SHORTLIST]
    finally:
        conn.close()

    budget = BuildBudget(youtube_limit=MAX_YOUTUBE_UNITS, llm_limit=1.0)
    client = YoutubeBuildClient(budget)
    try:
        refreshed = _refresh_channels(client, candidates)
        eligible = [
            item for item in refreshed
            if not _prefilter_reason(
                item["channel"],
                {"subscriber_min": settings["subscriber_min"], "language": settings["language"]},
                identity,
            )
        ]
        if len(eligible) < MAX_RESULTS:
            top_up = _search_top_up(client, terms, excluded)
            conn = get_db_readonly()
            try:
                known_ids = _known_channel_ids(
                    conn, [item["candidate"]["channel_id"] for item in top_up],
                )
            finally:
                conn.close()
            top_up = [
                item for item in top_up
                if item["candidate"]["channel_id"] not in known_ids
            ]
            top_up = _refresh_channels(client, top_up)
            for item in top_up:
                if not _prefilter_reason(
                    item["channel"],
                    {"subscriber_min": settings["subscriber_min"], "language": settings["language"]},
                    identity,
                ):
                    eligible.append(item)
        deduped = {}
        for item in eligible:
            channel_id = item["candidate"]["channel_id"]
            deduped.setdefault(channel_id, item)
        shortlisted = list(deduped.values())
        shortlisted.sort(key=lambda item: _lexical_score(anchor, item["channel"]), reverse=True)
        views = [
            _candidate_view(item["channel"], source=(item["candidate"].get("sources") or ["outreach_db"])[0])
            for item in shortlisted[:MAX_SHORTLIST]
        ]
        ranked, llm_cost = _rank_with_llm(anchor, views)
        return {
            "anchor": anchor, "candidates": ranked, "llm_cost_usd": llm_cost,
            "youtube_units": budget.youtube_units, "db_eligible": len(candidates),
            "top_up_used": any(row.get("source") == "youtube_top_up" for row in ranked),
        }
    finally:
        client.close()
