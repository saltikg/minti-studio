ALTER TABLE niche_channel_audits
    ADD COLUMN IF NOT EXISTS activity_ok BOOLEAN;

UPDATE niche_channel_audits
SET activity_ok = CASE
    WHEN failed_check = 'activity' THEN FALSE
    WHEN last_upload_at IS NULL THEN NULL
    ELSE last_upload_at >= CURRENT_TIMESTAMP - INTERVAL '60 days'
END
WHERE activity_ok IS NULL;
