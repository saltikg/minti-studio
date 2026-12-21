from datetime import datetime, timezone

from app.video_shorts.services import outreach_reporting


def _report():
    return {
        "today_pt": "2026-11-19",
        "dates": [f"2026-11-{day:02d}" for day in range(13, 20)],
        "rows": [
            {
                "label": "Channels discovered",
                "key": "channels_discovered",
                "values": [1, 2, 3, 4, 5, 6, 7],
                "total": 28,
            }
        ],
        "status": {
            "promotable_ready_pool": 3,
            "awaiting_email_enrichment": 2,
            "discovery_jobs_queued": 1,
            "discovery_jobs_processing": 0,
            "leads_stuck_over_48h_last_30d": 1,
            "needs_your_action": 2,
            "legacy_stale_over_30d": 4,
            "root_disk_pct": 61,
            "demo_ingest_today": {"terminal_jobs": 5, "succeeded": 4, "failed": 1, "success_rate_pct": 80.0},
            "demo_ingest_7d": {"terminal_jobs": 20, "succeeded": 18, "failed": 2, "success_rate_pct": 90.0},
            "first_email_queue": 0,
        },
        "clicked_today": [{"channel_name": "A Doctor", "category": "Doctors"}],
        "warnings": ["first-email queue empty"],
    }


def test_render_outreach_report_has_html_and_plain_text():
    rendered = outreach_reporting.render_outreach_report(_report())

    assert rendered["subject"] == "Minti Outreach — 2026-11-19 · ⚠️ first-email queue empty"
    assert "Metric | Thu 19 | Wed 18 | Tue 17 | Mon 16 | Sun 15 | Sat 14 | Fri 13 | 7 days" in rendered["text"]
    assert "Channels discovered | 7 | 6 | 5 | 4 | 3 | 2 | 1 | 28" in rendered["text"]
    assert "A Doctor — Doctors" in rendered["text"]
    assert "Needs your action: 2" in rendered["text"]
    assert "Demo ingest success today: 80.0% (4/5)" in rendered["text"]
    assert "Demo ingest success last 7 days: 90.0% (18/20)" in rendered["text"]
    assert rendered["html"].index("Thu 19") < rendered["html"].index("Fri 13")
    assert "Legacy stale (state unchanged &gt;30 days)" in rendered["html"]
    assert "overflow-x:auto" in rendered["html"]
    assert "<td" in rendered["html"]


def test_render_outreach_report_labels_real_funnel_steps():
    report = _report()
    for label, key in (
        ("Email link clicks (unique)", "unique_link_clicks"),
        ("Magic link activated", "magic_link_activated"),
        ("Yes clicked", "yes_clicked"),
        ("Autopilot started", "autopilot_started"),
        ("YouTube connected", "youtube_connected"),
        ("Password set", "password_set"),
    ):
        report["rows"].append(
            {"label": label, "key": key, "values": [0, 0, 0, 0, 0, 0, 1], "total": 1}
        )

    rendered = outreach_reporting.render_outreach_report(report)

    assert "Magic link activated | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 1" in rendered["text"]
    assert "Email link clicks (unique)" in rendered["html"]
    assert "Yes clicked" in rendered["html"]
    assert "Autopilot started" in rendered["html"]
    assert "YouTube connected" in rendered["html"]
    assert "Password set" in rendered["html"]


def test_render_outreach_report_shows_none_when_no_clicks():
    report = _report()
    report["clicked_today"] = []

    rendered = outreach_reporting.render_outreach_report(report)

    assert "Clicked today\nnone" in rendered["text"]
    assert ">none</p>" in rendered["html"]


def test_next_report_run_is_dst_aware():
    before_dst = datetime(2026, 3, 7, 20, tzinfo=timezone.utc)
    after_dst = datetime(2026, 3, 9, 20, tzinfo=timezone.utc)

    first = outreach_reporting.next_report_run_pt(now=before_dst)
    second = outreach_reporting.next_report_run_pt(now=after_dst)

    assert first.hour == 18 and first.utcoffset().total_seconds() == -8 * 3600
    assert second.hour == 18 and second.utcoffset().total_seconds() == -7 * 3600


def test_scheduled_report_catches_up_after_18_and_dedupes(monkeypatch):
    sent = []
    claimed = []
    monkeypatch.setattr(
        outreach_reporting,
        "_claim_report_day",
        lambda report_date, _now: claimed.append(report_date) or len(claimed) == 1,
    )
    monkeypatch.setattr(outreach_reporting, "collect_outreach_report", lambda **_kwargs: _report())
    monkeypatch.setattr(outreach_reporting, "send_outreach_report", lambda report: sent.append(report))

    now = datetime(2026, 11, 20, 4, 30, tzinfo=timezone.utc)  # Nov 19, 20:30 PT
    assert outreach_reporting.process_scheduled_outreach_report(now=now) is True
    assert outreach_reporting.process_scheduled_outreach_report(now=now) is False
    assert len(sent) == 1


def test_shared_account_filter_keeps_known_exclusions():
    sql = outreach_reporting.outreach_account_filter_sql(
        "sl", email_column="recipient_email", name_column="recipient_name", id_column="id"
    )

    assert "mintistudio.com" in sql
    assert "99, 171, 194" in sql
    assert "+test@" in sql
    assert "shorts_brands" in outreach_reporting.outreach_user_filter_sql("u")
    assert "substr(lower(trim(COALESCE(report_brand.name, ''))), 1, 4) = 'test'" in (
        outreach_reporting.outreach_user_filter_sql("u")
    )


def test_daily_report_warns_for_low_keyword_supply_and_two_zero_days():
    warnings = outreach_reporting._discovery_supply_warnings(19, [4, 2, 0, 0])

    assert "keyword queue low: 19 queued (<20, about one day left)" in warnings
    assert "channels discovered = 0 for 2 consecutive days" in warnings
    assert outreach_reporting._discovery_supply_warnings(20, [0, 1]) == []


def test_report_uses_stored_content_category_then_keyword_category():
    sql = outreach_reporting._stored_lead_category_sql("dl")

    assert "dl.content_category" in sql
    assert "dl.category" in sql
    assert "keyword_queue" not in sql
