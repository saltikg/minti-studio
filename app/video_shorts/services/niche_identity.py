from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

import requests

from app.video_shorts import youtube_api
from app.video_shorts.config import _openai_client
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.youtube_quota import (
    record_youtube_data_api_call,
    research_youtube_api_key,
    require_youtube_quota_available,
)


MODEL = "gpt-4.1-mini"
FEATURE = "niche_identity_builder"


class NicheIdentityError(RuntimeError):
    pass


def _duration_seconds(value: Any) -> int:
    import re

    match = re.match(
        r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$",
        str(value or ""),
    )
    if not match:
        return 0
    parts = {key: int(item or 0) for key, item in match.groupdict().items()}
    return parts["days"] * 86400 + parts["hours"] * 3600 + parts["minutes"] * 60 + parts["seconds"]


def _youtube_get(session: requests.Session, method: str, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    require_youtube_quota_available(feature=FEATURE, method=method)
    response = session.get(
        f"{youtube_api.YOUTUBE_API_BASE}/{endpoint}",
        params={**params, "key": research_youtube_api_key()},
        timeout=30,
    )
    record_youtube_data_api_call(feature=FEATURE, method=method)
    response.raise_for_status()
    return response.json() or {}


def _long_form_items(session: requests.Session, channel_id: str) -> tuple[dict[str, Any], list[dict[str, str]]]:
    channel_payload = _youtube_get(
        session, "channels.list", "channels",
        {"part": "snippet,contentDetails,statistics", "id": channel_id, "maxResults": 1},
    )
    channel = (channel_payload.get("items") or [None])[0]
    if not channel:
        raise NicheIdentityError(f"YouTube channel not found: {channel_id}")
    uploads = (((channel.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads") or "")
    candidates: list[dict[str, Any]] = []
    page_token = ""
    for _ in range(10):
        params = {"part": "snippet,contentDetails", "playlistId": uploads, "maxResults": 50}
        if page_token:
            params["pageToken"] = page_token
        payload = _youtube_get(session, "playlistItems.list", "playlistItems", params)
        candidates.extend(payload.get("items") or [])
        page_token = str(payload.get("nextPageToken") or "")
        if not page_token:
            break
    by_id: dict[str, dict[str, Any]] = {}
    ids = [
        str((item.get("contentDetails") or {}).get("videoId") or "")
        for item in candidates
    ]
    ids = [item for item in ids if item]
    for start in range(0, len(ids), 50):
        payload = _youtube_get(
            session, "videos.list", "videos",
            {"part": "snippet,contentDetails", "id": ",".join(ids[start:start + 50]), "maxResults": 50},
        )
        by_id.update({str(item.get("id") or ""): item for item in payload.get("items") or []})
    output = []
    for video_id in ids:
        item = by_id.get(video_id) or {}
        if _duration_seconds((item.get("contentDetails") or {}).get("duration")) <= 180:
            continue
        snippet = item.get("snippet") or {}
        output.append({
            "title": " ".join(str(snippet.get("title") or "").split())[:300],
            "description": " ".join(str(snippet.get("description") or "").split())[:700],
            "published_at": str(snippet.get("publishedAt") or ""),
        })
        if len(output) >= 50:
            break
    snippet = channel.get("snippet") or {}
    statistics = channel.get("statistics") or {}
    return ({
        "channel_id": channel_id,
        "title": str(snippet.get("title") or channel_id),
        "description": " ".join(str(snippet.get("description") or "").split())[:3000],
        "subscribers": int(statistics.get("subscriberCount") or 0),
    }, output)


def _json_value(value: Any, fallback: Any) -> Any:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return fallback
    return value


def latest_niche_identity(conn: Any, niche_id: Any) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT version,created_at,payload_json,source_hash,source_channel_ids,
                  source_title_counts,model,input_tokens,output_tokens,cost_usd,source
           FROM niche_identity WHERE niche_id=? ORDER BY version DESC LIMIT 1""",
        [niche_id],
    ).fetchone()
    if not row:
        return None
    return {
        "version": int(row[0]), "created_at": row[1],
        "payload": _json_value(row[2], {}), "source_hash": str(row[3] or ""),
        "source_channel_ids": _json_value(row[4], []),
        "source_title_counts": _json_value(row[5], {}), "model": str(row[6] or ""),
        "input_tokens": int(row[7] or 0), "output_tokens": int(row[8] or 0),
        "cost_usd": float(row[9] or 0), "source": str(row[10] or ""),
    }


def list_niche_identity_versions(conn: Any, niche_id: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT version,created_at,payload_json,model,cost_usd,source
           FROM niche_identity WHERE niche_id=? ORDER BY version DESC""",
        [niche_id],
    ).fetchall()
    return [
        {
            "version": int(row[0]), "created_at": row[1],
            "payload": _json_value(row[2], {}), "model": str(row[3] or ""),
            "cost_usd": float(row[4] or 0), "source": str(row[5] or ""),
        }
        for row in rows
    ]


def _identity_source(conn: Any, niche_id: Any) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    niche = conn.execute(
        """SELECT name,anchor_channel_id,growth_language,growth_subscriber_min,
                  growth_subscriber_max,identity_regenerate_requested
           FROM niches WHERE id=? AND COALESCE(growth_enabled,FALSE)=TRUE""",
        [niche_id],
    ).fetchone()
    if not niche:
        raise NicheIdentityError("Growth is not enabled for this niche.")
    anchor_id = str(niche[1] or "").strip()
    if not anchor_id:
        raise NicheIdentityError("Set an anchor channel before building the niche identity.")
    snapshot = conn.execute("SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?", [niche_id]).fetchone()
    snapshot_date = snapshot[0] if snapshot else None
    rows = conn.execute(
        """SELECT youtube_channel_id,title,COALESCE(subscriber_count,0),origin
           FROM niche_channels WHERE niche_id=? AND snapshot_date=?
             AND COALESCE(admin_exclude,FALSE)=FALSE
             AND (youtube_channel_id=? OR COALESCE(origin,'seed')='seed')
           ORDER BY CASE WHEN youtube_channel_id=? THEN 0 ELSE 1 END,lower(title)""",
        [niche_id, snapshot_date, anchor_id, anchor_id],
    ).fetchall()
    channels = [
        {"channel_id": str(row[0]), "title": str(row[1] or row[0]),
         "subscribers": int(row[2] or 0), "origin": str(row[3] or "seed")}
        for row in rows
    ]
    ids = list(dict.fromkeys([anchor_id, *[row["channel_id"] for row in channels]]))
    source_hash = hashlib.sha256(json.dumps(ids, sort_keys=True).encode()).hexdigest()
    return ({
        "name": str(niche[0] or ""), "anchor_channel_id": anchor_id,
        "language": str(niche[2] or ""), "subscriber_min": niche[3],
        "subscriber_max": niche[4], "force": bool(niche[5]),
    }, channels, source_hash)


def ensure_niche_identity(niche_id: Any) -> dict[str, Any]:
    conn = get_db_readonly()
    try:
        niche, source_channels, source_hash = _identity_source(conn, niche_id)
        latest = latest_niche_identity(conn, niche_id)
    finally:
        conn.close()
    if latest and latest["source_hash"] == source_hash and not niche["force"]:
        return {**latest, "cached": True}
    session = requests.Session()
    collected = []
    try:
        for item in source_channels:
            channel, videos = _long_form_items(session, item["channel_id"])
            collected.append({**channel, "origin": item["origin"], "videos": videos})
    finally:
        session.close()
    if not collected:
        raise NicheIdentityError("No anchor or seed channel data was available.")
    if _openai_client is None:
        raise NicheIdentityError("OpenAI is not configured.")
    prompt = {
        "niche_name": niche["name"], "anchor_channel_id": niche["anchor_channel_id"],
        "requested_language": niche["language"],
        "anchor_channel": next(
            (row for row in collected if row["channel_id"] == niche["anchor_channel_id"]),
            collected[0],
        ),
        "seed_channels": [
            row for row in collected if row["channel_id"] != niche["anchor_channel_id"]
        ],
    }
    response = _openai_client.chat.completions.create(
        model=MODEL, temperature=0, max_tokens=1800,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": (
                "Build a precise YouTube creator niche identity from one anchor and its seed channels. "
                "Derive the niche audience primarily from the ANCHOR channel's audience; use seeds to refine "
                "that definition, not to replace or broaden it into a different audience. The identity must let "
                "reviewers answer this generic question: Does a candidate channel regularly speak to the "
                "anchor's audience about the niche's core topics? Content aimed mainly at a different age, life "
                "stage, or need is outside the niche even when some topics overlap. "
                "Use the supplied recent long-form (>180 seconds) titles and descriptions. Return JSON only with: "
                "summary (one readable paragraph), topics (array of {name,weight}, weights total 1), core_terms "
                "(concise viewer search terms; every future search keyword must contain at least one), exclusions "
                "(array), audience (one concise description of who watches: age or generation when supported, "
                "gender or identity when supported, life stage, and the needs that bring them to this content), "
                "language, format {individual,on_camera,long_form}, person_types (array), subscriber_range "
                "{min,max,rationale} based on seeds but widened sensibly, activity_rule {long_form_days:60,description}, "
                "and role_rule {peer,inspiration}. Be specific to the shared main focus, not incidental topics."
            )},
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ],
    )
    try:
        payload = json.loads(response.choices[0].message.content or "{}")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise NicheIdentityError("Identity model returned invalid JSON.") from exc
    core_terms = [" ".join(str(item or "").split()) for item in payload.get("core_terms") or []]
    exclusions = [" ".join(str(item or "").split()) for item in payload.get("exclusions") or []]
    if not core_terms or not isinstance(payload.get("topics"), list):
        raise NicheIdentityError("Identity model omitted required topics or core terms.")
    payload["core_terms"] = list(dict.fromkeys(item for item in core_terms if item))[:40]
    payload["exclusions"] = list(dict.fromkeys(item for item in exclusions if item))[:40]
    payload["audience"] = " ".join(str(payload.get("audience") or "").split())[:1200]
    if not payload["audience"]:
        raise NicheIdentityError("Identity model omitted the niche audience.")
    usage = response.usage
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or getattr(usage, "output_tokens", 0) or 0)
    cost = (input_tokens * 0.40 + output_tokens * 1.60) / 1_000_000
    title_counts = {row["channel_id"]: len(row["videos"]) for row in collected}
    conn = get_db()
    try:
        version = int((conn.execute(
            "SELECT COALESCE(MAX(version),0)+1 FROM niche_identity WHERE niche_id=?", [niche_id]
        ).fetchone() or [1])[0])
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""INSERT INTO niche_identity
                (niche_id,version,payload_json,source_hash,source_channel_ids,source_title_counts,
                 model,input_tokens,output_tokens,cost_usd,source)
                VALUES (?,?,{json_sql},?,{json_sql},{json_sql},?,?,?,?,?)""",
            [niche_id, version, json.dumps(payload), source_hash,
             json.dumps([row["channel_id"] for row in collected]), json.dumps(title_counts),
             MODEL, input_tokens, output_tokens, cost, "build"],
        )
        conn.execute(
            "UPDATE niches SET identity_regenerate_requested=FALSE WHERE id=?", [niche_id]
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "version": version, "payload": payload, "source_hash": source_hash,
        "source_channel_ids": [row["channel_id"] for row in collected],
        "source_title_counts": title_counts, "model": MODEL,
        "input_tokens": input_tokens, "output_tokens": output_tokens,
        "cost_usd": cost, "source": "build", "cached": False,
    }


def edit_niche_identity(
    niche_id: Any, *, core_terms: list[str] | None = None, exclusions: list[str] | None = None, user_id: str,
    person_types: list[str] | None = None, audience: str | None = None, summary: str | None = None,
) -> dict[str, Any]:
    conn = get_db()
    try:
        latest = latest_niche_identity(conn, niche_id)
        if not latest:
            raise NicheIdentityError("Build the niche identity before editing it.")
        payload = dict(latest["payload"])
        if core_terms is not None:
            payload["core_terms"] = list(dict.fromkeys(item for item in core_terms if item))[:40]
        if exclusions is not None:
            payload["exclusions"] = list(dict.fromkeys(item for item in exclusions if item))[:40]
        if person_types is not None:
            payload["person_types"] = list(dict.fromkeys(item for item in person_types if item))[:40]
        if audience is not None:
            payload["audience"] = " ".join(str(audience or "").split())[:1200]
            if not payload["audience"]:
                raise NicheIdentityError("Keep a niche audience description.")
        if summary is not None:
            payload["summary"] = " ".join(str(summary or "").split())[:3000]
            if not payload["summary"]:
                raise NicheIdentityError("Keep a niche summary.")
        if not payload["core_terms"]:
            raise NicheIdentityError("Keep at least one core term.")
        version = latest["version"] + 1
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""INSERT INTO niche_identity
                (niche_id,version,payload_json,source_hash,source_channel_ids,source_title_counts,
                 model,input_tokens,output_tokens,cost_usd,source,edited_by_user_id)
                VALUES (?,?,{json_sql},?,{json_sql},{json_sql},?,?,?,?,?,?)""",
            [niche_id, version, json.dumps(payload), latest["source_hash"],
             json.dumps(latest["source_channel_ids"]), json.dumps(latest["source_title_counts"]),
             latest["model"], 0, 0, 0.0, "admin_edit", user_id or None],
        )
        conn.commit()
        return {**latest, "version": version, "payload": payload, "source": "admin_edit"}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def label_counts(conn: Any, niche_id: Any) -> dict[str, int]:
    counts = {"IN": 0, "OUT": 0}
    for label, count in conn.execute(
        "SELECT label,COUNT(*) FROM niche_labels WHERE niche_id=? GROUP BY label", [niche_id]
    ).fetchall():
        counts[str(label)] = int(count or 0)
    return counts


def list_niche_labels(conn: Any, niche_id: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT l.youtube_channel_id,l.label,l.source,COALESCE(l.note,''),l.updated_at,
                  COALESCE((SELECT nc.title FROM niche_channels nc
                            WHERE nc.niche_id=l.niche_id
                              AND nc.youtube_channel_id=l.youtube_channel_id
                            ORDER BY nc.snapshot_date DESC LIMIT 1),
                           (SELECT al.creator_name FROM autopilot_leads al
                            WHERE al.youtube_channel_id=l.youtube_channel_id
                              AND COALESCE(al.creator_name,'')<>'' LIMIT 1),
                           l.youtube_channel_id)
           FROM niche_labels l WHERE l.niche_id=?
           ORDER BY lower(COALESCE((SELECT nc.title FROM niche_channels nc
                                    WHERE nc.niche_id=l.niche_id
                                      AND nc.youtube_channel_id=l.youtube_channel_id
                                    ORDER BY nc.snapshot_date DESC LIMIT 1),
                                   (SELECT al.creator_name FROM autopilot_leads al
                                    WHERE al.youtube_channel_id=l.youtube_channel_id
                                      AND COALESCE(al.creator_name,'')<>'' LIMIT 1),
                                   l.youtube_channel_id))""",
        [niche_id],
    ).fetchall()
    return [
        {
            "youtube_channel_id": str(row[0]), "label": str(row[1]),
            "source": str(row[2] or ""), "note": str(row[3] or ""),
            "updated_at": row[4], "channel_name": str(row[5] or row[0]),
        }
        for row in rows
    ]


def import_niche_labels(
    niche_id: Any, *, lines: list[str], source: str, user_id: str = "",
) -> dict[str, Any]:
    from app.video_shorts.services.brand_owned_niches import _parse_channel_input, resolve_channel

    parsed: list[tuple[str, str, str]] = []
    unmatched: list[str] = []
    for raw in lines:
        parts = [part.strip() for part in str(raw or "").split(",", 2)]
        if len(parts) < 2 or parts[1].upper() not in {"IN", "OUT"}:
            unmatched.append(raw)
            continue
        channel_id, handle = _parse_channel_input(parts[0])
        try:
            if not channel_id:
                channel_id = str(resolve_channel(f"@{handle}")["channel_id"])
        except Exception:
            unmatched.append(raw)
            continue
        if not channel_id:
            unmatched.append(raw)
            continue
        parsed.append((channel_id, parts[1].upper(), parts[2][:1000] if len(parts) > 2 else ""))
    if not parsed and unmatched:
        raise NicheIdentityError("No valid label rows were found.")
    conn = get_db()
    try:
        existing_ids = {
            str(row[0]) for row in conn.execute(
                "SELECT youtube_channel_id FROM niche_labels WHERE niche_id=?",
                [niche_id],
            ).fetchall()
        }
        for channel_id, label, note in parsed:
            conn.execute(
                """INSERT INTO niche_labels
                    (niche_id,youtube_channel_id,label,source,note,created_at,updated_at)
                   VALUES (?,?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
                   ON CONFLICT(niche_id,youtube_channel_id) DO UPDATE SET
                     label=EXCLUDED.label,source=EXCLUDED.source,note=EXCLUDED.note,
                     updated_at=CURRENT_TIMESTAMP""",
                [niche_id, channel_id, label, source[:120], note or None],
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "saved": len(parsed), "unmatched": unmatched,
        "imported": sum(channel_id not in existing_ids for channel_id, _, _ in parsed),
        "updated": sum(channel_id in existing_ids for channel_id, _, _ in parsed),
        "in": sum(label == "IN" for _, label, _ in parsed),
        "out": sum(label == "OUT" for _, label, _ in parsed),
    }
