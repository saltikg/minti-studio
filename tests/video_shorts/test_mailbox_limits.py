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
    monkeypatch.setenv("OUTREACH_SENDING_ENABLED", "false")
    conn.execute("UPDATE outreach_scheduled_emails SET status='paused' WHERE share_link_id=1")
    queues = m.followup_counts(conn, m.settings(conn))
    assert queues[address][0] == queues[other][0] == queues[disabled][0] == 1
    assert queues[other][2] == 1
    assert queues[disabled][2] is None
    conn.execute("UPDATE outreach_scheduled_emails SET status='scheduled' WHERE share_link_id=1")
    job = sender.claim_due_scheduled_outreach_email(conn)
    assert m.followup_counts(conn, m.settings(conn))[other] == [0, None, 0]
    assert job["share_link_id"] == 3
    assert conn.execute("SELECT sender_address FROM outreach_scheduled_emails WHERE id=?", [job["id"]]).fetchone()[0] == other
    assert conn.execute("SELECT count(*) FROM outreach_scheduled_emails WHERE status='scheduled'").fetchone()[0] == 2


def test_ready_new_includes_paused_first_and_approved(monkeypatch):
    import sqlite3
    from app.video_shorts.routes import generation as g
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE autopilot_leads(id INTEGER, creator_email TEXT, user_id TEXT, brand_id TEXT,
                                     first_video_id INTEGER, pipeline_state TEXT, converted_at TEXT);
        CREATE TABLE discovery_leads(autopilot_lead_id INTEGER, category TEXT);
        CREATE TABLE short_share_links(id INTEGER, autopilot_lead_id INTEGER, emailed_at TEXT);
        CREATE TABLE outreach_scheduled_emails(share_link_id INTEGER, stage TEXT, status TEXT, sent_at TEXT);
        INSERT INTO discovery_leads VALUES(4,'Career');
    """)
    monkeypatch.setenv("OUTREACH_SENDING_ENABLED","false")
    monkeypatch.setattr(g,"load_blocked_outreach_categories",lambda c:["Career"])
    monkeypatch.setattr(g,"_load_existing_lead_watch_page",lambda c,k:None)
    monkeypatch.setattr(g,"_load_lead_watch_page_entry_short",lambda c,lead:lead["id"]!="5")
    for i,state in enumerate(["scheduled","approved","sent","approved","approved","awaiting_approval"],1):
        conn.execute("INSERT INTO autopilot_leads VALUES (?, 'a@example.org','u','b',1,?,NULL)",[i,state])
        conn.execute("INSERT INTO short_share_links VALUES (?,?,NULL)",[i,i])
    conn.execute("INSERT INTO outreach_scheduled_emails VALUES (1,'first','paused',NULL),(3,'first','sent','2026-12-10')")
    assert g.ready_new_count(conn)==2
    conn.execute("UPDATE outreach_scheduled_emails SET status='scheduled' WHERE share_link_id=1")
    assert g.ready_new_count(conn)==2
