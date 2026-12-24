from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.video_shorts.services.db import table_columns

PT = ZoneInfo("America/Los_Angeles")
DEFAULTS = {
    "info@mintistudio.com": (10, 5),
    "gokhan@getmintistudio.com": (4, 4),
    "gokhan.saltik@getmintistudio.com": (4, 4),
}


def migrate(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outreach_mailbox_limits (
            mailbox TEXT PRIMARY KEY, enabled BOOLEAN NOT NULL,
            daily_new_cap INTEGER NOT NULL CHECK (daily_new_cap >= 0),
            daily_followup_cap INTEGER NOT NULL CHECK (daily_followup_cap >= 0))
    """)
    for address, caps in DEFAULTS.items():
        conn.execute("""
            INSERT INTO outreach_mailbox_limits VALUES (?, TRUE, ?, ?)
            ON CONFLICT (mailbox) DO NOTHING
        """, [address, *caps])
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outreach_manual_usage (
            sender_address TEXT NOT NULL, stage TEXT NOT NULL,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)
    """)
    conn.execute("ALTER TABLE outreach_scheduled_emails ADD COLUMN IF NOT EXISTS sender_address TEXT")
    conn.execute("""
        UPDATE outreach_scheduled_emails e SET sender_address=lower(trim(l.outreach_sending_mailbox))
        FROM short_share_links l WHERE l.id=e.share_link_id AND e.sender_address IS NULL
        AND e.status IN ('sent','failed') AND trim(l.outreach_sending_mailbox)<>''
        AND coalesce(e.recipient_email_override,'')=''
    """)


def settings(conn):
    if not hasattr(conn, 'execute') or not table_columns(conn, "outreach_mailbox_limits"):
        return {}
    return {r[0]: tuple(r[1:]) for r in conn.execute(
        "SELECT mailbox, enabled, daily_new_cap, daily_followup_cap FROM outreach_mailbox_limits ORDER BY mailbox"
    ).fetchall()}


def lock(conn):
    # Serialize cap edits, slot reservations and provider hand-offs.
    if getattr(conn, "backend_name", "") == "postgres":
        conn.execute("SELECT pg_advisory_xact_lock(724091)")


def save(conn, form):
    updates = []
    for address in DEFAULTS:
        values = [form.get(address + suffix, '') for suffix in ('_new', '_fu')]
        if any(not v.isascii() or not v.isdigit() or len(v)>9 for v in values):
            raise ValueError("Enter nonnegative whole numbers up to nine digits.")
        updates.append([form.get(address) == 'on', *map(int, values), address])
    lock(conn)
    conn.executemany("""
        UPDATE outreach_mailbox_limits SET enabled=?, daily_new_cap=?, daily_followup_cap=?
        WHERE mailbox=?
    """, updates)


def history(conn, now=None, *, reserve=False):
    today = (now or datetime.now(PT)).astimezone(PT).date()
    days = {(today - timedelta(days=i)).isoformat(): {a: [0, 0, 0] for a in DEFAULTS} for i in range(7)}
    if not settings(conn):
        return days
    rows = conn.execute("""
        SELECT CAST(timezone('America/Los_Angeles', CASE WHEN status='sent' THEN sent_at ELSE updated_at END) AS DATE),
               sender_address, status, stage, count(*)
        FROM (
            SELECT sender_address, stage, status, sent_at, updated_at FROM outreach_scheduled_emails
            UNION ALL
            SELECT sender_address, stage, 'sent', sent_at, sent_at FROM outreach_manual_usage
        ) activity
        WHERE status IN ('sent','failed','processing') AND
          (CASE WHEN status='sent' THEN sent_at ELSE updated_at END) >= CAST(? AS DATE) AT TIME ZONE 'America/Los_Angeles'
        GROUP BY 1,2,3,4
    """, [min(days)]).fetchall()
    for day, address, status, stage, count in rows:
        if status == "processing" and not reserve:
            continue
        if str(day) in days and address in DEFAULTS:
            days[str(day)][address][2 if status=='failed' else int(stage!='first')] += count
    return days


def available(limits, usage, followup):
    index = int(followup)
    return [address for address, caps in limits.items()
            if caps[0] and usage[address][index] < caps[index+1]]

def new_capacity(conn, fallback):
    limits = settings(conn)
    return sum(caps[1] for caps in limits.values() if caps[0]) if limits else fallback
