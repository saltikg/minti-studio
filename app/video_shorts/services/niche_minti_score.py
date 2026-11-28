from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any

from app.video_shorts.config import _openai_client
from app.video_shorts.services.db import get_db, get_db_readonly, table_columns
from app.video_shorts.services.niche_outliers import (
    customer_visible_outlier_rows,
    load_latest_niche_outliers,
)
from app.video_shorts.services.niches import final_niche_pool, load_niche_snapshot
from app.video_shorts.services.video_metrics import SNAPSHOT_TABLE


MATCH_TABLE = "niche_minti_trend_matches"
MATCH_MODEL = "gpt-4.1-mini"


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _percentile(value: float, population: list[float]) -> float:
    """Inclusive 0–100 percentile rank, with tied values assigned their average rank."""
    if len(population) <= 1:
        return 50.0
    lower = sum(item < value for item in population)
    equal = sum(item == value for item in population)
    average_zero_based_rank = lower + (equal - 1) / 2
    return 100.0 * average_zero_based_rank / (len(population) - 1)


def _score_label(score: int) -> tuple[str, str]:
    if score >= 80:
        return "Top performer", "top"
    if score >= 50:
        return "Solid", "solid"
    return "Below your usual", "below"


def score_platform(rows: list[dict[str, Any]], as_of: date, platform: str) -> dict[str, Any]:
    normalized = []
    for raw in rows:
        published = _as_date(raw.get("published_at"))
        if not published:
            continue
        age_days = (as_of - published).days
        if age_days < 0 or age_days > 90:
            continue
        views = max(0, int(raw.get("views") or 0))
        likes = None if raw.get("likes") is None else max(0, int(raw["likes"]))
        comments = None if raw.get("comments") is None else max(0, int(raw["comments"]))
        engagement = (
            (likes + comments) / views
            if views and likes is not None and comments is not None
            else None
        )
        normalized.append({
            **raw,
            "platform": platform,
            "published_at": published,
            "posted_display": published.strftime("%b %d").replace(" 0", " "),
            "age_days": age_days,
            "views": views,
            "views_display": f"{views:,}",
            "likes": likes,
            "comments": comments,
            "engagement": engagement,
            "engagement_display": f"{engagement * 100:.1f}%" if engagement is not None else "—",
        })
    reference = [row for row in normalized if 7 <= row["age_days"] <= 90]
    recent = [row for row in normalized if row["age_days"] <= 30]
    enough = len(reference) >= 5
    view_values = [float(row["views"]) for row in reference]
    engagement_values = [float(row["engagement"]) for row in reference if row["engagement"] is not None]
    for row in recent:
        if row["age_days"] < 7:
            row.update({"status": "measuring", "score": None, "score_label": "Measuring…"})
            continue
        if not enough:
            row.update({"status": "not_enough", "score": None, "score_label": "Not enough data"})
            continue
        views_pct = _percentile(float(row["views"]), view_values)
        engagement_pct = (
            _percentile(float(row["engagement"]), engagement_values)
            if row["engagement"] is not None and engagement_values
            else None
        )
        score = int(round(views_pct))
        label, score_class = _score_label(score)
        row.update({
            "status": "scored",
            "views_pct": views_pct,
            "engagement_pct": engagement_pct,
            "strong_engagement": engagement_pct is not None and engagement_pct >= 75,
            "score": score,
            "score_label": label,
            "score_class": score_class,
        })
    recent.sort(key=lambda row: (row["published_at"], row["views"]), reverse=True)
    scored = [row for row in recent if row.get("status") == "scored"]
    measuring = [row for row in recent if row.get("status") == "measuring"]
    return {
        "platform": platform,
        "platform_name": "YouTube" if platform == "youtube" else "Instagram",
        "enough": enough,
        "reference_count": len(reference),
        "rows": recent,
        "scored_count": len(scored),
        "measuring_count": len(measuring),
        "avg_score": int(round(sum(row["score"] for row in scored) / len(scored))) if scored else None,
        "top_performers": sum(int(row["score"]) >= 80 for row in scored),
        "strong_engagement_count": sum(bool(row.get("strong_engagement")) for row in scored),
        "trend_count": sum(bool(row.get("trend_match")) for row in scored),
    }


def _metric_rows(conn: Any, brand_id: str) -> tuple[date | None, list[dict[str, Any]]]:
    if not table_columns(conn, SNAPSHOT_TABLE):
        return None, []
    result = conn.execute(
        f"""
        WITH ranked AS (
            SELECT snapshot_date,effective_at,channel_type,video_id,video_title,views,likes,comments,
                   MIN(snapshot_date) OVER (PARTITION BY channel_type,video_id) AS first_seen,
                   ROW_NUMBER() OVER (
                       PARTITION BY channel_type,video_id ORDER BY snapshot_date DESC,effective_at DESC
                   ) AS row_number
            FROM {SNAPSHOT_TABLE}
            WHERE CAST(brand_id AS VARCHAR)=CAST(? AS VARCHAR)
              AND channel_type IN ('youtube','instagram')
        )
        SELECT snapshot_date,effective_at,channel_type,video_id,video_title,views,likes,comments,first_seen
        FROM ranked WHERE row_number=1
        """,
        [brand_id],
    )
    rows = [{
        "snapshot_date": row[0], "snapshot_at": row[1], "platform": str(row[2]), "video_id": str(row[3]),
        "title": str(row[4] or "Untitled Short"), "views": row[5], "likes": row[6],
        "comments": row[7], "published_at": row[8],
    } for row in result.fetchall()]
    if not rows:
        return None, []
    as_of = max(item for item in (_as_date(row["snapshot_date"]) for row in rows) if item)
    by_key = {(row["platform"], row["video_id"]): row for row in rows}

    if table_columns(conn, "shorts_generated_videos"):
        generated = conn.execute(
            """SELECT youtube_video_id,instagram_media_id,generated_title,
                      youtube_published_at,instagram_published_at,published_at,planned_publish_at
               FROM shorts_generated_videos WHERE CAST(brand_id AS VARCHAR)=CAST(? AS VARCHAR)""",
            [brand_id],
        ).fetchall()
        for yt_id, ig_id, title, yt_at, ig_at, published_at, planned_at in generated:
            for platform, video_id, platform_at in (
                ("youtube", yt_id, yt_at), ("instagram", ig_id, ig_at),
            ):
                item = by_key.get((platform, str(video_id or "")))
                if not item:
                    continue
                item["published_at"] = _as_date(platform_at) or _as_date(published_at) or _as_date(planned_at) or item["published_at"]
                if title:
                    item["title"] = str(title)

    if table_columns(conn, "shorts_ai_videos"):
        for video_id, title, published_at, planned_at in conn.execute(
            """SELECT youtube_video_id,title,youtube_published_at,youtube_publish_at
               FROM shorts_ai_videos WHERE CAST(brand_id AS VARCHAR)=CAST(? AS VARCHAR)
                 AND TRIM(COALESCE(youtube_video_id,''))<>''""",
            [brand_id],
        ).fetchall():
            item = by_key.get(("youtube", str(video_id or "")))
            if item:
                item["published_at"] = _as_date(published_at) or _as_date(planned_at) or item["published_at"]
                if title:
                    item["title"] = str(title)

    if table_columns(conn, "shorts_instagram_queue"):
        for video_id, title, published_at, permalink, views, likes, comments, updated_at in conn.execute(
            """SELECT instagram_media_id,plan_title,published_at,permalink,
                      views,like_count,comment_count,updated_at
               FROM shorts_instagram_queue WHERE CAST(brand_id AS VARCHAR)=CAST(? AS VARCHAR)
                 AND status='published' AND TRIM(COALESCE(instagram_media_id,''))<>''""",
            [brand_id],
        ).fetchall():
            item = by_key.get(("instagram", str(video_id or "")))
            if item:
                item["published_at"] = _as_date(published_at) or item["published_at"]
                item["url"] = str(permalink or "")
                if title:
                    item["title"] = str(title)
                queue_at = _as_datetime(updated_at)
                snapshot_at = _as_datetime(item.get("snapshot_at"))
                if queue_at and (not snapshot_at or queue_at > snapshot_at):
                    item["views"] = views
                    item["likes"] = likes
                    item["comments"] = comments
                    item["snapshot_at"] = queue_at
                    as_of = max(as_of, queue_at.date())
    for row in rows:
        if row["platform"] == "youtube":
            row["url"] = f"https://youtube.com/shorts/{row['video_id']}"
    return as_of, rows


def _current_themes(conn: Any, niche_id: Any) -> tuple[str, list[str]]:
    if not table_columns(conn, "niche_outlier_shorts"):
        return "", []
    latest = conn.execute(
        """SELECT MAX(cohort_start) FROM niche_outlier_shorts
           WHERE niche_id=? AND signal_type='weekly' AND cohort_start IS NOT NULL""",
        [niche_id],
    ).fetchone()
    cohort_start = str(latest[0]) if latest and latest[0] else ""
    if not cohort_start:
        return "", []
    _as_of, outliers = load_latest_niche_outliers(
        conn, niche_id, cohort_start=cohort_start, signal_type="weekly"
    )
    niche_row = conn.execute("SELECT slug FROM niches WHERE id=? LIMIT 1", [niche_id]).fetchone()
    niche_slug = str(niche_row[0] or "") if niche_row else ""
    niche, pool_rows = load_niche_snapshot(conn, niche_slug)
    if not niche:
        return cohort_start, []
    pool_ids = {
        str(row.get("youtube_channel_id") or "")
        for row in final_niche_pool(pool_rows, clinicians_only=False, niche=niche)
    }
    winners = customer_visible_outlier_rows(
        [row for row in outliers if str(row.get("youtube_channel_id") or "") in pool_ids],
        views_floor=int(niche.get("shorts_views_floor") or 10_000),
    )
    theme_counts: dict[str, int] = {}
    for winner in winners:
        theme = str(winner.get("theme_label") or "").strip()
        if theme:
            theme_counts[theme] = theme_counts.get(theme, 0) + 1
    themes = sorted(theme for theme, count in theme_counts.items() if count >= 2)
    return cohort_start, themes


def load_brand_minti_scores(conn: Any, brand_id: str, niche_id: Any) -> dict[str, Any]:
    as_of, rows = _metric_rows(conn, brand_id)
    cohort_start, _themes = _current_themes(conn, niche_id)
    matches = {}
    if cohort_start and table_columns(conn, MATCH_TABLE):
        match_columns = table_columns(conn, MATCH_TABLE)
        detail_sql = (
            ",confidence,reason,evidence"
            if {"confidence", "reason", "evidence"}.issubset(match_columns)
            else ",NULL,NULL,NULL"
        )
        for platform, video_id, matched, theme, confidence, reason, evidence in conn.execute(
            f"""SELECT platform,video_id,matched,theme_label{detail_sql} FROM {MATCH_TABLE}
                WHERE CAST(brand_id AS VARCHAR)=CAST(? AS VARCHAR) AND niche_id=? AND cohort_start=?""",
            [brand_id, niche_id, cohort_start],
        ).fetchall():
            valid_theme = str(theme or "") in _themes
            matches[(str(platform), str(video_id))] = (
                bool(matched) and valid_theme, str(theme or "") if valid_theme else "",
                confidence, str(reason or ""), str(evidence or ""),
            )
    for row in rows:
        matched, theme, confidence, reason, evidence = matches.get(
            (row["platform"], row["video_id"]), (False, "", None, "", "")
        )
        row["trend_match"] = matched
        row["trend_theme"] = theme
        row["trend_confidence"] = confidence
        row["trend_reason"] = reason
        row["trend_evidence"] = evidence
    effective_date = as_of or date.today()
    platforms = [
        score_platform([row for row in rows if row["platform"] == platform], effective_date, platform)
        for platform in ("youtube", "instagram")
    ]
    return {"as_of": effective_date.isoformat(), "platforms": platforms}


def _usage_cost(response: Any) -> tuple[int, int, float]:
    usage = getattr(response, "usage", None)
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or getattr(usage, "output_tokens", 0) or 0)
    return input_tokens, output_tokens, (input_tokens * 0.40 + output_tokens * 1.60) / 1_000_000


def _classified_theme(item: dict[str, Any], themes: list[str]) -> str:
    try:
        index = int(item.get("theme_index", -1))
    except (TypeError, ValueError):
        return ""
    return themes[index] if 0 <= index < len(themes) else ""


def _classified_match(item: dict[str, Any], themes: list[str]) -> dict[str, Any]:
    theme = _classified_theme(item, themes)
    try:
        confidence = float(item.get("confidence", 0) or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    reason = str(item.get("reason") or "").strip()
    evidence = str(item.get("evidence") or "").strip()
    matched = bool(theme and confidence >= 0.85 and reason and evidence)
    return {
        "matched": matched,
        "theme": theme if matched else "",
        "confidence": confidence,
        "reason": reason,
        "evidence": evidence,
    }


def refresh_niche_trend_matches(*, client: Any = None, force: bool = False) -> dict[str, Any]:
    selected_client = client or _openai_client
    if selected_client is None:
        return {"items": 0, "skipped": "OpenAI client is not configured"}
    conn = get_db_readonly()
    try:
        if not table_columns(conn, MATCH_TABLE):
            return {"items": 0, "skipped": "migration not applied"}
        latest_run = conn.execute(f"SELECT MAX(computed_at) FROM {MATCH_TABLE}").fetchone()
        if not force and latest_run and _as_date(latest_run[0]) == date.today():
            return {"items": 0, "skipped": "already refreshed today"}
        brands = conn.execute(
            """SELECT CAST(id AS VARCHAR),niche_id FROM shorts_brands
               WHERE niche_id IS NOT NULL ORDER BY CAST(id AS VARCHAR)"""
        ).fetchall()
        payload_items = []
        for brand_id, niche_id in brands:
            cohort_start, themes = _current_themes(conn, niche_id)
            if not cohort_start or not themes:
                continue
            as_of, metric_rows = _metric_rows(conn, str(brand_id))
            if not as_of:
                continue
            for row in metric_rows:
                published = _as_date(row.get("published_at"))
                if not published or not 0 <= (as_of - published).days <= 30:
                    continue
                item_id = f"{brand_id}:{row['platform']}:{row['video_id']}"
                payload_items.append({
                    "item_id": item_id, "brand_id": str(brand_id), "niche_id": str(niche_id),
                    "cohort_start": cohort_start, "platform": row["platform"],
                    "video_id": row["video_id"], "title": row["title"], "themes": themes,
                })
    finally:
        conn.close()
    if not payload_items:
        return {"items": 0, "skipped": "no recent videos or cohort themes"}
    niche_themes = {}
    compact_items = []
    for index, item in enumerate(payload_items):
        niche_themes[item["niche_id"]] = item["themes"]
        compact_items.append({"i": index, "niche": item["niche_id"], "title": item["title"]})
    response = selected_client.chat.completions.create(
        model=MATCH_MODEL,
        temperature=0,
        max_tokens=max(500, len(payload_items) * 55),
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": (
                "For every indexed Short title, decide whether it covers the same specific topic as one current "
                "niche theme. A shared emotion, moral value, broad subject, or format is not a match. For example, "
                "Vefa does not match Uyurken sevap kazanma. Return compact JSON only as "
                "{\"items\":[{\"i\":0,\"theme_index\":2,\"confidence\":0.96,"
                "\"reason\":\"same specific claim\",\"evidence\":\"short title evidence\"}]}. "
                "Use theme_index -1 and low confidence when none matches. Reason and evidence must each be short. "
                "Return every item index exactly once; theme_index is zero-based in that niche's list."
            )},
            {"role": "user", "content": json.dumps(
                {"themes_by_niche": niche_themes, "items": compact_items}, ensure_ascii=False
            )},
        ],
    )
    content = response.choices[0].message.content if response.choices else ""
    parsed = json.loads(str(content or "{}"))
    classified = {}
    for item in (parsed.get("items") or []):
        if not isinstance(item, dict):
            continue
        try:
            classified[int(item.get("i"))] = item
        except (TypeError, ValueError):
            continue
    conn = get_db()
    try:
        for index, source in enumerate(payload_items):
            match = _classified_match(classified.get(index) or {}, source["themes"])
            conn.execute(
                f"""INSERT INTO {MATCH_TABLE}
                    (brand_id,niche_id,cohort_start,platform,video_id,matched,theme_label,
                     confidence,reason,evidence,computed_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT (brand_id,niche_id,cohort_start,platform,video_id)
                    DO UPDATE SET matched=EXCLUDED.matched,theme_label=EXCLUDED.theme_label,
                                  confidence=EXCLUDED.confidence,reason=EXCLUDED.reason,
                                  evidence=EXCLUDED.evidence,
                                  computed_at=CURRENT_TIMESTAMP""",
                [source["brand_id"], source["niche_id"], source["cohort_start"], source["platform"],
                 source["video_id"], match["matched"], match["theme"], match["confidence"],
                 match["reason"], match["evidence"]],
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    input_tokens, output_tokens, cost = _usage_cost(response)
    return {"items": len(payload_items), "input_tokens": input_tokens, "output_tokens": output_tokens,
            "llm_cost_usd": cost}
