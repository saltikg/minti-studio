from datetime import datetime, timezone
import sqlite3

from flask import Flask

from app.video_shorts.routes import generation
from app.video_shorts.services import outreach_email_send


def test_deploy_pause_skips_seed_and_scheduled_claims(monkeypatch):
    events = []

    class FakeConnection:
        def close(self):
            events.append("closed")

    monkeypatch.setattr(outreach_email_send, "get_db", lambda: FakeConnection())
    monkeypatch.setattr(outreach_email_send, "acquire_outreach_sender_lock", lambda _conn: events.append("locked"))
    monkeypatch.setattr(outreach_email_send, "release_outreach_sender_lock", lambda _conn: events.append("unlocked"))
    monkeypatch.setattr(outreach_email_send, "outreach_sends_paused", lambda _conn: True)
    monkeypatch.setattr(
        outreach_email_send,
        "process_daily_outreach_seed_emails",
        lambda _conn: (_ for _ in ()).throw(AssertionError("seed send must not be claimed")),
    )
    monkeypatch.setattr(
        outreach_email_send,
        "claim_due_scheduled_outreach_email",
        lambda _conn: (_ for _ in ()).throw(AssertionError("scheduled send must not be claimed")),
    )

    app = Flask(__name__)
    with app.app_context():
        assert outreach_email_send.process_due_scheduled_outreach_email() is False

    assert events == ["locked", "unlocked", "closed"]


def _utc_from_pt(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=generation.PST_ZONE).astimezone(timezone.utc)


def test_outreach_caps_use_safe_defaults_and_env_overrides(monkeypatch):
    monkeypatch.delenv("OUTREACH_DAILY_NEW_CAP", raising=False)
    monkeypatch.delenv("OUTREACH_DAILY_TOTAL_CAP", raising=False)
    assert outreach_email_send.outreach_daily_new_cap() == 8
    assert outreach_email_send.outreach_daily_total_cap() == 40

    monkeypatch.setenv("OUTREACH_DAILY_NEW_CAP", "20")
    monkeypatch.setenv("OUTREACH_DAILY_TOTAL_CAP", "35")
    assert outreach_email_send.outreach_daily_new_cap() == 20
    assert outreach_email_send.outreach_daily_total_cap() == 35


def test_followup_footer_omits_empty_address_separator(monkeypatch):
    monkeypatch.delenv("OUTREACH_POSTAL_ADDRESS", raising=False)
    text, html = outreach_email_send._append_outreach_footer(text="Gokhan", html="<p>Gokhan</p>")

    assert "Minti Studio\n" in text
    assert "Minti Studio ·" not in text
    assert "Minti Studio<br>" in html


def test_due_followups_use_total_capacity_before_first_touch():
    assert outreach_email_send.outreach_send_capacity(
        first_sent=0,
        total_sent=20,
        reserved_first=20,
        new_cap=20,
        total_cap=40,
    ) == (True, True)
    assert outreach_email_send.outreach_send_capacity(
        first_sent=20,
        total_sent=20,
        reserved_first=0,
        new_cap=20,
        total_cap=40,
    ) == (False, True)
    assert outreach_email_send.outreach_send_capacity(
        first_sent=20,
        total_sent=40,
        reserved_first=0,
        new_cap=20,
        total_cap=40,
    ) == (False, False)


def test_due_claim_prefers_oldest_followup_over_first_touch(monkeypatch):
    monkeypatch.setenv("OUTREACH_DAILY_NEW_CAP", "20")
    monkeypatch.setenv("OUTREACH_DAILY_TOTAL_CAP", "40")
    conn = sqlite3.connect(":memory:")
    outreach_email_send.ensure_outreach_scheduled_email_schema(conn)
    conn.execute(
        """
        INSERT INTO outreach_scheduled_emails
          (share_link_id, stage, language, scheduled_at, status, sequence_number)
        VALUES (1, 'first', 'EN', '2000-01-01 00:00:00', 'scheduled', 1),
               (2, 'followup', 'EN', '2000-01-02 00:00:00', 'scheduled', 2)
        """
    )
    conn.commit()

    claimed = outreach_email_send.claim_due_scheduled_outreach_email(conn)

    assert claimed is not None
    assert claimed["share_link_id"] == 2
    assert claimed["sequence_number"] == 2


def test_due_claim_skips_sixth_shorts_poster_but_allows_standard(monkeypatch):
    monkeypatch.setattr(outreach_email_send, "is_outreach_send_day", lambda _value: True)
    monkeypatch.setenv("OUTREACH_DAILY_NEW_CAP", "20")
    monkeypatch.setenv("OUTREACH_DAILY_TOTAL_CAP", "40")
    conn = sqlite3.connect(":memory:")
    outreach_email_send.ensure_outreach_scheduled_email_schema(conn)
    for index in range(5):
        conn.execute(
            """
            INSERT INTO outreach_scheduled_emails
              (share_link_id, stage, language, scheduled_at, status, sequence_number, sent_at, s1_template)
            VALUES (?, 'first', 'EN', CURRENT_TIMESTAMP, 'sent', 1, CURRENT_TIMESTAMP, 'shorts_poster')
            """,
            [index + 1],
        )
    conn.execute(
        """
        INSERT INTO outreach_scheduled_emails
          (share_link_id, stage, language, scheduled_at, status, sequence_number, s1_template)
        VALUES (6, 'first', 'EN', '2000-01-01 00:00:00', 'scheduled', 1, 'shorts_poster'),
               (7, 'first', 'EN', '2000-01-02 00:00:00', 'scheduled', 1, 'standard')
        """
    )
    conn.commit()

    claimed = outreach_email_send.claim_due_scheduled_outreach_email(conn)

    assert claimed is not None
    assert claimed["share_link_id"] == 7


def test_schedule_snapshots_share_link_s1_template_and_frozen_render(monkeypatch):
    conn = sqlite3.connect(":memory:")
    outreach_email_send.ensure_outreach_scheduled_email_schema(conn)
    conn.execute(
        """CREATE TABLE short_share_links (
            id INTEGER PRIMARY KEY, recipient_email VARCHAR, declined BOOLEAN,
            s1_template VARCHAR, outreach_subject_id VARCHAR, outreach_variant_ids VARCHAR
        )"""
    )
    conn.execute(
        "INSERT INTO short_share_links (id, recipient_email, declined, s1_template) VALUES (1, 'lead@example.com', 0, 'shorts_poster')"
    )

    monkeypatch.setattr(
        outreach_email_send,
        "render_share_link_outreach_email",
        lambda *_args, **_kwargs: {
            "s1_template": "shorts_poster",
            "email": {
                "key": "SHORTS_POSTER_EN",
                "subject_id": "SP3",
                "variant_ids": "SP3/PO2/L1/PW2/PC2",
                "subject": "Your next Shorts, already edited",
                "text": "Frozen text",
                "html": "<p>Frozen text</p>",
            },
        },
    )

    scheduled = outreach_email_send.schedule_outreach_email(
        conn,
        share_link_id=1,
        stage="first",
        language="EN",
        scheduled_at=datetime.now(timezone.utc),
    )

    row = conn.execute(
        "SELECT s1_template, subject_id, variant_ids, rendered_subject, rendered_text "
        "FROM outreach_scheduled_emails"
    ).fetchone()
    assert row == (
        "shorts_poster",
        "SP3",
        "SP3/PO2/L1/PW2/PC2",
        "Your next Shorts, already edited",
        "Frozen text",
    )
    assert scheduled["variant_ids"] == "SP3/PO2/L1/PW2/PC2"
    assert conn.execute(
        "SELECT outreach_variant_ids FROM short_share_links WHERE id=1"
    ).fetchone()[0] == "SP3/PO2/L1/PW2/PC2"
    monkeypatch.setattr(
        outreach_email_send,
        "render_share_link_outreach_email",
        lambda *_args, **_kwargs: {
            "s1_template": "shorts_poster",
            "email": {
                "key": "SHORTS_POSTER_EN",
                "subject": "A different live preview",
                "text": "Different live text",
                "html": "<p>Different live text</p>",
            },
        },
    )
    preview = outreach_email_send.load_frozen_scheduled_outreach_render(
        conn, share_link_id=1, sequence_number=1
    )
    assert preview is not None
    assert preview["email"]["subject"] == "Your next Shorts, already edited"
    assert preview["email"]["text"] == "Frozen text"

    outreach_email_send.materialize_scheduled_outreach_render(conn, schedule_id=scheduled["id"], force=True)
    rerendered = conn.execute(
        "SELECT subject_id, variant_ids, rendered_subject, rendered_text FROM outreach_scheduled_emails WHERE id=?",
        [scheduled["id"]],
    ).fetchone()
    assert rerendered == (
        "SP3",
        "SP3/PO2/L1/PW2/PC2",
        "A different live preview",
        "Different live text",
    )


def test_followups_are_due_after_business_days_in_pacific_time():
    s1_sent = _utc_from_pt(2026, 12, 3, 10, 17)  # Thursday
    s2_due = outreach_email_send._sequence_slot_scheduled_at(
        object(), share_link_id=1, sequence_number=2, current_sent_at=s1_sent
    )
    assert s2_due.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2026-12-08 10:17"

    s3_due = outreach_email_send._sequence_slot_scheduled_at(
        object(), share_link_id=1, sequence_number=3, current_sent_at=s2_due
    )
    assert s3_due.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2026-12-14 10:17"


def test_outreach_send_days_exclude_weekends_and_fixed_holidays():
    assert outreach_email_send.is_outreach_send_day(datetime(2026, 12, 23).date()) is True
    assert outreach_email_send.is_outreach_send_day(datetime(2026, 12, 24).date()) is False
    assert outreach_email_send.is_outreach_send_day(datetime(2026, 12, 25).date()) is False
    assert outreach_email_send.is_outreach_send_day(datetime(2026, 12, 26).date()) is False
    assert outreach_email_send.is_outreach_send_day(datetime(2026, 12, 31).date()) is False
    assert outreach_email_send.is_outreach_send_day(datetime(2027, 1, 1).date()) is False


def test_followup_business_days_skip_outreach_holidays():
    s1_sent = _utc_from_pt(2026, 12, 22, 10, 17)
    s2_due = outreach_email_send._sequence_slot_scheduled_at(
        object(), share_link_id=1, sequence_number=2, current_sent_at=s1_sent
    )
    assert s2_due.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2026-12-29 10:17"

    s3_due = outreach_email_send._sequence_slot_scheduled_at(
        object(), share_link_id=1, sequence_number=3, current_sent_at=s2_due
    )
    assert s3_due.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2027-01-06 10:17"


def test_first_touch_slots_skip_outreach_holidays_and_weekend(monkeypatch):
    monkeypatch.setenv("OUTREACH_DAILY_NEW_CAP", "20")
    slot = generation.allocate_next_outreach_slot(
        now=_utc_from_pt(2026, 12, 23, 16, 0),
        scheduled_datetimes=[],
        gap_minutes=10,
    )
    assert slot.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2026-12-28 07:10"


def test_approved_lead_query_renders_priority_sql(monkeypatch):
    captured_sql = []

    class Result:
        def fetchall(self):
            return []

    class Conn:
        def execute(self, sql, _params=None):
            captured_sql.append(sql)
            return Result()

        def commit(self):
            return None

        def rollback(self):
            return None

        def close(self):
            return None

    conn = Conn()
    monkeypatch.setattr(generation, "get_db", lambda: conn)
    monkeypatch.setattr(generation, "lead_pipeline_available", lambda _conn: True)
    monkeypatch.setattr(
        generation,
        "table_columns",
        lambda _conn, table: {"autopilot_lead_id", "shorts_last_15d"} if table == "discovery_leads" else set(),
    )

    assert generation.process_approved_lead_autoschedule() is False
    query = captured_sql[0]
    assert "{discovery_shorts_sql}" not in query
    assert "COALESCE(d.shorts_last_15d, 0) >= 9" in query
    assert "BETWEEN 1000 AND 20000" in query


def test_first_touch_slots_are_spaced_inside_pacific_window(monkeypatch):
    monkeypatch.setenv("OUTREACH_DAILY_NEW_CAP", "20")
    first = generation.allocate_next_outreach_slot(
        now=_utc_from_pt(2026, 11, 23, 6, 50),
        scheduled_datetimes=[],
        gap_minutes=10,
    )
    second = generation.allocate_next_outreach_slot(
        now=_utc_from_pt(2026, 11, 23, 6, 50),
        scheduled_datetimes=[first],
        gap_minutes=25,
    )
    assert first.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2026-11-23 07:10"
    assert second.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2026-11-23 07:35"


def test_first_touch_slots_roll_over_at_daily_cap_or_window_end(monkeypatch):
    monkeypatch.setenv("OUTREACH_DAILY_NEW_CAP", "2")
    existing = [
        _utc_from_pt(2026, 11, 23, 7, 10),
        _utc_from_pt(2026, 11, 23, 7, 30),
    ]
    capped = generation.allocate_next_outreach_slot(
        now=_utc_from_pt(2026, 11, 23, 6, 50),
        scheduled_datetimes=existing,
        gap_minutes=10,
    )
    assert capped.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2026-11-24 07:10"

    monkeypatch.setenv("OUTREACH_DAILY_NEW_CAP", "20")
    after_window = generation.allocate_next_outreach_slot(
        now=_utc_from_pt(2026, 11, 23, 15, 50),
        scheduled_datetimes=[],
        gap_minutes=25,
    )
    assert after_window.astimezone(generation.PST_ZONE).strftime("%Y-%m-%d %H:%M") == "2026-11-24 07:25"


def test_shorts_poster_first_touch_is_capped_at_five_inside_daily_cap(monkeypatch):
    monkeypatch.setenv("OUTREACH_DAILY_NEW_CAP", "20")
    poster_slots = [_utc_from_pt(2026, 11, 23, 7, 10 + index * 10) for index in range(5)]

    sixth_poster = generation.allocate_next_outreach_slot(
        now=_utc_from_pt(2026, 11, 23, 6, 50),
        scheduled_datetimes=poster_slots,
        shorts_poster_scheduled_datetimes=poster_slots,
        s1_template="shorts_poster",
        gap_minutes=10,
    )
    standard = generation.allocate_next_outreach_slot(
        now=_utc_from_pt(2026, 11, 23, 6, 50),
        scheduled_datetimes=poster_slots,
        shorts_poster_scheduled_datetimes=poster_slots,
        s1_template="standard",
        gap_minutes=10,
    )

    assert sixth_poster.astimezone(generation.PST_ZONE).date().isoformat() == "2026-11-24"
    assert standard.astimezone(generation.PST_ZONE).date().isoformat() == "2026-11-23"
