from app.video_shorts.routes.generation import (
    _build_admin_share_links_funnel,
    _build_outreach_email_source_comparison,
)
from app.video_shorts.services.outreach_reporting import outreach_account_filter_sql


def test_admin_share_links_funnel_is_unique_and_cumulative() -> None:
    rows = [
        {
            "share_link_id": 1,
            "recipient_key": "lead-a",
            "recipient_name": "A",
            "recipient_email": "a@example.net",
            "sent": True,
            "opened": True,
            "played": True,
            "watched_75": True,
            "entered_feed": True,
            "reached_trial_card": True,
            "requested": True,
            "converted": True,
            "clicked": True,
        },
        {
            "share_link_id": 2,
            "recipient_key": "lead-a",
            "recipient_name": "A duplicate link",
            "recipient_email": "a@example.net",
            "sent": True,
            "opened": True,
            "played": True,
            "watched_75": False,
            "entered_feed": False,
            "reached_trial_card": False,
            "requested": False,
            "converted": False,
            "clicked": True,
        },
        {
            "share_link_id": 3,
            "recipient_key": "lead-b",
            "recipient_name": "B",
            "recipient_email": "b@example.net",
            "sent": True,
            "opened": True,
            "played": True,
            "watched_75": False,
            "entered_feed": True,
            "reached_trial_card": True,
            "requested": True,
            "converted": True,
            "clicked": False,
        },
    ]

    funnel, side_metrics = _build_admin_share_links_funnel(rows)

    assert [step["key"] for step in funnel] == [
        "sent",
        "viewed",
        "played",
        "watched_75",
        "entered_feed",
        "reached_trial_card",
    ]
    assert [step["count"] for step in funnel] == [2, 2, 2, 1, 1, 1]
    assert all(
        funnel[index]["count"] <= funnel[index - 1]["count"]
        for index in range(1, len(funnel))
    )
    metrics_by_key = {metric["key"]: metric for metric in side_metrics}
    assert metrics_by_key["clicked"]["count"] == 1
    assert metrics_by_key["requested"]["count"] == 2
    assert metrics_by_key["converted"]["count"] == 2
    assert metrics_by_key["requested"]["leads"] == [
        "A — a@example.net",
        "B — b@example.net",
    ]


def test_admin_share_links_account_filter_has_required_exclusions() -> None:
    sql = outreach_account_filter_sql(
        "sl", email_column="recipient_email", name_column="recipient_name", id_column="id"
    )

    assert "NOT IN (99, 171, 194)" in sql
    assert "mintistudio.com" in sql
    assert "example.com" in sql
    assert "substr" in sql
    assert "+test@" in sql


def test_outreach_results_are_split_by_email_source() -> None:
    rows = [
        {"recipient_key": "h1", "email_source": "hunter", "sent": True, "opened": True, "requested": True, "replied": False},
        {"recipient_key": "h1", "email_source": "hunter", "sent": True, "opened": True, "requested": False, "replied": True},
        {"recipient_key": "a1", "email_source": "trakk", "sent": True, "opened": False, "requested": False, "replied": False},
        {"recipient_key": "a2", "email_source": "apify", "sent": True, "opened": True, "requested": False, "replied": True},
        {"recipient_key": "m1", "email_source": "manual_admin", "sent": True, "opened": True, "requested": True, "replied": True},
    ]

    result = {row["key"]: row for row in _build_outreach_email_source_comparison(rows)}
    assert result["hunter"] == {"key": "hunter", "label": "Hunter", "sent": 1, "opened": 1, "requested": 1, "replied": 1}
    assert result["apify"] == {"key": "apify", "label": "Apify", "sent": 2, "opened": 1, "requested": 0, "replied": 1}
