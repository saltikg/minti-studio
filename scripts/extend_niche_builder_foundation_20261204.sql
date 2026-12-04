ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS origin VARCHAR;
ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS role VARCHAR;
ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS fit_score INTEGER;
ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS fit_reason TEXT;
ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS fit_model_version VARCHAR;

ALTER TABLE niche_build_state
    ADD COLUMN IF NOT EXISTS progress_json JSONB NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS growth_enabled BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS target_size INTEGER NOT NULL DEFAULT 100;
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS fit_threshold INTEGER NOT NULL DEFAULT 60;
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS growth_subscriber_min BIGINT;
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS growth_subscriber_max BIGINT;
ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS growth_language VARCHAR;

UPDATE niche_channels
SET origin = CASE
    WHEN COALESCE(added_by, '') = 'system' THEN 'customer_channel'
    ELSE 'seed'
END
WHERE origin IS NULL;

WITH customer_sizes AS (
    SELECT niche_id, snapshot_date, MAX(COALESCE(subscriber_count, 0)) AS customer_subscribers
    FROM niche_channels
    WHERE origin = 'customer_channel'
    GROUP BY niche_id, snapshot_date
)
UPDATE niche_channels channel
SET role = CASE
    WHEN channel.origin = 'customer_channel' THEN 'peer'
    WHEN COALESCE(channel.subscriber_count, 0) > 1000000 THEN 'inspiration'
    WHEN COALESCE(customer_sizes.customer_subscribers, 0) > 0
         AND COALESCE(channel.subscriber_count, 0) > 10 * customer_sizes.customer_subscribers
      THEN 'inspiration'
    ELSE 'peer'
END
FROM customer_sizes
WHERE channel.niche_id = customer_sizes.niche_id
  AND channel.snapshot_date = customer_sizes.snapshot_date
  AND channel.role IS NULL;

UPDATE niche_channels
SET role = CASE
    WHEN origin = 'customer_channel' THEN 'peer'
    WHEN COALESCE(subscriber_count, 0) > 1000000 THEN 'inspiration'
    ELSE 'peer'
END
WHERE role IS NULL;

ALTER TABLE niche_channels DROP CONSTRAINT IF EXISTS niche_channels_origin_check;
ALTER TABLE niche_channels ADD CONSTRAINT niche_channels_origin_check
    CHECK (origin IS NULL OR origin IN ('customer_channel', 'seed', 'auto'));
ALTER TABLE niche_channels DROP CONSTRAINT IF EXISTS niche_channels_role_check;
ALTER TABLE niche_channels ADD CONSTRAINT niche_channels_role_check
    CHECK (role IS NULL OR role IN ('peer', 'inspiration'));
ALTER TABLE niche_channels DROP CONSTRAINT IF EXISTS niche_channels_fit_score_check;
ALTER TABLE niche_channels ADD CONSTRAINT niche_channels_fit_score_check
    CHECK (fit_score IS NULL OR (fit_score >= 0 AND fit_score <= 100));

ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_target_size_check;
ALTER TABLE niches ADD CONSTRAINT niches_target_size_check CHECK (target_size >= 1);
ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_fit_threshold_check;
ALTER TABLE niches ADD CONSTRAINT niches_fit_threshold_check
    CHECK (fit_threshold >= 0 AND fit_threshold <= 100);
ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_growth_subscriber_range_check;
ALTER TABLE niches ADD CONSTRAINT niches_growth_subscriber_range_check CHECK (
    growth_subscriber_min IS NULL OR growth_subscriber_max IS NULL
    OR growth_subscriber_min <= growth_subscriber_max
);
