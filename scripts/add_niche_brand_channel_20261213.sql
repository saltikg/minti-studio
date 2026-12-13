ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS brand_channel BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS brand_channel_reason TEXT,
    ADD COLUMN IF NOT EXISTS approval_override BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS approval_override_reason TEXT;

ALTER TABLE niche_channel_judgments
    ADD COLUMN IF NOT EXISTS brand_channel BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS brand_channel_reason TEXT;

ALTER TABLE niche_channel_audits
    ADD COLUMN IF NOT EXISTS brand_channel BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS brand_channel_reason TEXT;

CREATE INDEX IF NOT EXISTS idx_niche_channels_brand_channel
    ON niche_channels (niche_id, brand_channel, approval_status, snapshot_date);
