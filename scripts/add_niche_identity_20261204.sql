ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS anchor_channel_id VARCHAR;
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS identity_regenerate_requested BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE niches n
SET anchor_channel_id = candidate.youtube_channel_id
FROM (
    SELECT DISTINCT ON (niche_id) niche_id, youtube_channel_id
    FROM niche_channels
    WHERE origin = 'customer_channel'
    ORDER BY niche_id, snapshot_date DESC, updated_at DESC
) candidate
WHERE n.id = candidate.niche_id
  AND n.anchor_channel_id IS NULL;

CREATE TABLE IF NOT EXISTS niche_identity (
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    payload_json JSONB NOT NULL,
    source_hash VARCHAR NOT NULL,
    source_channel_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    source_title_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    model VARCHAR NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    source VARCHAR NOT NULL DEFAULT 'build',
    edited_by_user_id VARCHAR,
    PRIMARY KEY (niche_id, version)
);

CREATE INDEX IF NOT EXISTS idx_niche_identity_latest
    ON niche_identity (niche_id, version DESC);

CREATE TABLE IF NOT EXISTS niche_labels (
    niche_id BIGINT NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
    youtube_channel_id VARCHAR NOT NULL,
    label VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    note TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (niche_id, youtube_channel_id),
    CONSTRAINT niche_labels_label_check CHECK (label IN ('IN', 'OUT'))
);

CREATE INDEX IF NOT EXISTS idx_niche_labels_niche_label
    ON niche_labels (niche_id, label);
