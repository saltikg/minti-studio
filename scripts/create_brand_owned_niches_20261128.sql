ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS owner_type VARCHAR NOT NULL DEFAULT 'minti';
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS owner_brand_id VARCHAR;

UPDATE niches SET owner_type='minti' WHERE owner_type IS NULL OR owner_type='';

ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS added_by VARCHAR NOT NULL DEFAULT 'admin';
ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS added_by_user_id VARCHAR;
ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS added_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP;

CREATE INDEX IF NOT EXISTS idx_niches_owner_brand
    ON niches (owner_type, owner_brand_id);
CREATE INDEX IF NOT EXISTS idx_niche_channels_membership
    ON niche_channels (niche_id, youtube_channel_id, snapshot_date DESC);

CREATE TABLE IF NOT EXISTS niche_build_state (
    niche_id BIGINT PRIMARY KEY,
    requested_revision BIGINT NOT NULL DEFAULT 0,
    completed_revision BIGINT NOT NULL DEFAULT 0,
    status VARCHAR NOT NULL DEFAULT 'idle',
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    last_error TEXT,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
