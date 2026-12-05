ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS audit_status VARCHAR,
    ADD COLUMN IF NOT EXISTS audit_failed_check VARCHAR,
    ADD COLUMN IF NOT EXISTS audit_reason TEXT,
    ADD COLUMN IF NOT EXISTS audit_run_id VARCHAR,
    ADD COLUMN IF NOT EXISTS audit_override BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS audited_at TIMESTAMP;

ALTER TABLE niche_channels DROP CONSTRAINT IF EXISTS niche_channels_audit_status_check;
ALTER TABLE niche_channels ADD CONSTRAINT niche_channels_audit_status_check
    CHECK (audit_status IS NULL OR audit_status IN ('pending','passed','failed','unsure'));

UPDATE niche_channels
SET audit_status='pending'
WHERE COALESCE(pending_audit,FALSE)=TRUE AND audit_status IS NULL;

ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS quality_alert BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS quality_alert_audit_run_id VARCHAR;

ALTER TABLE niche_growth_runs
    ADD COLUMN IF NOT EXISTS quality_alert BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS audit_run_id VARCHAR;

CREATE TABLE IF NOT EXISTS niche_audit_runs (
    id VARCHAR PRIMARY KEY,
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    identity_version INTEGER NOT NULL,
    growth_revision BIGINT,
    scope VARCHAR NOT NULL,
    status VARCHAR NOT NULL DEFAULT 'running',
    total_count INTEGER NOT NULL DEFAULT 0,
    current_count INTEGER NOT NULL DEFAULT 0,
    pass_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    unsure_count INTEGER NOT NULL DEFAULT 0,
    quality_alert BOOLEAN NOT NULL DEFAULT FALSE,
    publish_blocked BOOLEAN NOT NULL DEFAULT FALSE,
    total_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration_seconds DOUBLE PRECISION,
    model VARCHAR NOT NULL,
    message TEXT,
    last_error TEXT,
    created_by_user_id VARCHAR,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP,
    CONSTRAINT niche_audit_runs_scope_check CHECK (scope IN ('members','test')),
    CONSTRAINT niche_audit_runs_status_check CHECK (status IN ('queued','running','completed','failed'))
);

CREATE INDEX IF NOT EXISTS idx_niche_audit_runs_niche_created
    ON niche_audit_runs (niche_id, created_at DESC);

CREATE TABLE IF NOT EXISTS niche_channel_audits (
    id BIGSERIAL PRIMARY KEY,
    run_id VARCHAR NOT NULL REFERENCES niche_audit_runs(id) ON DELETE CASCADE,
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    youtube_channel_id VARCHAR NOT NULL,
    channel_name VARCHAR NOT NULL,
    expected_label VARCHAR,
    verdict VARCHAR NOT NULL,
    failed_check VARCHAR,
    reason TEXT NOT NULL,
    evidence_format VARCHAR,
    subscriber_count BIGINT,
    last_upload_at TIMESTAMP,
    model VARCHAR NOT NULL,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    latency_seconds DOUBLE PRECISION,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (run_id, youtube_channel_id),
    CONSTRAINT niche_channel_audits_verdict_check CHECK (verdict IN ('PASS','FAIL','UNSURE'))
);

CREATE INDEX IF NOT EXISTS idx_niche_channel_audits_run
    ON niche_channel_audits (run_id, verdict);
