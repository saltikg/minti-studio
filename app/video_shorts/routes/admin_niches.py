from __future__ import annotations

import json
import math
from collections import Counter
from datetime import datetime, timedelta

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for

from app.video_shorts import video_shorts_bp
from app.video_shorts.config import OUTREACH_MAX_SUBS
from app.video_shorts.routes.auth import require_admin
from app.video_shorts.services.db import get_db, get_db_readonly, table_columns
from app.video_shorts.services.niche_outliers import (
    list_niche_cohorts,
    load_latest_niche_outliers,
    niche_signal_windows,
)
from app.video_shorts.services.niche_weekly_ideas import load_admin_weekly_ideas
from app.video_shorts.services.niche_definitions import (
    parse_focus_options,
    parse_optional_focus_options,
    parse_optional_key_list,
    parse_topic_lines,
    update_niche_definition,
)
from app.video_shorts.services.niches import (
    OUTREACH_LABELS,
    apply_table_filters,
    attach_outreach_statuses,
    excluded_niche_rows,
    final_niche_pool,
    list_niches,
    load_niche_snapshot,
    load_snapshot_dates,
    near_miss_niche_rows,
    pool_kpis,
)
from app.video_shorts.services.niche_admin_seeds import add_niche_channels
from app.video_shorts.services.niche_channel_suggestions import (
    SuggestionError,
    decide_channel_suggestion,
    list_niche_suggestions,
)
from app.video_shorts.services.brand_owned_niches import (
    BrandNicheError,
    add_brand_niche_channel,
    clean_niche_name,
    create_brand_niche,
    enqueue_niche_build,
    list_customer_brands,
    remove_brand_niche_channel,
    niche_build_status,
    set_brand_niche_anchor,
)
from app.video_shorts.services.niche_identity import (
    NicheIdentityError,
    edit_niche_identity,
    import_niche_labels,
    label_counts,
    latest_niche_identity,
    list_niche_identity_versions,
    list_niche_labels,
)
from app.video_shorts.services.niche_judges import (
    NicheJudgeError,
    enqueue_judge_test,
    load_judge_dashboard,
)
from app.video_shorts.services.niche_candidate_discovery import (
    latest_growth_report,
    niche_daily_youtube_cap,
    niche_daily_youtube_used,
)
from app.video_shorts.services.niche_seed_suggestions import (
    SeedSuggestionError,
    suggest_niche_seeds,
)
from app.video_shorts.services.niche_auditor import (
    NicheAuditError, decide_approval,
    enqueue_audit,
    load_approval_queue,
    load_audit_dashboard,
    publish_blocked_audit,
    recommended_approval_rows,
)
from app.video_shorts.services.customer_niche import compact_number
from app.video_shorts.services.niche_policy import (
    ensure_niche_policy,
    set_sensitive_domain_override,
)
from app.video_shorts.services.niche_outreach_phase_a import (
    ManualNicheEmailError,
    load_niche_outreach_progress,
    save_manual_niche_email,
)


@video_shorts_bp.app_context_processor
def inject_admin_niche_navigation():
    if not request.path.startswith("/video_shorts/admin"):
        return {}
    conn = None
    try:
        conn = get_db_readonly()
        if not table_columns(conn, "niche_channel_suggestions"):
            count = 0
        else:
            row = conn.execute(
                "SELECT COUNT(*) FROM niche_channel_suggestions WHERE status='pending'"
            ).fetchone()
            count = int((row or [0])[0])
    except Exception:
        current_app.logger.exception("Could not load pending niche suggestion count")
        count = 0
    finally:
        if conn is not None:
            conn.close()
    return {"admin_niche_suggestion_pending_count": count}


def _niche_build_history_overview(conn) -> dict:
    """Read-only rollup for the admin niche-building explainer."""
    stages = ("input", "identity", "keywords", "search", "prefilter", "judges", "audit", "weekly")
    totals = {
        stage: {"samples": 0, "youtube_units": 0.0, "llm_cost_usd": 0.0, "duration_seconds": 0.0}
        for stage in stages
    }
    month_start = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = conn.execute(
        """SELECT niche_id,revision,report_json,created_at,youtube_units,llm_cost_usd,duration_seconds
             FROM niche_growth_runs
           WHERE status IN ('completed','failed') AND report_json IS NOT NULL"""
    ).fetchall() if table_columns(conn, "niche_growth_runs") else []
    logical_builds: dict[tuple[str, int], dict] = {}
    for niche_id, revision, raw_report, created_at, youtube_units, llm_cost, duration in rows:
        try:
            report = json.loads(raw_report) if isinstance(raw_report, str) else (raw_report or {})
        except (TypeError, ValueError, json.JSONDecodeError):
            report = {}
        build = logical_builds.setdefault((str(niche_id), int(revision)), {
            "youtube_units": 0.0, "llm_cost_usd": 0.0, "duration_seconds": 0.0,
            "search_units": 0.0,
        })
        build["youtube_units"] += float(youtube_units or 0)
        build["llm_cost_usd"] += float(llm_cost or 0)
        build["duration_seconds"] += float(duration or 0)
        query_count = len(report.get("queries") or []) + len(report.get("guest_searches") or [])
        if not query_count:
            keyword_found = int(((report.get("sources") or {}).get("keywords") or {}).get("found") or 0)
            query_count = math.ceil(keyword_found / 50) if keyword_found else 0
        build["search_units"] += min(float(youtube_units or 0), query_count * 100.0)
        flow = report.get("flow") or {}
        for stage in stages:
            if stage in {"keywords", "search", "prefilter", "judges", "audit"}:
                continue
            metric = flow.get(stage)
            if not isinstance(metric, dict):
                continue
            if not any(float(metric.get(field) or 0) for field in (
                "youtube_units", "llm_cost_usd", "duration_seconds",
            )):
                continue
            bucket = totals[stage]
            bucket["samples"] += 1
            for field in ("youtube_units", "llm_cost_usd", "duration_seconds"):
                bucket[field] += float(metric.get(field) or 0)

    judge_by_build: dict[tuple[str, int], dict] = {}
    if table_columns(conn, "niche_channel_judgments") and table_columns(conn, "niche_growth_runs"):
        judge_rows = conn.execute(
            """SELECT CAST(g.niche_id AS VARCHAR),g.revision,
                      COALESCE(SUM(j.cost_usd),0),COALESCE(SUM(j.latency_seconds),0),COUNT(*)
                 FROM niche_growth_runs g
                 JOIN niche_channel_judgments j ON j.run_id=g.judge_run_id
                WHERE g.status IN ('completed','failed')
                GROUP BY g.niche_id,g.revision"""
        ).fetchall()
        for niche_id, revision, cost, latency, count in judge_rows:
            key = (str(niche_id), int(revision))
            judge_by_build[key] = {
                "cost": float(cost or 0),
                # Stored channel latency is real measured work; divide by the configured
                # concurrency to approximate the elapsed judge stage wall time.
                "duration": float(latency or 0) / 5.0,
                "count": int(count or 0),
            }

    # Older builds predate flow instrumentation. Reconstruct their stage averages from
    # canonical run, judgment, and query records, grouped by logical build revision.
    for key, build in logical_builds.items():
        units = float(build["youtube_units"])
        if units <= 0 and float(build["llm_cost_usd"]) <= 0:
            continue
        search_units = min(units, float(build["search_units"]))
        prefilter_units = max(0.0, units - search_units)
        judge = judge_by_build.get(key, {"cost": 0.0, "duration": 0.0, "count": 0})
        judge_duration = min(float(build["duration_seconds"]), float(judge["duration"]))
        api_duration = max(0.0, float(build["duration_seconds"]) - judge_duration)
        api_units = search_units + prefilter_units
        search_duration = api_duration * search_units / api_units if api_units else 0.0
        prefilter_duration = api_duration - search_duration
        reconstructed = [
            ("search", search_units, 0.0, search_duration),
            ("prefilter", prefilter_units, 0.0, prefilter_duration),
            ("keywords", 0.0, max(0.0, float(build["llm_cost_usd"]) - float(judge["cost"])), 0.0),
        ]
        if int(judge["count"]):
            reconstructed.append(("judges", 0.0, float(judge["cost"]), judge_duration))
        for stage, stage_units, stage_cost, stage_duration in reconstructed:
            bucket = totals[stage]
            bucket["samples"] += 1
            bucket["youtube_units"] += stage_units
            bucket["llm_cost_usd"] += stage_cost
            bucket["duration_seconds"] += stage_duration

    if table_columns(conn, "niche_audit_runs"):
        audit_rows = conn.execute(
            """SELECT total_cost_usd,duration_seconds FROM niche_audit_runs
                WHERE scope='members' AND status='completed'"""
        ).fetchall()
        for cost, duration in audit_rows:
            totals["audit"]["samples"] += 1
            totals["audit"]["llm_cost_usd"] += float(cost or 0)
            totals["audit"]["duration_seconds"] += float(duration or 0)
    month_ai_cost = 0.0
    monthly_cost_sources = (
        ("niche_growth_runs", "llm_cost_usd", ""),
        ("niche_identity", "cost_usd", ""),
        ("niche_audit_runs", "total_cost_usd", ""),
        ("niche_judge_runs", "total_cost_usd", "AND run_type='test'"),
    )
    for table, cost_column, extra_where in monthly_cost_sources:
        if not table_columns(conn, table):
            continue
        row = conn.execute(
            f"""SELECT COALESCE(SUM({cost_column}),0) FROM {table}
                WHERE created_at>=? {extra_where}""",
            [month_start],
        ).fetchone()
        month_ai_cost += float((row or [0])[0] or 0)
    averages = {}
    for stage, bucket in totals.items():
        samples = int(bucket["samples"])
        averages[stage] = {
            "samples": samples,
            "youtube_units": bucket["youtube_units"] / samples if samples else None,
            "llm_cost_usd": bucket["llm_cost_usd"] / samples if samples else None,
            "duration_seconds": bucket["duration_seconds"] / samples if samples else None,
        }
    awaiting = 0
    if "approval_status" in table_columns(conn, "niche_channels"):
        awaiting = int((conn.execute(
            """SELECT COUNT(DISTINCT CAST(niche_id AS VARCHAR) || ':' || youtube_channel_id)
               FROM niche_channels
               WHERE approval_status='pending' AND audit_status IN ('passed','unsure')"""
        ).fetchone() or [0])[0] or 0)
    return {
        "stages": averages,
        "daily_used": niche_daily_youtube_used(),
        "daily_cap": niche_daily_youtube_cap(),
        "month_ai_cost": month_ai_cost,
        "awaiting_approval": awaiting,
    }


@video_shorts_bp.route("/admin/niches", methods=["GET"])
@require_admin
def admin_niches():
    legacy_slug = str(request.args.get("niche") or "").strip()
    if legacy_slug:
        legacy_tab = str(request.args.get("tab") or "").strip()
        tab_map = {
            "top_shorts": "working", "weekly_ideas": "ideas",
            "suggestions": "channels", "pool": "channels",
            "near_misses": "channels", "faceless_story": "channels", "excluded": "channels",
        }
        args = request.args.to_dict(flat=True)
        args.pop("niche", None)
        args["tab"] = tab_map.get(legacy_tab, "channels")
        if legacy_tab in {"near_misses", "faceless_story", "excluded"}:
            args["channel_view"] = legacy_tab
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=legacy_slug, **args), code=302)
    conn = get_db_readonly()
    try:
        niches = list_niches(conn)
        build_history = _niche_build_history_overview(conn)
        brand_rows = conn.execute(
            """SELECT CAST(niche_id AS VARCHAR),name FROM shorts_brands
               WHERE niche_id IS NOT NULL ORDER BY lower(name)"""
        ).fetchall()
        brands_by_niche: dict[str, list[str]] = {}
        for niche_id, brand_name in brand_rows:
            brands_by_niche.setdefault(str(niche_id), []).append(str(brand_name or "Brand"))
        build_state_ready = bool(table_columns(conn, "niche_build_state"))
        outlier_ready = bool(table_columns(conn, "niche_outlier_shorts"))
        for niche in niches:
            selected, snapshot_rows = load_niche_snapshot(conn, niche["slug"])
            pool = final_niche_pool(snapshot_rows, clinicians_only=False, niche=selected)
            niche["channel_count"] = len(pool)
            niche["minimum_channel_count"] = (
                sum(str(row.get("added_by") or "") != "system" for row in pool)
                if niche.get("owner_type") == "brand" else len(pool)
            )
            niche["assigned_brands"] = brands_by_niche.get(str(niche["id"]), [])
            niche["build"] = niche_build_status(conn, niche["id"]) if niche.get("owner_type") == "brand" else {"building": False}
            niche["awaiting_approval_count"] = int((conn.execute(
                """SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels
                   WHERE niche_id=? AND approval_status='pending' AND audit_status IN ('passed','unsure')""",
                [niche["id"]],
            ).fetchone() or [0])[0] or 0) if "approval_status" in table_columns(conn, "niche_channels") else 0
            latest_channel = conn.execute(
                "SELECT MAX(updated_at) FROM niche_channels WHERE niche_id=?", [niche["id"]]
            ).fetchone()
            latest_build = None
            if niche.get("owner_type") == "brand" and build_state_ready:
                latest_build = conn.execute(
                    "SELECT completed_at FROM niche_build_state WHERE niche_id=?", [niche["id"]]
                ).fetchone()
            elif outlier_ready:
                latest_build = conn.execute(
                    "SELECT MAX(as_of) FROM niche_outlier_shorts WHERE niche_id=?", [niche["id"]]
                ).fetchone()
            niche["updated_at"] = (
                latest_build[0] if latest_build and latest_build[0] else
                (latest_channel[0] if latest_channel else None)
            )
        if str(request.args.get("awaiting") or "").strip() == "1":
            niches = [niche for niche in niches if niche["awaiting_approval_count"] > 0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM niche_channel_suggestions WHERE status='pending'"
        ).fetchone() if table_columns(conn, "niche_channel_suggestions") else (0,)
        pending_count = int((pending or [0])[0])
        customer_brands = list_customer_brands(conn)
    finally:
        conn.close()
    return render_template(
        "shorts_admin_niches_list.html", admin_title="Niches", niches=niches,
        pending_count=pending_count, customer_brands=customer_brands,
        build_history=build_history,
        build_guide_storage_key=(
            "minti:niche-build-guide:" +
            str((getattr(g, "vs_current_user", None) or {}).get("id") or "admin")
        ),
    )


@video_shorts_bp.route("/admin/niches/customers", methods=["GET"])
@require_admin
def admin_niche_customer_search():
    query = str(request.args.get("q") or "").strip()
    conn = get_db_readonly()
    try:
        rows = list_customer_brands(conn, query)[:8] if len(query) >= 2 else []
    finally:
        conn.close()
    return jsonify(results=[{"id": row["id"], "label": f'{row["name"]} · {row["email"] or "No email"}'} for row in rows])


@video_shorts_bp.route("/admin/niches/suggestions", methods=["GET"])
@require_admin
def admin_niche_suggestions():
    conn = get_db_readonly()
    try:
        niches = list_niches(conn)
        selected_slug = str(request.args.get("niche") or "").strip()
        selected = next((row for row in niches if row["slug"] == selected_slug), None)
        suggestions = list_niche_suggestions(conn, selected["id"] if selected else None)
        pending_count = sum(row.get("status") == "pending" for row in suggestions)
        if selected is None:
            pending = conn.execute("SELECT COUNT(*) FROM niche_channel_suggestions WHERE status='pending'").fetchone() if table_columns(conn, "niche_channel_suggestions") else (0,)
            pending_count = int((pending or [0])[0])
    finally:
        conn.close()
    return render_template(
        "shorts_admin_niche_suggestions.html", admin_title="Suggestions", niches=niches,
        selected=selected, suggestions=suggestions, pending_count=pending_count,
    )


@video_shorts_bp.route("/admin/niches/<slug>", methods=["GET"])
@require_admin
def admin_niche_detail(slug: str):
    conn = get_db_readonly()
    niche_channel_columns = table_columns(conn, "niche_channels")
    niche_columns = table_columns(conn, "niches")
    strict_columns = {
        "primary_niche",
        "on_topic_share",
        "on_topic_count",
        "entity",
        "reclass_reason",
        "views_90d",
        "admin_exclude",
        "admin_include",
        "exclude_reason",
        "country",
        "audience_language",
        "relevance",
        "relevance_reason",
        "primary_focus",
        "classification_status",
        "classification_title_count",
        "channel_type",
    }
    if (
        not {
            "language", "target_focus", "focus_options", "search_queries", "status",
            "channel_type_options", "allowed_channel_types",
        }.issubset(niche_columns)
        or not niche_channel_columns
        or not strict_columns.issubset(niche_channel_columns)
    ):
        return render_template(
            "shorts_admin_niches.html",
            admin_title="Niches",
            schema_missing=True,
            niches=[],
            rows=[],
            kpis=pool_kpis([]),
        )

    niches = list_niches(conn)
    selected_slug = str(slug or "").strip()
    selected, rows = load_niche_snapshot(conn, selected_slug, str(request.args.get("snapshot") or ""))
    if selected is None:
        abort(404)

    section = str(request.args.get("tab") or "channels").strip().lower()
    if section not in {"channels", "working", "ideas", "outreach", "settings"}:
        section = "channels"
    tab = {
        "working": "top_shorts", "ideas": "weekly_ideas", "outreach": "outreach",
        "settings": "settings",
    }.get(section, str(request.args.get("channel_view") or "pool").strip().lower())
    channel_type_enabled = bool(selected and selected.get("channel_type_options") is not None)
    if tab not in {"pool", "top_shorts", "weekly_ideas", "outreach", "settings", "excluded", "near_misses", "faceless_story"}:
        tab = "pool"
    if tab == "faceless_story" and not channel_type_enabled:
        tab = "pool"
    pool = final_niche_pool(rows, clinicians_only=False, niche=selected)
    minimum_pool_size = (
        sum(str(row.get("added_by") or "") != "system" for row in pool)
        if selected.get("owner_type") == "brand" else len(pool)
    )
    pool_by_channel = {
        str(row.get("youtube_channel_id") or ""): row
        for row in pool
    }
    all_by_channel = {
        str(row.get("youtube_channel_id") or ""): row
        for row in rows
    }
    cohort_options = list_niche_cohorts(conn, selected["id"]) if selected else []
    selected_cohort = str(request.args.get("cohort") or (cohort_options[0] if cohort_options else ""))
    if selected_cohort:
        selected_cohort_date = datetime.fromisoformat(selected_cohort)
        winners_view_label = (
            f"Winners · {selected_cohort_date:%b %-d}–"
            f"{selected_cohort_date + timedelta(days=6):%b %-d}"
        )
    else:
        winners_view_label = "Winners"
    early_view_label = f"Since {niche_signal_windows()['early_start']:%b %-d} · early signal"
    short_view = str(request.args.get("short_view") or "weekly").strip()
    if short_view not in {"weekly", "early"}:
        short_view = "weekly"
    outlier_as_of, outlier_rows = load_latest_niche_outliers(
        conn, selected["id"] if selected else None,
        cohort_start=selected_cohort if short_view == "weekly" else "",
        signal_type=short_view,
    )
    ideas_as_of, weekly_ideas = load_admin_weekly_ideas(
        conn, selected["id"] if selected else None
    )
    shorts_show_all = str(request.args.get("shorts_all") or "") == "1"
    outlier_rows = [
        row for row in outlier_rows
        if str(row.get("youtube_channel_id") or "") in all_by_channel
    ]
    best_by_channel = {}
    for outlier in outlier_rows:
        channel_id = str(outlier.get("youtube_channel_id") or "")
        channel = all_by_channel[channel_id]
        outlier["channel_title"] = channel.get("title")
        outlier["credential"] = channel.get("credential")
        outlier["channel_type"] = channel.get("channel_type")
        outlier["channel_in_pool"] = channel_id in pool_by_channel
        engagement = float(outlier.get("engagement") or 0)
        normal_engagement = float(outlier.get("baseline_engagement") or 0)
        if normal_engagement > 0 and engagement >= 2 * normal_engagement:
            outlier["engagement_badge"] = "high_engagement"
        elif normal_engagement > 0 and engagement < normal_engagement / 3:
            outlier["engagement_badge"] = "possibly_promoted"
        else:
            outlier["engagement_badge"] = ""
        outlier["topic_badge"] = (
            "off_topic" if outlier.get("topic_status") == "off_topic" else ""
        )
        if outlier["channel_in_pool"] and outlier.get("topic_status") != "off_topic":
            best_by_channel.setdefault(channel_id, outlier)
    short_sort = str(request.args.get("short_sort") or "views").strip().lower()
    sort_fields = {
        "published": "published_at",
        "views": "views",
        "ratio": "outlier_ratio",
        "engagement": "engagement",
        "duration": "duration_s",
    }
    if short_view == "early":
        sort_fields["ratio"] = "speed_ratio"
    if short_sort not in sort_fields:
        short_sort = "views"
    short_dir = str(request.args.get("short_dir") or "desc").strip().lower()
    if short_dir not in {"asc", "desc"}:
        short_dir = "desc"
    if not shorts_show_all:
        outlier_rows = [row for row in outlier_rows if row.get("channel_in_pool")]
    outlier_rows.sort(
        key=lambda row: row.get(sort_fields[short_sort]),
        reverse=short_dir == "desc",
    )
    outlier_total_count = len(outlier_rows)
    if not shorts_show_all:
        outlier_rows = [
            row for row in outlier_rows if row.get("topic_status") != "off_topic"
        ]
        channel_counts = {}
        capped_rows = []
        for outlier in outlier_rows:
            channel_id = str(outlier.get("youtube_channel_id") or "")
            if channel_counts.get(channel_id, 0) >= 2:
                continue
            capped_rows.append(outlier)
            channel_counts[channel_id] = channel_counts.get(channel_id, 0) + 1
        outlier_rows = capped_rows
    for rank, outlier in enumerate(outlier_rows, start=1):
        outlier["rank"] = rank

    assigned_brands = [
        {"id": str(row[0]), "name": str(row[1] or "Brand"), "owner_user_id": str(row[2] or "")}
        for row in conn.execute(
            "SELECT CAST(id AS VARCHAR),name,CAST(owner_user_id AS VARCHAR) FROM shorts_brands WHERE niche_id=? ORDER BY lower(name)",
            [selected["id"]],
        ).fetchall()
    ]
    if tab in {"top_shorts", "weekly_ideas", "outreach", "settings"}:
        tab_rows = []
    elif tab == "faceless_story":
        tab_rows = [row for row in rows if row.get("channel_type") == "faceless_story"]
    elif tab == "excluded":
        tab_rows = excluded_niche_rows(rows, clinicians_only=False)
    elif tab == "near_misses":
        tab_rows = near_miss_niche_rows(rows, clinicians_only=False, niche=selected)
    else:
        tab_rows = pool
    origin_filter = str(request.args.get("origin_filter") or "").strip().lower()
    if selected.get("owner_type") == "brand" and tab == "pool":
        if origin_filter == "seed":
            tab_rows = [row for row in tab_rows if str(row.get("origin") or "seed") == "seed"]
        elif origin_filter == "auto":
            tab_rows = [row for row in tab_rows if str(row.get("origin") or "") == "auto"]
        elif origin_filter == "pending":
            tab_rows = [row for row in tab_rows if bool(row.get("pending_audit"))]
        elif origin_filter == "passed":
            tab_rows = [row for row in tab_rows if str(row.get("audit_status") or "") == "passed"]
        elif origin_filter == "failed":
            tab_rows = [row for row in rows if str(row.get("audit_status") or "") == "failed"]
        elif origin_filter == "unsure":
            tab_rows = [row for row in tab_rows if str(row.get("audit_status") or "") == "unsure"]
    tab_rows.sort(
        key=lambda row: (-int(row.get("subscriber_count") or 0), str(row.get("title") or "").lower())
    )
    attach_outreach_statuses(conn, tab_rows)
    for rank, row in enumerate(tab_rows, start=1):
        row["rank"] = rank
        row["best_short_30d"] = best_by_channel.get(
            str(row.get("youtube_channel_id") or "")
        )
        row["subscriber_display"] = compact_number(row.get("subscriber_count")) if int(row.get("subscriber_count") or 0) else "—"
        row["views_90d_display"] = compact_number(row.get("views_90d")) if int(row.get("views_90d") or 0) else "—"
        row["shorts_90d_display"] = compact_number(row.get("shorts_90d")) if int(row.get("shorts_90d") or 0) else "—"
    subscriber_band = str(request.args.get("subscriber_band") or "").strip()
    outreach_status = str(request.args.get("outreach_status") or "").strip()
    channel_type_filter = str(request.args.get("channel_type") or "").strip()
    visible_rows = apply_table_filters(tab_rows, subscriber_band, outreach_status)
    channel_type_counts = Counter(
        str(row.get("channel_type") or "other") for row in tab_rows
    )
    if channel_type_enabled and channel_type_filter:
        visible_rows = [
            row for row in visible_rows
            if str(row.get("channel_type") or "other") == channel_type_filter
        ]
    snapshot_dates = load_snapshot_dates(conn, selected["id"]) if selected else []
    outreach_progress = load_niche_outreach_progress(conn, selected_slug)
    identity = (
        latest_niche_identity(conn, selected["id"])
        if table_columns(conn, "niche_identity") else None
    )
    identity_versions = (
        list_niche_identity_versions(conn, selected["id"])
        if table_columns(conn, "niche_identity") else []
    )
    requested_identity_version = str(request.args.get("identity_version") or "").strip()
    identity_is_latest = True
    if requested_identity_version and requested_identity_version.isdigit():
        older = next(
            (item for item in identity_versions if item["version"] == int(requested_identity_version)),
            None,
        )
        if older:
            identity = older
            identity_is_latest = bool(identity_versions and older["version"] == identity_versions[0]["version"])
    test_label_counts = (
        label_counts(conn, selected["id"])
        if table_columns(conn, "niche_labels") else {"IN": 0, "OUT": 0}
    )
    test_labels = (
        list_niche_labels(conn, selected["id"])
        if table_columns(conn, "niche_labels") else []
    )
    judge_dashboard = (
        load_judge_dashboard(
            conn, selected["id"], str(request.args.get("judge_run") or "").strip()
        )
        if table_columns(conn, "niche_judge_runs")
        and table_columns(conn, "niche_channel_judgments")
        else {"runs": [], "selected": None, "judgments": [], "active": False}
    )
    growth_report = (
        latest_growth_report(conn, selected["id"])
        if table_columns(conn, "niche_growth_runs") else None
    )
    audit_dashboard = (
        load_audit_dashboard(conn, selected["id"])
        if table_columns(conn, "niche_audit_runs")
        and table_columns(conn, "niche_channel_audits")
        else {"runs": [], "latest_members": None, "latest_test": None, "results": [], "active": False}
    )
    approval_queue = (
        load_approval_queue(conn, selected["id"])
        if "approval_status" in table_columns(conn, "niche_channels") else []
    )
    approval_sort = str(request.args.get("approval_sort") or "subscribers").strip().lower()
    if approval_sort not in {"subscribers", "shorts_90d"}:
        approval_sort = "subscribers"
    approval_dir = str(request.args.get("approval_dir") or "desc").strip().lower()
    if approval_dir not in {"asc", "desc"}:
        approval_dir = "desc"
    approval_queue.sort(
        key=lambda item: (int(item.get(approval_sort) or 0), str(item.get("name") or "").casefold()),
        reverse=approval_dir == "desc",
    )
    approval_recommendation_counts = Counter(
        item.get("recommendation") for item in approval_queue
    )
    anchor_row = all_by_channel.get(str(selected.get("anchor_channel_id") or ""), {})
    anchor_channel = {
        "id": str(selected.get("anchor_channel_id") or ""),
        "name": str(anchor_row.get("title") or selected.get("anchor_channel_id") or ""),
        "avatar_url": str(session.get(f"niche_anchor_avatar:{selected['id']}") or ""),
    }
    snapshot_value = selected.get("snapshot_date") if selected else None
    if hasattr(snapshot_value, "strftime"):
        snapshot_label = snapshot_value.strftime("%b %-d")
    else:
        try:
            snapshot_label = datetime.fromisoformat(str(snapshot_value)).strftime("%b %-d")
        except (TypeError, ValueError):
            snapshot_label = str(snapshot_value or "")
    return render_template(
        "shorts_admin_niches.html",
        admin_title="Niches",
        schema_missing=False,
        niches=niches,
        selected=selected,
        snapshot_dates=snapshot_dates,
        snapshot_label=snapshot_label,
        rows=visible_rows,
        pool_size=len(pool),
        minimum_pool_size=minimum_pool_size,
        kpis=pool_kpis(pool),
        tab=tab,
        section=section,
        assigned_brands=assigned_brands,
        build=niche_build_status(conn, selected["id"]) if selected.get("owner_type") == "brand" else {"building": False},
        excluded_count=len(excluded_niche_rows(rows, clinicians_only=False)),
        near_miss_count=len(near_miss_niche_rows(rows, clinicians_only=False, niche=selected)),
        faceless_story_count=sum(row.get("channel_type") == "faceless_story" for row in rows),
        subscriber_band=subscriber_band,
        outreach_status=outreach_status,
        outreach_labels=OUTREACH_LABELS,
        channel_type_enabled=channel_type_enabled,
        channel_type_filter=channel_type_filter,
        channel_type_counts=channel_type_counts,
        origin_filter=origin_filter,
        outlier_as_of=outlier_as_of,
        outlier_rows=outlier_rows,
        outlier_total_count=outlier_total_count,
        short_sort=short_sort,
        short_dir=short_dir,
        shorts_show_all=shorts_show_all,
        cohort_options=cohort_options,
        selected_cohort=selected_cohort,
        winners_view_label=winners_view_label,
        early_view_label=early_view_label,
        short_view=short_view,
        ideas_as_of=ideas_as_of,
        weekly_ideas=weekly_ideas,
        outreach_progress=outreach_progress,
        identity=identity,
        identity_versions=identity_versions,
        identity_is_latest=identity_is_latest,
        test_label_counts=test_label_counts,
        test_labels=test_labels,
        judge_dashboard=judge_dashboard,
        anchor_channel=anchor_channel,
        growth_report=growth_report,
        audit_dashboard=audit_dashboard,
        approval_queue=approval_queue,
        approval_recommendation_counts=approval_recommendation_counts,
        approval_sort=approval_sort,
        approval_dir=approval_dir,
        outreach_max_subscribers=OUTREACH_MAX_SUBS,
    )


@video_shorts_bp.route("/admin/niches/outreach/manual-email", methods=["POST"])
@require_admin
def admin_niche_manual_email():
    niche_slug = str(request.form.get("niche") or "").strip()
    conn = get_db()
    try:
        result = save_manual_niche_email(
            conn,
            niche_slug=niche_slug,
            channel_query=str(request.form.get("channel") or ""),
            email=str(request.form.get("email") or ""),
            note=str(request.form.get("note") or ""),
        )
        conn.commit()
        state = "READY" if result["ready"] else "saved but excluded from READY"
        flash(f"Manual public email verified for {result['channel_name']}: {state}.", "success")
    except ManualNicheEmailError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except Exception:
        conn.rollback()
        current_app.logger.exception("Could not save manual niche email niche=%s", niche_slug)
        flash("Could not save the manual email.", "danger")
    finally:
        conn.close()
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="outreach"))


@video_shorts_bp.route("/admin/niches/customer", methods=["POST"])
@require_admin
def admin_create_customer_niche():
    try:
        niche = create_brand_niche(
            brand_id=str(request.form.get("brand_id") or "").strip(),
            name=str(request.form.get("name") or ""),
        )
    except BrandNicheError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("video_shorts_bp.admin_niches", new="1"))
    flash("Customer niche created and assigned to the brand.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche["slug"], tab="channels", focus="add"))


@video_shorts_bp.route("/admin/niches/settings", methods=["POST"])
@require_admin
def admin_niche_settings():
    niche_slug = str(request.form.get("niche") or "").strip()
    name = clean_niche_name(request.form.get("name"))
    if not niche_slug or not name:
        abort(400)
    try:
        target_size = int(request.form.get("target_size") or 100)
        fit_threshold = int(request.form.get("fit_threshold") or 60)
        subscriber_min = (
            max(1000, int(request.form.get("growth_subscriber_min")))
            if str(request.form.get("growth_subscriber_min") or "").strip() else None
        )
        subscriber_max = (
            int(request.form.get("growth_subscriber_max"))
            if str(request.form.get("growth_subscriber_max") or "").strip() else None
        )
        topic_out_threshold = float(request.form.get("judge_topic_out_threshold") or .25)
        topic_c_threshold = float(request.form.get("judge_topic_c_threshold") or .40)
        low_confidence_max = int(request.form.get("judge_low_confidence_max") or 75)
        youtube_budget_raw = str(request.form.get("growth_youtube_units_budget") or "").strip()
        llm_budget_raw = str(request.form.get("growth_llm_budget_usd") or "").strip()
        youtube_budget = int(youtube_budget_raw) if youtube_budget_raw else 3000
        llm_budget = float(llm_budget_raw) if llm_budget_raw else 5.0
        large_channel_percent = int(request.form.get("growth_large_channel_percent") or 20)
        low_yield_threshold = int(request.form.get("growth_low_yield_threshold") or 5)
    except ValueError:
        flash("Growth settings must be whole numbers.", "warning")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
    if (
        target_size < 1 or not 0 <= fit_threshold <= 100
        or (subscriber_min is not None and subscriber_min < 0)
        or (subscriber_max is not None and subscriber_max < 0)
        or (subscriber_min is not None and subscriber_max is not None and subscriber_min > subscriber_max)
        or not 0 <= topic_out_threshold < topic_c_threshold <= 1
        or not 60 <= low_confidence_max <= 100
        or youtube_budget < 0 or llm_budget < 0 or not 0 <= large_channel_percent <= 100
        or not 1 <= low_yield_threshold <= 100
    ):
        flash("Check the target, fit threshold, and subscriber range.", "warning")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
    growth_language = " ".join(str(request.form.get("growth_language") or "").split())[:40]
    growth_enabled = str(request.form.get("growth_enabled") or "").lower() in {"1", "true", "yes", "on"}
    auto_publish_values = request.form.getlist("auto_publish")
    anchor_input = str(request.form.get("anchor_channel") or "").strip()
    conn = get_db()
    try:
        niche_row = conn.execute(
            """SELECT id,COALESCE(anchor_channel_id,''),COALESCE(growth_enabled,FALSE),
                      COALESCE(auto_publish,FALSE)
               FROM niches WHERE slug=?""", [niche_slug]
        ).fetchone()
        if not niche_row:
            abort(404)
        niche_id = niche_row[0]
        auto_publish = (
            bool(niche_row[3]) if not auto_publish_values
            else any(str(value).lower() in {"1", "true", "yes", "on"} for value in auto_publish_values)
        )
        result = conn.execute(
            """UPDATE niches SET name=?,growth_enabled=?,target_size=?,fit_threshold=?,
                      growth_subscriber_min=?,growth_subscriber_max=?,growth_language=?,
                      judge_topic_out_threshold=?,judge_topic_c_threshold=?,judge_low_confidence_max=?,
                      growth_youtube_units_budget=?,growth_llm_budget_usd=?,growth_large_channel_percent=?,
                      growth_low_yield_threshold=?,auto_publish=?
               WHERE id=?""",
            [name, growth_enabled, target_size, fit_threshold, subscriber_min,
             subscriber_max, growth_language or None, topic_out_threshold, topic_c_threshold,
             low_confidence_max, youtube_budget, llm_budget, large_channel_percent,
             low_yield_threshold, auto_publish, niche_id],
        )
        if result.rowcount != 1:
            abort(404)
        conn.commit()
    finally:
        conn.close()
    anchor_changed = bool(anchor_input and anchor_input != str(niche_row[1] or ""))
    if anchor_changed:
        try:
            anchor_channel = set_brand_niche_anchor(
                niche_id=niche_id, channel_input=anchor_input,
                user_id=str((getattr(g, "vs_current_user", None) or {}).get("id") or ""),
            )
            session[f"niche_anchor_avatar:{niche_id}"] = str(anchor_channel.get("avatar_url") or "")
        except Exception as exc:
            flash(f"Settings saved, but anchor was not updated: {exc}", "warning")
            anchor_changed = False
    should_build = False
    if growth_enabled and (anchor_changed or not bool(niche_row[2])):
        conn = get_db_readonly()
        try:
            build_inputs = conn.execute(
                """SELECT COALESCE(anchor_channel_id,''),COUNT(*) FILTER (
                         WHERE COALESCE(nc.origin,'seed')='seed' AND COALESCE(nc.admin_exclude,FALSE)=FALSE
                       )
                   FROM niches n LEFT JOIN niche_channels nc ON nc.niche_id=n.id
                    AND nc.snapshot_date=(SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=n.id)
                   WHERE n.id=? GROUP BY n.anchor_channel_id""",
                [niche_id],
            ).fetchone()
            should_build = bool(build_inputs and str(build_inputs[0] or "") and int(build_inputs[1] or 0) > 0)
        finally:
            conn.close()
    if should_build:
        enqueue_niche_build(niche_id)
    ensure_niche_policy(niche_id, force=True)
    flash("Niche settings updated.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))


@video_shorts_bp.route("/admin/niches/seeds/suggest", methods=["POST"])
@require_admin
def admin_niche_seed_suggest():
    niche_slug = str(request.form.get("niche") or "").strip()
    if not niche_slug:
        abort(400)
    conn = get_db_readonly()
    try:
        niche = conn.execute(
            """SELECT id,name,slug,COALESCE(anchor_channel_id,'')
                 FROM niches WHERE slug=?""",
            [niche_slug],
        ).fetchone()
    finally:
        conn.close()
    if not niche:
        abort(404)
    if not str(niche[3] or ""):
        flash("Set and save an anchor channel before suggesting seeds.", "warning")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
    try:
        report = suggest_niche_seeds(niche[0])
    except SeedSuggestionError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
    except Exception:
        current_app.logger.exception("Could not suggest niche seeds niche=%s", niche_slug)
        flash("Seed suggestions could not be generated.", "danger")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
    return render_template(
        "shorts_admin_niche_seed_suggestions.html",
        niche={"id": niche[0], "name": str(niche[1]), "slug": str(niche[2])},
        report=report,
    )


@video_shorts_bp.route("/admin/niches/seeds/add-selected", methods=["POST"])
@require_admin
def admin_niche_seed_add_selected():
    niche_slug = str(request.form.get("niche") or "").strip()
    channel_ids = list(dict.fromkeys(
        str(item).strip() for item in request.form.getlist("channel_ids") if str(item).strip()
    ))[:10]
    if not niche_slug or not channel_ids:
        flash("Select at least one suggested channel.", "warning")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
    conn = get_db_readonly()
    try:
        niche = conn.execute(
            "SELECT id,COALESCE(owner_type,'minti') FROM niches WHERE slug=?",
            [niche_slug],
        ).fetchone()
    finally:
        conn.close()
    if not niche:
        abort(404)
    if str(niche[1]) != "brand":
        report = add_niche_channels(
            niche_slug, channel_ids,
            admin_reason="trusted anchor-based seed suggestion",
            fill_missing=False,
        )
        added = len(report.get("resolved") or [])
        unresolved = report.get("unresolved") or []
    else:
        added, unresolved = 0, []
        admin_user_id = str((getattr(g, "vs_current_user", None) or {}).get("id") or "")
        for channel_id in channel_ids:
            try:
                add_brand_niche_channel(
                    niche_id=niche[0], channel_input=channel_id, added_by="admin",
                    user_id=admin_user_id, enqueue_build=False,
                )
                added += 1
            except Exception as exc:
                unresolved.append(f"{channel_id}: {exc}")
        conn = get_db_readonly()
        try:
            seed_count = conn.execute(
                """SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels
                    WHERE niche_id=?
                      AND snapshot_date=(SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?)
                      AND COALESCE(origin,'seed')='seed'
                      AND COALESCE(admin_exclude,FALSE)=FALSE""",
                [niche[0], niche[0]],
            ).fetchone()
        finally:
            conn.close()
        if added and int((seed_count or [0])[0]) >= 5:
            enqueue_niche_build(niche[0])
    flash(f"Added {added} selected channel(s) as trusted seeds.", "success")
    if unresolved:
        flash("Unresolved: " + ", ".join(str(item) for item in unresolved), "warning")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels"))


@video_shorts_bp.route("/admin/niches/customer-access", methods=["POST"])
@require_admin
def admin_niche_customer_access():
    niche_slug = str(request.form.get("niche") or "").strip()
    action = str(request.form.get("action") or "").strip().lower()
    if not niche_slug or action not in {"open", "close"}:
        abort(400)
    conn = get_db()
    try:
        result = conn.execute(
            """UPDATE niches SET status=?
               WHERE slug=? AND COALESCE(owner_type,'minti')='brand'""",
            ["active" if action == "open" else "draft", niche_slug],
        )
        if result.rowcount != 1:
            abort(404)
        conn.commit()
    finally:
        conn.close()
    flash(
        "Niche opened to the customer." if action == "open"
        else "Niche hidden from the customer.",
        "success",
    )
    return redirect(url_for(
        "video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings",
    ))


@video_shorts_bp.route("/admin/niches/identity/regenerate", methods=["POST"])
@require_admin
def admin_niche_identity_regenerate():
    niche_slug = str(request.form.get("niche") or "").strip()
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id FROM niches WHERE slug=? AND COALESCE(growth_enabled,FALSE)=TRUE",
            [niche_slug],
        ).fetchone()
        if not row:
            conn.rollback()
            flash("Enable growth before regenerating identity.", "warning")
            return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
        conn.execute(
            "UPDATE niches SET identity_regenerate_requested=TRUE WHERE id=?", [row[0]]
        )
        conn.commit()
        niche_id = row[0]
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    from app.video_shorts.services.brand_owned_niches import enqueue_niche_build

    enqueue_niche_build(niche_id)
    flash("Identity regeneration queued.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))


@video_shorts_bp.route("/admin/niches/identity/edit", methods=["POST"])
@require_admin
def admin_niche_identity_edit():
    niche_slug = str(request.form.get("niche") or "").strip()
    conn = get_db_readonly()
    try:
        row = conn.execute("SELECT id FROM niches WHERE slug=?", [niche_slug]).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)
    try:
        edit_niche_identity(
            row[0],
            core_terms=(
                [line.strip() for line in str(request.form.get("core_terms") or "").splitlines() if line.strip()]
                if "core_terms" in request.form else None
            ),
            exclusions=(
                [line.strip() for line in str(request.form.get("exclusions") or "").splitlines() if line.strip()]
                if "exclusions" in request.form else None
            ),
            person_types=(
                [line.strip() for line in str(request.form.get("person_types") or "").splitlines() if line.strip()]
                if "person_types" in request.form else None
            ),
            audience=(str(request.form.get("audience") or "").strip() if "audience" in request.form else None),
            user_id=str((getattr(g, "vs_current_user", None) or {}).get("id") or ""),
        )
        flash("Niche identity saved as a new version.", "success")
    except NicheIdentityError as exc:
        flash(str(exc), "warning")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))


@video_shorts_bp.route("/admin/niches/labels/import", methods=["POST"])
@require_admin
def admin_niche_labels_import():
    niche_slug = str(request.form.get("niche") or "").strip()
    source = " ".join(str(request.form.get("source") or "manual_admin").split())[:120]
    lines = [line.strip() for line in str(request.form.get("labels") or "").splitlines() if line.strip()]
    conn = get_db_readonly()
    try:
        row = conn.execute("SELECT id FROM niches WHERE slug=?", [niche_slug]).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)
    try:
        result = import_niche_labels(
            row[0], lines=lines, source=source,
            user_id=str((getattr(g, "vs_current_user", None) or {}).get("id") or ""),
        )
        flash(
            f"Label import result: {result['imported']} imported · {result['updated']} updated · "
            f"{len(result['unmatched'])} unmatched.",
            "success",
        )
        if result["unmatched"]:
            flash("Unmatched lines: " + " | ".join(result["unmatched"]), "warning")
    except NicheIdentityError as exc:
        flash(str(exc), "warning")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))


@video_shorts_bp.route("/admin/niches/labels/delete", methods=["POST"])
@require_admin
def admin_niche_label_delete():
    niche_slug = str(request.form.get("niche") or "").strip()
    channel_id = str(request.form.get("youtube_channel_id") or "").strip()
    if not niche_slug or not channel_id:
        abort(400)
    conn = get_db()
    try:
        result = conn.execute(
            """DELETE FROM niche_labels l USING niches n
               WHERE l.niche_id=n.id AND n.slug=? AND l.youtube_channel_id=?""",
            [niche_slug, channel_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    flash("Test label removed." if result.rowcount else "Test label was already removed.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))


@video_shorts_bp.route("/admin/niches/judges/run", methods=["POST"])
@require_admin
def admin_niche_judge_run():
    niche_slug = str(request.form.get("niche") or "").strip()
    conn = get_db_readonly()
    try:
        row = conn.execute(
            "SELECT id FROM niches WHERE slug=? AND owner_type='brand'", [niche_slug]
        ).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)
    try:
        result = enqueue_judge_test(
            row[0], str((getattr(g, "vs_current_user", None) or {}).get("id") or ""),
        )
        if result.get("kind") == "existing":
            flash("A judge test is already queued or running.", "warning")
        else:
            flash("Judge test queued for all current labels.", "success")
    except NicheJudgeError as exc:
        flash(str(exc), "warning")
    except Exception:
        current_app.logger.exception("Could not queue niche judge test niche=%s", niche_slug)
        flash("Could not queue the judge test.", "danger")
    return redirect(url_for(
        "video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings",
        judge_run=result.get("run_id") if "result" in locals() else None,
    ) + "#test-labels")


@video_shorts_bp.route("/admin/niches/audit/run", methods=["POST"])
@require_admin
def admin_niche_audit_run():
    niche_slug = str(request.form.get("niche") or "").strip()
    conn = get_db_readonly()
    try:
        row = conn.execute(
            "SELECT id FROM niches WHERE slug=? AND owner_type='brand'", [niche_slug]
        ).fetchone()
    finally:
        conn.close()
    if not row:
        abort(404)
    try:
        result = enqueue_audit(
            row[0], str((getattr(g, "vs_current_user", None) or {}).get("id") or ""),
            include_test=True,
        )
        flash(
            "An audit is already queued or running." if result.get("kind") == "existing"
            else "Member audit and auditor label test queued.",
            "warning" if result.get("kind") == "existing" else "success",
        )
    except NicheAuditError as exc:
        flash(str(exc), "warning")
    except Exception:
        current_app.logger.exception("Could not queue niche audit niche=%s", niche_slug)
        flash("Could not queue the niche audit.", "danger")
    return redirect(url_for(
        "video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings",
    ) + "#build-flow")


@video_shorts_bp.route("/admin/niches/audit/publish", methods=["POST"])
@require_admin
def admin_niche_audit_publish():
    niche_slug = str(request.form.get("niche") or "").strip()
    run_id = str(request.form.get("run_id") or "").strip()
    conn = get_db_readonly()
    try:
        row = conn.execute("SELECT id FROM niches WHERE slug=?", [niche_slug]).fetchone()
    finally:
        conn.close()
    if not row or not run_id:
        abort(404)
    try:
        count = publish_blocked_audit(row[0], run_id)
        flash(f"Published {count} audited channel rows despite the quality warning.", "success")
    except NicheAuditError as exc:
        flash(str(exc), "warning")
    return redirect(url_for(
        "video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings",
    ) + "#build-flow")


@video_shorts_bp.route("/admin/niches/approval/decide", methods=["POST"])
@require_admin
def admin_niche_approval_decide():
    niche_slug = str(request.form.get("niche") or "").strip()
    decision = str(request.form.get("decision") or "").strip()
    channel_ids = request.form.getlist("youtube_channel_id")
    bulk_recommended = str(request.form.get("bulk_recommended") or "") == "1"
    approval_rows = []
    conn = get_db_readonly()
    try:
        row = conn.execute("SELECT id FROM niches WHERE slug=?", [niche_slug]).fetchone()
        if row and bulk_recommended and decision in {"approve", "reject"}:
            approval_rows = recommended_approval_rows(
                load_approval_queue(conn, row[0]), decision,
            )
            channel_ids = [item["channel_id"] for item in approval_rows]
    finally:
        conn.close()
    if not row or decision not in {"approve", "reject"}:
        abort(400)
    try:
        user_id = str((getattr(g, "vs_current_user", None) or {}).get("id") or "")
        if bulk_recommended and decision == "reject":
            count = sum(
                decide_approval(
                    row[0], [item["channel_id"]], "reject", user_id,
                    reason=str(item.get("judge_reason") or "").strip(),
                )
                for item in approval_rows
            )
        elif bulk_recommended:
            count = decide_approval(
                row[0], channel_ids, decision, user_id,
                reason=str(request.form.get("reason") or "").strip(),
            )
        else:
            override = str(request.form.get("override") or "") == "1"
            count = decide_approval(
                row[0], channel_ids, decision, user_id,
                reason=str(request.form.get("reason") or "").strip(),
                override=override,
                override_reason=str(request.form.get("override_reason") or "").strip(),
            )
        verb = "approved" if decision == "approve" else "rejected"
        flash(f"{count} channel{'s' if count != 1 else ''} {verb}.", "success")
    except NicheAuditError as exc:
        flash(str(exc), "warning")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels") + "#awaiting-approval")


@video_shorts_bp.route("/admin/niches/channel-role", methods=["POST"])
@require_admin
def admin_niche_channel_role_update():
    niche_slug = str(request.form.get("niche") or "").strip()
    channel_id = str(request.form.get("youtube_channel_id") or "").strip()
    snapshot_date = str(request.form.get("snapshot_date") or "").strip()
    role = str(request.form.get("role") or "").strip()
    if not niche_slug or not channel_id or not snapshot_date or role not in {"peer", "inspiration"}:
        abort(400)
    conn = get_db()
    try:
        result = conn.execute(
            """UPDATE niche_channels nc SET role=?,updated_at=CURRENT_TIMESTAMP
               FROM niches n WHERE nc.niche_id=n.id AND n.slug=?
                 AND nc.youtube_channel_id=? AND nc.snapshot_date=?""",
            [role, niche_slug, channel_id, snapshot_date],
        )
        if result.rowcount != 1:
            conn.rollback()
            abort(404)
        conn.commit()
    finally:
        conn.close()
    flash("Channel role updated.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels"))


@video_shorts_bp.route("/admin/niches/sensitive-domain", methods=["POST"])
@require_admin
def admin_niche_sensitive_domain():
    niche_slug = str(request.form.get("niche") or "").strip()
    conn = get_db_readonly()
    try:
        niche = conn.execute("SELECT id FROM niches WHERE slug=?", [niche_slug]).fetchone()
    finally:
        conn.close()
    if not niche:
        abort(404)
    try:
        result = set_sensitive_domain_override(niche[0], request.form.get("sensitive_domain"))
    except ValueError as exc:
        flash(str(exc), "warning")
    else:
        flash(f"Sensitive domain set to {result['sensitive_domain']}.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))


@video_shorts_bp.route("/admin/niches/assignments", methods=["POST"])
@require_admin
def admin_niche_assignments():
    niche_slug = str(request.form.get("niche") or "").strip()
    action = str(request.form.get("action") or "replace").strip().lower()
    requested_ids = {str(value).strip() for value in request.form.getlist("brand_ids") if str(value).strip()}
    single_brand_id = str(request.form.get("brand_id") or "").strip()
    if action in {"add", "remove"} and single_brand_id:
        requested_ids = {single_brand_id}
    conn = get_db()
    try:
        niche = conn.execute("SELECT id,COALESCE(owner_type,'minti') FROM niches WHERE slug=?", [niche_slug]).fetchone()
        if not niche:
            abort(404)
        valid_ids = {
            str(row[0]) for row in conn.execute("SELECT CAST(id AS VARCHAR) FROM shorts_brands").fetchall()
        }
        if not requested_ids.issubset(valid_ids):
            abort(400)
        if action == "add":
            for brand_id in requested_ids:
                conn.execute(
                    "UPDATE shorts_brands SET niche_id=?,updated_at=CURRENT_TIMESTAMP WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR)",
                    [niche[0], brand_id],
                )
        elif action == "remove":
            for brand_id in requested_ids:
                conn.execute(
                    "UPDATE shorts_brands SET niche_id=NULL,updated_at=CURRENT_TIMESTAMP WHERE niche_id=? AND CAST(id AS VARCHAR)=CAST(? AS VARCHAR)",
                    [niche[0], brand_id],
                )
        else:
            conn.execute("UPDATE shorts_brands SET niche_id=NULL,updated_at=CURRENT_TIMESTAMP WHERE niche_id=?", [niche[0]])
            for brand_id in requested_ids:
                conn.execute(
                    "UPDATE shorts_brands SET niche_id=?,updated_at=CURRENT_TIMESTAMP WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR)",
                    [niche[0], brand_id],
                )
        if str(niche[1]) == "brand":
            owner_brand = conn.execute(
                "SELECT CAST(id AS VARCHAR) FROM shorts_brands WHERE niche_id=? ORDER BY lower(name) LIMIT 1",
                [niche[0]],
            ).fetchone()
            conn.execute(
                "UPDATE niches SET owner_brand_id=? WHERE id=?",
                [owner_brand[0] if owner_brand else None, niche[0]],
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    flash("Brand assignments updated.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))


@video_shorts_bp.route("/admin/niches/delete", methods=["POST"])
@require_admin
def admin_niche_delete():
    niche_slug = str(request.form.get("niche") or "").strip()
    confirmation = " ".join(str(request.form.get("confirmation") or "").split())
    conn = get_db()
    try:
        niche = conn.execute("SELECT id,name FROM niches WHERE slug=?", [niche_slug]).fetchone()
        if not niche:
            abort(404)
        if confirmation != str(niche[1]):
            flash("Type the exact niche name to confirm deletion.", "warning")
            return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
        conn.execute("UPDATE shorts_brands SET niche_id=NULL,updated_at=CURRENT_TIMESTAMP WHERE niche_id=?", [niche[0]])
        conn.execute("DELETE FROM niches WHERE id=?", [niche[0]])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    flash("Niche deleted.", "success")
    return redirect(url_for("video_shorts_bp.admin_niches"))


@video_shorts_bp.route("/admin/niches/suggestions/<suggestion_id>/decision", methods=["POST"])
@require_admin
def admin_niche_suggestion_decision(suggestion_id: str):
    niche_slug = str(request.form.get("niche") or "").strip()
    action = str(request.form.get("action") or "").strip().lower()
    reason = str(request.form.get("reason") or "").strip()
    if action not in {"include", "reject"} or not niche_slug:
        abort(400)
    admin_user_id = str((getattr(g, "vs_current_user", None) or {}).get("id") or "").strip()
    try:
        decide_channel_suggestion(
            suggestion_id, approve=action == "include", reason=reason,
            admin_user_id=admin_user_id,
        )
    except SuggestionError as exc:
        flash(str(exc), "warning")
    else:
        flash("Suggestion approved and added." if action == "include" else "Suggestion rejected.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_suggestions", niche=niche_slug))


@video_shorts_bp.route("/admin/niches/definition", methods=["POST"])
@require_admin
def admin_niche_definition_update():
    niche_slug = str(request.form.get("niche") or "").strip()
    if not niche_slug:
        abort(400)
    conn = get_db()
    try:
        version = update_niche_definition(
            conn,
            slug=niche_slug,
            name=str(request.form.get("name") or ""),
            description=str(request.form.get("description") or ""),
            core_topics=parse_topic_lines(request.form.get("core_topics")),
            adjacent_topics=parse_topic_lines(request.form.get("adjacent_topics")),
            excluded_topics=parse_topic_lines(request.form.get("excluded_topics")),
            language=str(request.form.get("language") or ""),
            target_focus=str(request.form.get("target_focus") or ""),
            focus_options=parse_focus_options(request.form.get("focus_options")),
            search_queries=parse_topic_lines(request.form.get("search_queries")),
            channel_type_options=parse_optional_focus_options(
                request.form.get("channel_type_options")
            ),
            allowed_channel_types=parse_optional_key_list(
                request.form.get("allowed_channel_types")
            ),
        )
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    conn = get_db_readonly()
    try:
        niche_id = conn.execute("SELECT id FROM niches WHERE slug=?", [niche_slug]).fetchone()[0]
    finally:
        conn.close()
    ensure_niche_policy(niche_id, force=True)
    flash(f"Niche definition saved as version {version}.", "success")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="settings"))


@video_shorts_bp.route("/admin/niches/short-topic", methods=["POST"])
@require_admin
def admin_niche_short_topic_update():
    niche_slug = str(request.form.get("niche") or "").strip()
    video_id = str(request.form.get("video_id") or "").strip()
    action = str(request.form.get("action") or "").strip()
    if not niche_slug or not video_id or action not in {"mark_on_topic", "mark_off_topic"}:
        abort(400)
    topic_status = "on_topic" if action == "mark_on_topic" else "off_topic"
    conn = get_db()
    try:
        if not table_columns(conn, "niche_outlier_short_topic_overrides"):
            abort(503)
        exists = conn.execute(
            """
            SELECT 1
            FROM niche_outlier_shorts outlier
            JOIN niches niche ON niche.id = outlier.niche_id
            WHERE niche.slug = ? AND outlier.video_id = ?
            LIMIT 1
            """,
            [niche_slug, video_id],
        ).fetchone()
        if not exists:
            abort(404)
        conn.execute(
            """
            INSERT INTO niche_outlier_short_topic_overrides (
                niche_id, video_id, topic_status, updated_at
            )
            SELECT id, ?, ?, CURRENT_TIMESTAMP FROM niches WHERE slug = ?
            ON CONFLICT (niche_id, video_id) DO UPDATE SET
                topic_status = EXCLUDED.topic_status,
                updated_at = CURRENT_TIMESTAMP
            """,
            [video_id, topic_status, niche_slug],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    flash("Short topic override updated.", "success")
    return_to = str(request.form.get("return_to") or "").strip()
    if not return_to.startswith("/video_shorts/admin/niches"):
        return_to = url_for(
            "video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="working"
        )
    return redirect(return_to)


@video_shorts_bp.route("/admin/niches/channel", methods=["POST"])
@require_admin
def admin_niche_channel_update():
    niche_slug = str(request.form.get("niche") or "").strip()
    channel_id = str(request.form.get("youtube_channel_id") or "").strip()
    snapshot_date = str(request.form.get("snapshot_date") or "").strip()
    if not niche_slug or not channel_id or not snapshot_date:
        abort(400)
    action = str(request.form.get("action") or "").strip().lower()
    reason = str(request.form.get("reason") or "").strip()
    if action not in {"exclude", "include", "clear"}:
        abort(400)
    if len(reason) > 1000 or (action in {"exclude", "include"} and not reason):
        flash("Add a reason before applying an override.", "warning")
        return_to = str(request.form.get("return_to") or "").strip()
        if not return_to.startswith("/video_shorts/admin/niches"):
            return_to = url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels")
        return redirect(return_to)
    admin_exclude = action == "exclude"
    admin_include = action == "include"
    stored_reason = reason if action != "clear" else ""
    conn = get_db()
    try:
        result = conn.execute(
            """
            UPDATE niche_channels nc
            SET admin_exclude = ?, admin_include = ?, exclude_reason = ?,
                updated_at = CURRENT_TIMESTAMP
            FROM niches n
            WHERE nc.niche_id = n.id
              AND n.slug = ?
              AND nc.youtube_channel_id = ?
              AND nc.snapshot_date = ?
            """,
            [admin_exclude, admin_include, stored_reason, niche_slug, channel_id, snapshot_date],
        )
        if result.rowcount != 1:
            conn.rollback()
            abort(404)
        if action == "include" and "audit_override" in table_columns(conn, "niche_channels"):
            conn.execute(
                """UPDATE niche_channels nc SET audit_override=TRUE,audit_status='passed',
                          audit_reason=?,audit_failed_check=NULL,pending_audit=FALSE,audited_at=CURRENT_TIMESTAMP
                   FROM niches n WHERE nc.niche_id=n.id AND n.slug=?
                     AND nc.youtube_channel_id=? AND nc.snapshot_date=?""",
                [f"Admin override: {reason}", niche_slug, channel_id, snapshot_date],
            )
        conn.commit()
    finally:
        conn.close()
    flash("Niche override updated.", "success")
    return_to = str(request.form.get("return_to") or "").strip()
    if not return_to.startswith("/video_shorts/admin/niches"):
        return_to = url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels")
    return redirect(return_to)


@video_shorts_bp.route("/admin/niches/add-channels", methods=["POST"])
@require_admin
def admin_niche_add_channels():
    niche_slug = str(request.form.get("niche") or "").strip()
    lines = [
        " ".join(line.split())
        for line in str(request.form.get("channels") or "").splitlines()
        if line.strip()
    ]
    if not niche_slug or not lines:
        abort(400)
    if len(lines) > 50:
        flash("Add at most 50 channels per submit.", "warning")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels"))
    conn = get_db_readonly()
    try:
        niche = conn.execute("SELECT id,COALESCE(owner_type,'minti') FROM niches WHERE slug=?", [niche_slug]).fetchone()
    finally:
        conn.close()
    if niche and str(niche[1]) == "brand":
        added, unresolved = [], []
        admin_user_id = str((getattr(g, "vs_current_user", None) or {}).get("id") or "")
        for line in lines:
            try:
                added.append(add_brand_niche_channel(
                    niche_id=niche[0], channel_input=line, added_by="admin",
                    user_id=admin_user_id, enqueue_build=False,
                ))
            except (BrandNicheError, Exception) as exc:
                unresolved.append(f"{line}: {exc}")
        if added:
            enqueue_niche_build(niche[0])
        flash(f"Added {len(added)} channel(s); classification skipped for this customer niche.", "success")
        if unresolved:
            flash("Unresolved: " + ", ".join(unresolved), "warning")
        return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels"))
    report = add_niche_channels(niche_slug, lines)
    resolved = report.get("resolved") or []
    snowball = report.get("snowball") or []
    flash(
        f"Added {len(resolved)} channel(s); found {len(snowball)} new featured candidate(s).",
        "success",
    )
    unresolved = report.get("unresolved") or []
    if unresolved:
        flash("Unresolved: " + ", ".join(unresolved), "warning")
    if report.get("stopped_reason"):
        remaining = report.get("remaining") or []
        suffix = f" Remaining: {', '.join(remaining)}" if remaining else ""
        flash(f"Stopped: {report['stopped_reason']}.{suffix}", "warning")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels"))


@video_shorts_bp.route("/admin/niches/remove-channel", methods=["POST"])
@require_admin
def admin_brand_niche_remove_channel():
    niche_slug = str(request.form.get("niche") or "").strip()
    channel_id = str(request.form.get("youtube_channel_id") or "").strip()
    conn = get_db_readonly()
    try:
        niche = conn.execute("SELECT id,owner_type FROM niches WHERE slug=?", [niche_slug]).fetchone()
    finally:
        conn.close()
    if not niche or str(niche[1]) != "brand":
        abort(400)
    try:
        remove_brand_niche_channel(niche_id=niche[0], channel_id=channel_id)
        flash("Channel removed; niche rebuild queued.", "success")
    except BrandNicheError as exc:
        flash(str(exc), "warning")
    return redirect(url_for("video_shorts_bp.admin_niche_detail", slug=niche_slug, tab="channels"))
