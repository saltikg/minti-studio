from datetime import date, timedelta

from app.video_shorts.services.niche_minti_score import _classified_match, _classified_theme, score_platform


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


def test_score_platform_uses_own_7_to_90_day_reference_and_lists_measuring():
    as_of = date(2026, 11, 28)
    rows = [
        _row(as_of, 10, 100, .01, video_id="low"),
        _row(as_of, 15, 200, .02, video_id="middle-low"),
        _row(as_of, 20, 300, .03, video_id="middle", trend=True),
        _row(as_of, 40, 400, .04, video_id="older"),
        _row(as_of, 80, 500, .05, video_id="oldest"),
        _row(as_of, 3, 900, .09, video_id="young"),
    ]

    result = score_platform(rows, as_of, "youtube")
    by_id = {row["video_id"]: row for row in result["rows"]}

    assert result["enough"] is True
    assert result["reference_count"] == 5
    assert result["scored_count"] == 3
    assert result["measuring_count"] == 1
    assert by_id["low"]["score"] == 0
    assert by_id["middle-low"]["score"] == 25
    assert by_id["middle"]["score"] == 50
    assert by_id["middle"]["score_label"] == "Solid"
    assert by_id["young"]["score_label"] == "Measuring…"
    assert result["avg_score"] == 25
    assert result["strong_engagement_count"] == 0
    assert [row["video_id"] for row in result["display_rows"]] == [
        "middle", "middle-low", "low", "young",
    ]
    assert result["default_row_count"] == 3
    assert result["display_row_count"] == 4


def test_score_platform_reports_not_enough_with_fewer_than_five_mature_shorts():
    as_of = date(2026, 11, 28)
    rows = [
        _row(as_of, age, 100 * age, .01, video_id=str(age))
        for age in (8, 12, 20, 40)
    ] + [_row(as_of, 2, 999, .05, video_id="young")]

    result = score_platform(rows, as_of, "instagram")

    assert result["enough"] is False
    assert result["reference_count"] == 4
    assert result["scored_count"] == 0
    assert result["measuring_count"] == 1
    assert next(row for row in result["rows"] if row["video_id"] == "young")["status"] == "measuring"


def test_compact_trend_response_resolves_only_valid_theme_indexes():
    themes = ["dua", "ölüm ve ahiret"]

    assert _classified_theme({"theme_index": 1}, themes) == "ölüm ve ahiret"
    assert _classified_theme({"theme_index": -1}, themes) == ""
    assert _classified_theme({"theme_index": 9}, themes) == ""


def test_missing_engagement_stays_missing_and_does_not_affect_score():
    as_of = date(2026, 11, 28)
    rows = [_row(as_of, age, views, .01, video_id=str(age)) for age, views in (
        (8, 100), (12, 200), (20, 300), (40, 400), (80, 500),
    )]
    rows[2]["likes"] = None
    rows[2]["comments"] = None

    result = score_platform(rows, as_of, "youtube")
    middle = next(row for row in result["rows"] if row["video_id"] == "20")

    assert middle["score"] == 50
    assert middle["likes"] is None
    assert middle["comments"] is None
    assert middle["engagement"] is None
    assert middle["engagement_pct"] is None
    assert middle["strong_engagement"] is False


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
