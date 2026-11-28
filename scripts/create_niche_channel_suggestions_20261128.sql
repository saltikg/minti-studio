CREATE TABLE IF NOT EXISTS niche_channel_suggestions (
    id VARCHAR PRIMARY KEY,
    niche_id VARCHAR NOT NULL,
    brand_id VARCHAR NOT NULL,
    user_id VARCHAR NOT NULL,
    channel_id VARCHAR NOT NULL,
    input_url TEXT NOT NULL,
    note TEXT,
    status VARCHAR NOT NULL DEFAULT 'pending',
    decided_by VARCHAR,
    decided_at TIMESTAMP,
    reason TEXT,
    auto_verdict VARCHAR NOT NULL,
    auto_reason TEXT,
    channel_title TEXT,
    subscriber_count BIGINT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (niche_id, channel_id),
    CHECK (status IN ('pending','approved','rejected')),
    CHECK (auto_verdict IN ('fits','does_not_fit'))
);

CREATE INDEX IF NOT EXISTS idx_niche_channel_suggestions_admin
    ON niche_channel_suggestions (niche_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_niche_channel_suggestions_brand_day
    ON niche_channel_suggestions (brand_id, created_at DESC);
