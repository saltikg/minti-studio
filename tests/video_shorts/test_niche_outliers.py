import json
from datetime import date, datetime, timezone

import pytest

from app.video_shorts.services import niche_outliers


def test_compute_niche_outliers_uses_settled_window_median(monkeypatch, tmp_path):
    monkeypatch.setattr(
        niche_outliers,
        "_current_pool",
        lambda _slug: (
            {"id": 7, "slug": "menopause_hormones"},
            [
                {"youtube_channel_id": "channel-a"},
                {"youtube_channel_id": "channel-b"},
            ],
        ),
    )
    manifest = {
        "version": "niche-outliers-v1",
        "uploads": {
            "channel-a": [
                {"video_id": "a1", "title": "Normal one", "published_at": "2026-11-01T18:00:00Z"},
                {"video_id": "a2", "title": "Normal two", "published_at": "2026-11-05T18:00:00Z"},
                {"video_id": "a4", "title": "Normal four", "published_at": "2026-10-25T18:00:00Z"},
                {"video_id": "a5", "title": "Normal five", "published_at": "2026-10-28T18:00:00Z"},
                {"video_id": "a3", "title": "Normal three", "published_at": "2026-11-10T18:00:00Z"},
                {"video_id": "hit", "title": "Working now", "published_at": "2026-11-15T18:00:00Z"},
                {"video_id": "duet", "title": "#Duet with someone", "published_at": "2026-11-16T18:00:00Z"},
                {"video_id": "tiny", "title": "A six second clip", "published_at": "2026-11-17T18:00:00Z"},
                {"video_id": "early", "title": "Early winner", "published_at": "2026-11-20T18:00:00Z"},
                {"video_id": "young", "title": "Too young", "published_at": "2026-11-23T18:00:00Z"},
            ],
            "channel-b": [
                {"video_id": "b1", "title": "One", "published_at": "2026-11-01T18:00:00Z"},
                {"video_id": "b2", "title": "Two", "published_at": "2026-11-02T18:00:00Z"},
            ],
        },
        "videos": {
            "a1": {"duration_s": 60, "views": 100, "likes": 1, "comments": 0},
            "a2": {"duration_s": 70, "views": 100, "likes": 1, "comments": 0},
            "a4": {"duration_s": 60, "views": 100, "likes": 1, "comments": 0},
            "a5": {"duration_s": 60, "views": 100, "likes": 1, "comments": 0},
            "a3": {"duration_s": 80, "views": 100, "likes": 1, "comments": 0},
            "hit": {"duration_s": 90, "views": 10000, "likes": 400, "comments": 100},
            "duet": {"duration_s": 60, "views": 100000, "likes": 100, "comments": 10},
            "tiny": {"duration_s": 6, "views": 100000, "likes": 100, "comments": 10},
            "early": {"duration_s": 35, "views": 20000, "likes": 500, "comments": 50},
            "young": {"duration_s": 30, "views": 50000, "likes": 500, "comments": 50},
            "b1": {"duration_s": 30, "views": 100, "likes": 0, "comments": 0},
            "b2": {"duration_s": 30, "views": 5000, "likes": 0, "comments": 0},
        },
    }
    path = tmp_path / "niche_outliers" / "menopause_hormones" / "2026-11-24.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")

    result = niche_outliers.compute_niche_outlier_shorts(
        "menopause_hormones",
        "2026-11-24",
        cache_root=tmp_path,
    )

    assert result["channels_with_5_shorts"] == 1
    assert result["channels_with_3_shorts"] == 1
    assert result["outlier_count"] == 3
    weekly_rows = [row for row in result["rows"] if row["signal_type"] == "weekly"]
    weekly = next(row for row in weekly_rows if row["video_id"] == "hit")
    early = next(row for row in result["rows"] if row["signal_type"] == "early")
    assert weekly["video_id"] == "hit"
    assert [row["video_id"] for row in weekly_rows] == ["hit", "a3"]
    assert weekly_rows[1]["selection_label"] == "Top Shorts this week"
    assert weekly["baseline"] == 100
    assert weekly["outlier_ratio"] == 100
    assert weekly["engagement"] == 0.05
    assert weekly["baseline_engagement"] == 0.01
    assert early["video_id"] == "early"
    assert result["cohort_start"] == "2026-11-09"
    assert result["cohort_end"] == "2026-11-15"
    assert result["early_start"] == "2026-11-16"
    assert result["early_end"] == "2026-11-22"


def test_zero_view_short_has_no_engagement_ratio():
    windows = niche_outliers.niche_signal_windows(date(2026, 12, 16))
    baseline_start = windows["run_start"] - niche_outliers.timedelta(days=60)
    baseline_end = windows["run_start"] - niche_outliers.timedelta(days=7)
    uploads = [
        {"video_id": f"base-{index}", "published_at": f"2026-11-0{index + 1}T18:00:00Z"}
        for index in range(4)
    ] + [{"video_id": "zero", "published_at": "2026-12-09T18:00:00Z"}]
    videos = {
        **{f"base-{index}": {"duration_s": 30, "views": 100} for index in range(4)},
        "zero": {"duration_s": 30, "views": 0, "likes": 0, "comments": 0},
    }

    _ready, rows = niche_outliers._compute_channel_outlier_rows(
        channel_id="channel-zero",
        channel_uploads=uploads,
        videos=videos,
        niche_id=1,
        as_of_date=date(2026, 12, 16),
        run_start=windows["run_start"],
        cohort_start=windows["cohort_start"],
        cohort_end=windows["cohort_end"],
        baseline_start=baseline_start,
        baseline_end=baseline_end,
        early_start=windows["early_start"],
        early_end=windows["early_end"],
    )

    zero = next(row for row in rows if row["video_id"] == "zero")
    assert _ready is False
    assert zero["baseline"] == 0
    assert zero["engagement"] is None
    assert zero["outlier_ratio"] == 0


def test_persist_normalizes_missing_engagement_for_zero_view_rows(monkeypatch):
    inserted = []

    class Result:
        @staticmethod
        def fetchall():
            return []

    class Connection:
        def execute(self, sql, params=None):
            if "INSERT INTO niche_outlier_shorts" in sql:
                inserted.append(params)
            return Result()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(niche_outliers, "get_db", Connection)
    monkeypatch.setattr(niche_outliers, "table_columns", lambda *_args: {"id"})
    niche_outliers.persist_niche_outlier_shorts({
        "niche_id": 1,
        "as_of": "2026-12-22",
        "rows": [{
            "niche_id": 1, "as_of": "2026-12-22", "youtube_channel_id": "UC1",
            "video_id": "zero", "title": "Zero", "published_at": "2026-12-18T00:00:00Z",
            "duration_s": 30, "views": 0, "baseline": 4, "outlier_ratio": 0,
            "engagement": None, "baseline_engagement": None, "signal_type": "early",
            "cohort_start": "2026-12-07", "age_days": 4, "speed_ratio": 0,
            "llm_in_category": False, "on_topic": False, "topic_status": "off_topic",
        }],
    })

    assert inserted[0][10:12] == [0.0, 0.0]


def test_bad_channel_does_not_fail_entire_niche(monkeypatch, tmp_path):
    monkeypatch.setattr(
        niche_outliers,
        "_current_pool",
        lambda _slug: (
            {"id": 7, "slug": "test-niche"},
            [{"youtube_channel_id": "bad"}, {"youtube_channel_id": "good"}],
        ),
    )
    manifest = {
        "version": "niche-outliers-v1",
        "uploads": {"bad": [], "good": []},
        "videos": {},
    }
    path = tmp_path / "niche_outliers" / "test-niche" / "2026-12-16.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    original = niche_outliers._compute_channel_outlier_rows

    def compute(**kwargs):
        if kwargs["channel_id"] == "bad":
            raise ValueError("bad channel data")
        return original(**kwargs)

    monkeypatch.setattr(niche_outliers, "_compute_channel_outlier_rows", compute)

    result = niche_outliers.compute_niche_outlier_shorts(
        "test-niche", "2026-12-16", cache_root=tmp_path,
    )

    assert result["outlier_count"] == 0


def test_weekly_channel_short_views_uses_full_refresh_manifest(tmp_path):
    path = tmp_path / "niche_outliers" / "niche-a" / "2026-12-14.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "version": "niche-outliers-v1",
        "uploads": {
            "UC1": [
                {"video_id": "one", "title": "One", "published_at": "2026-12-01T18:00:00Z"},
                {"video_id": "long", "title": "Long", "published_at": "2026-12-02T18:00:00Z"},
            ],
            "UC2": [
                {"video_id": "two", "title": "Two", "published_at": "2026-12-06T18:00:00Z"},
                {"video_id": "tiny", "title": "#duet reply", "published_at": "2026-12-06T19:00:00Z"},
                {"video_id": "later", "title": "Later", "published_at": "2026-12-07T18:00:00Z"},
            ],
        },
        "videos": {
            "one": {"duration_s": 60, "views": 1_200},
            "long": {"duration_s": 181, "views": 50_000},
            "two": {"duration_s": 30, "views": 800},
            "tiny": {"duration_s": 10, "views": 300},
            "later": {"duration_s": 30, "views": 9_000},
        },
    }), encoding="utf-8")

    totals = niche_outliers.load_weekly_channel_short_views(
        "niche-a", "2026-11-30", cache_root=tmp_path,
    )

    assert totals == {"UC1": 1_200, "UC2": 1_100}
    assert niche_outliers.load_weekly_channel_short_views(
        "missing", "2026-11-30", cache_root=tmp_path,
    ) is None


def test_channel_short_counts_use_publish_dates_across_four_settled_weeks(tmp_path):
    path = tmp_path / "niche_outliers" / "niche-a" / "2026-12-14.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "version": "niche-outliers-v1",
        "uploads": {
            "UC1": [
                {"video_id": "before", "published_at": "2026-11-09T07:59:59Z"},
                {"video_id": "first", "published_at": "2026-11-09T08:00:00Z"},
                {"video_id": "last", "published_at": "2026-12-07T07:59:59Z"},
                {"video_id": "after", "published_at": "2026-12-07T08:00:00Z"},
                {"video_id": "long", "published_at": "2026-11-20T18:00:00Z"},
            ],
            "UC2": [],
        },
        "videos": {
            "before": {"duration_s": 30},
            "first": {"duration_s": 180},
            "last": {"duration_s": 30},
            "after": {"duration_s": 30},
            "long": {"duration_s": 181},
        },
    }), encoding="utf-8")

    counts = niche_outliers.load_channel_short_counts(
        "niche-a", date(2026, 11, 30), weeks=4, cache_root=tmp_path,
    )

    assert counts == {"UC1": 2, "UC2": 0}
    assert niche_outliers.load_channel_short_counts(
        "missing", date(2026, 11, 30), weeks=4, cache_root=tmp_path,
    ) is None


def test_weekly_snapshot_uses_exact_settle_and_never_falls_back(tmp_path):
    cache_dir = tmp_path / "niche_outliers" / "test-niche"
    cache_dir.mkdir(parents=True)
    (cache_dir / "2026-12-07.json").write_text(json.dumps({
        "version": "niche-outliers-v1",
        "weekly_cohort_start": "2026-11-23",
        "weekly_channel_short_views": {"UC-1": 125},
        "uploads": {"UC-1": [{
            "video_id": "short-1", "published_at": "2026-11-17T08:00:00Z",
        }]},
        "videos": {"short-1": {"duration_s": 30, "views": 220}},
    }), encoding="utf-8")
    (cache_dir / "2026-12-14.json").write_text(json.dumps({
        "version": "niche-outliers-v1",
        "uploads": {"UC-1": [{
            "video_id": "short-1", "published_at": "2026-11-17T08:00:00Z",
        }]},
        "videos": {"short-1": {"duration_s": 30, "views": 220}},
    }), encoding="utf-8")

    exact = niche_outliers.load_weekly_channel_short_views_snapshot(
        "test-niche", date(2026, 11, 23), cache_root=tmp_path,
    )
    assert exact == {
        "views": {"UC-1": 125},
        "cohort_start": "2026-11-23",
        "target_snapshot_date": "2026-12-07",
        "snapshot_date": "2026-12-07",
        "exact": True,
        "offset_days": 0,
    }

    missing_exact = niche_outliers.load_weekly_channel_short_views_snapshot(
        "test-niche", date(2026, 11, 16), cache_root=tmp_path,
    )
    assert missing_exact is None


def test_latest_completed_weekly_cohort_ignores_calendar_until_settle_completes(tmp_path):
    cache_dir = tmp_path / "niche_outliers" / "test-niche"
    cache_dir.mkdir(parents=True)
    (cache_dir / "2026-12-14.json").write_text(json.dumps({
        "version": "niche-outliers-v1",
        "uploads": {"UC-1": [{
            "video_id": "short-1", "published_at": "2026-12-02T08:00:00Z",
        }]},
        "videos": {"short-1": {"duration_s": 30, "views": 900}},
    }), encoding="utf-8")

    class Result:
        def fetchall(self):
            return [(
                "niche_outliers:weekly:test-niche",
                datetime(2026, 12, 14, 12, 5, tzinfo=timezone.utc),
                "niche_outlier_weekly_complete",
            )]

    class Connection:
        def execute(self, _sql, _params):
            return Result()

    assert niche_outliers.latest_completed_weekly_cohort(
        Connection(), "test-niche", cache_root=tmp_path,
    ) == "2026-11-30"


@pytest.mark.parametrize(
    "title",
    ["#DUET reply", "Duet With creator", "#Stitch this", "STITCH WITH me", "Quick repost"],
)
def test_title_exclusions_are_case_insensitive(title):
    assert niche_outliers._is_excluded_short(title, 60)


def test_shorts_under_fifteen_seconds_are_excluded():
    assert niche_outliers._is_excluded_short("Ordinary title", 14)
    assert not niche_outliers._is_excluded_short("Ordinary title", 15)


def test_run_quota_stops_before_call_over_cap(monkeypatch):
    monkeypatch.setattr(niche_outliers, "require_youtube_quota_available", lambda **_kwargs: None)
    quota = niche_outliers.RunQuota(max_units=1)
    quota.reserve("videos.list")

    with pytest.raises(niche_outliers.NicheOutlierError, match="cap reached"):
        quota.reserve("playlistItems.list")


def test_weekly_refresh_due_wednesday_after_four_pacific():
    before = datetime(2026, 12, 2, 11, 59, tzinfo=timezone.utc)
    due = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

    assert not niche_outliers.weekly_refresh_due(before)
    assert niche_outliers.weekly_refresh_due(due)
    assert not niche_outliers.weekly_refresh_due(due, "2026-12-02T12:01:00Z")


def test_weekly_refresh_remains_due_after_wednesday_until_current_cycle_completes():
    thursday = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)

    assert niche_outliers.weekly_refresh_due(thursday, "2026-12-02T12:01:00Z")
    assert not niche_outliers.weekly_refresh_due(thursday, "2026-12-09T12:01:00Z")


def test_week_settles_three_days_after_sunday():
    assert niche_outliers.cohort_settle_date(date(2026, 12, 7)) == date(2026, 12, 16)
    assert niche_outliers.settled_cohort_start(date(2026, 12, 15)) == date(2026, 11, 30)
    assert niche_outliers.settled_cohort_start(date(2026, 12, 16)) == date(2026, 12, 7)


def test_daily_early_refresh_runs_once_after_four_pacific():
    before = datetime(2026, 11, 28, 11, 59, tzinfo=timezone.utc)
    due = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)

    assert not niche_outliers.daily_early_refresh_due(before)
    assert niche_outliers.daily_early_refresh_due(due)
    assert not niche_outliers.daily_early_refresh_due(due, "2026-11-28T12:01:00Z")


def test_daily_refresh_preserves_weekly_theme_metadata():
    row = {"video_id": "short-1", "theme_label": "", "format_label": None}

    assert niche_outliers._cohort_metadata_values(
        row, {"short-1": ("dua", "story")}
    ) == ("dua", "story")
    assert niche_outliers._cohort_metadata_values(
        {**row, "theme_label": "zikir", "format_label": "tip"},
        {"short-1": ("dua", "story")},
    ) == ("zikir", "tip")


def test_pattern_generation_uses_customer_top_six_and_builds_sentence(monkeypatch):
    monkeypatch.setattr(niche_outliers, "OPENAI_MODEL", "gpt-4.1-mini")
    monkeypatch.setattr(
        niche_outliers, "ensure_niche_policy",
        lambda *_args, **_kwargs: {"banned_theme_labels": ["Women's health"]},
    )
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            message = type(
                "Message",
                (),
                {"content": json.dumps({"items": [
                    {"video_id": str(index), "theme": "HRT safety" if index in {5, 6, 7} else f"theme {index}"}
                    for index in range(2, 8)
                ]})},
            )()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 100, "completion_tokens": 20})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = {
        "niche_id": 1,
        "as_of": "2026-11-25",
        "language": "en",
        "rows": [
            {
                "youtube_channel_id": f"channel-{index}",
                "video_id": str(index),
                "title": f"Title {index}",
                "duration_s": 20 + index,
                "views": 10_000 + index,
                "outlier_ratio": 4,
                "engagement": 0.02,
                "baseline_engagement": 0.02,
                "in_category": True,
                "format_label": "story" if index in {6, 7} else "explanation",
            }
            for index in range(8)
        ],
    }

    pattern = niche_outliers.generate_niche_outlier_pattern(result, client=client)

    assert len(calls) == 1
    assert calls[0]["model"] == "gpt-4.1-mini"
    assert len(json.loads(calls[0]["messages"][1]["content"])["titles"]) == 6
    assert pattern["source_count"] == 6
    assert pattern["pattern_sentence"] == (
        "Last week's pattern: 3 of 6 winners were about HRT safety; "
        "2 were stories. Most ran 23–26s."
    )
    assert pattern["estimated_cost_usd"] == 0.000072


def test_customer_visible_rows_preserve_niche_floor_screened_results():
    rows = [{
        "youtube_channel_id": "channel-1",
        "video_id": "low-floor-winner",
        "views": 3_500,
        "outlier_ratio": 4.2,
        "in_category": True,
        "engagement": 0.03,
        "baseline_engagement": 0.03,
    }]

    assert niche_outliers.customer_visible_outlier_rows(rows, views_floor=3_000) == rows


def test_customer_visible_rows_fail_closed_when_topic_verdict_is_missing():
    rows = [{
        "youtube_channel_id": "channel-1",
        "video_id": "unclassified-winner",
        "views": 50_000,
        "outlier_ratio": 10,
        "in_category": None,
        "engagement": 0.03,
        "baseline_engagement": 0.03,
    }]

    assert niche_outliers.customer_visible_outlier_rows(rows, views_floor=3_000) == []


def test_topic_fallback_is_empty_when_every_weekly_short_is_off_topic():
    rows = [{
        "youtube_channel_id": "channel-1", "video_id": "only-short",
        "views": 800, "outlier_ratio": 1.2, "in_category": False,
    }]

    selected = niche_outliers.customer_visible_outlier_rows(rows, views_floor=3_000)

    assert selected == []


def test_fallback_prefers_multiplier_then_views_and_labels_fillers():
    rows = [
        {"youtube_channel_id": "A", "video_id": "standout-1", "views": 8_000,
         "outlier_ratio": 5.0, "in_category": True},
        {"youtube_channel_id": "B", "video_id": "standout-2", "views": 7_000,
         "outlier_ratio": 4.0, "in_category": True},
        {"youtube_channel_id": "C", "video_id": "multiplier-1", "views": 900,
         "outlier_ratio": 2.0, "in_category": True},
        {"youtube_channel_id": "D", "video_id": "multiplier-2", "views": 600,
         "outlier_ratio": 1.5, "in_category": True},
        {"youtube_channel_id": "E", "video_id": "views-1", "views": 12_000,
         "outlier_ratio": 1.2, "in_category": True},
        {"youtube_channel_id": "F", "video_id": "views-2", "views": 11_000,
         "outlier_ratio": 1.1, "in_category": True},
    ]

    selected = niche_outliers.customer_visible_outlier_rows(rows, views_floor=3_000)

    assert [row["video_id"] for row in selected] == [
        "standout-1", "standout-2", "multiplier-1", "multiplier-2", "views-1",
        "views-2",
    ]
    assert [row["selection_label"] for row in selected] == [
        "", "", "Top Shorts this week", "Top Shorts this week", "Top Shorts this week",
        "Top Shorts this week",
    ]


def test_early_fallback_uses_speed_multiplier():
    rows = [
        {"youtube_channel_id": str(index), "video_id": str(index), "views": 500 + index,
         "speed_ratio": ratio, "in_category": True}
        for index, ratio in enumerate((2.5, 2.0, 1.5, 1.4, 1.3, 1.2))
    ]

    selected = niche_outliers.customer_visible_outlier_rows(
        rows, score_key="speed_ratio", views_floor=1_000,
    )

    assert len(selected) == 6
    assert [row["video_id"] for row in selected[:3]] == ["0", "1", "2"]
    assert all(row["selection_label"] == "Top Shorts this week" for row in selected)


def test_early_standout_requires_three_x_speed_and_view_floor_then_sorts_groups():
    rows = [
        {"youtube_channel_id": "fallback-high", "video_id": "fallback-high",
         "views": 8_000, "speed_ratio": 2.9, "in_category": True},
        {"youtube_channel_id": "standout-low", "video_id": "standout-low",
         "views": 3_000, "speed_ratio": 3.0, "in_category": True},
        {"youtube_channel_id": "standout-high", "video_id": "standout-high",
         "views": 4_000, "speed_ratio": 4.0, "in_category": True},
        {"youtube_channel_id": "under-floor", "video_id": "under-floor",
         "views": 2_999, "speed_ratio": 9.0, "in_category": True},
    ]

    selected = niche_outliers.customer_visible_outlier_rows(
        rows, score_key="speed_ratio", views_floor=3_000,
    )

    assert [row["video_id"] for row in selected] == [
        "standout-high", "standout-low", "under-floor", "fallback-high",
    ]
    assert [row["selection_label"] for row in selected] == [
        "", "", "Top Shorts this week", "Top Shorts this week",
    ]


def test_views_phase_fills_six_after_multiplier_fill():
    rows = [
        {"youtube_channel_id": str(index), "video_id": str(index), "views": 10_000 - index,
         "speed_ratio": ratio, "in_category": True}
        for index, ratio in enumerate((3.5, 2.5, 2.0, 1.8, 1.5, 0.9))
    ]

    selected = niche_outliers.customer_visible_outlier_rows(
        rows, score_key="speed_ratio", views_floor=1_000,
    )

    assert len(selected) == 6
    assert [row["video_id"] for row in selected] == ["0", "1", "2", "3", "4", "5"]


def test_four_standouts_still_fill_to_six_from_full_on_topic_pool():
    rows = [
        {
            "youtube_channel_id": str(index), "video_id": str(index),
            "views": 10_000 - index, "outlier_ratio": ratio,
            "in_category": True,
            "engagement": 0.001 if index == 5 else 0.03,
            "baseline_engagement": 0.03,
        }
        for index, ratio in enumerate((6.0, 5.0, 4.0, 3.0, 1.8, 1.0))
    ]

    selected = niche_outliers.customer_visible_outlier_rows(rows, views_floor=3_000)

    assert [row["video_id"] for row in selected] == ["0", "1", "2", "3", "4", "5"]
    assert [row["selection_label"] for row in selected] == [
        "", "", "", "", "Top Shorts this week", "Top Shorts this week",
    ]


def test_pattern_without_repeated_theme_or_two_stories_only_shows_duration(monkeypatch):
    monkeypatch.setattr(niche_outliers, "OPENAI_MODEL", "gpt-4.1-mini")
    monkeypatch.setattr(
        niche_outliers, "ensure_niche_policy",
        lambda *_args, **_kwargs: {"banned_theme_labels": ["Women's health"]},
    )

    class Completions:
        def create(self, **_kwargs):
            message = type("Message", (), {"content": json.dumps({"items": [
                {"video_id": str(index), "theme": f"theme {index}"}
                for index in range(3)
            ]})})()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 10, "completion_tokens": 5})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = {
        "niche_id": 1,
        "as_of": "2026-11-25",
        "language": "en",
        "rows": [
            {
                "youtube_channel_id": f"channel-{index}",
                "video_id": str(index),
                "title": f"Title {index}",
                "duration_s": 20 + (10 * index),
                "views": 10_000,
                "engagement": 0.02,
                "baseline_engagement": 0.02,
                "in_category": True,
                "format_label": "story" if index == 0 else "tip",
            }
            for index in range(3)
        ],
    }

    pattern = niche_outliers.generate_niche_outlier_pattern(result, client=client)

    assert pattern["pattern_sentence"] == "Most ran 25–35s."


def test_pattern_retries_broad_niche_theme_then_omits_it(monkeypatch):
    monkeypatch.setattr(niche_outliers, "OPENAI_MODEL", "gpt-4.1-mini")
    monkeypatch.setattr(
        niche_outliers, "ensure_niche_policy",
        lambda *_args, **_kwargs: {"banned_theme_labels": ["Creator education"]},
    )
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            message = type("Message", (), {"content": json.dumps({"items": [
                {"video_id": "a", "theme": "Creator education"},
                {"video_id": "b", "theme": "Creator education"},
            ]})})()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 10, "completion_tokens": 5})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = {
        "niche_id": 1, "as_of": "2026-11-25", "language": "en",
        "rows": [
            {"youtube_channel_id": f"channel-{video_id}", "video_id": video_id,
             "title": f"Title {video_id}", "duration_s": duration, "views": 10_000,
             "engagement": .02, "baseline_engagement": .02, "in_category": True,
             "format_label": "tip"}
            for video_id, duration in (("a", 30), ("b", 50))
        ],
    }

    pattern = niche_outliers.generate_niche_outlier_pattern(result, client=client)

    assert len(calls) == 2
    assert pattern["pattern_sentence"] == "Most ran 35–45s."


def test_pattern_retries_incomplete_model_output_then_keeps_non_theme_summary(monkeypatch):
    monkeypatch.setattr(niche_outliers, "OPENAI_MODEL", "gpt-4.1-mini")
    monkeypatch.setattr(
        niche_outliers, "ensure_niche_policy",
        lambda *_args, **_kwargs: {"banned_theme_labels": ["Creator education"]},
    )
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            message = type("Message", (), {"content": json.dumps({"items": [
                {"video_id": "a", "theme": "Specific question"},
            ]})})()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 10, "completion_tokens": 5})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = {
        "niche_id": 1, "as_of": "2026-11-25", "language": "en",
        "rows": [
            {"youtube_channel_id": f"channel-{video_id}", "video_id": video_id,
             "title": f"Title {video_id}", "duration_s": duration, "views": 10_000,
             "engagement": .02, "baseline_engagement": .02, "in_category": True,
             "format_label": "story"}
            for video_id, duration in (("a", 30), ("b", 50))
        ],
    }

    pattern = niche_outliers.generate_niche_outlier_pattern(result, client=client)

    assert len(calls) == 2
    assert pattern["pattern_sentence"] == "Last week's pattern: 2 were stories. Most ran 35–45s."


def test_topic_classification_uses_one_call_per_short(monkeypatch, tmp_path):
    monkeypatch.setattr(niche_outliers, "OPENAI_MODEL", "gpt-4.1-mini")
    channel_path = tmp_path / "channels" / "UC1.json"
    channel_path.parent.mkdir(parents=True)
    channel_path.write_text(
        json.dumps({"payload": {"item": {"snippet": {"description": "Menopause clinic"}}}}),
        encoding="utf-8",
    )
    calls = []
    video_path = tmp_path / "niche_expansion" / "pool_video_details" / "batch.json"
    video_path.parent.mkdir(parents=True)
    video_path.write_text(
        json.dumps(
            {
                "payload": {
                    "items": [
                        {
                            "id": "a",
                            "snippet": {
                                "description": "Estrogen cream details #menopause" * 30,
                                "tags": ["HRT"],
                            },
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            in_category = "First" in kwargs["messages"][1]["content"]
            message = type(
                "Message", (), {"content": json.dumps({
                    "in_category": in_category,
                    "reason": "The Short itself matches the core topic." if in_category
                    else "The Short itself is outside the core topic.",
                })}
            )()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 50, "completion_tokens": 5})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = {
        "definition": {
            "name": "Women's Hormones & Midlife Health",
            "description": "A stored category definition.",
            "core_topics": ["menopause"],
            "adjacent_topics": ["midlife mood"],
            "excluded_topics": ["male health"],
            "definition_version": 2,
        },
        "rows": [
            {"youtube_channel_id": "UC1", "video_id": "a", "title": "First title"},
            {"youtube_channel_id": "UC1", "video_id": "b", "title": "Second title"},
        ]
    }

    usage = niche_outliers.classify_niche_outlier_topics(
        result, cache_root=tmp_path, client=client
    )

    assert len(calls) == 2
    assert [row["in_category"] for row in result["rows"]] == [True, False]
    assert "Stored category definition:" in calls[0]["messages"][1]["content"]
    assert "Menopause clinic" not in calls[0]["messages"][1]["content"]
    assert "Video description: " in calls[0]["messages"][1]["content"]
    assert "Hashtags: HRT, #menopause" in calls[0]["messages"][1]["content"]
    assert "Judge the title first" in calls[0]["messages"][0]["content"]
    assert "Short's own main subject" in calls[0]["messages"][0]["content"]
    assert "When the title's own topic is ambiguous, return false" in calls[0]["messages"][0]["content"]
    assert result["rows"][0]["topic_reason"] == "The Short itself matches the core topic."
    description_line = next(
        line for line in calls[0]["messages"][1]["content"].splitlines()
        if line.startswith("Video description:")
    )
    assert len(description_line.removeprefix("Video description: ")) == 500
    assert usage["input_tokens"] == 100
    assert usage["output_tokens"] == 10


def test_refresh_classifies_full_pool_before_caps_and_fallback(monkeypatch):
    rows = [
        {
            "signal_type": "weekly", "youtube_channel_id": "off", "video_id": "off",
            "views": 100_000, "outlier_ratio": 100, "engagement": .05,
            "baseline_engagement": .02,
        },
        *[
            {
                "signal_type": "weekly", "youtube_channel_id": f"on-{index}",
                "video_id": f"on-{index}", "views": views, "outlier_ratio": ratio,
                "engagement": .05, "baseline_engagement": .02,
            }
            for index, (views, ratio) in enumerate([
                (8_000, 4.0), (7_000, 3.5), (2_000, 2.0),
                (1_500, 1.8), (900, 1.2), (800, 1.1),
            ])
        ],
    ]
    computed = {
        "niche": "test", "niche_id": 7, "as_of": "2026-12-22",
        "views_floor": 3_000, "rows": rows,
    }
    classified_ids = []
    persisted = []

    monkeypatch.setattr(
        niche_outliers, "refresh_niche_outlier_cache", lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        niche_outliers, "compute_niche_outlier_shorts",
        lambda *_args, **_kwargs: computed,
    )

    def classify(result, **_kwargs):
        for row in result["rows"]:
            classified_ids.append(row["video_id"])
            value = row["video_id"] != "off"
            row.update(
                llm_in_category=value, in_category=value, on_topic=value,
                topic_status="on_topic" if value else "off_topic",
            )
        return {"decisions": len(result["rows"])}

    monkeypatch.setattr(niche_outliers, "classify_niche_outlier_topics", classify)
    monkeypatch.setattr(
        niche_outliers, "persist_niche_outlier_shorts",
        lambda result: persisted.extend(result["rows"]),
    )

    result = niche_outliers.refresh_compute_and_persist("test", "2026-12-22")

    assert classified_ids == [row["video_id"] for row in rows]
    assert len(persisted) == len(rows)
    assert all(type(row["in_category"]) is bool for row in persisted)
    assert result["selected_count"] == 6
    assert result["outlier_count"] == 6


def test_topic_selection_uses_full_on_topic_pool_for_fallback():
    rows = [
        {
            "youtube_channel_id": "off", "video_id": "off", "views": 100_000,
            "outlier_ratio": 100, "in_category": False,
        },
        *[
            {
                "youtube_channel_id": f"on-{index}", "video_id": f"on-{index}",
                "views": views, "outlier_ratio": ratio, "in_category": True,
            }
            for index, (views, ratio) in enumerate([
                (8_000, 4.0), (7_000, 3.5), (2_000, 2.0),
                (1_500, 1.8), (900, 1.2), (800, 1.1),
            ])
        ],
    ]

    selected = niche_outliers.customer_visible_outlier_rows(rows, views_floor=3_000)

    assert len(selected) == 6
    assert "off" not in {row["video_id"] for row in selected}
    assert {row["video_id"] for row in selected} == {
        "on-0", "on-1", "on-2", "on-3", "on-4", "on-5",
    }


def test_versioned_brand_niche_does_not_force_off_topic_row_on_topic():
    row = {"llm_in_category": False, "topic_override": None}
    assert niche_outliers._resolved_in_category(
        row, brand_owned=True, has_versioned_identity=True,
    ) is False
    assert niche_outliers._resolved_in_category(
        row, brand_owned=True, has_versioned_identity=False,
    ) is True


def test_whole_percentile_interpolates():
    durations = [33, 39, 58, 80, 95, 134]

    assert niche_outliers._whole_percentile(durations, 0.25) == 44
    assert niche_outliers._whole_percentile(durations, 0.75) == 91
