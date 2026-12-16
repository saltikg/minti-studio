BEGIN;

ALTER TABLE IF EXISTS discovery_promote_requests
    ADD COLUMN IF NOT EXISTS s1_template VARCHAR NOT NULL DEFAULT 'standard';
ALTER TABLE IF EXISTS discovery_promote_requests
    ADD COLUMN IF NOT EXISTS shorts_15d_at_promote INTEGER;

ALTER TABLE IF EXISTS short_share_links
    ADD COLUMN IF NOT EXISTS s1_template VARCHAR NOT NULL DEFAULT 'standard';
ALTER TABLE IF EXISTS short_share_links
    ADD COLUMN IF NOT EXISTS s1_shorts_15d INTEGER;

ALTER TABLE IF EXISTS outreach_scheduled_emails
    ADD COLUMN IF NOT EXISTS s1_template VARCHAR NOT NULL DEFAULT 'standard';

UPDATE short_share_links
SET s1_template = 'standard'
WHERE NULLIF(trim(s1_template), '') IS NULL;

UPDATE outreach_scheduled_emails
SET s1_template = COALESCE(
    (
        SELECT COALESCE(NULLIF(trim(sl.s1_template), ''), 'standard')
        FROM short_share_links sl
        WHERE sl.id = outreach_scheduled_emails.share_link_id
        LIMIT 1
    ),
    'standard'
)
WHERE NULLIF(trim(s1_template), '') IS NULL;

COMMIT;
