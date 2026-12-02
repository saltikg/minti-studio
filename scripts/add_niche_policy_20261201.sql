ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS sensitive_domain VARCHAR NOT NULL DEFAULT 'none';
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS sensitive_domain_override BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS pattern_banned_labels JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS pattern_banned_labels_source_hash VARCHAR;

ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_sensitive_domain_check;
ALTER TABLE niches ADD CONSTRAINT niches_sensitive_domain_check
    CHECK (sensitive_domain IN ('none', 'health', 'finance', 'legal'));

INSERT INTO shorts_scheduler_state (name,last_tick_at,last_worker_id,updated_at)
SELECT 'niche_outliers:weekly',MAX(last_tick_at),'niche_policy_migration',CURRENT_TIMESTAMP
FROM shorts_scheduler_state
WHERE name LIKE 'niche_outliers:%' AND name <> 'niche_outliers:daily_early_signal'
HAVING MAX(last_tick_at) IS NOT NULL
ON CONFLICT (name) DO NOTHING;
