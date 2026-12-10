CREATE TABLE IF NOT EXISTS discovery_keyword_generation_items (
    id BIGSERIAL PRIMARY KEY,
    generation_id UUID NOT NULL,
    lane VARCHAR(40) NOT NULL,
    position INTEGER NOT NULL,
    keyword VARCHAR(120) NOT NULL,
    category VARCHAR(200) NOT NULL DEFAULT '',
    decision VARCHAR(20) NOT NULL,
    reason VARCHAR(120) NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_discovery_keyword_generation_items_created
    ON discovery_keyword_generation_items (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_discovery_keyword_generation_items_generation
    ON discovery_keyword_generation_items (generation_id, position);
