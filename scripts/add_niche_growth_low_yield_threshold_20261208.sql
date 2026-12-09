ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS growth_low_yield_threshold INTEGER NOT NULL DEFAULT 5;

ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_growth_low_yield_threshold_check;
ALTER TABLE niches ADD CONSTRAINT niches_growth_low_yield_threshold_check
    CHECK (growth_low_yield_threshold >= 1 AND growth_low_yield_threshold <= 100);
