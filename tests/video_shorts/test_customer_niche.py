from datetime import date, datetime
from pathlib import Path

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


def test_page_keeps_completed_week_values_when_calendar_advanced_before_settle(monkeypatch):
    rows = [
        {"youtube_channel_id": "UC-B", "title": "Source B", "subscriber_count": 3_000},
        {"youtube_channel_id": "UC-A", "title": "Publishing A", "subscriber_count": 2_000},
        {"youtube_channel_id": "UC-C", "title": "Source C", "subscriber_count": 1_000},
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
    monkeypatch.setattr(customer_niche, "list_niche_cohorts", lambda *_args: [])
    monkeypatch.setattr(customer_niche, "_pacific_today", lambda: date(2026, 12, 16))
    monkeypatch.setattr(
        customer_niche, "latest_completed_weekly_cohort",
        lambda *_args, **_kwargs: "2026-11-30",
    )
    monkeypatch.setattr(
        customer_niche, "load_weekly_channel_short_views",
        lambda _slug, cohort: (
            {"UC-A": 1_000, "UC-B": 200, "UC-C": 50}
            if str(cohort) == "2026-11-30"
            else {"UC-A": 100, "UC-B": 500, "UC-C": 50}
        ),
    )
    monkeypatch.setattr(
        customer_niche, "load_weekly_channel_short_views_snapshot",
        lambda _slug, cohort: {
            "views": {"UC-A": 250, "UC-B": 400, "UC-C": 50},
            "cohort_start": str(cohort), "snapshot_date": "2026-12-07",
            "exact": True, "offset_days": 0,
        },
    )
    monkeypatch.setattr(
        customer_niche, "load_channel_short_counts",
        lambda _slug, _cohort, weeks=4: {"UC-A": 8, "UC-B": 2, "UC-C": 0},
    )

    page = customer_niche.load_customer_niche_page(
        _CustomerConnection(), owner_user_id="owner-1", brand_id="brand-1"
    )

    assert page["place"]["rank"] == 2
    own_row = next(row for row in page["place"]["neighbors"] if row.get("is_you"))
    assert own_row["rank_change_display"] == "—"
    assert [row["youtube_channel_id"] for row in page["place"]["neighbors"] if row["is_you"]] == ["UC-A"]
    client_own = next(row for row in page["ranking_rows"] if row["is_you"])
    assert client_own["rank_by"] == {
        "weekly_views": 1, "growth": 1, "subscribers": 2,
        "shorts_per_week": 1,
    }
    assert client_own["shorts_last_4_weeks"] == 8
    assert client_own["shorts_per_week"] == 2.0
    assert client_own["shorts_per_week_display"] == "2.0"
    assert client_own["rank_change_by"]["weekly_views"] == "↑1"
    assert page["show_weekly_change"] is True
    assert page["initial_rank"] == 2
    assert page["ranking"] == "subscribers"
    assert page["selected_cohort"] == "2026-11-30"
    assert page["cohort_start_display"] == "Nov 30"
    assert own_row["weekly_shorts_views"] == 1_000


def test_compact_number():
    assert customer_niche.compact_number(28_800) == "28.8K"
    assert customer_niche.compact_number(1_200_000) == "1.2M"
    assert customer_niche.compact_number(720_473) == "720.5K"
    assert customer_niche.compact_number(7_000) == "7K"
    assert customer_niche.compact_number(999) == "999"


def test_cohort_options_never_advances_past_latest_completed_settle():
    assert customer_niche._cohort_options(
        ["2026-12-07", "2026-11-30", "2026-11-23"], "2026-11-30",
    ) == ["2026-11-30", "2026-11-23"]
    assert customer_niche._cohort_options([], "2026-11-30") == ["2026-11-30"]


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


def test_rank_row_formats_shorts_per_week_with_one_decimal_and_zero_plain():
    base = {
        "youtube_channel_id": "UC-RATE", "title": "Rate",
        "subscriber_count": 1_000,
    }
    half = customer_niche._display_rank_row(
        base, 1, set(), four_week_short_counts={"UC-RATE": 2},
    )
    zero = customer_niche._display_rank_row(
        base, 1, set(), four_week_short_counts={"UC-RATE": 0},
    )

    assert half["shorts_last_4_weeks"] == 2
    assert half["shorts_per_week"] == 0.5
    assert half["shorts_per_week_display"] == "0.5"
    assert zero["shorts_per_week_display"] == "0"


def test_ranking_modes_and_weekly_change_follow_selected_metric():
    rows = [
        {"youtube_channel_id": "A", "title": "Alpha", "subscriber_count": 1_000},
        {"youtube_channel_id": "B", "title": "Beta", "subscriber_count": 500},
        {"youtube_channel_id": "C", "title": "Gamma", "subscriber_count": 2_000},
    ]
    views = {"A": 1_100, "B": 1_200, "C": 50}
    growth = {
        "A": {"status": "measured", "value": 1.0},
        "B": {"status": "measured", "value": -0.5},
        "C": {"status": "new", "value": None},
    }

    assert [row["youtube_channel_id"] for row in customer_niche._rank_pool(
        rows, "weekly_views", views,
    )] == ["B", "A", "C"]
    assert [row["youtube_channel_id"] for row in customer_niche._rank_pool(
        rows, "growth", views, growth,
    )] == ["A", "B", "C"]
    assert [row["youtube_channel_id"] for row in customer_niche._rank_pool(
        rows, "subscribers", views,
    )] == ["C", "A", "B"]
    assert [row["youtube_channel_id"] for row in customer_niche._rank_pool(
        rows, "shorts_per_week", views,
        four_week_short_counts={"A": 2, "B": 8, "C": 4},
    )] == ["B", "C", "A"]

    display = customer_niche._display_rank_row(
        rows[0], 2, {"A"}, weekly_views=views, growth_metrics=growth,
        previous_rank=4, has_previous=True,
    )
    assert display["weekly_shorts_views_display"] == "1.1K"
    assert display["growth_display"] == "+100%"
    assert display["rank_change_display"] == "↑2"
    assert customer_niche._rank_change_display(4, 2, True) == "↓2"
    assert customer_niche._rank_change_display(2, None, True) == "New"
    assert customer_niche._rank_change_display(2, None, False) == "—"


def test_weekly_and_growth_rank_maps_leave_unavailable_channels_unranked():
    rows = [
        {"youtube_channel_id": "A", "title": "Alpha", "subscriber_count": 1_000},
        {"youtube_channel_id": "B", "title": "Beta", "subscriber_count": 500},
        {"youtube_channel_id": "C", "title": "Gamma", "subscriber_count": 2_000},
        {"youtube_channel_id": "D", "title": "Delta", "subscriber_count": 999},
    ]
    views = {"A": 1_500, "B": 0, "C": 1_200, "D": 500}
    growth = {
        "A": {"status": "measured", "value": 0.5},
        "B": {"status": "no_shorts", "value": None},
        "C": {"status": "measured", "value": -0.2},
        "D": {"status": "new", "value": None},
    }

    assert customer_niche._rank_map(rows, "weekly_views", views) == {"A": 1, "C": 2, "D": 3}
    assert customer_niche._rank_map(rows, "growth", views, growth) == {"A": 1, "C": 2}
    assert customer_niche._rank_map(rows, "subscribers", views) == {
        "C": 1, "A": 2, "D": 3, "B": 4,
    }

    measured = customer_niche._display_rank_row(
        rows[0], 1, set(), weekly_views=views, growth_metrics=growth,
    )
    assert measured["growth_display"] == "+50%"
    negative = customer_niche._display_rank_row(
        rows[2], 2, set(), weekly_views=views, growth_metrics=growth,
    )
    assert negative["growth_display"] == "−20%"
    capped = customer_niche._display_rank_row(
        rows[0], 1, set(), weekly_views=views,
        growth_metrics={"A": {"status": "measured", "value": 12.0}},
    )
    assert capped["growth_display"] == ">+999%"


def test_growth_uses_only_exact_history_and_at_most_four_previous_weeks():
    metrics = customer_niche._channel_growth_metrics(
        ["measured"],
        {"measured": 2_000},
        [
            {"exact": True, "views": {"measured": 1_000}},
            {"exact": False, "views": {"measured": 99_000}},
            {"exact": True, "views": {"measured": 500}},
            {"exact": True, "views": {"measured": 250}},
            {"exact": True, "views": {"measured": 125}},
            {"exact": True, "views": {"measured": 1}},
        ],
    )

    assert metrics["measured"]["status"] == "measured"
    assert metrics["measured"]["weeks"] == 4
    assert metrics["measured"]["previous_views"] == [1_000, 500, 250, 125]
    assert metrics["measured"]["previous_average"] == 468.75
    assert round(metrics["measured"]["value"], 3) == 3.267


def test_growth_edge_cases_require_two_exact_weeks_without_a_volume_floor():
    metrics = customer_niche._channel_growth_metrics(
        ["measured", "under", "new", "insufficient", "none"],
        {"measured": 2_000, "under": 900, "new": 1_500,
         "insufficient": 1_500, "none": 0},
        [
            {"exact": True, "views": {
                "measured": 1_000, "under": 450, "new": 0,
                "insufficient": 500, "none": 8,
            }},
            {"exact": True, "views": {
                "measured": 500, "under": 450, "new": 0, "none": 4,
            }},
            {"exact": False, "views": {"insufficient": 500}},
        ],
    )

    assert metrics["measured"]["status"] == "measured"
    assert round(metrics["measured"]["value"], 3) == 1.667
    assert metrics["measured"]["previous_average"] == 750
    assert metrics["under"]["status"] == "measured"
    assert metrics["under"]["value"] == 1.0
    assert metrics["new"]["status"] == "new"
    assert metrics["insufficient"]["status"] == "insufficient"
    assert metrics["none"]["status"] == "no_shorts"


def test_growth_rank_map_includes_below_one_thousand_views():
    rows = [
        {"youtube_channel_id": "ranked", "title": "Ranked", "subscriber_count": 1_000},
        {"youtube_channel_id": "under", "title": "Under", "subscriber_count": 1_000},
    ]
    views = {"ranked": 1_000, "under": 999}
    growth = {
        "ranked": {"status": "measured", "value": 0.1},
        "under": {"status": "measured", "value": 5.0},
    }

    assert customer_niche._rank_map(rows, "growth", views, growth) == {
        "under": 1, "ranked": 2,
    }
    under = customer_niche._display_rank_row(
        rows[1], 2, set(), weekly_views=views, growth_metrics=growth,
    )
    assert under["growth_display"] == "+500%"
    assert under["growth_status"] == "measured"


def test_change_rank_requires_current_and_previous_volume_but_keeps_value():
    rows = [
        {"youtube_channel_id": "qualified", "title": "Qualified", "subscriber_count": 1},
        {"youtube_channel_id": "low-current", "title": "Low current", "subscriber_count": 1},
        {"youtube_channel_id": "low-previous", "title": "Low previous", "subscriber_count": 1},
    ]
    views = {"qualified": 1_000, "low-current": 999, "low-previous": 5_000}
    metrics = customer_niche._channel_growth_metrics(
        list(views), views, [
            {"exact": True, "views": {
                "qualified": 200, "low-current": 500, "low-previous": 199,
            }},
            {"exact": True, "views": {
                "qualified": 200, "low-current": 500, "low-previous": 199,
            }},
        ],
    )

    assert metrics["qualified"]["rank_eligible"] is True
    assert metrics["low-current"]["rank_eligible"] is False
    assert metrics["low-previous"]["rank_eligible"] is False
    assert customer_niche._rank_map(rows, "growth", views, metrics) == {"qualified": 1}
    display = customer_niche._display_rank_row(
        rows[2], 2, set(), weekly_views=views, growth_metrics=metrics,
    )
    assert display["growth_value"] is not None
    assert display["growth_display"] == ">+999%"
    assert display["growth_rank_eligible"] is False


def test_zero_previous_average_displays_new_and_is_not_change_ranked():
    rows = [{
        "youtube_channel_id": "new", "title": "New channel",
        "subscriber_count": 2_000,
    }]
    metrics = customer_niche._channel_growth_metrics(
        ["new"], {"new": 800}, [
            {"exact": True, "views": {"new": 0}},
            {"exact": True, "views": {"new": 0}},
        ],
    )

    assert metrics["new"]["status"] == "new"
    assert customer_niche._rank_map(rows, "growth", {"new": 800}, metrics) == {}
    display = customer_niche._display_rank_row(
        rows[0], 1, set(), weekly_views={"new": 800}, growth_metrics=metrics,
    )
    assert display["growth_display"] == "New"


def test_hidden_niche_is_only_allowed_for_admin_operation_preview():
    class CaptureConnection:
        def __init__(self):
            self.sql = ""

        def execute(self, sql, params=None):
            self.sql = sql
            return _Result([])

    public = CaptureConnection()
    admin = CaptureConnection()

    assert customer_niche.load_customer_niche_page(
        public, owner_user_id="owner", brand_id="brand", include_hidden=False,
    ) is None
    assert "COALESCE(n.status,'active')='active'" in public.sql
    assert customer_niche.load_customer_niche_page(
        admin, owner_user_id="owner", brand_id="brand", include_hidden=True,
    ) is None
    assert "COALESCE(n.status,'active')='active'" not in admin.sql


def test_customer_niche_template_has_one_sortable_six_column_table():
    template = Path("app/video_shorts/templates/customer_niche.html").read_text(encoding="utf-8")

    assert "customer-niche-eyebrow" not in template
    assert "creators Minti follows, checked by hand" not in template
    assert "refreshes every Monday" not in template
    assert "{{ niche_page.pool_size }} channels · {{ niche_page.cohort_start_display }} – {{ niche_page.cohort_end_display }}" in template
    assert "customer-niche-switcher" not in template
    assert "customer-niche-switch" not in template
    assert "Views (90d)" not in template
    assert "Rank by" not in template
    assert 'data-rank-sort="weekly_views"' in template
    assert 'data-rank-sort="growth"' in template
    assert 'data-rank-sort="subscribers"' in template
    assert 'data-rank-sort="shorts_per_week"' in template
    assert "var sortState={key:'subscribers',direction:'desc'}" in template
    assert "shorts_per_week:'Shorts / week'" in template
    assert "metric==='shorts_per_week'" in template
    assert "sortState.direction=sortState.direction==='desc'?'asc':'desc'" in template
    assert "direction==='desc'?'▼':'▲'" in template
    assert "views updated daily" in template
    assert "measured 3 days after the week ends" not in template
    assert "This week's Shorts views vs this channel's average of the 4 weeks before." in template
    assert "Average Shorts published per week over the last 4 weeks." in template
    assert "Reach" not in template
    assert "reachPercent" not in template
    assert "+'%'" not in template
    assert "<th>Rank</th><th>Creator</th>" in template
    assert ">Subscribers <span" in template
    assert ">Shorts / week <span" in template
    assert ">Shorts views <span" in template
    assert ">Change <span" in template
    header = template[template.index("<thead>"):template.index("</thead>")]
    assert header.index('data-rank-sort="subscribers"') < header.index(
        'data-rank-sort="shorts_per_week"'
    ) < header.index('data-rank-sort="weekly_views"') < header.index(
        'data-rank-sort="growth"'
    )
    assert "customer-niche-place-foot" not in template
    assert "visibleRows" in template
    assert "ownIndex<15" in template
    assert "ownIndex-5" in template
    assert "ownIndex+6" in template
    assert "channels had no Shorts / not enough history" in template
    assert "https://youtube.com/channel/" in template
    assert "growth_status==='new'?'New'" in template
    assert "growth_rank_eligible===true" in template
    assert "customer-niche-growth.is-unranked" in template
    assert "growth_display" in template
    assert "growth_status==='under_minimum'" not in template
    assert "data-niche-growth-empty" not in template
    assert "Growth appears once we have 2 weeks of data" not in template
    assert "rankNote.textContent='by '+metricLabels[metric]" in template
    assert "gap.colSpan=6" in template
    assert "label.colSpan=6" in template
    assert "Views / sub" not in template
    assert '<a class="customer-niche-short" href="{{ card.url }}" target="_blank"' in template
    assert template.count("{% if card.show_multiplier %}") == 2


def test_fallback_card_without_baseline_hides_multiplier():
    cards = customer_niche._top_outlier_cards(
        [{
            "youtube_channel_id": "UC1", "video_id": "fallback", "title": "Fallback",
            "views": 900, "baseline": 0, "outlier_ratio": 0, "speed_ratio": 0,
            "in_category": True,
        }],
        pool_by_channel={"UC1": {"title": "Channel One"}},
        own_channel_ids=set(),
        views_floor=1_000,
    )

    assert len(cards) == 1
    assert cards[0]["selection_label"] == "Top Shorts this week"
    assert cards[0]["has_usual"] is False
    assert cards[0]["show_multiplier"] is False
    assert cards[0]["ratio_display"] == ""


def test_cards_hide_multipliers_below_one_point_five_for_weekly_and_early():
    rows = [
        {"youtube_channel_id": "low", "video_id": "low", "title": "Low",
         "views": 1_000, "baseline": 100, "outlier_ratio": 1.4,
         "speed_ratio": 1.4, "in_category": True},
        {"youtube_channel_id": "edge", "video_id": "edge", "title": "Edge",
         "views": 900, "baseline": 100, "outlier_ratio": 1.5,
         "speed_ratio": 1.5, "in_category": True},
    ]
    pool = {"low": {"title": "Low"}, "edge": {"title": "Edge"}}

    weekly = customer_niche._top_outlier_cards(
        [dict(row) for row in rows], pool_by_channel=pool,
        own_channel_ids=set(), views_floor=5_000,
    )
    early = customer_niche._top_outlier_cards(
        [dict(row) for row in rows], pool_by_channel=pool,
        own_channel_ids=set(), early=True, views_floor=5_000,
    )

    weekly_by_id = {card["video_id"]: card for card in weekly}
    early_by_id = {card["video_id"]: card for card in early}
    assert weekly_by_id["low"]["show_multiplier"] is False
    assert weekly_by_id["low"]["ratio_display"] == ""
    assert weekly_by_id["edge"]["show_multiplier"] is True
    assert weekly_by_id["edge"]["ratio_display"] == "1.5"
    assert early_by_id["low"]["show_multiplier"] is False
    assert early_by_id["edge"]["show_multiplier"] is True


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

    assert [card["video_id"] for card in cards] == ["one", "two", "promoted", "small"]
    assert [card["channel_name"] for card in cards] == [
        "You", "You", "Channel Two", "Channel Two",
    ]
    assert cards[2]["selection_label"] == "Top Shorts this week"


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
    monkeypatch.setattr(
        customer_niche, "latest_completed_weekly_cohort",
        lambda *_args, **_kwargs: "2026-11-16",
    )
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
    assert page["selected_cohort"] == "2026-11-16"
    assert page["cohort_start_display"] == "Nov 16"
    assert page["cohort_end_display"] == "Nov 22"
    assert page["early_start_display"] == "Nov 23"
    assert page["as_of_display"] == "Nov 28, 2026"
    assert page["show_weekly_change"] is False
    own = next(channel for channel in page["managed_channels"] if channel["is_own"])
    assert own["added_by_label"] == "Your channel"
