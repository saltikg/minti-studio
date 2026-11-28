from datetime import date, timedelta

from app.video_shorts.services.niche_minti_score import (
    _classified_match,
    _classified_theme,
    recent_shorts_platform,
)


def _row(as_of, age, views, engagement, *, video_id, trend=False):
    likes_and_comments = int(views * engagement)
    return {
        "video_id": video_id,
        "title": f"Short {video_id}",
        "published_at": as_of - timedelta(days=age),
        "views": views,
        "likes": likes_and_comments,
        "comments": 0,
        "trend_match": trend,
    }


def test_recent_shorts_uses_own_7_to_60_day_median_and_lists_measuring():
    as_of = date(2026, 11, 28)
    rows = [
        _row(as_of, 10, 100, .01, video_id="low"),
        _row(as_of, 15, 200, .02, video_id="middle-low"),
        _row(as_of, 20, 300, .03, video_id="middle", trend=True),
        _row(as_of, 40, 400, .04, video_id="older"),
        _row(as_of, 80, 500, .05, video_id="oldest"),
        _row(as_of, 3, 900, .09, video_id="young"),
    ]

    result = recent_shorts_platform(rows, as_of, "youtube")
    by_id = {row["video_id"]: row for row in result["rows"]}

    assert result["enough"] is True
    assert result["reference_count"] == 4
    assert result["baseline"] == 250
    assert result["baseline_display"] == "250"
    assert result["measured_count"] == 3
    assert result["measuring_count"] == 1
    assert by_id["low"]["ratio"] == .4
    assert by_id["middle-low"]["ratio"] == .8
    assert by_id["middle"]["ratio"] == 1.2
    assert by_id["middle"]["ratio_display"] == "1.2×"
    assert by_id["low"]["ratio_class"] == "muted"
    assert by_id["young"]["status"] == "measuring"
    assert [row["video_id"] for row in result["display_rows"]] == [
        "middle", "middle-low", "low", "young",
    ]
    assert result["default_row_count"] == 3
    assert result["display_row_count"] == 4


def test_recent_shorts_reports_not_enough_with_fewer_than_three_baseline_shorts():
    as_of = date(2026, 11, 28)
    rows = [
        _row(as_of, age, 100 * age, .01, video_id=str(age))
        for age in (8, 12, 80)
    ] + [_row(as_of, 2, 999, .05, video_id="young")]

    result = recent_shorts_platform(rows, as_of, "instagram")

    assert result["enough"] is False
    assert result["reference_count"] == 2
    assert result["measured_count"] == 0
    assert result["measuring_count"] == 1
    assert next(row for row in result["rows"] if row["video_id"] == "young")["status"] == "measuring"


def test_compact_trend_response_resolves_only_valid_theme_indexes():
    themes = ["dua", "ölüm ve ahiret"]

    assert _classified_theme({"theme_index": 1}, themes) == "ölüm ve ahiret"
    assert _classified_theme({"theme_index": -1}, themes) == ""
    assert _classified_theme({"theme_index": 9}, themes) == ""


def test_three_times_usual_is_accented_and_trailing_zero_is_removed():
    as_of = date(2026, 11, 28)
    rows = [_row(as_of, age, views, .01, video_id=str(age)) for age, views in (
        (8, 100), (12, 200), (20, 300), (40, 400), (80, 500),
    )]
    rows.append(_row(as_of, 9, 900, .01, video_id="outlier"))

    result = recent_shorts_platform(rows, as_of, "youtube")
    outlier = next(row for row in result["rows"] if row["video_id"] == "outlier")

    assert result["baseline"] == 300
    assert outlier["ratio"] == 3
    assert outlier["ratio_display"] == "3×"
    assert outlier["ratio_class"] == "outlier"


def test_half_view_median_is_rounded_for_display():
    as_of = date(2026, 11, 28)
    rows = [
        _row(as_of, age, views, .01, video_id=str(age))
        for age, views in ((8, 10_000), (10, 13_325), (12, 13_326), (14, 20_000))
    ]

    result = recent_shorts_platform(rows, as_of, "youtube")

    assert result["baseline"] == 13_325.5
    assert result["baseline_display"] == "13,326"
    assert {row["ratio_display"] for row in result["display_rows"]} == {"0.8×", "1×", "1.5×"}


def test_trend_match_requires_high_confidence_reason_and_evidence():
    themes = ["dua", "ölüm ve ahiret"]

    match = _classified_match({
        "theme_index": 0, "confidence": .93,
        "reason": "same specific prayer", "evidence": "title names the prayer",
    }, themes)
    assert match["matched"] is True
    assert match["theme"] == "dua"
    assert _classified_match({
        "theme_index": 0, "confidence": .7,
        "reason": "broadly spiritual", "evidence": "religious title",
    }, themes)["matched"] is False
