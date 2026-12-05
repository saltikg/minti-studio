ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS growth_large_channel_percent INTEGER NOT NULL DEFAULT 20;

ALTER TABLE niches ALTER COLUMN growth_subscriber_min SET DEFAULT 1000;
ALTER TABLE niches ALTER COLUMN growth_subscriber_max DROP DEFAULT;
UPDATE niches SET growth_subscriber_min=1000 WHERE growth_subscriber_min IS NULL;

ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_growth_large_channel_percent_check;
ALTER TABLE niches ADD CONSTRAINT niches_growth_large_channel_percent_check
    CHECK (growth_large_channel_percent BETWEEN 0 AND 100);

ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS size_tier VARCHAR;

UPDATE niche_channels SET size_tier=CASE
    WHEN COALESCE(subscriber_count,0) >= 1000000 THEN 'mega'
    WHEN COALESCE(subscriber_count,0) >= 100000 THEN 'large'
    WHEN COALESCE(subscriber_count,0) >= 10000 THEN 'mid'
    WHEN COALESCE(subscriber_count,0) >= 1000 THEN 'small'
    ELSE NULL
END;

ALTER TABLE niche_channels DROP CONSTRAINT IF EXISTS niche_channels_size_tier_check;
ALTER TABLE niche_channels ADD CONSTRAINT niche_channels_size_tier_check
    CHECK (size_tier IS NULL OR size_tier IN ('small','mid','large','mega'));

ALTER TABLE niche_growth_candidates DROP CONSTRAINT IF EXISTS niche_growth_candidates_status_check;
ALTER TABLE niche_growth_candidates ADD CONSTRAINT niche_growth_candidates_status_check
    CHECK (status IN ('found','prefilter_rejected','prefiltered','accepted','unsure','out','skipped_size_cap'));
