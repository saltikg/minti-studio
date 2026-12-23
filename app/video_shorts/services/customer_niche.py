from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.video_shorts.services.brand_niches import brand_publishing_channel_id
from app.video_shorts.services.db import table_columns
from app.video_shorts.services.niche_outliers import (
    cohort_settle_date,
    customer_visible_outlier_rows,
    list_niche_cohorts,
    load_channel_short_counts,
    latest_completed_weekly_cohort,
    load_latest_niche_outliers,
    load_weekly_channel_short_views,
    load_weekly_channel_short_views_snapshot,
    niche_signal_windows,
    next_settle_date,
    settled_cohort_start,
    _whole_percentile,
)
from app.video_shorts.services.niche_short_ideas import load_niche_short_ideas
from app.video_shorts.services.niche_minti_score import load_brand_recent_shorts
from app.video_shorts.services.niche_weekly_ideas import (
    archive_match_customer_enabled,
    load_brand_weekly_ideas,
)
from app.video_shorts.services.niche_rising_topics import load_rising_topics  # legacy test/extension hook
from app.video_shorts.services.niches import (
    final_niche_pool,
    load_niche_snapshot,
    niche_views_floor,
)
from app.video_shorts.services.brand_owned_niches import niche_build_status


PACIFIC = ZoneInfo("America/Los_Angeles")
RANKING_OPTIONS = (
    ("subscribers", "Subscribers"),
    ("shorts_per_week", "Shorts / week"),
    ("weekly_views", "Shorts views"),
    ("growth", "Change"),
)
MIN_CARD_MULTIPLIER = 1.5
CHANGE_MIN_CURRENT_VIEWS = 1_000
CHANGE_MIN_PREVIOUS_AVERAGE = 200


def compact_number(value: Any) -> str:
    number = int(value or 0)
    for divisor, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if abs(number) >= divisor:
            compact = f"{number / divisor:.1f}".rstrip("0").rstrip(".")
            return f"{compact}{suffix}"
    return f"{number:,}"


def _pacific_today() -> date:
    return datetime.now(PACIFIC).date()


def _weekly_cohort_start(value: date) -> date:
    return settled_cohort_start(value)


def _cohort_options(cohorts: list[str], completed_cohort: str) -> list[str]:
    """Expose only weeks at or before the latest completed settle snapshot."""
    completed = str(completed_cohort or "").strip()
    if not completed:
        return []
    return sorted({completed, *(item for item in cohorts if item <= completed)}, reverse=True)


def _date_display(value: Any) -> str:
    if not value:
        return "Not updated yet"
    if isinstance(value, datetime):
        timestamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        parsed = timestamp.astimezone(PACIFIC).date()
    elif isinstance(value, date):
        parsed = value
    else:
        raw = str(value)
        try:
            timestamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if timestamp.tzinfo:
                parsed = timestamp.astimezone(PACIFIC).date()
            else:
                parsed = timestamp.date()
        except ValueError:
            return raw
    return parsed.strftime("%b %d, %Y").replace(" 0", " ")


def _ranked_pool(rows: list[dict[str, Any]], niche: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted(
        [
            row for row in final_niche_pool(rows, clinicians_only=False, niche=niche)
            if not bool(row.get("pending_audit"))
        ],
        key=lambda row: (
            -int(row.get("subscriber_count") or 0),
            str(row.get("title") or "").lower(),
        ),
    )


def _ranking_key(value: Any) -> str:
    key = str(value or "subscribers").strip().lower()
    if key == "change":
        key = "growth"
    return key if key in {item[0] for item in RANKING_OPTIONS} else "subscribers"


def _change_rank_eligible(growth: dict[str, Any]) -> bool:
    if "rank_eligible" in growth:
        return growth.get("rank_eligible") is True
    return growth.get("status") == "measured"


def _rank_pool(
    rows: list[dict[str, Any]], ranking: str, weekly_views: dict[str, int],
    growth_metrics: dict[str, dict[str, Any]] | None = None,
    four_week_short_counts: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    def values(row: dict[str, Any]) -> tuple[Any, ...]:
        channel_id = str(row.get("youtube_channel_id") or "")
        subscribers = int(row.get("subscriber_count") or 0)
        views = int(weekly_views.get(channel_id, 0))
        short_count = int((four_week_short_counts or {}).get(channel_id, 0))
        growth = (growth_metrics or {}).get(channel_id) or {}
        measured = (
            growth.get("status") == "measured"
            and (
                ranking not in {"change", "growth"}
                or _change_rank_eligible(growth)
            )
        )
        is_change = ranking in {"change", "growth"}
        primary = (
            subscribers if ranking == "subscribers"
            else short_count if ranking == "shorts_per_week"
            else float(growth.get("value") or 0) if is_change and measured
            else views
        )
        unavailable = is_change and not measured
        return (unavailable, -primary, -views, -subscribers, str(row.get("title") or "").lower())

    return sorted(rows, key=values)


def _rank_map(
    rows: list[dict[str, Any]], ranking: str, weekly_views: dict[str, int],
    growth_metrics: dict[str, dict[str, Any]] | None = None,
    four_week_short_counts: dict[str, int] | None = None,
) -> dict[str, int]:
    ranked = _rank_pool(
        rows, ranking, weekly_views, growth_metrics, four_week_short_counts,
    )
    if ranking in {"weekly_views", "change", "growth"}:
        ranked = [
            row for row in ranked
            if int(weekly_views.get(str(row.get("youtube_channel_id") or ""), 0)) > 0
            and (
                ranking not in {"change", "growth"}
                or _change_rank_eligible((growth_metrics or {}).get(
                    str(row.get("youtube_channel_id") or ""), {}
                ))
            )
        ]
    return {
        str(row.get("youtube_channel_id") or ""): index
        for index, row in enumerate(ranked, start=1)
    }


def _channel_growth_metrics(
    channel_ids: list[str],
    weekly_views: dict[str, int],
    previous_snapshots: list[dict[str, Any] | None],
) -> dict[str, dict[str, Any]]:
    metrics: dict[str, dict[str, Any]] = {}
    for channel_id in channel_ids:
        current = int(weekly_views.get(channel_id, 0))
        exact_snapshots = [
            snapshot for snapshot in previous_snapshots
            if snapshot is not None and snapshot.get("exact") is True
        ][:4]
        previous = [
            int((snapshot.get("views") or {}).get(channel_id, 0))
            for snapshot in exact_snapshots
            if channel_id in (snapshot.get("views") or {})
        ]
        if current <= 0:
            status, value = "no_shorts", None
        elif len(previous) < 2:
            status, value = "insufficient", None
        else:
            average = sum(previous) / len(previous)
            if average <= 0:
                status, value = "new", None
            else:
                status, value = "measured", current / average - 1
        previous_average = sum(previous) / len(previous) if previous else None
        rank_eligible = bool(
            status == "measured"
            and current >= CHANGE_MIN_CURRENT_VIEWS
            and previous_average is not None
            and previous_average >= CHANGE_MIN_PREVIOUS_AVERAGE
        )
        metrics[channel_id] = {
            "status": status,
            "value": value,
            "rank_eligible": rank_eligible,
            "weeks": len(previous),
            "previous_views": previous,
            "previous_average": previous_average,
        }
    return metrics


def _rank_change_display(rank: int, previous_rank: int | None, has_previous: bool) -> str:
    if not has_previous:
        return "—"
    if previous_rank is None:
        return "New"
    change = int(previous_rank) - int(rank)
    return f"↑{change}" if change > 0 else f"↓{abs(change)}" if change < 0 else "—"


def _display_rank_row(
    row: dict[str, Any], rank: int, own_channel_ids: set[str], *,
    weekly_views: dict[str, int] | None = None,
    four_week_short_counts: dict[str, int] | None = None,
    growth_metrics: dict[str, dict[str, Any]] | None = None,
    previous_rank: int | None = None, has_previous: bool = False,
) -> dict[str, Any]:
    channel_id = str(row.get("youtube_channel_id") or "")
    subscribers = int(row.get("subscriber_count") or 0)
    views_90d = int(row.get("views_90d") or 0)
    shorts_views = int((weekly_views or {}).get(channel_id, 0))
    shorts_last_4_weeks = int((four_week_short_counts or {}).get(channel_id, 0))
    shorts_per_week = shorts_last_4_weeks / 4
    growth = (growth_metrics or {}).get(channel_id) or {"status": "insufficient", "value": None}
    growth_value = growth.get("value") if growth.get("status") == "measured" else None
    growth_display = "—"
    if growth.get("status") == "new":
        growth_display = "New"
    elif growth_value is not None:
        percent = round(float(growth_value) * 100)
        if percent > 999:
            growth_display = ">+999%"
        elif percent > 0:
            growth_display = f"+{percent}%"
        elif percent < 0:
            growth_display = f"−{abs(percent)}%"
        else:
            growth_display = "0%"
    return {
        "rank": rank,
        "youtube_channel_id": channel_id,
        "channel_name": str(row.get("title") or "Untitled channel"),
        "subscribers": subscribers,
        "subscribers_display": compact_number(subscribers) if subscribers > 0 else "—",
        "views_90d": views_90d,
        "views_90d_display": compact_number(views_90d) if views_90d > 0 else "—",
        "views_per_subscriber": (views_90d / subscribers) if subscribers > 0 and views_90d > 0 else None,
        "views_per_subscriber_display": (
            f"{views_90d / subscribers:.1f}".rstrip("0").rstrip(".")
            if subscribers > 0 and views_90d > 0 else "—"
        ),
        "weekly_shorts_views": shorts_views,
        "weekly_shorts_views_display": compact_number(shorts_views),
        "shorts_last_4_weeks": shorts_last_4_weeks,
        "shorts_per_week": shorts_per_week,
        "shorts_per_week_display": (
            f"{shorts_per_week:.1f}" if shorts_per_week else "0"
        ),
        "growth_value": growth_value,
        "growth_status": str(growth.get("status") or "insufficient"),
        "growth_display": growth_display,
        "growth_weeks": int(growth.get("weeks") or 0),
        "growth_previous_average": growth.get("previous_average"),
        "growth_rank_eligible": growth.get("rank_eligible") is True,
        "growth_reason": {
            "no_shorts": "No Shorts this week",
            "insufficient": "Not enough history",
            "new": "Not enough history",
        }.get(str(growth.get("status") or "insufficient"), ""),
        "change_value": growth_value,
        "change_status": str(growth.get("status") or "insufficient"),
        "change_display": growth_display,
        "rank_change_display": _rank_change_display(rank, previous_rank, has_previous),
        "best_views_per_subscriber": False,
        "is_you": channel_id in own_channel_ids,
    }


def _condensed_ladder(ranked_rows: list[dict[str, Any]], own_index: int) -> list[dict[str, Any]]:
    own_rank = own_index + 1
    total = len(ranked_rows)
    named_ranks = {1, own_rank + 10, *(range(own_rank - 2, own_rank + 3))}
    named_ranks = sorted(rank for rank in named_ranks if 1 <= rank <= total)
    named = [dict(ranked_rows[rank - 1]) for rank in named_ranks]
    ladder = []
    previous_rank = None
    for row in named:
        rank = int(row["rank"])
        if previous_rank is not None and rank - previous_rank > 1:
            hidden = rank - previous_rank - 1
            ladder.append({
                "is_divider": True,
                "hidden_channels": hidden,
                "hidden_start": previous_rank + 1,
                "hidden_end": rank - 1,
                "dot_count": min(hidden, 60),
            })
        ladder.append(row)
        previous_rank = rank
    return ladder


def display_short_title(value: Any) -> str:
    original = " ".join(str(value or "").split())
    cleaned = re.sub(r"#[\w-]+", " ", original, flags=re.UNICODE)
    cleaned = " ".join(cleaned.split()).rstrip(" .,:;!?-–—|/")
    return cleaned or original


def _ratio_display(value: Any) -> str:
    return f"{float(value or 0):.1f}"


def _top_outlier_cards(
    rows: list[dict[str, Any]],
    *,
    pool_by_channel: dict[str, dict[str, Any]],
    own_channel_ids: set[str],
    early: bool = False,
    views_floor: int = 5_000,
) -> list[dict[str, Any]]:
    eligible = customer_visible_outlier_rows(
        [
            row for row in rows
            if str(row.get("youtube_channel_id") or "") in pool_by_channel
        ],
        score_key="speed_ratio" if early else "outlier_ratio",
        views_floor=views_floor,
    )
    creators_by_theme: dict[str, set[str]] = defaultdict(set)
    for row in eligible:
        theme = str(row.get("theme_label") or "").strip()
        if theme:
            creators_by_theme[theme].add(str(row.get("youtube_channel_id") or ""))
    cards = []
    for row in eligible:
        channel_id = str(row.get("youtube_channel_id") or "")
        # Persisted outlier rows always include baseline. Treat an omitted
        # value as legacy/caller-provided data, while an explicit zero means
        # the channel did not meet the baseline sample minimum.
        has_usual = row.get("baseline") is None or float(row.get("baseline") or 0) > 0
        displayed_multiplier = float(
            row.get("speed_ratio" if early else "outlier_ratio") or 0
        )
        show_multiplier = has_usual and displayed_multiplier >= MIN_CARD_MULTIPLIER
        cards.append(
            {
                "video_id": str(row.get("video_id") or ""),
                "url": f"https://youtube.com/shorts/{row.get('video_id')}",
                "title": display_short_title(row.get("title") or "Untitled Short"),
                "channel_name": (
                    "You"
                    if channel_id in own_channel_ids
                    else str(pool_by_channel[channel_id].get("title") or "Untitled channel")
                ),
                "views": int(row.get("views") or 0),
                "views_display": compact_number(row.get("views")),
                "ratio": float(row.get("outlier_ratio") or 0),
                "ratio_display": (
                    _ratio_display(row.get("outlier_ratio")) if show_multiplier else ""
                ),
                "speed_ratio": float(row.get("speed_ratio") or 0),
                "has_usual": has_usual,
                "show_multiplier": show_multiplier,
                "age_days": float(row.get("age_days") or 0),
                "duration_s": int(row.get("duration_s") or 0),
                "thumbnail_url": f"https://i.ytimg.com/vi/{row.get('video_id')}/hqdefault.jpg",
                "theme_label": str(row.get("theme_label") or ""),
                "format_label": str(row.get("format_label") or ""),
                "selection_label": str(row.get("selection_label") or ""),
                "badges": [badge for badge in (
                    str(row.get("selection_label") or ""),
                    (
                        f"Worked for {len(creators_by_theme[str(row.get('theme_label') or '')])} creators"
                        if len(creators_by_theme[str(row.get("theme_label") or "")]) >= 2 else ""
                    ),
                    (
                        "High engagement" if float(row.get("baseline_engagement") or 0) > 0
                        and float(row.get("engagement") or 0) >= 2 * float(row.get("baseline_engagement") or 0)
                        else ""
                    ),
                    "Story" if row.get("format_label") == "story" else "",
                ) if badge],
            }
        )
    return cards


def _pattern_line(cards: list[dict[str, Any]]) -> str:
    if not cards:
        return ""
    stories = sum(card.get("format_label") == "story" for card in cards)
    durations = [int(card["duration_s"]) for card in cards]
    theme_counts = defaultdict(int)
    for card in cards:
        theme = str(card.get("theme_label") or "").strip()
        if theme:
            theme_counts[theme] += 1
    repeated = sorted(theme_counts.items(), key=lambda item: (-item[1], item[0].casefold()))
    repeated = [item for item in repeated if item[1] >= 2]
    details = []
    if repeated:
        details.append(f"{repeated[0][1]} of {len(cards)} winners were about {repeated[0][0]}")
    if repeated or stories >= 2:
        details.append("1 was a story" if stories == 1 else f"{stories} were stories")
    duration_text = (
        f"Most ran {_whole_percentile(durations, .25)}–"
        f"{_whole_percentile(durations, .75)}s."
    )
    return f"Last week's pattern: {'; '.join(details)}. {duration_text}" if details else duration_text


def load_customer_niche_page(
    conn,
    *,
    owner_user_id: str,
    brand_id: str,
    cohort_start: str = "",
    ranking: str = "subscribers",
    include_hidden: bool = False,
) -> dict[str, Any] | None:
    status_clause = "" if include_hidden else "AND COALESCE(n.status,'active')='active'"
    brand = conn.execute(
        f"""
        SELECT CAST(b.id AS VARCHAR), b.name, n.id, n.slug, n.name,
               COALESCE(n.owner_type,'minti'),CAST(n.owner_brand_id AS VARCHAR)
        FROM shorts_brands b
        JOIN niches n ON n.id = b.niche_id
        WHERE CAST(b.id AS VARCHAR) = CAST(? AS VARCHAR)
          AND CAST(b.owner_user_id AS VARCHAR) = CAST(? AS VARCHAR)
          {status_clause}
        LIMIT 1
        """,
        [brand_id, owner_user_id],
    ).fetchone()
    if not brand:
        return None
    niche, snapshot_rows = load_niche_snapshot(conn, str(brand[3]))
    if not niche:
        return None
    subscriber_pool = _ranked_pool(snapshot_rows, niche)
    owner_type = str((brand[5] if len(brand) > 5 else niche.get("owner_type")) or "minti")
    is_brand_owned = owner_type == "brand"
    publishing_channel_id = brand_publishing_channel_id(conn, owner_user_id, brand_id)
    own_channel_ids = {publishing_channel_id} if publishing_channel_id else set()
    pool_by_channel = {
        str(row.get("youtube_channel_id") or ""): row for row in subscriber_pool
    }
    cohorts = list_niche_cohorts(conn, niche["id"])
    completed_cohort = latest_completed_weekly_cohort(conn, niche["slug"])
    cohorts = _cohort_options(cohorts, completed_cohort)
    selected_cohort = (
        cohort_start if cohort_start in cohorts else completed_cohort
    )
    ranking = _ranking_key(ranking)
    weekly_views = (
        load_weekly_channel_short_views(niche["slug"], selected_cohort) or {}
        if selected_cohort else {}
    )
    selected_start = date.fromisoformat(selected_cohort) if selected_cohort else None
    four_week_short_counts = (
        load_channel_short_counts(niche["slug"], selected_start, weeks=4) or {}
        if selected_start else {}
    )
    growth_snapshots = [
        load_weekly_channel_short_views_snapshot(
            niche["slug"], selected_start - timedelta(days=7 * offset),
        )
        for offset in range(1, 5)
    ] if selected_start else []
    growth_metrics = _channel_growth_metrics(
        [str(row.get("youtube_channel_id") or "") for row in subscriber_pool],
        weekly_views,
        growth_snapshots,
    )
    growth_ready_count = sum(
        metric.get("status") == "measured" for metric in growth_metrics.values()
    )
    exact_previous_weeks = sum(
        bool(snapshot and snapshot.get("exact") is True)
        for snapshot in growth_snapshots
    )
    additional_snapshot_weeks = max(0, 2 - exact_previous_weeks)
    if growth_ready_count < 5:
        additional_snapshot_weeks = max(1, additional_snapshot_weeks)
    growth_available_date = (
        cohort_settle_date(selected_start) + timedelta(days=7 * additional_snapshot_weeks)
        if selected_start else None
    )
    previous_start = (
        selected_start - timedelta(days=7) if selected_start else None
    )
    previous_views = (
        load_weekly_channel_short_views(niche["slug"], previous_start)
        if previous_start else None
    )
    previous_pool = subscriber_pool
    previous_snapshot_found = False
    try:
        snapshot = str(niche.get("snapshot_date") or "")
        previous_snapshot = conn.execute(
            """SELECT MAX(snapshot_date) FROM niche_channels
               WHERE niche_id=? AND snapshot_date<?""",
            [niche["id"], snapshot],
        ).fetchone() if snapshot else None
        if previous_snapshot and previous_snapshot[0]:
            _previous_niche, previous_rows = load_niche_snapshot(
                conn, niche["slug"], str(previous_snapshot[0]),
            )
            previous_pool = _ranked_pool(previous_rows, niche)
            previous_snapshot_found = True
    except Exception:
        previous_pool = subscriber_pool
    current_rank_maps = {
        key: _rank_map(
            subscriber_pool, key, weekly_views, growth_metrics,
            four_week_short_counts,
        )
        for key, _label in RANKING_OPTIONS
    }
    previous_rank_maps = {
        "weekly_views": (
            _rank_map(previous_pool, "weekly_views", previous_views or {})
            if previous_views is not None else {}
        ),
        "growth": {},
        "shorts_per_week": {},
        "subscribers": (
            _rank_map(previous_pool, "subscribers", previous_views or {})
            if previous_snapshot_found else {}
        ),
    }
    has_previous_by_ranking = {
        "weekly_views": previous_views is not None,
        "growth": False,
        "shorts_per_week": False,
        "subscribers": previous_snapshot_found,
    }
    has_previous = has_previous_by_ranking[ranking]
    previous_ranks = previous_rank_maps[ranking]
    ranked_pool = _rank_pool(
        subscriber_pool, ranking, weekly_views, growth_metrics,
        four_week_short_counts,
    )
    ranked_rows = []
    for rank, row in enumerate(ranked_pool, start=1):
        channel_id = str(row.get("youtube_channel_id") or "")
        ranked_rows.append(_display_rank_row(
            row, rank, own_channel_ids,
            weekly_views=weekly_views,
            four_week_short_counts=four_week_short_counts,
            growth_metrics=growth_metrics,
            previous_rank=previous_ranks.get(channel_id),
            has_previous=has_previous,
        ))
        display_row = ranked_rows[-1]
        display_row["rank_by"] = {
            key: current_rank_maps[key].get(channel_id)
            for key, _label in RANKING_OPTIONS
        }
        display_row["rank_change_by"] = {}
        for key, _label in RANKING_OPTIONS:
            current_rank = current_rank_maps[key].get(channel_id)
            display_row["rank_change_by"][key] = (
                _rank_change_display(
                    current_rank,
                    previous_rank_maps[key].get(channel_id),
                    has_previous_by_ranking[key],
                )
                if current_rank is not None else "—"
            )
    peer_count = sum(
        str(row.get("youtube_channel_id") or "") not in own_channel_ids
        for row in subscriber_pool
    )
    own_index = next(
        (index for index, row in enumerate(ranked_rows) if row["is_you"]),
        None,
    )
    place = None
    if own_index is not None:
        rank = own_index + 1
        total = len(ranked_rows)
        neighbors = _condensed_ladder(ranked_rows, own_index)
        place = {
            "rank": rank,
            "total": total,
            "top_percent": max(1, math.ceil(rank * 100 / total)) if total else 0,
            "position_percent": (
                0.0 if total <= 1 else round((rank - 1) * 100 / (total - 1), 2)
            ),
            "neighbors": neighbors,
            "ranking": ranking,
        }

    build = niche_build_status(conn, niche["id"]) if is_brand_owned else {"building": False}
    as_of, outlier_rows = load_latest_niche_outliers(
        conn, niche["id"], cohort_start=selected_cohort, signal_type="weekly"
    )
    cards = _top_outlier_cards(
        outlier_rows,
        pool_by_channel=pool_by_channel,
        own_channel_ids=own_channel_ids,
        views_floor=niche_views_floor(niche),
    )
    pattern = ""
    if as_of and table_columns(conn, "niche_outlier_patterns"):
        pattern_row = conn.execute(
            """SELECT pattern_sentence FROM niche_outlier_patterns
               WHERE niche_id=? AND as_of=? LIMIT 1""", [niche["id"], as_of],
        ).fetchone()
        pattern = str((pattern_row[0] if pattern_row else "") or "").strip()
    if not pattern:
        pattern = _pattern_line(cards)
    early_as_of, early_rows = load_latest_niche_outliers(conn, niche["id"], signal_type="early")
    early_cards = _top_outlier_cards(
        early_rows, pool_by_channel=pool_by_channel, own_channel_ids=own_channel_ids, early=True,
        views_floor=niche_views_floor(niche),
    )
    ideas_as_of, short_ideas = load_niche_short_ideas(conn, niche["id"], brand_id)
    cards_by_video = {str(card.get("video_id") or ""): card for card in cards}
    for idea in short_ideas:
        idea["source_title"] = display_short_title(idea.get("source_title"))
        matching_card = cards_by_video.get(str(idea.get("source_video_id") or ""))
        if matching_card:
            idea["source_ratio"] = matching_card["ratio"]
            idea["source_ratio_display"] = matching_card["ratio_display"]
        else:
            idea["source_ratio_display"] = _ratio_display(idea.get("source_ratio"))
    recent_shorts = load_brand_recent_shorts(conn, brand_id, niche["id"])
    top_in_niche_ratio = max((float(card.get("ratio") or 0) for card in cards), default=0.0)
    top_in_niche_display = (
        f"{top_in_niche_ratio:.1f}".rstrip("0").rstrip(".") + "×"
        if top_in_niche_ratio > 0 else "—"
    )
    for platform in recent_shorts["platforms"]:
        if platform["platform"] == "youtube":
            platform["top_in_niche_display"] = top_in_niche_display
            platform["top_in_niche_available"] = top_in_niche_ratio > 0
    archive_ideas_enabled = archive_match_customer_enabled()
    _archive_as_of, archive_weekly_ideas = (
        load_brand_weekly_ideas(conn, niche["id"], brand_id)
        if archive_ideas_enabled else ("", [])
    )
    signal_windows = (
        niche_signal_windows(cohort_settle_date(selected_start))
        if selected_start else niche_signal_windows(_pacific_today())
    )
    return {
        "brand_id": str(brand[0]),
        "brand_name": str(brand[1] or "Customer"),
        "publishing_channel_id": publishing_channel_id,
        "niche_id": niche["id"],
        "niche_slug": niche["slug"],
        "niche_name": niche["name"],
        "owner_type": owner_type,
        "is_brand_owned": is_brand_owned,
        "build": build,
        "managed_channels": [
            {
                "channel_id": str(row.get("youtube_channel_id") or ""),
                "name": str(row.get("title") or "Untitled channel"),
                "subscribers_display": compact_number(row.get("subscriber_count")) if int(row.get("subscriber_count") or 0) else "—",
                "is_own": str(row.get("youtube_channel_id") or "") in own_channel_ids,
                "added_by_label": (
                    "Your channel"
                    if str(row.get("youtube_channel_id") or "") in own_channel_ids
                    else "Added by you" if row.get("added_by") == "customer" else "Added by Minti"
                ),
            }
            for row in ranked_pool
        ] if is_brand_owned else [],
        "insights_ready": peer_count >= 5 if is_brand_owned else len(ranked_rows) >= 5,
        "peer_count": peer_count,
        "pool_size": len(ranked_rows),
        "ranking": ranking,
        "ranking_label": dict(RANKING_OPTIONS)[ranking],
        "ranking_options": [
            {"key": key, "label": label} for key, label in RANKING_OPTIONS
        ],
        "ranking_rows": ranked_rows,
        "show_weekly_change": previous_views is not None,
        "growth_snapshot_quality": [
            {
                "cohort_start": snapshot.get("cohort_start") if snapshot else "",
                "snapshot_date": snapshot.get("snapshot_date") if snapshot else "",
                "exact": bool(snapshot and snapshot.get("exact")),
                "offset_days": snapshot.get("offset_days") if snapshot else None,
            }
            for snapshot in growth_snapshots
        ],
        "growth_ready_count": growth_ready_count,
        "growth_available_date": (
            growth_available_date.isoformat() if growth_available_date else ""
        ),
        "growth_available_date_display": (
            growth_available_date.strftime("%b %-d") if growth_available_date else ""
        ),
        "initial_rank": (
            current_rank_maps["subscribers"].get(publishing_channel_id)
            if publishing_channel_id else None
        ),
        "as_of": as_of,
        "as_of_display": _date_display(as_of or build.get("completed_at")),
        "place": place,
        "cards": cards,
        "early_cards": early_cards,
        "early_as_of": early_as_of,
        "cohorts": cohorts,
        "selected_cohort": selected_cohort,
        "cohort_start_display": date.fromisoformat(selected_cohort).strftime("%b %-d") if selected_cohort else "",
        "cohort_end_display": (date.fromisoformat(selected_cohort) + timedelta(days=6)).strftime("%b %-d") if selected_cohort else "",
        "early_start_display": signal_windows["early_start"].strftime("%b %-d"),
        "next_update_display": (
            next_settle_date(_pacific_today())
        ).strftime("%b %-d") if selected_cohort else "",
        "pattern": pattern,
        "ideas_as_of": ideas_as_of,
        "short_ideas": short_ideas[:2],
        "recent_shorts": recent_shorts,
        "archive_match_ideas_enabled": archive_ideas_enabled,
        "weekly_ideas": archive_weekly_ideas[:3],
    }
