from __future__ import annotations

from datetime import datetime, time, timezone
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.video_shorts.services.db import get_db, get_db_readonly, table_columns
from app.video_shorts.services.niche_admin_seeds import SeedError, SeedRunner
from app.video_shorts.services.niches import is_final_niche_pool_row


TABLE = "niche_channel_suggestions"
PACIFIC = ZoneInfo("America/Los_Angeles")


class SuggestionError(ValueError):
    pass


def normalize_channel_input(value: Any) -> str:
    raw = " ".join(str(value or "").split())
    if not raw:
        raise SuggestionError("Add a YouTube channel URL or @handle.")
    if raw.startswith("UC") and "/" not in raw and len(raw) >= 20:
        return raw
    if raw.startswith("@") and len(raw) > 1:
        return raw
    if "://" not in raw and raw.startswith(("youtube.com/", "www.youtube.com/")):
        raw = "https://" + raw
    if "://" not in raw:
        raise SuggestionError("Use a YouTube channel URL or @handle.")
    parsed = urlparse(raw)
    if parsed.netloc.casefold().removeprefix("www.") not in {"youtube.com", "m.youtube.com"}:
        raise SuggestionError("Use a YouTube channel URL or @handle.")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 2 and parts[0] == "channel" and parts[1].startswith("UC"):
        return f"https://youtube.com/channel/{parts[1]}"
    if parts and parts[0].startswith("@"):
        return parts[0]
    raise SuggestionError("Use a YouTube /channel/ URL or @handle.")


def _candidate_row(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "admin_include": False,
        "admin_exclude": False,
        "in_niche": "yes" if result.get("classification_status") == "classified" else "no",
        "primary_focus": result.get("primary_focus"),
        "audience_language": result.get("language"),
        "language": result.get("language"),
        "entity": result.get("entity"),
        "presenter": result.get("presenter"),
        "classification_status": result.get("classification_status"),
        "channel_type": result.get("channel_type"),
    }


def submit_channel_suggestion(
    *, owner_user_id: str, brand_id: str, channel_input: Any, note: Any
) -> dict[str, Any]:
    clean_input = normalize_channel_input(channel_input)
    clean_note = " ".join(str(note or "").split())[:1000]
    conn = get_db_readonly()
    try:
        if not table_columns(conn, TABLE):
            raise SuggestionError("Channel suggestions are temporarily unavailable.")
        brand = conn.execute(
            """SELECT CAST(b.niche_id AS VARCHAR),n.slug,b.name
               FROM shorts_brands b JOIN niches n ON n.id=b.niche_id
               WHERE CAST(b.id AS VARCHAR)=CAST(? AS VARCHAR)
                 AND CAST(b.owner_user_id AS VARCHAR)=CAST(? AS VARCHAR)
                 AND b.niche_id IS NOT NULL LIMIT 1""",
            [brand_id, owner_user_id],
        ).fetchone()
        if not brand:
            raise SuggestionError("This brand does not have a niche.")
        niche_id, niche_slug, brand_name = str(brand[0]), str(brand[1]), str(brand[2] or "Brand")
        day_start = datetime.combine(datetime.now(PACIFIC).date(), time.min, tzinfo=PACIFIC).astimezone(timezone.utc)
        count = conn.execute(
            f"""SELECT COUNT(*) FROM {TABLE}
                WHERE CAST(brand_id AS VARCHAR)=CAST(? AS VARCHAR) AND created_at>=?""",
            [brand_id, day_start],
        ).fetchone()
        if count and int(count[0] or 0) >= 5:
            raise SuggestionError("You can suggest up to 5 channels per day.")
    finally:
        conn.close()

    runner = SeedRunner(niche_slug)
    try:
        channel_id, item = runner.resolve(clean_input)
        if not channel_id or not item:
            raise SuggestionError("We couldn't find that YouTube channel.")
        existing = runner.existing_by_id.get(channel_id)
        if existing and is_final_niche_pool_row(existing, runner.selected):
            raise SuggestionError("That channel is already in your niche.")
        enriched = runner.enrich(channel_id, item)
        result = runner.classify(enriched)
        fits = is_final_niche_pool_row(_candidate_row(result), runner.definition)
        title = str(enriched["channel"].get("title") or channel_id)
        subscribers = enriched["channel"].get("subscriber_count")
    except SeedError as exc:
        raise SuggestionError(str(exc)) from exc
    finally:
        runner.close()

    write_conn = get_db()
    try:
        duplicate = write_conn.execute(
            f"""SELECT 1 FROM {TABLE}
                WHERE CAST(niche_id AS VARCHAR)=CAST(? AS VARCHAR) AND channel_id=? LIMIT 1""",
            [niche_id, channel_id],
        ).fetchone()
        if duplicate:
            raise SuggestionError("That channel has already been suggested.")
        suggestion_id = str(uuid4())
        write_conn.execute(
            f"""INSERT INTO {TABLE}
                (id,niche_id,brand_id,user_id,channel_id,input_url,note,status,
                 auto_verdict,auto_reason,channel_title,subscriber_count,created_at)
                VALUES (?,?,?,?,?,?,?,'pending',?,?,?, ?,CURRENT_TIMESTAMP)""",
            [suggestion_id, niche_id, brand_id, owner_user_id, channel_id, clean_input,
             clean_note, "fits" if fits else "does_not_fit", str(result.get("reason") or ""),
             title, subscribers],
        )
        write_conn.commit()
    except Exception:
        write_conn.rollback()
        raise
    finally:
        write_conn.close()
    return {
        "id": suggestion_id, "channel_id": channel_id, "channel_title": title,
        "brand_name": brand_name, "auto_verdict": "fits" if fits else "does_not_fit",
    }


def list_niche_suggestions(conn: Any, niche_id: Any) -> list[dict[str, Any]]:
    if not table_columns(conn, TABLE):
        return []
    where = ""
    params: list[Any] = []
    if niche_id is not None:
        where = "WHERE CAST(s.niche_id AS VARCHAR)=CAST(? AS VARCHAR)"
        params = [str(niche_id)]
    result = conn.execute(
        f"""SELECT s.id,s.channel_id,s.channel_title,s.subscriber_count,s.input_url,s.note,
                   s.status,s.auto_verdict,s.auto_reason,s.reason,s.created_at,s.decided_at,
                   b.name AS brand_name,n.name AS niche_name,n.slug AS niche_slug
            FROM {TABLE} s LEFT JOIN shorts_brands b ON CAST(b.id AS VARCHAR)=CAST(s.brand_id AS VARCHAR)
            LEFT JOIN niches n ON CAST(n.id AS VARCHAR)=CAST(s.niche_id AS VARCHAR)
            {where}
            ORDER BY CASE s.status WHEN 'pending' THEN 0 ELSE 1 END,s.created_at DESC""",
        params,
    )
    keys = [item[0] for item in result.description]
    return [dict(zip(keys, row)) for row in result.fetchall()]


def decision_notifications(conn: Any, *, brand_id: str, user_id: str) -> list[dict[str, Any]]:
    if not table_columns(conn, TABLE):
        return []
    rows = conn.execute(
        f"""SELECT id,channel_title,status,reason,decided_at FROM {TABLE}
            WHERE CAST(brand_id AS VARCHAR)=CAST(? AS VARCHAR)
              AND CAST(user_id AS VARCHAR)=CAST(? AS VARCHAR)
              AND status IN ('approved','rejected') ORDER BY decided_at DESC LIMIT 20""",
        [brand_id, user_id],
    ).fetchall()
    output = []
    for suggestion_id, title, status, reason, decided_at in rows:
        message = (
            f"{title} was added to your niche ✓"
            if status == "approved"
            else f"{title} wasn't added: {reason}"
        )
        output.append({
            "id": str(suggestion_id), "title": "Niche suggestion", "message": message,
            "createdAt": (
                decided_at.isoformat() if hasattr(decided_at, "isoformat") else str(decided_at or "")
            ),
        })
    return output


def decide_channel_suggestion(
    suggestion_id: str, *, approve: bool, reason: str, admin_user_id: str
) -> dict[str, Any]:
    clean_reason = " ".join(str(reason or "").split())[:1000]
    if not approve and not clean_reason:
        raise SuggestionError("A rejection reason is required.")
    conn = get_db_readonly()
    try:
        row = conn.execute(
            f"""SELECT s.channel_id,s.status,n.slug,b.name
                FROM {TABLE} s JOIN niches n
                  ON CAST(n.id AS VARCHAR)=CAST(s.niche_id AS VARCHAR)
                LEFT JOIN shorts_brands b ON CAST(b.id AS VARCHAR)=CAST(s.brand_id AS VARCHAR)
                WHERE CAST(s.id AS VARCHAR)=CAST(? AS VARCHAR) LIMIT 1""",
            [suggestion_id],
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise SuggestionError("Suggestion not found.")
    channel_id, status, niche_slug, brand_name = str(row[0]), str(row[1]), str(row[2]), str(row[3] or "brand")
    if status != "pending":
        raise SuggestionError("This suggestion has already been reviewed.")
    if approve:
        runner = SeedRunner(niche_slug)
        try:
            item = runner._channels_lookup(channel_id=channel_id)
            enriched = runner.enrich(channel_id, item)
            result = runner.classify(enriched)
            runner.persist_channel(
                channel_id, enriched, result, source="customer_suggestion", admin_include=True,
                admin_reason=f"Suggested by {brand_name}",
            )
            run_id = runner.write_run(f"approved customer suggestion {suggestion_id}")
        finally:
            runner.close()
        clean_reason = f"Suggested by {brand_name}"
    else:
        run_id = None
    write_conn = get_db()
    try:
        result = write_conn.execute(
            f"""UPDATE {TABLE} SET status=?,decided_by=?,decided_at=CURRENT_TIMESTAMP,reason=?
                WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR) AND status='pending'""",
            ["approved" if approve else "rejected", admin_user_id, clean_reason, suggestion_id],
        )
        if result.rowcount != 1:
            raise SuggestionError("This suggestion has already been reviewed.")
        write_conn.commit()
    except Exception:
        write_conn.rollback()
        raise
    finally:
        write_conn.close()
    return {"id": suggestion_id, "status": "approved" if approve else "rejected",
            "channel_id": channel_id, "run_id": run_id}
