BEGIN;

ALTER TABLE main.discovery_automation_control
    ADD COLUMN IF NOT EXISTS discovery_auto_keywords_enabled BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE main.discovery_automation_control
    ADD COLUMN IF NOT EXISTS last_empty_queue_email_date_pt DATE;

UPDATE main.discovery_automation_control
SET discovery_auto_keywords_enabled = FALSE,
    updated_at = CURRENT_TIMESTAMP
WHERE id = 1;

UPDATE main.keyword_queue
SET status = 'searched',
    next_run_at = NULL,
    updated_at = CURRENT_TIMESTAMP
WHERE status = 'queued'
  AND COALESCE(times_searched, 0) > 0;

UPDATE main.keyword_queue
SET status = 'retired',
    next_run_at = NULL,
    updated_at = CURRENT_TIMESTAMP
WHERE COALESCE(source, '') <> 'manual'
  AND status = 'queued'
  AND COALESCE(times_searched, 0) = 0;

COMMIT;
