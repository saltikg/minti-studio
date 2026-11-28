from __future__ import annotations

import calendar
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from app.video_shorts.config import _openai_client
from app.video_shorts.services.brand_niches import brand_publishing_channel_id
from app.video_shorts.services.db import get_db, get_db_readonly, table_columns
from app.video_shorts.services.niche_definitions import definition_prompt, load_niche_definition
from app.video_shorts.services.niche_minti_score import _metric_rows, score_platform
from app.video_shorts.services.niche_outliers import (
    _is_excluded_short,
    _load_manifest,
    _parse_timestamp,
    refresh_niche_outlier_cache,
)
from app.video_shorts.services.niches import final_niche_pool, load_niche_snapshot


PACIFIC = ZoneInfo("America/Los_Angeles")
SNAPSHOT_TABLE = "niche_month_end_snapshots"
WINNERS_TABLE = "niche_monthly_winners"
PERIOD_SNAPSHOT_TABLE = "niche_report_period_snapshots"
TOPIC_MODEL = "gpt-4.1-mini"


def _month_start(value: date) -> date:
    if isinstance(value, datetime):
        value = value.date()
    return value.replace(day=1)


def _previous_month(value: date) -> date:
    return (value.replace(day=1) - timedelta(days=1)).replace(day=1)


def _month_end(value: date) -> date:
    return date(value.year, value.month, calendar.monthrange(value.year, value.month)[1])


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    columns = [str(item[0]) for item in (result.description or [])]
    return [dict(zip(columns, row)) for row in result.fetchall()]


def _compact(value: Any) -> str:
    number = int(value or 0)
    for divisor, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if abs(number) >= divisor:
            rendered = f"{number / divisor:.1f}".rstrip("0").rstrip(".")
            return rendered + suffix
    return f"{number:,}"


def _display_title(value: Any) -> str:
    original = " ".join(str(value or "").split())
    cleaned = re.sub(r"#[\w-]+", " ", original, flags=re.UNICODE)
    return " ".join(cleaned.split()).rstrip(" .,:;!?-–—|/") or original


def _classify_candidates(niche_id: Any, candidates: list[dict[str, Any]]) -> dict[str, Any]:
    if not candidates:
        return {"input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.0}
    if _openai_client is None:
        raise RuntimeError("OpenAI client is required to classify monthly niche winners")
    conn = get_db_readonly()
    try:
        definition = load_niche_definition(conn, niche_id=niche_id)
    finally:
        conn.close()
    if not definition:
        raise RuntimeError("Stored niche definition is required for monthly winners")
    response = _openai_client.chat.completions.create(
        model=TOPIC_MODEL,
        temperature=0,
        max_tokens=max(500, len(candidates) * 50),
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": (
                "Classify every Short title against the supplied niche definition. Core and adjacent topics "
                "count; unrelated lifestyle or entertainment does not. Return JSON only as "
                "{\"items\":[{\"video_id\":\"id\",\"in_category\":true}]}. Return every video_id once."
            )},
            {"role": "user", "content": json.dumps({
                "definition": definition_prompt(definition),
                "shorts": [{"video_id": row["video_id"], "title": row["title"]} for row in candidates],
            }, ensure_ascii=False)},
        ],
    )
    raw = response.choices[0].message.content if response.choices else "{}"
    parsed = json.loads(raw or "{}")
    decisions = {
        str(item.get("video_id") or ""): item.get("in_category") is True
        for item in (parsed.get("items") or []) if isinstance(item, dict)
    }
    if set(decisions) != {str(row["video_id"]) for row in candidates}:
        raise RuntimeError("Monthly winner topic classifier returned an incomplete result")
    for row in candidates:
        row["in_category"] = decisions[row["video_id"]]
    usage = getattr(response, "usage", None)
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    return {"input_tokens": input_tokens, "output_tokens": output_tokens,
            "estimated_cost_usd": (input_tokens * .40 + output_tokens * 1.60) / 1_000_000}


def ensure_schema(conn: Any) -> None:
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {SNAPSHOT_TABLE} (
            brand_id VARCHAR NOT NULL, report_month DATE NOT NULL,
            snapshot_date DATE NOT NULL, niche_id VARCHAR NOT NULL,
            rank INTEGER, pool_size INTEGER NOT NULL DEFAULT 0,
            subscribers BIGINT, next_milestone_rank INTEGER,
            next_milestone_subscribers BIGINT, next_milestone_gap BIGINT,
            youtube_avg_score INTEGER, instagram_avg_score INTEGER,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (brand_id, report_month)
        )"""
    )
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {WINNERS_TABLE} (
            niche_id VARCHAR NOT NULL, report_month DATE NOT NULL,
            youtube_channel_id VARCHAR NOT NULL, channel_name VARCHAR,
            video_id VARCHAR NOT NULL, title VARCHAR NOT NULL,
            published_at TIMESTAMP NOT NULL, duration_s INTEGER NOT NULL,
            views BIGINT NOT NULL, baseline DOUBLE PRECISION NOT NULL,
            ratio DOUBLE PRECISION NOT NULL, in_category BOOLEAN NOT NULL DEFAULT TRUE,
            possibly_promoted BOOLEAN NOT NULL DEFAULT FALSE,
            computed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (niche_id, report_month, video_id)
        )"""
    )
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {PERIOD_SNAPSHOT_TABLE} (
            brand_id VARCHAR NOT NULL, period_start DATE NOT NULL, period_end DATE NOT NULL,
            snapshot_date DATE NOT NULL, niche_id VARCHAR NOT NULL, rank INTEGER,
            pool_size INTEGER NOT NULL DEFAULT 0, subscribers BIGINT,
            next_milestone_rank INTEGER, next_milestone_subscribers BIGINT,
            next_milestone_gap BIGINT, youtube_avg_score INTEGER,
            instagram_avg_score INTEGER, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (brand_id, period_start, period_end)
        )"""
    )


def _ranked_pool(conn: Any, niche_slug: str, snapshot_date: str = "") -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    niche, rows = load_niche_snapshot(conn, niche_slug, snapshot_date)
    if not niche:
        return None, []
    pool = sorted(
        final_niche_pool(rows, clinicians_only=False, niche=niche),
        key=lambda row: (-int(row.get("subscriber_count") or 0), str(row.get("title") or "").lower()),
    )
    return niche, pool


def _snapshot_for_month(conn: Any, niche_id: Any, report_month: date) -> str:
    end = _month_end(report_month).isoformat()
    row = conn.execute(
        "SELECT snapshot_date FROM niche_channels WHERE niche_id=? AND snapshot_date=? LIMIT 1",
        [niche_id, end],
    ).fetchone()
    if row and row[0]:
        return str(row[0])
    row = conn.execute(
        "SELECT MIN(snapshot_date) FROM niche_channels WHERE niche_id=? AND snapshot_date>?",
        [niche_id, end],
    ).fetchone()
    return str(row[0]) if row and row[0] else ""


def _snapshot_closest_to(conn: Any, niche_id: Any, target: date) -> str:
    rows = conn.execute(
        "SELECT DISTINCT snapshot_date FROM niche_channels WHERE CAST(niche_id AS VARCHAR)=?",
        [str(niche_id)],
    ).fetchall()
    dates = [date.fromisoformat(str(row[0])[:10]) for row in rows if row and row[0]]
    if not dates:
        return ""
    return min(dates, key=lambda value: (abs((value - target).days), value > target, value)).isoformat()


def _score_averages(conn: Any, brand_id: str, report_month: date) -> dict[str, int | None]:
    _latest, rows = _metric_rows(conn, brand_id)
    as_of = _month_end(report_month)
    result: dict[str, int | None] = {}
    for platform in ("youtube", "instagram"):
        scored = score_platform([row for row in rows if row["platform"] == platform], as_of, platform)
        in_month = [
            row for row in scored["rows"]
            if row.get("status") == "scored" and _month_start(row["published_at"]) == report_month
        ]
        result[platform] = (
            int(round(sum(int(row["score"]) for row in in_month) / len(in_month)))
            if in_month else None
        )
    return result


def seed_month_end_snapshots(report_month: date | None = None, *, as_of: date | None = None) -> dict[str, Any]:
    today = as_of or datetime.now(PACIFIC).date()
    month = _month_start(report_month or _previous_month(today))
    read_conn = get_db_readonly()
    try:
        brands = read_conn.execute(
            """SELECT CAST(id AS VARCHAR), CAST(niche_id AS VARCHAR), CAST(owner_user_id AS VARCHAR)
               FROM shorts_brands WHERE niche_id IS NOT NULL ORDER BY CAST(id AS VARCHAR)"""
        ).fetchall()
        payload = []
        for brand_id, niche_id, owner_user_id in brands:
            niche_row = read_conn.execute("SELECT slug FROM niches WHERE CAST(id AS VARCHAR)=?", [str(niche_id)]).fetchone()
            if not niche_row:
                continue
            selected_date = _snapshot_for_month(read_conn, niche_id, month)
            niche, pool = _ranked_pool(read_conn, str(niche_row[0]), selected_date)
            own_channel = brand_publishing_channel_id(read_conn, str(owner_user_id), str(brand_id))
            own_index = next((i for i, row in enumerate(pool) if str(row.get("youtube_channel_id") or "") == own_channel), None)
            rank = own_index + 1 if own_index is not None else None
            subscribers = int(pool[own_index].get("subscriber_count") or 0) if own_index is not None else None
            milestone_rank = rank - 10 if rank and rank > 10 else None
            milestone_subscribers = int(pool[milestone_rank - 1].get("subscriber_count") or 0) if milestone_rank else None
            averages = _score_averages(read_conn, str(brand_id), month)
            payload.append({
                "brand_id": str(brand_id), "niche_id": str(niche_id), "report_month": month,
                "snapshot_date": date.fromisoformat(str((niche or {}).get("snapshot_date") or today.isoformat())),
                "rank": rank, "pool_size": len(pool), "subscribers": subscribers,
                "milestone_rank": milestone_rank, "milestone_subscribers": milestone_subscribers,
                "gap": max(0, (milestone_subscribers or 0) - (subscribers or 0)) if milestone_rank else None,
                "youtube_avg": averages["youtube"], "instagram_avg": averages["instagram"],
            })
    finally:
        read_conn.close()
    write_conn = get_db()
    try:
        ensure_schema(write_conn)
        for item in payload:
            write_conn.execute(
                f"""INSERT INTO {SNAPSHOT_TABLE}
                    (brand_id,report_month,snapshot_date,niche_id,rank,pool_size,subscribers,
                     next_milestone_rank,next_milestone_subscribers,next_milestone_gap,
                     youtube_avg_score,instagram_avg_score,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT (brand_id,report_month) DO UPDATE SET
                     snapshot_date=excluded.snapshot_date,niche_id=excluded.niche_id,rank=excluded.rank,
                     pool_size=excluded.pool_size,subscribers=excluded.subscribers,
                     next_milestone_rank=excluded.next_milestone_rank,
                     next_milestone_subscribers=excluded.next_milestone_subscribers,
                     next_milestone_gap=excluded.next_milestone_gap,
                     youtube_avg_score=excluded.youtube_avg_score,
                     instagram_avg_score=excluded.instagram_avg_score,created_at=CURRENT_TIMESTAMP""",
                [item["brand_id"], item["report_month"], item["snapshot_date"], item["niche_id"],
                 item["rank"], item["pool_size"], item["subscribers"], item["milestone_rank"],
                 item["milestone_subscribers"], item["gap"], item["youtube_avg"], item["instagram_avg"]],
            )
        write_conn.commit()
    finally:
        write_conn.close()
    return {"report_month": month.isoformat(), "snapshot_date": today.isoformat(), "brands": len(payload)}


def run_month_end_snapshot_if_due(*, today: date | None = None) -> dict[str, Any] | None:
    current = today or datetime.now(PACIFIC).date()
    if current.day != 1 or datetime.now(PACIFIC).hour < 5:
        return None
    month = _previous_month(current)
    conn = get_db_readonly()
    try:
        exists = bool(table_columns(conn, SNAPSHOT_TABLE) and conn.execute(
            f"SELECT 1 FROM {SNAPSHOT_TABLE} WHERE report_month=? LIMIT 1", [month]
        ).fetchone())
    finally:
        conn.close()
    return None if exists else seed_month_end_snapshots(month, as_of=current)


def seed_report_period_snapshot(brand_id: str, period_start: date, period_end: date) -> dict[str, Any] | None:
    read_conn = get_db_readonly()
    try:
        brand = read_conn.execute(
            """SELECT CAST(b.niche_id AS VARCHAR),n.slug,CAST(b.owner_user_id AS VARCHAR)
               FROM shorts_brands b JOIN niches n ON CAST(n.id AS VARCHAR)=CAST(b.niche_id AS VARCHAR)
               WHERE CAST(b.id AS VARCHAR)=? AND b.niche_id IS NOT NULL LIMIT 1""",
            [brand_id],
        ).fetchone()
        if not brand:
            return None
        niche_id, niche_slug, owner_user_id = str(brand[0]), str(brand[1]), str(brand[2])
        selected_date = _snapshot_closest_to(read_conn, niche_id, period_end)
        _niche, pool = _ranked_pool(read_conn, niche_slug, selected_date)
        own_channel = brand_publishing_channel_id(read_conn, owner_user_id, brand_id)
        own_index = next((i for i, row in enumerate(pool) if str(row.get("youtube_channel_id") or "") == own_channel), None)
        rank = own_index + 1 if own_index is not None else None
        subscribers = int(pool[own_index].get("subscriber_count") or 0) if own_index is not None else None
        milestone_rank = rank - 10 if rank and rank > 10 else None
        milestone_subscribers = int(pool[milestone_rank - 1].get("subscriber_count") or 0) if milestone_rank else None
        scores = _load_best_shorts(read_conn, brand_id, period_start, period_end)
        averages = {item["name"]: item["average"] for item in scores["platforms"]}
    finally:
        read_conn.close()
    write_conn = get_db()
    try:
        ensure_schema(write_conn)
        write_conn.execute(
            f"""INSERT INTO {PERIOD_SNAPSHOT_TABLE}
                (brand_id,period_start,period_end,snapshot_date,niche_id,rank,pool_size,subscribers,
                 next_milestone_rank,next_milestone_subscribers,next_milestone_gap,
                 youtube_avg_score,instagram_avg_score,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT (brand_id,period_start,period_end) DO UPDATE SET
                 snapshot_date=excluded.snapshot_date,niche_id=excluded.niche_id,rank=excluded.rank,
                 pool_size=excluded.pool_size,subscribers=excluded.subscribers,
                 next_milestone_rank=excluded.next_milestone_rank,
                 next_milestone_subscribers=excluded.next_milestone_subscribers,
                 next_milestone_gap=excluded.next_milestone_gap,
                 youtube_avg_score=excluded.youtube_avg_score,
                 instagram_avg_score=excluded.instagram_avg_score,created_at=CURRENT_TIMESTAMP""",
            [brand_id, period_start, period_end, selected_date or period_end, niche_id, rank, len(pool),
             subscribers, milestone_rank, milestone_subscribers,
             max(0, (milestone_subscribers or 0) - (subscribers or 0)) if milestone_rank else None,
             averages.get("YouTube"), averages.get("Instagram")],
        )
        write_conn.commit()
    finally:
        write_conn.close()
    return {"brand_id": brand_id, "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(), "snapshot_date": selected_date}


def run_report_period_snapshots_if_due(*, today: date | None = None) -> dict[str, Any] | None:
    current = today or datetime.now(PACIFIC).date()
    conn = get_db_readonly()
    try:
        columns = table_columns(conn, "autopilot_monthly_reports")
        if not {"period_start", "period_end"}.issubset(columns):
            return None
        has_snapshots = bool(table_columns(conn, PERIOD_SNAPSHOT_TABLE))
        query = """SELECT CAST(r.brand_id AS VARCHAR),r.period_start,r.period_end
                   FROM autopilot_monthly_reports r WHERE r.period_end=?"""
        if has_snapshots:
            query += f""" AND NOT EXISTS (
                SELECT 1 FROM {PERIOD_SNAPSHOT_TABLE} s
                WHERE CAST(s.brand_id AS VARCHAR)=CAST(r.brand_id AS VARCHAR)
                  AND s.period_start=r.period_start AND s.period_end=r.period_end
            )"""
        rows = conn.execute(query, [current]).fetchall()
    finally:
        conn.close()
    seeded = [seed_report_period_snapshot(str(row[0]), row[1], row[2]) for row in rows]
    return {"period_end": current.isoformat(), "brands": len([item for item in seeded if item])} if rows else None


def backfill_monthly_winners(niche_slug: str, report_month: date, *, as_of: date | None = None) -> dict[str, Any]:
    month = _month_start(report_month)
    measured = as_of or datetime.now(PACIFIC).date()
    try:
        manifest = _load_manifest(niche_slug, measured)
        cached_quota = manifest.get("quota") or {}
        refresh = {
            "niche": niche_slug, "as_of": measured.isoformat(), "units_used": 0,
            "calls": {}, "cache_hit": True,
            "original_units_used": int(cached_quota.get("units_used") or 0),
        }
    except Exception:
        refresh = refresh_niche_outlier_cache(niche_slug, measured)
        manifest = _load_manifest(niche_slug, measured)
    read_conn = get_db_readonly()
    try:
        niche, pool = _ranked_pool(read_conn, niche_slug)
    finally:
        read_conn.close()
    if not niche:
        return {**refresh, "winners": 0}
    pool_by_id = {str(row.get("youtube_channel_id") or ""): row for row in pool}
    videos = manifest.get("videos") or {}
    measured_at = datetime.combine(measured, time.min, tzinfo=PACIFIC)
    baseline_start = measured_at - timedelta(days=60)
    baseline_end = measured_at - timedelta(days=7)
    candidates = []
    for channel_id, uploads in (manifest.get("uploads") or {}).items():
        if channel_id not in pool_by_id:
            continue
        normalized = []
        for upload in uploads or []:
            published = _parse_timestamp(upload.get("published_at"))
            details = videos.get(upload.get("video_id")) or {}
            duration = details.get("duration_s")
            views = details.get("views")
            if published is None or duration is None or views is None or int(duration) > 180:
                continue
            if _is_excluded_short(upload.get("title"), int(duration)):
                continue
            normalized.append({**upload, **details, "published": published.astimezone(PACIFIC)})
        baseline_rows = [row for row in normalized if baseline_start <= row["published"] < baseline_end]
        if len(baseline_rows) < 3:
            continue
        usual = float(median(int(row["views"]) for row in baseline_rows))
        if usual <= 0:
            continue
        for row in normalized:
            if _month_start(row["published"].date()) != month:
                continue
            views = int(row["views"])
            likes = row.get("likes")
            comments = row.get("comments")
            engagement = ((int(likes or 0) + int(comments or 0)) / views) if views else 0
            baseline_engagement_values = [
                (int(item.get("likes") or 0) + int(item.get("comments") or 0)) / int(item["views"])
                for item in baseline_rows if int(item["views"])
            ]
            usual_engagement = median(baseline_engagement_values) if baseline_engagement_values else 0
            promoted = bool(usual_engagement and engagement < usual_engagement / 3)
            ratio = views / usual
            if views < int(niche.get("shorts_views_floor") or 10_000) or promoted:
                continue
            candidates.append({
                "channel_id": channel_id, "channel_name": str(pool_by_id[channel_id].get("title") or ""),
                "video_id": row["video_id"], "title": row.get("title") or "Untitled Short",
                "published_at": row["published"].astimezone(timezone.utc), "duration": int(row["duration_s"]),
                "views": views, "baseline": usual, "ratio": ratio,
            })
    candidates.sort(key=lambda row: (-row["ratio"], -row["views"], row["video_id"]))
    channel_candidates, seen = [], set()
    for row in candidates:
        if row["channel_id"] in seen:
            continue
        seen.add(row["channel_id"])
        channel_candidates.append(row)
    topic_usage = _classify_candidates(niche["id"], channel_candidates)
    winners = []
    for row in channel_candidates:
        if not row.get("in_category"):
            continue
        winners.append(row)
    conn = get_db()
    try:
        ensure_schema(conn)
        conn.execute(f"DELETE FROM {WINNERS_TABLE} WHERE niche_id=? AND report_month=?", [str(niche["id"]), month])
        for row in winners:
            conn.execute(
                f"""INSERT INTO {WINNERS_TABLE}
                    (niche_id,report_month,youtube_channel_id,channel_name,video_id,title,published_at,
                     duration_s,views,baseline,ratio,in_category,possibly_promoted,computed_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,TRUE,FALSE,CURRENT_TIMESTAMP)""",
                [str(niche["id"]), month, row["channel_id"], row["channel_name"], row["video_id"],
                 row["title"], row["published_at"], row["duration"], row["views"], row["baseline"], row["ratio"]],
            )
        conn.commit()
    finally:
        conn.close()
    return {**refresh, "winners": len(winners), "report_month": month.isoformat(),
            "topic_classification": topic_usage}


def _load_best_shorts(conn: Any, brand_id: str, period_start: date, period_end: date) -> dict[str, Any]:
    _latest, rows = _metric_rows(conn, brand_id)
    as_of = period_end
    platforms = []
    for platform in ("youtube", "instagram"):
        scored = score_platform([row for row in rows if row["platform"] == platform], as_of, platform)
        month_rows = [
            row for row in scored["rows"]
            if period_start <= row["published_at"] <= period_end and row.get("status") == "scored"
        ]
        month_rows.sort(key=lambda row: (int(row["score"]), int(row["views"])), reverse=True)
        platforms.append({
            "name": scored["platform_name"], "count": len(month_rows),
            "average": int(round(sum(int(row["score"]) for row in month_rows) / len(month_rows))) if month_rows else None,
            "best": month_rows[0] if month_rows else None,
        })
    scorable = sum(item["count"] for item in platforms)
    best_items = [(item["best"], item["name"]) for item in platforms if item["best"]]
    best = max(best_items, key=lambda item: (int(item[0]["score"]), int(item[0]["views"])), default=None)
    return {"enough": scorable >= 2, "platforms": platforms, "best": best[0] if best else None, "best_platform": best[1] if best else ""}


def load_monthly_niche_report(
    conn: Any, brand_id: str, period_start: date, period_end: date
) -> dict[str, Any] | None:
    brand = conn.execute(
        """SELECT CAST(b.niche_id AS VARCHAR),n.slug,n.name,CAST(b.owner_user_id AS VARCHAR)
           FROM shorts_brands b JOIN niches n ON CAST(n.id AS VARCHAR)=CAST(b.niche_id AS VARCHAR)
           WHERE CAST(b.id AS VARCHAR)=CAST(? AS VARCHAR) AND b.niche_id IS NOT NULL LIMIT 1""",
        [brand_id],
    ).fetchone()
    if not brand:
        return None
    niche_id, niche_slug, niche_name, owner_user_id = str(brand[0]), str(brand[1]), str(brand[2]), str(brand[3])
    selected_date = _snapshot_closest_to(conn, niche_id, period_end)
    _niche, pool = _ranked_pool(conn, niche_slug, selected_date)
    own_channel = brand_publishing_channel_id(conn, owner_user_id, brand_id)
    period_days = (period_end - period_start).days + 1
    previous_end = period_start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=period_days - 1)
    own_index = next((i for i, row in enumerate(pool) if str(row.get("youtube_channel_id") or "") == own_channel), None)
    place = None
    if own_index is not None:
        own_rank = own_index + 1
        ranks = sorted({1, max(1, own_rank - 10), own_rank - 1, own_rank, own_rank + 1})
        named_rows = []
        for rank in ranks:
            if not 1 <= rank <= len(pool) or len(named_rows) >= 4:
                continue
            row = pool[rank - 1]
            gap = max(0, int(row.get("subscriber_count") or 0) - int(pool[own_index].get("subscriber_count") or 0))
            named_rows.append({"rank": rank, "name": str(row.get("title") or "Untitled channel"),
                         "subscribers": _compact(row.get("subscriber_count")), "is_you": rank == own_rank,
                         "is_milestone": rank == max(1, own_rank - 10) and rank != own_rank,
                         "gap": f"+{gap:,} subscribers"})
        rows = []
        for index, row in enumerate(named_rows):
            if index and row["rank"] - named_rows[index - 1]["rank"] > 1:
                rows.append({"is_divider": True, "hidden_channels": row["rank"] - named_rows[index - 1]["rank"] - 1})
            rows.append(row)
        previous_date = _snapshot_closest_to(conn, niche_id, previous_end)
        prior_rank = None
        if previous_date:
            _previous_niche, previous_pool = _ranked_pool(conn, niche_slug, previous_date)
            previous_index = next(
                (i for i, row in enumerate(previous_pool) if str(row.get("youtube_channel_id") or "") == own_channel),
                None,
            )
            prior_rank = previous_index + 1 if previous_index is not None else None
        change = None if prior_rank is None else prior_rank - own_rank
        change_label = "" if change is None else ("no change" if change == 0 else (f"▲{change}" if change > 0 else f"▼{abs(change)}"))
        place = {"rank": own_rank, "total": len(pool), "rows": rows, "snapshot_date": selected_date,
                 "as_of_label": f"as of {date.fromisoformat(selected_date):%b %-d, %Y}" if selected_date else "",
                 "change": change, "change_label": change_label}
    winners = []
    if table_columns(conn, WINNERS_TABLE):
        winners = _dict_rows(conn.execute(
            f"""SELECT video_id,title,channel_name,views,ratio FROM (
                    SELECT video_id,title,channel_name,views,ratio,youtube_channel_id,
                           ROW_NUMBER() OVER (
                               PARTITION BY youtube_channel_id ORDER BY ratio DESC,views DESC
                           ) AS channel_rank
                    FROM {WINNERS_TABLE}
                    WHERE CAST(niche_id AS VARCHAR)=? AND CAST(published_at AS DATE) BETWEEN ? AND ?
                      AND in_category=TRUE AND possibly_promoted=FALSE
                ) ranked
                WHERE channel_rank=1 ORDER BY ratio DESC,views DESC LIMIT 3""",
            [niche_id, period_start, period_end],
        ))
    for row in winners:
        row.update({"title": _display_title(row["title"]), "views_display": _compact(row["views"]),
                    "ratio_display": f"{float(row['ratio']):.1f}× usual",
                    "thumbnail_url": f"https://i.ytimg.com/vi/{row['video_id']}/hqdefault.jpg"})
    best = _load_best_shorts(conn, brand_id, period_start, period_end)
    prior_best = _load_best_shorts(conn, brand_id, previous_start, previous_end)
    prior_avgs = {item["name"]: item["average"] for item in prior_best["platforms"]}
    for platform in best["platforms"]:
        prior = prior_avgs.get(platform["name"])
        platform["change"] = platform["average"] - int(prior) if platform["average"] is not None and prior is not None else None
    return {
        "niche_name": niche_name, "place": place, "winners": winners, "best": best,
        "period_start": period_start, "period_end": period_end,
        "period_label": f"{period_start:%b %-d} – {period_end:%b %-d, %Y}",
        "snapshot_date": selected_date,
    }
