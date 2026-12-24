import pytest
from app.video_shorts.services import outreach_limits as m


def test_limits():
    limits = {"one": (True, 1, 2), "two": (True, 2, 1), "off": (False, 9, 9)}
    usage = {"one": [1, 1, 0], "two": [0, 1, 0], "off": [0, 0, 0]}
    assert m.available(limits, usage, False) == ["two"]
    assert m.available(limits, usage, True) == ["one"]


@pytest.mark.parametrize("bad", ["", "-1", "1.5", "1e3", "1000000000"])
def test_invalid_settings(bad):
    form = {a + suffix: "4" for a in m.DEFAULTS for suffix in ("_new", "_fu")}
    form[next(iter(m.DEFAULTS)) + "_fu"] = bad
    with pytest.raises(ValueError):
        m.save(None, form)


def test_followup_full_does_not_switch_mailboxes(monkeypatch):
    import sqlite3
    from app.video_shorts.services import outreach_email_send as sender
    address, other, disabled = m.DEFAULTS
    conn = sqlite3.connect(":memory:")
    sender.ensure_outreach_scheduled_email_schema(conn)
    conn.execute("ALTER TABLE outreach_scheduled_emails ADD COLUMN sender_address TEXT")
    conn.execute("CREATE TABLE short_share_links(id INTEGER, outreach_sending_mailbox TEXT)")
    for i, box in enumerate((address, disabled, other), 1):
        conn.execute("INSERT INTO short_share_links VALUES (?,?)", (i, box))
        conn.execute("""
            INSERT INTO outreach_scheduled_emails(share_link_id, stage, language, scheduled_at, sequence_number)
            VALUES (?, 'followup', 'EN', '2000-01-01', 2)
        """, (i,))
    monkeypatch.setattr(sender, "outreach_sending_enabled", lambda: True)
    monkeypatch.setattr(sender, "is_outreach_send_day", lambda day: True)
    monkeypatch.setattr(m, "settings", lambda conn: {
        address: (True, 0, 1), other: (True, 0, 1), disabled: (False, 1, 1)})
    monkeypatch.setattr(m, "history", lambda *a, **kw: {"today": {
        address: [0,1,0], other: [0,0,0], disabled: [0,0,0]}})
    from datetime import datetime, timezone
    monkeypatch.setattr(sender, "is_share_link_recipient_declined", lambda c, link, **kw: link == 1)
    monkeypatch.setattr(sender, "load_current_outreach_bucket", lambda c, link: "converted" if link == 2 else "sent_no_visit")
    now = datetime.now(timezone.utc)
    queues = m.followup_counts(conn, m.settings(conn), now)
    assert queues[address] == queues[disabled] == [0, 0, 0]
    assert queues[other] == [1, 0, 1]
    job = sender.claim_due_scheduled_outreach_email(conn)
    assert sender.eligible_bucket(conn, job)[1]
    assert m.followup_counts(conn, m.settings(conn), now)[other] == [0, 0, 0]
    assert job["share_link_id"] == 3
    assert conn.execute("SELECT sender_address FROM outreach_scheduled_emails WHERE id=?", [job["id"]]).fetchone()[0] == other
    assert conn.execute("SELECT count(*) FROM outreach_scheduled_emails WHERE status='scheduled'").fetchone()[0] == 2
