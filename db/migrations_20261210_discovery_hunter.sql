ALTER TABLE main.discovery_leads
    ADD COLUMN IF NOT EXISTS hunter_attempted_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS hunter_status VARCHAR,
    ADD COLUMN IF NOT EXISTS hunter_candidate_email VARCHAR,
    ADD COLUMN IF NOT EXISTS hunter_confidence INTEGER,
    ADD COLUMN IF NOT EXISTS hunter_verification VARCHAR,
    ADD COLUMN IF NOT EXISTS hunter_source_url TEXT;

CREATE TABLE IF NOT EXISTS main.discovery_hunter_usage (
    id VARCHAR PRIMARY KEY,
    month_key VARCHAR NOT NULL,
    lead_id BIGINT,
    domain VARCHAR NOT NULL,
    credits_reserved DOUBLE PRECISION NOT NULL DEFAULT 1,
    credits_used DOUBLE PRECISION NOT NULL DEFAULT 0,
    status VARCHAR NOT NULL,
    error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_discovery_hunter_usage_month
    ON main.discovery_hunter_usage (month_key, created_at);
