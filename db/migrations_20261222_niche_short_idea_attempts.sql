CREATE TABLE IF NOT EXISTS main.niche_short_idea_attempts (
    niche_id BIGINT NOT NULL REFERENCES main.niches(id) ON DELETE CASCADE,
    as_of DATE NOT NULL,
    brand_id VARCHAR NOT NULL,
    source_video_id VARCHAR NOT NULL,
    identity_version INTEGER,
    status VARCHAR NOT NULL,
    validation_flags JSONB NOT NULL DEFAULT '{}'::jsonb,
    error TEXT,
    llm_input_tokens INTEGER NOT NULL DEFAULT 0,
    llm_output_tokens INTEGER NOT NULL DEFAULT 0,
    llm_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    computed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (niche_id, as_of, brand_id, source_video_id)
);

CREATE INDEX IF NOT EXISTS idx_niche_short_idea_attempts_latest
    ON main.niche_short_idea_attempts(niche_id, brand_id, as_of DESC, status);
