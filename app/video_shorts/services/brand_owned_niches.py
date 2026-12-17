from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests

from app.video_shorts import youtube_api
from app.video_shorts.services.db import get_db, get_db_readonly, table_columns
from app.video_shorts.services.render_jobs import (
    JOB_TYPE_NICHE_BUILD,
    enqueue_worker_job,
)
from app.video_shorts.services.youtube_quota import (
    record_youtube_data_api_call,
    research_youtube_api_key,
    require_youtube_quota_available,
)
from app.video_shorts.services.niche_policy import ensure_niche_policy


FEATURE = "brand_owned_niche_research_project"
MAX_CHANNELS = 50
NICHE_BUILD_ADVISORY_LOCK_ID = 746192443
PACIFIC = ZoneInfo("America/Los_Angeles")
_DURATION_RE = re.compile(r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$")


class BrandNicheError(ValueError):
    pass


def _pacific_today() -> date:
    return datetime.now(PACIFIC).date()


def _json_safe_build_result(value: Any) -> Any:
    """Keep worker results JSON serializable without discarding useful timestamps."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe_build_result(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_build_result(item) for item in value]
    return value


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(value or "").casefold()).strip("-")
    return (cleaned or "customer-niche")[:70]


def clean_niche_name(value: Any) -> str:
    """Normalize admin-entered names and discard accidental wrapping quotes."""
    cleaned = " ".join(str(value or "").split())
    cleaned = cleaned.strip(" \t\r\n\"'“”‘’")
    return " ".join(cleaned.split())[:120]


def list_customer_brands(conn: Any, query: str = "") -> list[dict[str, str]]:
    params: list[Any] = []
    where = ""
    if query.strip():
        where = "AND (lower(b.name) LIKE ? OR lower(COALESCE(u.email,'')) LIKE ? OR lower(COALESCE(u.name,'')) LIKE ?)"
        needle = f"%{query.strip().casefold()}%"
        params = [needle, needle, needle]
    result = conn.execute(
        f"""SELECT CAST(b.id AS VARCHAR),b.name,CAST(b.owner_user_id AS VARCHAR),
                   COALESCE(u.email,''),COALESCE(u.name,'')
            FROM shorts_brands b LEFT JOIN shorts_users u
              ON CAST(u.id AS VARCHAR)=CAST(b.owner_user_id AS VARCHAR)
            WHERE 1=1 {where} ORDER BY lower(b.name) LIMIT 2000""", params,
    )
    return [
        {"id": str(row[0]), "name": str(row[1] or "Brand"), "owner_user_id": str(row[2]),
         "email": str(row[3] or ""), "customer_name": str(row[4] or "")}
        for row in result.fetchall()
    ]


def create_brand_niche(*, brand_id: str, name: str) -> dict[str, Any]:
    clean_name = clean_niche_name(name)
    if not clean_name:
        raise BrandNicheError("Enter a niche name.")
    conn = get_db()
    try:
        if not {"owner_type", "owner_brand_id"}.issubset(table_columns(conn, "niches")):
            raise BrandNicheError("Brand niche migration has not been applied.")
        brand = conn.execute(
            "SELECT CAST(id AS VARCHAR),CAST(owner_user_id AS VARCHAR),name FROM shorts_brands WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR)",
            [brand_id],
        ).fetchone()
        if not brand:
            raise BrandNicheError("Brand not found.")
        existing = conn.execute(
            "SELECT id,slug FROM niches WHERE owner_type='brand' AND CAST(owner_brand_id AS VARCHAR)=CAST(? AS VARCHAR) LIMIT 1",
            [brand_id],
        ).fetchone()
        if existing:
            niche_id, niche_slug = existing
            conn.execute("UPDATE niches SET name=? WHERE id=?", [clean_name, niche_id])
        else:
            base = f"brand-{_slug(str(brand[2]))}-{_slug(clean_name)}"
            niche_slug = base
            suffix = 1
            while conn.execute("SELECT 1 FROM niches WHERE slug=?", [niche_slug]).fetchone():
                suffix += 1
                niche_slug = f"{base[:64]}-{suffix}"
            niche_id = conn.execute(
                """INSERT INTO niches
                   (slug,name,category,created_at,description,core_topics,adjacent_topics,
                    excluded_topics,definition_version,language,target_focus,focus_options,
                    status,search_queries,shorts_views_floor,owner_type,owner_brand_id)
                   VALUES (?,?,'customer',CURRENT_TIMESTAMP,'',CAST('[]' AS JSON),CAST('[]' AS JSON),
                           CAST('[]' AS JSON),1,'en','customer',CAST('[]' AS JSON),'draft',
                           CAST('[]' AS JSON),1000,'brand',?) RETURNING id""",
                [niche_slug, clean_name, brand_id],
            ).fetchone()[0]
        conn.execute("UPDATE shorts_brands SET niche_id=?,updated_at=CURRENT_TIMESTAMP WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR)", [niche_id, brand_id])
        conn.commit()
        created = {"id": niche_id, "slug": str(niche_slug), "brand_id": brand_id, "owner_user_id": str(brand[1])}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    ensure_niche_policy(niche_id, force=True)
    own_channel = ensure_brand_niche_own_channel(niche_id)
    created["build"] = (
        enqueue_niche_build(niche_id)
        if own_channel else {"kind": "awaiting_anchor", "job": None}
    )
    return created


def _parse_channel_input(value: Any) -> tuple[str, str]:
    raw = " ".join(str(value or "").split())
    if raw.startswith("UC") and "/" not in raw:
        return raw, ""
    if raw.startswith("@"):
        return "", raw[1:]
    if "://" not in raw and raw.startswith(("youtube.com/", "www.youtube.com/")):
        raw = "https://" + raw
    if "://" in raw:
        parsed = urlparse(raw)
        if parsed.netloc.casefold().removeprefix("www.") not in {"youtube.com", "m.youtube.com"}:
            raise BrandNicheError("Use a YouTube channel URL, @handle, or channel ID.")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] == "channel":
            return parts[1], ""
        if parts and parts[0].startswith("@"):
            return "", parts[0][1:]
    raise BrandNicheError("Use a YouTube channel URL, @handle, or channel ID.")


def _youtube_get(endpoint: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    require_youtube_quota_available(feature=FEATURE, method=method)
    response = requests.get(
        f"{youtube_api.YOUTUBE_API_BASE}/{endpoint}",
        params={**params, "key": research_youtube_api_key()}, timeout=30,
    )
    record_youtube_data_api_call(feature=FEATURE, method=method)
    response.raise_for_status()
    return response.json() or {}


def resolve_channel(value: Any) -> dict[str, Any]:
    channel_id, handle = _parse_channel_input(value)
    params: dict[str, Any] = {"part": "snippet,statistics,contentDetails", "maxResults": 1}
    params["id" if channel_id else "forHandle"] = channel_id or handle
    item = ((_youtube_get("channels", "channels.list", params).get("items") or [None])[0])
    if not item:
        raise BrandNicheError("We couldn't find that YouTube channel.")
    snippet, stats = item.get("snippet") or {}, item.get("statistics") or {}
    thumbnails = snippet.get("thumbnails") or {}
    avatar = (
        (thumbnails.get("high") or {}).get("url")
        or (thumbnails.get("medium") or {}).get("url")
        or (thumbnails.get("default") or {}).get("url")
        or ""
    )
    return {
        "channel_id": str(item.get("id") or ""), "title": str(snippet.get("title") or ""),
        "country": str(snippet.get("country") or ""),
        "subscribers": int(stats.get("subscriberCount") or 0),
        "avatar_url": str(avatar),
    }


def _upsert_channel(
    conn: Any,
    *,
    niche_id: Any,
    snapshot: str,
    channel: dict[str, Any],
    added_by: str,
    user_id: str = "",
) -> None:
    source = {
        "customer": "customer_direct",
        "system": "connected_channel",
    }.get(added_by, "admin_seed")
    origin = "customer_channel" if added_by == "system" else "seed"
    from app.video_shorts.services.niche_candidate_discovery import size_tier
    tier = size_tier(channel.get("subscribers"))
    conn.execute(
        """INSERT INTO niche_channels
           (niche_id,youtube_channel_id,snapshot_date,title,channel_url,credential,in_niche,
            presenter,language,subscriber_count,longform_90d,shorts_90d,avg_views_long_90d,
            avg_views_short_90d,source,replied,admin_note,updated_at,primary_niche,
            on_topic_share,on_topic_count,entity,reclass_reason,views_90d,admin_exclude,
            admin_include,exclude_reason,country,audience_language,primary_focus,
            classification_status,classification_title_count,channel_type,added_by,
            added_by_user_id,added_at,origin,role,size_tier)
           VALUES (?,?,?,?,?,'none','yes','real_person','',?,0,0,0,0,?,FALSE,'',CURRENT_TIMESTAMP,
                   'customer',1,0,'individual','Brand-owned niche: classification skipped',0,FALSE,
                   TRUE,'',?,'','customer','classified',0,NULL,?,?,CURRENT_TIMESTAMP,?,NULL,?)
           ON CONFLICT(niche_id,youtube_channel_id,snapshot_date) DO UPDATE SET
             title=EXCLUDED.title,subscriber_count=EXCLUDED.subscriber_count,admin_exclude=FALSE,
             admin_include=TRUE,added_by=EXCLUDED.added_by,added_by_user_id=EXCLUDED.added_by_user_id,
             added_at=CURRENT_TIMESTAMP,origin=COALESCE(niche_channels.origin,EXCLUDED.origin),
             role=NULL,size_tier=EXCLUDED.size_tier,updated_at=CURRENT_TIMESTAMP""",
        [niche_id, channel["channel_id"], snapshot, channel["title"],
         f"https://youtube.com/channel/{channel['channel_id']}", channel["subscribers"],
         source, channel["country"], added_by, user_id or None, origin, tier],
    )


def _default_channel_role(
    conn: Any, *, niche_id: Any, snapshot: str, subscribers: int, origin: str
) -> str:
    if origin == "customer_channel":
        return "peer"
    row = conn.execute(
        """SELECT MAX(COALESCE(subscriber_count,0)) FROM niche_channels
           WHERE niche_id=? AND snapshot_date=? AND COALESCE(origin,'')='customer_channel'""",
        [niche_id, snapshot],
    ).fetchone()
    customer_subscribers = int((row or [0])[0] or 0)
    if int(subscribers or 0) > 1_000_000:
        return "inspiration"
    if customer_subscribers > 0 and int(subscribers or 0) > 10 * customer_subscribers:
        return "inspiration"
    return "peer"


def ensure_brand_niche_own_channel(niche_id: Any) -> dict[str, Any] | None:
    """Ensure the brand's connected publishing channel is in its latest pool snapshot."""
    from app.video_shorts.services.brand_niches import brand_publishing_channel_id

    conn = get_db()
    try:
        owner = conn.execute(
            """SELECT CAST(n.owner_brand_id AS VARCHAR),CAST(b.owner_user_id AS VARCHAR)
               FROM niches n JOIN shorts_brands b
                 ON CAST(b.id AS VARCHAR)=CAST(n.owner_brand_id AS VARCHAR)
               WHERE n.id=? AND n.owner_type='brand' LIMIT 1""",
            [niche_id],
        ).fetchone()
        if not owner:
            return None
        channel_id = brand_publishing_channel_id(conn, str(owner[1]), str(owner[0]))
        if not channel_id:
            return None
        latest = conn.execute(
            "SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?", [niche_id]
        ).fetchone()
        snapshot = str(latest[0]) if latest and latest[0] else _pacific_today().isoformat()
        existing = conn.execute(
            """SELECT title,subscriber_count,country FROM niche_channels
               WHERE niche_id=? AND youtube_channel_id=? AND snapshot_date=? LIMIT 1""",
            [niche_id, channel_id, snapshot],
        ).fetchone()
        if existing:
            conn.execute(
                """UPDATE niche_channels SET added_by='system',added_by_user_id=NULL,
                          admin_exclude=FALSE,admin_include=TRUE,origin='customer_channel',
                          role=COALESCE(role,'peer'),updated_at=CURRENT_TIMESTAMP
                   WHERE niche_id=? AND youtube_channel_id=? AND snapshot_date=?""",
                [niche_id, channel_id, snapshot],
            )
            conn.execute(
                "UPDATE niches SET anchor_channel_id=COALESCE(anchor_channel_id,?) WHERE id=?",
                [channel_id, niche_id],
            )
            conn.commit()
            return {"channel_id": channel_id, "title": str(existing[0] or ""), "existing": True}
    finally:
        conn.close()

    channel = resolve_channel(channel_id)
    conn = get_db()
    try:
        latest = conn.execute(
            "SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?", [niche_id]
        ).fetchone()
        snapshot = str(latest[0]) if latest and latest[0] else _pacific_today().isoformat()
        _upsert_channel(
            conn, niche_id=niche_id, snapshot=snapshot, channel=channel,
            added_by="system",
        )
        conn.execute(
            "UPDATE niches SET anchor_channel_id=COALESCE(anchor_channel_id,?) WHERE id=?",
            [channel_id, niche_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {**channel, "existing": False}


def set_brand_niche_anchor(*, niche_id: Any, channel_input: Any, user_id: str = "") -> dict[str, Any]:
    channel = resolve_channel(channel_input)
    conn = get_db()
    try:
        niche = conn.execute(
            "SELECT owner_type FROM niches WHERE id=?", [niche_id]
        ).fetchone()
        if not niche or str(niche[0]) != "brand":
            raise BrandNicheError("This niche cannot have a custom anchor.")
        latest = conn.execute(
            "SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?", [niche_id]
        ).fetchone()
        snapshot = str(latest[0]) if latest and latest[0] else _pacific_today().isoformat()
        conn.execute(
            """UPDATE niche_channels SET origin='seed',added_by='admin',updated_at=CURRENT_TIMESTAMP
               WHERE niche_id=? AND snapshot_date=? AND origin='customer_channel'
                 AND youtube_channel_id<>?""",
            [niche_id, snapshot, channel["channel_id"]],
        )
        _upsert_channel(
            conn, niche_id=niche_id, snapshot=snapshot, channel=channel,
            added_by="system", user_id=user_id,
        )
        conn.execute(
            """UPDATE niche_channels SET origin='customer_channel',role='peer',added_by='system',
                      admin_exclude=FALSE,admin_include=TRUE,updated_at=CURRENT_TIMESTAMP
               WHERE niche_id=? AND snapshot_date=? AND youtube_channel_id=?""",
            [niche_id, snapshot, channel["channel_id"]],
        )
        conn.execute(
            """UPDATE niches SET anchor_channel_id=?,identity_regenerate_requested=TRUE
               WHERE id=?""",
            [channel["channel_id"], niche_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return channel


def enqueue_niche_build(niche_id: Any, *, mark_change: bool = True) -> dict[str, Any]:
    conn = get_db()
    try:
        row = conn.execute(
            """SELECT CAST(n.owner_brand_id AS VARCHAR),CAST(b.owner_user_id AS VARCHAR)
               FROM niches n JOIN shorts_brands b ON CAST(b.id AS VARCHAR)=CAST(n.owner_brand_id AS VARCHAR)
               WHERE n.id=? AND n.owner_type='brand' LIMIT 1""", [niche_id],
        ).fetchone()
        if not row:
            raise BrandNicheError("Brand-owned niche not found.")
        increment = 1 if mark_change else 0
        state = conn.execute(
            """INSERT INTO niche_build_state(niche_id,requested_revision,status,updated_at)
               VALUES (?,?, 'queued',CURRENT_TIMESTAMP)
               ON CONFLICT(niche_id) DO UPDATE SET requested_revision=niche_build_state.requested_revision+?,
               status=CASE WHEN niche_build_state.status='running' THEN 'running' ELSE 'queued' END,
               updated_at=CURRENT_TIMESTAMP RETURNING requested_revision""", [niche_id, max(1, increment), increment],
        ).fetchone()
        revision = int(state[0])
        active = []
        if table_columns(conn, "shorts_render_jobs"):
            active = conn.execute(
                "SELECT id,payload_json,status FROM shorts_render_jobs WHERE type=? AND status IN ('queued','processing')",
                [JOB_TYPE_NICHE_BUILD],
            ).fetchall()
        conn.commit()
    finally:
        conn.close()
    for job_id, payload, status in active:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        if str((payload or {}).get("niche_id") or "") == str(niche_id):
            return {"kind": "existing", "job": {"id": str(job_id), "status": str(status)}}
    return enqueue_worker_job(
        user_id=str(row[1]), job_type=JOB_TYPE_NICHE_BUILD,
        payload={"niche_id": str(niche_id), "brand_id": str(row[0]), "revision": revision, "job_origin": "niche_build"},
        input_hash=hashlib.sha256(f"niche-build:{niche_id}:{revision}".encode()).hexdigest(),
        priority=5,
    )


def add_brand_niche_channel(
    *, niche_id: Any, channel_input: Any, added_by: str, user_id: str = "",
    enqueue_build: bool = True,
) -> dict[str, Any]:
    channel = resolve_channel(channel_input)
    conn = get_db()
    try:
        niche = conn.execute("SELECT owner_type FROM niches WHERE id=?", [niche_id]).fetchone()
        if not niche or str(niche[0]) != "brand":
            raise BrandNicheError("This niche cannot be edited directly.")
        latest = conn.execute("SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?", [niche_id]).fetchone()
        snapshot = str(latest[0]) if latest and latest[0] else _pacific_today().isoformat()
        count = conn.execute("SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels WHERE niche_id=? AND snapshot_date=? AND COALESCE(admin_exclude,FALSE)=FALSE AND COALESCE(added_by,'admin')<>'system'", [niche_id, snapshot]).fetchone()
        if int((count or [0])[0]) >= MAX_CHANNELS:
            raise BrandNicheError("A customer niche can contain up to 50 channels.")
        _upsert_channel(
            conn, niche_id=niche_id, snapshot=snapshot, channel=channel,
            added_by=added_by, user_id=user_id,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    build = enqueue_niche_build(niche_id) if enqueue_build else {"kind": "deferred"}
    return {**channel, "build": build}


def remove_brand_niche_channel(*, niche_id: Any, channel_id: str) -> None:
    conn = get_db()
    try:
        protected = conn.execute(
            """SELECT 1 FROM niche_channels WHERE niche_id=? AND youtube_channel_id=?
               AND snapshot_date=(SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?)
               AND added_by='system' LIMIT 1""",
            [niche_id, channel_id, niche_id],
        ).fetchone()
        if protected:
            raise BrandNicheError("Your connected channel cannot be removed from this niche.")
        result = conn.execute(
            """UPDATE niche_channels SET admin_exclude=TRUE,updated_at=CURRENT_TIMESTAMP
               WHERE niche_id=? AND youtube_channel_id=? AND snapshot_date=(
                 SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?
               )""",
            [niche_id, channel_id, niche_id],
        )
        if result.rowcount < 1:
            raise BrandNicheError("Channel not found.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    enqueue_niche_build(niche_id)


def niche_build_status(conn: Any, niche_id: Any) -> dict[str, Any]:
    if not table_columns(conn, "niche_build_state"):
        return {"building": False, "status": "idle"}
    has_progress = "progress_json" in table_columns(conn, "niche_build_state")
    row = conn.execute(
        "SELECT requested_revision,completed_revision,status,last_error,completed_at,updated_at"
        + (",progress_json" if has_progress else "")
        + " FROM niche_build_state WHERE niche_id=?",
        [niche_id],
    ).fetchone()
    if not row:
        return {"building": False, "status": "idle"}
    progress = row[6] if has_progress and len(row) > 6 else {}
    if isinstance(progress, str):
        try:
            progress = json.loads(progress)
        except ValueError:
            progress = {}
    return {"building": str(row[2]) in {"queued", "running"} or int(row[1]) < int(row[0]),
            "status": str(row[2]), "last_error": str(row[3] or ""),
            "completed_at": row[4], "updated_at": row[5],
            "progress": progress if isinstance(progress, dict) else {}}


def _progress_sql(conn: Any) -> str:
    return "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"


def update_niche_build_progress(
    niche_id: Any, *, stage: str, current: int, total: int, message: str
) -> None:
    conn = get_db()
    try:
        if "progress_json" not in table_columns(conn, "niche_build_state"):
            return
        progress = json.dumps({
            "stage": str(stage or ""),
            "current": max(0, int(current or 0)),
            "total": max(0, int(total or 0)),
            "message": " ".join(str(message or "").split())[:240],
        })
        conn.execute(
            f"UPDATE niche_build_state SET progress_json={_progress_sql(conn)},updated_at=CURRENT_TIMESTAMP WHERE niche_id=?",
            [progress, niche_id],
        )
        conn.commit()
    finally:
        conn.close()


def enqueue_pending_niche_build_after_completion(niche_id: Any) -> dict[str, Any]:
    """Atomically create the next job after the current niche job is already done."""
    conn = get_db()
    try:
        if getattr(conn, "backend_name", "") == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(?)", [NICHE_BUILD_ADVISORY_LOCK_ID])
            state_sql = (
                "SELECT requested_revision,completed_revision,status FROM niche_build_state "
                "WHERE niche_id=? FOR UPDATE"
            )
        else:
            state_sql = (
                "SELECT requested_revision,completed_revision,status FROM niche_build_state "
                "WHERE niche_id=?"
            )
        state = conn.execute(state_sql, [niche_id]).fetchone()
        if not state or int(state[1] or 0) >= int(state[0] or 0):
            conn.commit()
            return {"kind": "up_to_date"}
        owner = conn.execute(
            """SELECT CAST(n.owner_brand_id AS VARCHAR),CAST(b.owner_user_id AS VARCHAR)
               FROM niches n JOIN shorts_brands b
                 ON CAST(b.id AS VARCHAR)=CAST(n.owner_brand_id AS VARCHAR)
               WHERE n.id=? AND n.owner_type='brand' LIMIT 1""",
            [niche_id],
        ).fetchone()
        if not owner:
            conn.commit()
            return {"kind": "missing_owner"}
        active = conn.execute(
            "SELECT id,payload_json,status FROM shorts_render_jobs WHERE type=? AND status IN ('queued','processing')",
            [JOB_TYPE_NICHE_BUILD],
        ).fetchall()
        for active_id, payload, active_status in active:
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = {}
            if str((payload or {}).get("niche_id") or "") == str(niche_id):
                conn.commit()
                return {"kind": "existing", "job": {"id": str(active_id), "status": str(active_status)}}
        revision = int(state[0] or 0)
        job_id = str(uuid4())
        payload = json.dumps({
            "niche_id": str(niche_id),
            "brand_id": str(owner[0]),
            "revision": revision,
            "job_origin": "niche_build",
        })
        input_hash = hashlib.sha256(f"niche-build:{niche_id}:{revision}".encode()).hexdigest()
        payload_value = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""INSERT INTO shorts_render_jobs
                (id,user_id,type,status,priority,payload_json,input_hash,attempts,max_attempts,created_at,updated_at)
                VALUES (?,?,?,'queued',5,{payload_value},?,0,3,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            [job_id, str(owner[1]), JOB_TYPE_NICHE_BUILD, payload, input_hash],
        )
        queued_progress = json.dumps({
            "stage": "queued", "current": 0, "total": 0,
            "message": "Waiting to continue the niche build.",
        })
        if "progress_json" in table_columns(conn, "niche_build_state"):
            conn.execute(
                f"UPDATE niche_build_state SET status='queued',progress_json={_progress_sql(conn)},updated_at=CURRENT_TIMESTAMP WHERE niche_id=?",
                [queued_progress, niche_id],
            )
        conn.commit()
        return {"kind": "queued", "job": {"id": job_id, "status": "queued"}, "revision": revision}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def execute_niche_build(niche_id: Any, revision: int) -> dict[str, Any]:
    quota_conn = get_db_readonly()
    try:
        quota_row = quota_conn.execute(
            """SELECT COALESCE(growth_enabled,FALSE),
                      COALESCE(growth_youtube_units_budget,3000)
                 FROM niches WHERE id=? AND owner_type='brand'""",
            [niche_id],
        ).fetchone()
    finally:
        quota_conn.close()
    if quota_row:
        from app.video_shorts.services.youtube_quota import require_research_project_capacity

        # Candidate discovery may use its full configured budget; the weekly
        # metrics/outlier refresh can use another 500 units afterward.
        requested_units = (int(quota_row[1] or 3000) if bool(quota_row[0]) else 0) + 500
        require_research_project_capacity(requested_units)
    own_channel = ensure_brand_niche_own_channel(niche_id)
    conn = get_db()
    try:
        conn.execute("UPDATE niche_build_state SET status='running',started_at=CURRENT_TIMESTAMP,last_error=NULL,updated_at=CURRENT_TIMESTAMP WHERE niche_id=?", [niche_id])
        niche = conn.execute(
            """SELECT slug,COALESCE(growth_enabled,FALSE),
                      COALESCE(growth_youtube_units_budget,3000)
                 FROM niches WHERE id=? AND owner_type='brand'""",
            [niche_id],
        ).fetchone()
        channel_count = int((conn.execute(
            "SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels WHERE niche_id=? AND COALESCE(admin_exclude,FALSE)=FALSE",
            [niche_id],
        ).fetchone() or [0])[0] or 0)
        conn.commit()
    finally:
        conn.close()
    if not niche:
        raise BrandNicheError("Brand-owned niche not found.")
    identity = None
    growth_report = None
    audit_report = None
    growth_schedule = None
    identity_duration = 0.0
    if bool(niche[1]):
        update_niche_build_progress(
            niche_id, stage="identity", current=0, total=1,
            message="Building the niche identity from anchor and seed channels.",
        )
        from app.video_shorts.services.niche_identity import ensure_niche_identity

        identity_conn = get_db_readonly()
        try:
            previous_identity = identity_conn.execute(
                "SELECT COALESCE(MAX(version),0) FROM niche_identity WHERE niche_id=?", [niche_id],
            ).fetchone()
            previous_identity_version = int((previous_identity or [0])[0] or 0)
        finally:
            identity_conn.close()
        identity_started = time.monotonic()
        identity = ensure_niche_identity(niche_id)
        identity_duration = time.monotonic() - identity_started
        update_niche_build_progress(
            niche_id, stage="identity", current=1, total=1,
            message="Niche identity is ready.",
        )
        from app.video_shorts.services.niche_candidate_discovery import run_candidate_discovery

        growth_report = run_candidate_discovery(
            niche_id, revision, identity,
            progress=lambda **values: update_niche_build_progress(niche_id, **values),
        )
        update_niche_build_progress(
            niche_id, stage="audit", current=0, total=channel_count,
            message="Running the independent niche quality audit.",
        )
        from app.video_shorts.services.niche_auditor import run_pending_audit

        audit_report = run_pending_audit(niche_id, growth_revision=revision)
        update_niche_build_progress(
            niche_id, stage="audit",
            current=int(audit_report.get("pass", 0)) + int(audit_report.get("fail", 0))
                    + int(audit_report.get("unsure", 0)),
            total=int(audit_report.get("pass", 0)) + int(audit_report.get("fail", 0))
                  + int(audit_report.get("unsure", 0)),
            message=("Audit complete; publishing is blocked by a quality alert."
                     if audit_report.get("quality_alert") else "Audit complete."),
        )
        conn = get_db_readonly()
        try:
            channel_count = int((conn.execute(
                "SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels "
                "WHERE niche_id=? AND COALESCE(admin_exclude,FALSE)=FALSE",
                [niche_id],
            ).fetchone() or [0])[0] or 0)
        finally:
            conn.close()
    weekly_started = time.monotonic()
    update_niche_build_progress(
        niche_id, stage="metrics", current=0, total=channel_count,
        message="Refreshing channel metrics.",
    )
    from app.video_shorts.services.niche_admin_seeds import SeedRunner
    runner = SeedRunner(str(niche[0]))
    try:
        channel_refresh = runner.fill_missing_data()
    finally:
        runner.close()
    update_niche_build_progress(
        niche_id, stage="outliers", current=0, total=channel_count,
        message="Computing standout Shorts and patterns.",
    )
    from app.video_shorts.services.niche_outliers import (
        NicheOutlierError, classify_cohort_metadata, classify_niche_outlier_topics,
        generate_niche_outlier_pattern,
        persist_cohort_metadata, persist_niche_outlier_pattern, persist_niche_outlier_topics,
        refresh_compute_and_persist,
    )
    result = refresh_compute_and_persist(str(niche[0]), _pacific_today())
    classify_niche_outlier_topics(result); persist_niche_outlier_topics(result)
    optional_errors = []
    try:
        classify_cohort_metadata(result); persist_cohort_metadata(result)
    except NicheOutlierError as exc:
        optional_errors.append(f"cohort metadata: {exc}")
    try:
        pattern = generate_niche_outlier_pattern(result)
        if pattern:
            persist_niche_outlier_pattern(pattern)
    except NicheOutlierError as exc:
        optional_errors.append(f"pattern: {exc}")
    update_niche_build_progress(
        niche_id, stage="ideas", current=0, total=2,
        message="Creating ideas from the strongest niche signals.",
    )
    from app.video_shorts.services.niche_short_ideas import (
        NicheShortIdeasError, compute_niche_short_ideas,
    )
    try:
        ideas = compute_niche_short_ideas(str(niche[0]))
    except NicheShortIdeasError as exc:
        ideas = {"skipped": True, "reason": str(exc)}
    if growth_report is not None:
        # Only a fully completed build advances the stop-rule streak. A quota
        # deferral at any earlier stage leaves scheduling state untouched.
        from app.video_shorts.services.niche_growth_schedule import finalize_growth_schedule

        growth_schedule = finalize_growth_schedule(niche_id, growth_report, audit_report)
    if growth_report is not None:
        from app.video_shorts.services.niche_candidate_discovery import update_growth_run_flow
        update_growth_run_flow(niche_id, revision, {
            "identity": {"in": 1, "out": 1, "youtube_units": 0,
                         "llm_cost_usd": (float(identity.get("cost_usd") or 0)
                                          if int(identity.get("version") or 0) > previous_identity_version else 0),
                         "duration_seconds": identity_duration},
            "weekly": {"in": channel_count, "out": channel_count, "youtube_units": 0,
                       "llm_cost_usd": 0, "duration_seconds": time.monotonic() - weekly_started},
            "audit": {
                "in": (int(audit_report.get("pass", 0)) + int(audit_report.get("fail", 0))
                       + int(audit_report.get("unsure", 0))) if audit_report else 0,
                "out": int(audit_report.get("pass", 0)) if audit_report else 0,
                "passed": int(audit_report.get("pass", 0)) if audit_report else 0,
                "failed": int(audit_report.get("fail", 0)) if audit_report else 0,
                "unsure": int(audit_report.get("unsure", 0)) if audit_report else 0,
                "new_pass": int(audit_report.get("new_pass", 0)) if audit_report else 0,
                "youtube_units": 0,
                "llm_cost_usd": float(audit_report.get("cost_usd", 0)) if audit_report else 0,
                "duration_seconds": float(audit_report.get("duration_seconds", 0)) if audit_report else 0,
            },
        })
    conn = get_db()
    try:
        final_progress = json.dumps({
            "stage": "ready", "current": channel_count, "total": channel_count,
            "message": "Niche insights are ready.",
        })
        if "progress_json" in table_columns(conn, "niche_build_state"):
            conn.execute(
                f"""UPDATE niche_build_state SET completed_revision=?,
                    status=CASE WHEN requested_revision>? THEN 'queued' ELSE 'ready' END,
                    progress_json=CASE WHEN requested_revision>? THEN progress_json ELSE {_progress_sql(conn)} END,
                    completed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE niche_id=?""",
                [revision, revision, revision, final_progress, niche_id],
            )
        else:
            conn.execute("UPDATE niche_build_state SET completed_revision=?,status=CASE WHEN requested_revision>? THEN 'queued' ELSE 'ready' END,completed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE niche_id=?", [revision, revision, niche_id])
        pending = conn.execute("SELECT requested_revision,status FROM niche_build_state WHERE niche_id=?", [niche_id]).fetchone()
        conn.commit()
    finally:
        conn.close()
    return _json_safe_build_result({
        "niche_id": str(niche_id), "revision": revision,
        "channels": channel_refresh, "own_channel": own_channel,
        "identity": identity,
        "growth": growth_report,
        "audit": audit_report,
        "growth_schedule": growth_schedule if bool(niche[1]) else None,
        "rows": len(result.get("rows") or []),
        "ideas": ideas, "optional_errors": optional_errors,
    })


def mark_niche_build_failed(niche_id: Any, error: Any) -> None:
    conn = get_db()
    try:
        message = str(error or "Build failed")[:1000]
        if "progress_json" in table_columns(conn, "niche_build_state"):
            progress = json.dumps({"stage": "failed", "current": 0, "total": 0, "message": message})
            conn.execute(
                f"UPDATE niche_build_state SET status='failed',last_error=?,progress_json={_progress_sql(conn)},updated_at=CURRENT_TIMESTAMP WHERE niche_id=?",
                [message, progress, niche_id],
            )
        else:
            conn.execute(
                "UPDATE niche_build_state SET status='failed',last_error=?,updated_at=CURRENT_TIMESTAMP WHERE niche_id=?",
                [message, niche_id],
            )
        conn.commit()
    finally:
        conn.close()


def mark_niche_build_deferred(niche_id: Any, error: Any, deferred_until: datetime) -> None:
    conn = get_db()
    try:
        message = str(error or "YouTube quota exhausted; build deferred.")[:1000]
        progress = json.dumps({
            "stage": "deferred", "current": 0, "total": 0,
            "message": f"YouTube quota reached. Build resumes after {deferred_until.isoformat()} UTC.",
        })
        if "progress_json" in table_columns(conn, "niche_build_state"):
            conn.execute(
                f"""UPDATE niche_build_state SET status='deferred',last_error=?,
                           progress_json={_progress_sql(conn)},updated_at=CURRENT_TIMESTAMP
                      WHERE niche_id=?""",
                [message, progress, niche_id],
            )
        else:
            conn.execute(
                "UPDATE niche_build_state SET status='deferred',last_error=?,updated_at=CURRENT_TIMESTAMP WHERE niche_id=?",
                [message, niche_id],
            )
        conn.commit()
    finally:
        conn.close()
