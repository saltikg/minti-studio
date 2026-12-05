CREATE TABLE IF NOT EXISTS niche_growth_yields (
    id BIGSERIAL PRIMARY KEY,
    growth_run_id VARCHAR NOT NULL REFERENCES niche_growth_runs(id) ON DELETE CASCADE,
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    round_number INTEGER NOT NULL,
    source VARCHAR NOT NULL,
    keyword VARCHAR NOT NULL,
    found INTEGER NOT NULL DEFAULT 0,
    prefiltered INTEGER NOT NULL DEFAULT 0,
    judged INTEGER NOT NULL DEFAULT 0,
    accepted INTEGER NOT NULL DEFAULT 0,
    unsure INTEGER NOT NULL DEFAULT 0,
    out_count INTEGER NOT NULL DEFAULT 0,
    youtube_units DOUBLE PRECISION NOT NULL DEFAULT 0,
    llm_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (growth_run_id, round_number, source, keyword)
);

CREATE INDEX IF NOT EXISTS idx_niche_growth_yields_niche
    ON niche_growth_yields (niche_id, source, created_at DESC);
