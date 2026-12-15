from datetime import date, datetime

from app.video_shorts.services import customer_niche


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _CustomerConnection:
    def execute(self, sql, params=None):
        if "FROM shorts_brands" in sql:
            return _Result([("brand-1", "Brand", 7, "niche-slug", "Niche")])
        raise AssertionError("unexpected query")


def test_connected_channel_is_you_when_source_channels_share_niche(monkeypatch):
    rows = [
        {"youtube_channel_id": "UC-B", "title": "Source B", "subscriber_count": 300},
        {"youtube_channel_id": "UC-A", "title": "Publishing A", "subscriber_count": 200},
        {"youtube_channel_id": "UC-C", "title": "Source C", "subscriber_count": 100},
    ]
    monkeypatch.setattr(
        customer_niche, "load_niche_snapshot",
        lambda *_args, **_kwargs: ({"id": 7, "slug": "niche-slug", "name": "Niche"}, rows),
    )
    monkeypatch.setattr(customer_niche, "_ranked_pool", lambda *_args: rows)
    monkeypatch.setattr(customer_niche, "brand_publishing_channel_id", lambda *_args: "UC-A")
    monkeypatch.setattr(customer_niche, "load_latest_niche_outliers", lambda *_args, **_kwargs: ("", []))
    monkeypatch.setattr(customer_niche, "load_niche_short_ideas", lambda *_args, **_kwargs: ("", []))
    monkeypatch.setattr(customer_niche, "load_brand_recent_shorts", lambda *_args, **_kwargs: {"platforms": []})
    monkeypatch.setattr(customer_niche, "load_brand_weekly_ideas", lambda *_args, **_kwargs: ("", []))
    monkeypatch.setattr(customer_niche, "archive_match_customer_enabled", lambda: False)

    page = customer_niche.load_customer_niche_page(
        _CustomerConnection(), owner_user_id="owner-1", brand_id="brand-1"
    )

    assert page["place"]["rank"] == 2
    assert [row["youtube_channel_id"] for row in page["place"]["neighbors"] if row["is_you"]] == ["UC-A"]


def test_compact_number():
    assert customer_niche.compact_number(28_800) == "28.8K"
    assert customer_niche.compact_number(1_200_000) == "1.2M"
    assert customer_niche.compact_number(720_473) == "720.5K"
    assert customer_niche.compact_number(7_000) == "7K"
    assert customer_niche.compact_number(999) == "999"


def test_cohort_options_never_falls_back_when_latest_settled_week_is_empty():
    assert customer_niche._cohort_options(["2026-11-16"], date(2026, 12, 7)) == [
        "2026-11-23", "2026-11-16",
    ]


def test_rank_row_uses_dash_for_zero_views_and_ratio():
    row = customer_niche._display_rank_row({
        "youtube_channel_id": "UC-ZERO", "title": "Zero Views",
        "subscriber_count": 1000, "views_90d": 0,
    }, 4, set())

    assert row["views_90d_display"] == "—"
    assert row["views_per_subscriber"] is None

    whole_ratio = customer_niche._display_rank_row({
        "youtube_channel_id": "UC-WHOLE", "title": "Whole Ratio",
        "subscriber_count": 1, "views_90d": 488,
    }, 5, set())
    assert whole_ratio["views_per_subscriber_display"] == "488"


def test_display_short_title_strips_hashtags_and_keeps_nonempty_fallback():
    assert customer_niche.display_short_title("Estrogen facts #menopause #HRT!!!") == "Estrogen facts"
    assert customer_niche.display_short_title("A secret #faith#prayer") == "A secret"
    assert customer_niche.display_short_title("#menopause #HRT") == "#menopause #HRT"


def test_pattern_line_handles_story_grammar_and_suppresses_weak_summary():
    one_story = [
        {"theme_label": "theme one", "format_label": "story", "duration_s": 30},
        {"theme_label": "theme two", "format_label": "tip", "duration_s": 50},
    ]
    assert customer_niche._pattern_line(one_story) == "Most ran 35–45s."

    repeated_theme = [
        {"theme_label": "HRT safety", "format_label": "story", "duration_s": 30},
        {"theme_label": "HRT safety", "format_label": "tip", "duration_s": 50},
    ]
    assert customer_niche._pattern_line(repeated_theme) == (
        "Last week's pattern: 2 of 2 winners were about HRT safety; "
        "1 was a story. Most ran 35–45s."
    )


def test_top_outlier_cards_filters_promoted_and_caps_channels():
    pool = {
        "UC1": {"title": "Channel One"},
        "UC2": {"title": "Channel Two"},
    }
    rows = [
        {
            "youtube_channel_id": "UC1", "video_id": "one", "title": "One",
            "views": 20_000, "outlier_ratio": 5, "duration_s": 30,
            "engagement": 0.02, "baseline_engagement": 0.02,
            "on_topic": True,
        },
        {
            "youtube_channel_id": "UC1", "video_id": "two", "title": "Two",
            "views": 18_000, "outlier_ratio": 4, "duration_s": 40,
            "engagement": 0.02, "baseline_engagement": 0.02,
            "on_topic": True,
        },
        {
            "youtube_channel_id": "UC1", "video_id": "three", "title": "Three",
            "views": 17_000, "outlier_ratio": 3.5, "duration_s": 50,
            "engagement": 0.02, "baseline_engagement": 0.02,
            "on_topic": True,
        },
        {
            "youtube_channel_id": "UC2", "video_id": "promoted", "title": "Promoted",
            "views": 50_000, "outlier_ratio": 8, "duration_s": 20,
            "engagement": 0.002, "baseline_engagement": 0.01,
            "on_topic": True,
        },
        {
            "youtube_channel_id": "UC2", "video_id": "small", "title": "Small",
            "views": 4_999, "outlier_ratio": 6, "duration_s": 25,
            "engagement": 0.02, "baseline_engagement": 0.01,
            "on_topic": True,
        },
        {
            "youtube_channel_id": "UC2", "video_id": "off-topic", "title": "First Aid",
            "views": 100_000, "outlier_ratio": 10, "duration_s": 45,
            "engagement": 0.02, "baseline_engagement": 0.01,
            "on_topic": False,
        },
    ]

    cards = customer_niche._top_outlier_cards(
        rows,
        pool_by_channel=pool,
        own_channel_ids={"UC1"},
    )

    assert [card["video_id"] for card in cards] == ["one", "two", "small"]
    assert [card["channel_name"] for card in cards] == ["You", "You", "Channel Two"]
    assert cards[-1]["selection_label"] == "Top Shorts this week"


def test_condensed_ladder_includes_nearby_future_and_dot_gaps():
    rows = [{
        "rank": rank,
        "channel_name": f"Channel {rank}",
        "subscribers": (31 - rank) * 1_000,
        "views_per_subscriber": float(rank),
        "best_views_per_subscriber": False,
        "is_you": rank == 15,
    } for rank in range(1, 31)]

    ladder = customer_niche._condensed_ladder(rows, 14)
    named = [row for row in ladder if not row.get("is_divider")]
    dividers = [row["hidden_channels"] for row in ladder if row.get("is_divider")]

    assert [row["rank"] for row in named] == [1, 13, 14, 15, 16, 17, 25]
    assert dividers == [11, 7]
    assert [row["dot_count"] for row in ladder if row.get("is_divider")] == [11, 7]
    assert len(named) == 7


def test_niche_uses_expected_empty_cohort_and_counts_only_peers(monkeypatch):
    rows = [
        {"youtube_channel_id": "UC-OWN", "title": "Own", "subscriber_count": 500,
         "added_by": "system"},
        *[
            {"youtube_channel_id": f"UC-{index}", "title": f"Peer {index}",
             "subscriber_count": 500 - index, "added_by": "admin"}
            for index in range(1, 6)
        ],
    ]

    class BrandConnection:
        def execute(self, sql, params=None):
            if "FROM shorts_brands b" in sql:
                return _Result([("brand-1", "Brand", 7, "niche-slug", "Niche", "brand", "brand-1")])
            raise AssertionError(f"unexpected query: {sql}")

    monkeypatch.setattr(
        customer_niche, "load_niche_snapshot",
        lambda *_args, **_kwargs: ({"id": 7, "slug": "niche-slug", "name": "Niche", "owner_type": "brand"}, rows),
    )
    monkeypatch.setattr(customer_niche, "_ranked_pool", lambda *_args: rows)
    monkeypatch.setattr(customer_niche, "brand_publishing_channel_id", lambda *_args: "UC-OWN")
    monkeypatch.setattr(customer_niche, "list_niche_cohorts", lambda *_args: [])
    monkeypatch.setattr(customer_niche, "load_latest_niche_outliers", lambda *_args, **_kwargs: ("", []))
    monkeypatch.setattr(customer_niche, "load_niche_short_ideas", lambda *_args, **_kwargs: ("", []))
    monkeypatch.setattr(customer_niche, "load_brand_recent_shorts", lambda *_args, **_kwargs: {"platforms": []})
    monkeypatch.setattr(customer_niche, "load_brand_weekly_ideas", lambda *_args, **_kwargs: ("", []))
    monkeypatch.setattr(customer_niche, "archive_match_customer_enabled", lambda: False)
    monkeypatch.setattr(customer_niche, "_pacific_today", lambda: date(2026, 11, 28))
    monkeypatch.setattr(
        customer_niche, "niche_build_status",
        lambda *_args: {"building": False, "status": "ready", "completed_at": datetime(2026, 11, 29, 5, 51)},
    )

    page = customer_niche.load_customer_niche_page(
        BrandConnection(), owner_user_id="owner-1", brand_id="brand-1"
    )

    assert page["insights_ready"] is True
    assert page["peer_count"] == 5
    assert page["selected_cohort"] == "2026-11-09"
    assert page["cohort_start_display"] == "Nov 9"
    assert page["cohort_end_display"] == "Nov 15"
    assert page["early_start_display"] == "Nov 16"
    assert page["as_of_display"] == "Nov 28, 2026"
    own = next(channel for channel in page["managed_channels"] if channel["is_own"])
    assert own["added_by_label"] == "Your channel"
