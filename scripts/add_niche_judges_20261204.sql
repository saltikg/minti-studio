CREATE TABLE IF NOT EXISTS niche_judge_runs (
    id VARCHAR PRIMARY KEY,
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    identity_version INTEGER NOT NULL,
    status VARCHAR NOT NULL DEFAULT 'queued',
    current_count INTEGER NOT NULL DEFAULT 0,
    total_count INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    total_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration_seconds DOUBLE PRECISION,
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_by_user_id VARCHAR,
    last_error TEXT,
    CONSTRAINT niche_judge_runs_status_check
        CHECK (status IN ('queued', 'running', 'completed', 'failed'))
);

CREATE INDEX IF NOT EXISTS idx_niche_judge_runs_niche_created
    ON niche_judge_runs (niche_id, created_at DESC);

CREATE TABLE IF NOT EXISTS niche_channel_judgments (
    id BIGSERIAL PRIMARY KEY,
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    youtube_channel_id VARCHAR NOT NULL,
    channel_name VARCHAR NOT NULL,
    expected_label VARCHAR NOT NULL,
    identity_version INTEGER NOT NULL,
    run_id VARCHAR NOT NULL REFERENCES niche_judge_runs(id) ON DELETE CASCADE,
    judge_a_score INTEGER,
    judge_a_verdict VARCHAR,
    judge_a_reason TEXT,
    judge_b_topic_score INTEGER,
    judge_b_format_score INTEGER,
    judge_b_exclusion_score INTEGER,
    judge_b_language_score INTEGER,
    judge_b_score INTEGER,
    judge_b_verdict VARCHAR,
    judge_b_reason TEXT,
    judge_c_score INTEGER,
    judge_c_verdict VARCHAR,
    judge_c_reason TEXT,
    final_verdict VARCHAR NOT NULL,
    size_ok BOOLEAN NOT NULL,
    active_ok BOOLEAN NOT NULL,
    model_a VARCHAR NOT NULL,
    model_b VARCHAR NOT NULL,
    model_c VARCHAR,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (run_id, youtube_channel_id),
    CONSTRAINT niche_judgment_final_check CHECK (final_verdict IN ('IN', 'OUT', 'UNSURE'))
);

CREATE INDEX IF NOT EXISTS idx_niche_channel_judgments_run
    ON niche_channel_judgments (run_id, final_verdict);
