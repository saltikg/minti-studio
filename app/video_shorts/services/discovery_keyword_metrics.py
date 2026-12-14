from __future__ import annotations

from typing import Any

from app.video_shorts.services.db import table_columns


def ensure_discovery_keyword_unique_results(conn) -> bool:
    """Add the exact unique-result denominator and backfill legacy rows."""
    stats_columns = table_columns(conn, "discovery_run_keyword_stats")
    if not stats_columns or "unique_results" in stats_columns:
        return False
    conn.execute("ALTER TABLE discovery_run_keyword_stats ADD COLUMN unique_results INTEGER")
    conn.execute(
        "UPDATE discovery_run_keyword_stats SET unique_results=raw_results WHERE unique_results IS NULL"
    )
    return True


def load_discovery_keyword_metrics(conn) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
    """Return latest per-keyword metrics and last-10 summaries by keyword group."""
    stats_columns = table_columns(conn, "discovery_run_keyword_stats")
    queue_columns = table_columns(conn, "keyword_queue")
    if not stats_columns or "keyword_group" not in queue_columns:
        return {}, []
    unique_sql = "s.unique_results" if "unique_results" in stats_columns else "s.raw_results"
    rows = conn.execute(
        f"""
        SELECT s.keyword_queue_id, s.keyword, {unique_sql} AS unique_results,
               s.new_candidates, s.icp_fit, s.run_started_at, s.id,
               COALESCE(q.keyword_group, '') AS keyword_group
        FROM discovery_run_keyword_stats s
        LEFT JOIN keyword_queue q ON q.id = s.keyword_queue_id
        ORDER BY s.run_started_at DESC NULLS LAST, s.id DESC
        """
    ).fetchall()
    latest_by_queue_id: dict[int, dict[str, Any]] = {}
    group_rows: dict[str, list[dict[str, Any]]] = {}
    group_seen: dict[str, set[str]] = {}
    for row in rows:
        queue_id = int(row[0]) if row[0] is not None else None
        keyword = str(row[1] or "").strip()
        unique_results = int(row[2] or 0)
        new_channels = int(row[3] or 0)
        icp_new = int(row[4] or 0)
        metric = {
            "unique_results": unique_results,
            "new_channels": new_channels,
            "new_rate": round((new_channels / unique_results) * 100, 1) if unique_results else 0.0,
            "icp_new": icp_new,
        }
        if queue_id is not None and queue_id not in latest_by_queue_id:
            latest_by_queue_id[queue_id] = metric
        group = str(row[7] or "").strip()
        if not group:
            continue
        identity = str(queue_id) if queue_id is not None else keyword.casefold()
        seen = group_seen.setdefault(group, set())
        selected = group_rows.setdefault(group, [])
        if identity in seen or len(selected) >= 10:
            continue
        seen.add(identity)
        selected.append(metric)
    summaries: list[dict[str, Any]] = []
    for group in sorted(group_rows, key=str.casefold):
        selected = group_rows[group]
        if not selected:
            continue
        avg_new_rate = sum(float(item["new_rate"]) for item in selected) / len(selected)
        avg_icp_new = sum(int(item["icp_new"]) for item in selected) / len(selected)
        summaries.append(
            {
                "keyword_group": group,
                "sample_size": len(selected),
                "avg_new_rate": round(avg_new_rate, 1),
                "avg_icp_new": round(avg_icp_new, 1),
                "saturated": avg_new_rate < 15 and avg_icp_new < 2,
            }
        )
    return latest_by_queue_id, summaries
