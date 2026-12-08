ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS review_policy_version VARCHAR;

ALTER TABLE niches ALTER COLUMN review_policy_version SET DEFAULT 'text_v1';
UPDATE niches SET review_policy_version='text_v1' WHERE review_policy_version IS NULL;

CREATE TABLE IF NOT EXISTS niche_channel_visual_evidence (
    youtube_channel_id VARCHAR PRIMARY KEY,
    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    model VARCHAR NOT NULL,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    refreshed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_niche_visual_evidence_expires
    ON niche_channel_visual_evidence (expires_at);

ALTER TABLE niche_channel_judgments
    ADD COLUMN IF NOT EXISTS judge_b_audience_score INTEGER,
    ADD COLUMN IF NOT EXISTS judge_b_commercial_score INTEGER,
    ADD COLUMN IF NOT EXISTS visual_evidence_json JSONB,
    ADD COLUMN IF NOT EXISTS visual_model VARCHAR,
    ADD COLUMN IF NOT EXISTS visual_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0;

ALTER TABLE niche_audit_runs
    ADD COLUMN IF NOT EXISTS policy_version VARCHAR NOT NULL DEFAULT 'text_v1';

ALTER TABLE niche_channel_audits
    ADD COLUMN IF NOT EXISTS visual_evidence_json JSONB,
    ADD COLUMN IF NOT EXISTS visual_model VARCHAR,
    ADD COLUMN IF NOT EXISTS visual_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0;
