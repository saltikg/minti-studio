ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS growth_youtube_units_budget INTEGER NOT NULL DEFAULT 3000,
    ADD COLUMN IF NOT EXISTS growth_llm_budget_usd DOUBLE PRECISION NOT NULL DEFAULT 5.0;

ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_growth_youtube_budget_check;
ALTER TABLE niches ADD CONSTRAINT niches_growth_youtube_budget_check
    CHECK (growth_youtube_units_budget >= 0);
ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_growth_llm_budget_check;
ALTER TABLE niches ADD CONSTRAINT niches_growth_llm_budget_check
    CHECK (growth_llm_budget_usd >= 0);

ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS pending_audit BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS discovery_source VARCHAR;

ALTER TABLE niche_judge_runs
    ADD COLUMN IF NOT EXISTS run_type VARCHAR NOT NULL DEFAULT 'test';
ALTER TABLE niche_judge_runs DROP CONSTRAINT IF EXISTS niche_judge_runs_type_check;
ALTER TABLE niche_judge_runs ADD CONSTRAINT niche_judge_runs_type_check
    CHECK (run_type IN ('test', 'discovery'));
ALTER TABLE niche_channel_judgments
    ALTER COLUMN expected_label DROP NOT NULL;

CREATE TABLE IF NOT EXISTS niche_growth_runs (
    id VARCHAR PRIMARY KEY,
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    revision BIGINT NOT NULL,
    identity_version INTEGER NOT NULL,
    judge_run_id VARCHAR REFERENCES niche_judge_runs(id) ON DELETE SET NULL,
    status VARCHAR NOT NULL DEFAULT 'running',
    report_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    youtube_units INTEGER NOT NULL DEFAULT 0,
    llm_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration_seconds DOUBLE PRECISION,
    stop_reason VARCHAR,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP,
    CONSTRAINT niche_growth_runs_status_check
        CHECK (status IN ('running', 'completed', 'failed'))
);

CREATE INDEX IF NOT EXISTS idx_niche_growth_runs_latest
    ON niche_growth_runs (niche_id, created_at DESC);

CREATE TABLE IF NOT EXISTS niche_growth_candidates (
    id BIGSERIAL PRIMARY KEY,
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    youtube_channel_id VARCHAR NOT NULL,
    channel_name VARCHAR,
    subscriber_count BIGINT,
    primary_source VARCHAR NOT NULL,
    sources_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    growth_run_id VARCHAR REFERENCES niche_growth_runs(id) ON DELETE SET NULL,
    status VARCHAR NOT NULL DEFAULT 'found',
    prefilter_reason TEXT,
    on_topic_share DOUBLE PRECISION,
    fit_score INTEGER,
    fit_reason TEXT,
    judgment_id BIGINT REFERENCES niche_channel_judgments(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (niche_id, youtube_channel_id),
    CONSTRAINT niche_growth_candidates_status_check
        CHECK (status IN ('found', 'prefilter_rejected', 'prefiltered', 'accepted', 'unsure', 'out'))
);

CREATE INDEX IF NOT EXISTS idx_niche_growth_candidates_status
    ON niche_growth_candidates (niche_id, status, updated_at DESC);
