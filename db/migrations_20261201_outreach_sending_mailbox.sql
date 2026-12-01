ALTER TABLE main.short_share_links
    ADD COLUMN IF NOT EXISTS outreach_sending_mailbox VARCHAR;

UPDATE main.short_share_links
SET outreach_sending_mailbox = 'info@mintistudio.com'
WHERE emailed_at IS NOT NULL
  AND NULLIF(trim(coalesce(outreach_sending_mailbox, '')), '') IS NULL;
