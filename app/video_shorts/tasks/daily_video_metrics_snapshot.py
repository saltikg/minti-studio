#!/usr/bin/env python3
"""
Capture published shorts’ YouTube + Instagram + Facebook metrics into the daily snapshot table.

Intended for cron, for example:
    30 03 * * * /path/to/venv/bin/python /path/to/app/video_shorts/tasks/daily_video_metrics_snapshot.py
"""
from __future__ import annotations
from app.video_shorts.services import tenant_media

import argparse
import json
from datetime import date, datetime, timedelta
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union

import duckdb

from app import DB_PATH
from app.video_shorts.config import SHORTS_DIR
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.instagram_queue import load_instagram_queue_map
from app.video_shorts.services.facebook_queue import (
    load_facebook_queue_map,
    update_facebook_queue_metrics,
)
from app.video_shorts.services.facebook_metrics import (
    FacebookMetricsError,
    fetch_facebook_metrics,
)
from app.video_shorts.services.ai_video_workspace import ensure_ai_video_schema
from app.video_shorts.services.video_metrics import (
    SNAPSHOT_COLUMNS,
    SNAPSHOT_INSERT_SQL,
    SNAPSHOT_TABLE,
    ANALYTICS_ARCHIVE_TABLE,
    ensure_snapshot_table,
)
from app.video_shorts.youtube_api import YoutubeApiError, fetch_video_stats
from src.trends.facebook_page_tokens import (
    get_facebook_page_data,
    mark_facebook_insights_status,
)
from app.video_shorts.services.social_queue_identity import queue_identity, queue_token_identity


def _parse_args():
    parser = argparse.ArgumentParser(description="Daily snapshot for published short metrics.")
    parser.add_argument(
        "--date",
        dest="snapshot_date",
        help="Target snapshot date (YYYY-MM-DD). Defaults to today.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress log output except for errors.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print tenant attribution only; no API calls, migration, or writes.")
    return parser.parse_args()


def _int_or_none(value: object) -> Optional[int]:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_brand_id(value: object) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


def _split_scoped_user_id(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    text = str(value or "").strip()
    if not text:
        return None, None
    if "::" not in text:
        return text, None
    user_id, brand_id = text.split("::", 1)
    return user_id or None, brand_id or None


def _parse_publish_timestamp(value: object) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = f"{raw[:-1]}+00:00"
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue
    return None


def _collect_published_entries(target_date: Optional[date] = None, *, migrate=True) -> List[Dict[str, Any]]:
    plan_suffix = "_plan.json"
    entries: List[Dict[str, Any]] = []
    for plan_video, plan_path in tenant_media.iter_plans(migrate=migrate):
        if not plan_path.is_file():
            continue
        video_id = plan_video.youtube_id
        if not video_id:
            continue
        try:
            raw = tenant_media.load_state(plan_video, migrate=migrate)
        except Exception:
            continue
        plan_entries = raw.get("plan") or raw.get("clips") or []
        for plan_entry in plan_entries:
            publish_status = (plan_entry.get("publish_status") or "").lower()
            short_video_id = (plan_entry.get("yt_video_id") or plan_entry.get("short_video_id") or "").strip()
            if publish_status != "published":
                publish_at = _parse_publish_timestamp(plan_entry.get("publish_at_iso") or plan_entry.get("publish_at"))
                if publish_status != "scheduled" or (target_date and publish_at and publish_at.date() > target_date):
                    short_video_id = ""
            plan_index = plan_entry.get("plan_index")
            plan_index_key = str(plan_index) if plan_index is not None else ""
            entries.append(
                {
                    "video_id": video_id,
                    "video_pk": plan_video.video_pk,
                    "owner_user_id": plan_video.owner_user_id,
                    "brand_id": plan_video.brand_id,
                    "identity": plan_video,
                    "clip_filename": plan_entry.get("output_filename") or plan_entry.get("clip_filename"),
                    "plan_index": plan_index,
                    "plan_index_key": plan_index_key,
                    "plan_title": plan_entry.get("title") or plan_entry.get("plan_title"),
                    "short_video_id": short_video_id,
                }
            )
    for item in _list_all_ai_broadcast_entries():
        youtube_status = str(item.get("youtube_status") or "").strip().lower()
        youtube_short_id = str(item.get("youtube_video_id") or "").strip()
        publish_at_raw = item.get("youtube_publish_at") or item.get("youtube_published_at")
        publish_at = _parse_publish_timestamp(publish_at_raw)
        publish_date = publish_at.date() if publish_at else None
        if target_date and publish_date and publish_date > target_date:
            continue
        has_youtube = youtube_status in {"published", "scheduled"} and youtube_short_id
        if not has_youtube:
            # Keep AI entry in the set anyway so Instagram/Facebook/TikTok queue snapshots can attach to it.
            youtube_short_id = ""
        entries.append(
            {
                "video_id": item.get("video_id"),
                "video_pk": None,
                "owner_user_id": _split_scoped_user_id(item.get("user_id"))[0],
                "clip_filename": item.get("clip_filename"),
                "plan_index": 1,
                "plan_index_key": "1",
                "plan_title": item.get("title") or "",
                "short_video_id": youtube_short_id,
                "brand_id": item.get("brand_id"),
                "scoped_user_id": item.get("user_id"),
            }
        )
    return entries


def _list_all_ai_broadcast_entries() -> List[Dict[str, Any]]:
    conn = get_db_readonly()
    try:
        rows = conn.execute(
            """
            SELECT
                video_id,
                user_id,
                brand_id,
                title,
                COALESCE(youtube_status, ''),
                COALESCE(youtube_video_id, ''),
                COALESCE(youtube_publish_at, ''),
                COALESCE(youtube_published_at, '')
            FROM shorts_ai_videos
            ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "video_id": row[0] or "",
            "user_id": row[1] or "",
            "brand_id": row[2],
            "title": row[3] or "",
            "youtube_status": row[4] or "",
            "youtube_video_id": row[5] or "",
            "youtube_publish_at": row[6] or "",
            "youtube_published_at": row[7] or "",
        }
        for row in rows
    ]


def _entry_scope(entry):
    return (entry.get("owner_user_id"), entry.get("brand_id"),
            entry.get("video_pk") if entry.get("video_pk") is not None else entry.get("video_id"))


def _social_key(entry):
    return (*_entry_scope(entry), str(entry.get("plan_index_key") or entry.get("plan_index") or ""))


def _load_scoped_queue_map(entries, platform):
    """Join persisted queue identities to the exact tenant plan, including old rows."""
    grouped = defaultdict(list)
    for entry in entries:
        if entry.get("owner_user_id"):
            grouped[(entry["owner_user_id"], entry.get("brand_id"))].append(entry)
    result = defaultdict(list)
    conn = get_db_readonly()
    try:
        for (owner, brand), scoped in grouped.items():
            from app.video_shorts.services.social_queue_identity import queue_identity_filter
            where, params = queue_identity_filter(owner, brand)
            cursor = conn.execute(f"SELECT * FROM shorts_{platform}_queue WHERE {where}", params)
            names = [d[0] for d in cursor.description]
            records = [dict(zip(names, row)) for row in cursor.fetchall()]
            for entry in scoped:
                for record in records:
                    if (str(record.get("video_id")) != str(entry["video_id"])
                            or str(record.get("plan_index")) != str(entry["plan_index_key"])):
                        continue
                    # An exact stored filename binds old queues (which have no video_pk).
                    if not entry.get("clip_filename") or record.get("clip_filename") != entry["clip_filename"]:
                        continue
                    result[_social_key(entry)].append(record)
    finally:
        conn.close()
    return result


def _load_youtube_meta(entries):
    result = {}
    conn = get_db_readonly()
    try:
        for entry in entries:
            scope = _entry_scope(entry)
            if scope in result:
                continue
            if entry.get("video_pk") is None:
                result[scope] = {"channel_name": "AI Video", "brand_id": entry.get("brand_id")}
                continue
            row = conn.execute("""SELECT v.channel_id, c.channel_name, v.title, v.brand_id
                FROM youtube_videos v LEFT JOIN youtube_channels c ON c.channel_id=v.channel_id
                  AND c.owner_user_id=v.owner_user_id AND c.brand_id IS NOT DISTINCT FROM v.brand_id
                WHERE v.id=? AND v.owner_user_id=? AND v.brand_id IS NOT DISTINCT FROM ?""",
                [entry["video_pk"], entry["owner_user_id"], entry.get("brand_id")]).fetchone()
            if row:
                result[scope] = dict(channel_id=row[0], channel_name=row[1], video_title=row[2], brand_id=row[3])
    finally:
        conn.close()
    return result


def _fetch_short_stats(short_ids: List[str]) -> Dict[str, Mapping[str, int]]:
    if not short_ids:
        return {}
    try:
        return fetch_video_stats(short_ids)
    except YoutubeApiError as exc:
        print(f"Failed to fetch YouTube stats: {exc}")
        return {}
    except Exception as exc:  # pragma: no cover
        print(f"Unexpected error while fetching YouTube stats: {exc}")
        return {}


def _build_youtube_rows(
    entries: List[Dict[str, Any]],
    video_meta: Dict[str, Mapping[str, Any]],
    short_stats: Dict[str, Mapping[str, int]],
    target_date: date,
    now: datetime,
) -> List[Mapping[str, object]]:
    rows: List[Mapping[str, object]] = []
    for entry in entries:
        short_id = entry.get("short_video_id")
        if not short_id:
            continue
        stats = short_stats.get(short_id) or {}
        if not stats:
            continue
        meta = video_meta.get(_entry_scope(entry), {})
        entry_brand_id = _normalize_brand_id(entry.get("brand_id")) or _split_scoped_user_id(
            str(entry.get("scoped_user_id") or "")
        )[1]
        rows.append(
            {
                "snapshot_date": target_date,
                "effective_at": now,
                "brand_id": entry_brand_id,
                "channel_type": "youtube",
                "video_id": short_id,
                "channel_id": meta.get("channel_id"),
                "channel_name": meta.get("channel_name"),
                "scoped_user_id": entry.get("scoped_user_id"),
                "video_title": entry.get("plan_title") or meta.get("video_title"),
                "impressions": None,
                "views": _int_or_none(stats.get("view_count")),
                "comments": _int_or_none(stats.get("comment_count")),
                "likes": _int_or_none(stats.get("like_count")),
                "shares": None,
                "reach": None,
                "saved": None,
                "stats_source": "youtube_api",
            }
        )
    return rows


def _load_previous_youtube_snapshot(target_date: date) -> List[Dict[str, object]]:
    conn = get_db_readonly()
    try:
        prev_row = conn.execute(
            f"""
            SELECT MAX(snapshot_date) AS snapshot_date
            FROM {SNAPSHOT_TABLE}
            WHERE channel_type = 'youtube'
              AND snapshot_date < ?
            """,
            [target_date.isoformat()],
        ).fetchone()
        prev_date = prev_row[0] if prev_row else None
        if not prev_date:
            return []
        rows = conn.execute(
            f"""
            SELECT video_id, channel_id, channel_name, video_title, brand_id
            FROM {SNAPSHOT_TABLE}
            WHERE channel_type = 'youtube'
              AND snapshot_date = ?
            """,
            [prev_date],
        ).fetchall()
        return [
            {
                "video_id": row[0],
                "channel_id": row[1],
                "channel_name": row[2],
                "video_title": row[3],
                "brand_id": row[4],
            }
            for row in rows
            if row[0]
        ]
    finally:
        conn.close()


def _build_instagram_rows(
    entries: List[Dict[str, Any]],
    instagram_map: Dict[tuple, List[Dict[str, Any]]],
    target_date: date,
    now: datetime,
) -> List[Mapping[str, object]]:
    rows: List[Mapping[str, object]] = []
    for entry in entries:
        key = _social_key(entry)
        records = instagram_map.get(key) or []
        for record in records:
            if (record.get("status") or "").lower() != "published":
                continue
            media_id = record.get("instagram_media_id")
            if not media_id:
                continue
            rows.append(
                {
                    "snapshot_date": target_date,
                    "effective_at": now,
                    "brand_id": _normalize_brand_id(record.get("brand_id"))
                    or _split_scoped_user_id(record.get("user_id"))[1],
                    "channel_type": "instagram",
                    "video_id": media_id,
                    "channel_id": record.get("instagram_business_account_id"),
                    "channel_name": record.get("instagram_username"),
                    "scoped_user_id": record.get("user_id"),
                    "video_title": entry.get("plan_title"),
                    "impressions": _int_or_none(record.get("impressions")),
                    "views": _int_or_none(record.get("views")),
                    "comments": _int_or_none(record.get("comment_count")),
                    "likes": _int_or_none(record.get("like_count")),
                    "shares": _int_or_none(record.get("shares")),
                    "reach": _int_or_none(record.get("reach")),
                    "saved": _int_or_none(record.get("saved")),
                    "stats_source": "shorts_instagram_queue",
                }
            )
    return rows


def _build_facebook_rows(
    entries: List[Dict[str, Any]],
    facebook_map: Dict[tuple, List[Dict[str, Any]]],
    target_date: date,
    now: datetime,
    *, refresh_metrics: bool = True,
) -> List[Mapping[str, object]]:
    rows: List[Mapping[str, object]] = []
    for entry in entries:
        key = _social_key(entry)
        records = facebook_map.get(key) or []
        for record in records:
            if (record.get("status") or "").lower() != "published":
                continue
            fb_video_id = record.get("facebook_video_id")
            if not fb_video_id:
                continue
            metrics = {
                "view_count": record.get("view_count"),
                "reach": record.get("reach"),
                "impressions": record.get("impressions"),
                "reactions": record.get("reactions"),
                "comment_count": record.get("comment_count"),
                "permalink": record.get("permalink"),
            }
            user_id = record.get("user_id")
            if user_id and refresh_metrics:
                owner_user_id, brand_id = queue_identity(
                    record.get("user_id"), record.get("brand_id")
                )
                creds = get_facebook_page_data(queue_token_identity(record))
                credential_page_id = str((creds or {}).get("page_id") or "")
                queue_page_id = str(record.get("page_id") or "")
                if (
                    creds
                    and creds.get("page_access_token")
                    and credential_page_id == queue_page_id
                    and creds.get("insights_status") != "needs_reconnect"
                ):
                    try:
                        metrics = fetch_facebook_metrics(
                            str(fb_video_id), str(creds.get("page_access_token"))
                        )
                        update_facebook_queue_metrics(
                            record.get("id"),
                            facebook_video_id=fb_video_id,
                            permalink=metrics.get("permalink"),
                            view_count=metrics.get("view_count"),
                            reach=metrics.get("reach"),
                            impressions=metrics.get("impressions"),
                            reactions=metrics.get("reactions"),
                            comment_count=metrics.get("comment_count"),
                        )
                        mark_facebook_insights_status(
                            owner_user_id,
                            brand_id=str(brand_id),
                            status="active",
                        )
                    except FacebookMetricsError as exc:
                        metrics = {
                            "view_count": None,
                            "reach": None,
                            "impressions": None,
                            "reactions": None,
                            "comment_count": None,
                            "permalink": record.get("permalink"),
                        }
                        mark_facebook_insights_status(
                            owner_user_id,
                            brand_id=str(brand_id),
                            status="needs_reconnect" if exc.needs_reconnect else "error",
                            error=str(exc),
                        )
                elif creds and creds.get("insights_status") == "needs_reconnect":
                    metrics = {
                        "view_count": None,
                        "reach": None,
                        "impressions": None,
                        "reactions": None,
                        "comment_count": None,
                        "permalink": record.get("permalink"),
                    }
                else:
                    metrics = {
                        "view_count": None,
                        "reach": None,
                        "impressions": None,
                        "reactions": None,
                        "comment_count": None,
                        "permalink": record.get("permalink"),
                    }
                    if creds:
                        mark_facebook_insights_status(
                            owner_user_id,
                            brand_id=str(brand_id),
                            status="error",
                            error=(
                                "Facebook credential Page does not match the published "
                                "media Page; metrics were not fetched."
                            ),
                        )
            rows.append(
                {
                    "snapshot_date": target_date,
                    "effective_at": now,
                    "brand_id": _normalize_brand_id(record.get("brand_id"))
                    or _split_scoped_user_id(record.get("user_id"))[1],
                    "channel_type": "facebook",
                    "video_id": fb_video_id,
                    "channel_id": record.get("page_id"),
                    "channel_name": record.get("page_name"),
                    "scoped_user_id": record.get("user_id"),
                    "video_title": entry.get("plan_title"),
                    "impressions": _int_or_none(metrics.get("impressions")),
                    "views": _int_or_none(metrics.get("view_count")),
                    "comments": _int_or_none(metrics.get("comment_count")),
                    "likes": _int_or_none(metrics.get("reactions")),
                    "shares": None,
                    "reach": _int_or_none(metrics.get("reach")),
                    "saved": None,
                    "stats_source": "facebook_graph",
                }
            )
    return rows


def _insert_records(conn: duckdb.DuckDBPyConnection, records: Iterable[Mapping[str, object]]) -> int:
    params = [tuple(record.get(col) for col in SNAPSHOT_COLUMNS) for record in records]
    if not params:
        return 0
    conn.executemany(SNAPSHOT_INSERT_SQL, params)
    return len(params)


def _enforce_non_null_brand_ids(records):
    # Never guess a brand from a shared source ID, channel, or global default.
    unresolved = [r for r in records if not _normalize_brand_id(r.get("brand_id"))]
    if unresolved:
        raise RuntimeError(f"Refusing unscoped snapshot rows: {len(unresolved)} missing brand identities")


def capture_daily_snapshot(
    target_date: Optional[Union[str, date]] = None,
    *,
    quiet: bool = False,
    dry_run: bool = False,
) -> int:
    if target_date and isinstance(target_date, str):
        try:
            target = date.fromisoformat(target_date)
        except ValueError as exc:
            raise ValueError(f"Invalid snapshot date: {exc}") from exc
    else:
        target = target_date if isinstance(target_date, date) else date.today()
    if not quiet:
        print(f"Taking daily snapshot for {target.isoformat()}", flush=True)

    plan_entries = _collect_published_entries(target, migrate=not dry_run)
    if not plan_entries and not quiet:
        print("No published short entries found; refreshing snapshot rows from existing sources.", flush=True)

    video_ids = sorted({entry["video_id"] for entry in plan_entries if entry.get("video_id")})
    video_meta = _load_youtube_meta(plan_entries)
    short_ids = sorted({entry["short_video_id"] for entry in plan_entries if entry.get("short_video_id")})
    if dry_run:
        for entry in plan_entries:
            if entry.get("short_video_id"):
                print(json.dumps({"filename": entry.get("clip_filename"), "video_pk": entry.get("video_pk"),
                    "owner": entry.get("owner_user_id"), "brand": entry.get("brand_id"),
                    "metadata_brand": video_meta.get(_entry_scope(entry), {}).get("brand_id"),
                    "youtube_video_id": entry.get("short_video_id")}, default=str))
        for platform in ("instagram", "facebook"):
            mapping = _load_scoped_queue_map(plan_entries, platform)
            for scope, records in mapping.items():
                for record in records:
                    if record.get("status") == "published":
                        print(json.dumps({"platform": platform, "scope": scope, "queue_id": record["id"]}, default=str))
        return 0
    short_stats = _fetch_short_stats(short_ids)
    instagram_map = _load_scoped_queue_map(plan_entries, "instagram")
    facebook_map = _load_scoped_queue_map(plan_entries, "facebook")

    now = datetime.utcnow()
    youtube_rows = _build_youtube_rows(plan_entries, video_meta, short_stats, target, now)
    previous_rows = _load_previous_youtube_snapshot(target)
    # Never carry a previously misattributed brand forward when the current
    # tenant plan establishes ownership of that exact published video.
    published_scopes = {(e.get("short_video_id"), e.get("brand_id")) for e in plan_entries if e.get("short_video_id")}
    known_ids = {video_id for video_id, _ in published_scopes}
    previous_rows = [r for r in previous_rows if r["video_id"] not in known_ids
                     or (r["video_id"], r.get("brand_id")) in published_scopes]
    current_ids = {row.get("video_id") for row in youtube_rows if row.get("video_id")}
    missing_ids = [
        row["video_id"]
        for row in previous_rows
        if row.get("video_id") and row["video_id"] not in current_ids
    ]
    if missing_ids:
        missing_stats = _fetch_short_stats(missing_ids)
        for row in previous_rows:
            video_id = row.get("video_id")
            if not video_id or video_id not in missing_stats:
                continue
            stats = missing_stats.get(video_id) or {}
            if not stats:
                continue
            youtube_rows.append(
                {
                    "snapshot_date": target,
                    "effective_at": now,
                    "brand_id": row.get("brand_id"),
                    "channel_type": "youtube",
                    "video_id": video_id,
                    "channel_id": row.get("channel_id"),
                    "channel_name": row.get("channel_name"),
                    "video_title": row.get("video_title"),
                    "impressions": None,
                    "views": _int_or_none(stats.get("view_count")),
                    "comments": _int_or_none(stats.get("comment_count")),
                    "likes": _int_or_none(stats.get("like_count")),
                    "shares": None,
                    "reach": None,
                    "saved": None,
                    "stats_source": "youtube_api_backfill",
                }
            )
    instagram_rows = _build_instagram_rows(plan_entries, instagram_map, target, now)
    facebook_rows = _build_facebook_rows(plan_entries, facebook_map, target, now)
    total_rows = youtube_rows + instagram_rows + facebook_rows
    _enforce_non_null_brand_ids(total_rows)  # Hard guard: never insert NULL brand_id again.

    metrics_conn = get_db()
    try:
        ensure_snapshot_table(metrics_conn)
        if not quiet:
            print(f" - {len(youtube_rows)} YouTube short rows", flush=True)
            if missing_ids:
                print(f" - backfilled {len(missing_ids)} YouTube rows from previous snapshot", flush=True)
            print(f" - {len(instagram_rows)} Instagram rows", flush=True)
            print(f" - {len(facebook_rows)} Facebook rows", flush=True)

        inserted = _insert_records(metrics_conn, total_rows)
        metrics_conn.commit()
        if not quiet:
            print(f"Inserted/updated {inserted} rows into {SNAPSHOT_TABLE}", flush=True)
            print(f"Legacy analytics archive table: {ANALYTICS_ARCHIVE_TABLE}", flush=True)
    finally:
        metrics_conn.close()

    try:
        from app.video_shorts.services.niche_minti_score import refresh_niche_trend_matches

        trend_result = refresh_niche_trend_matches()
        if not quiet:
            print(f"Minti Score niche trend matches: {trend_result}", flush=True)
    except Exception as exc:
        # Metrics snapshots remain useful even if the optional title classifier is unavailable.
        print(f"Minti Score niche trend matching failed: {exc}", flush=True)

    return inserted


def main() -> int:
    args = _parse_args()
    try:
        capture_daily_snapshot(target_date=args.snapshot_date, quiet=args.quiet, dry_run=args.dry_run)
    except ValueError as exc:
        raise SystemExit(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
