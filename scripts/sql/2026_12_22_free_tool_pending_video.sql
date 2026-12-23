BEGIN;

ALTER TABLE shorts_users
    ADD COLUMN IF NOT EXISTS pending_free_tool_url TEXT,
    ADD COLUMN IF NOT EXISTS pending_free_tool_locale VARCHAR,
    ADD COLUMN IF NOT EXISTS pending_free_tool_expires_at TIMESTAMP;

COMMIT;
