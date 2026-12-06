ALTER TABLE niches
    ADD COLUMN IF NOT EXISTS auto_publish BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS growth_status VARCHAR NOT NULL DEFAULT 'growing',
    ADD COLUMN IF NOT EXISTS growth_natural_size INTEGER,
    ADD COLUMN IF NOT EXISTS growth_next_build_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS growth_low_yield_streak INTEGER NOT NULL DEFAULT 0;

ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_growth_status_check;
ALTER TABLE niches ADD CONSTRAINT niches_growth_status_check
    CHECK (growth_status IN ('growing','complete'));

ALTER TABLE niche_channels
    ADD COLUMN IF NOT EXISTS approval_status VARCHAR,
    ADD COLUMN IF NOT EXISTS approval_decided_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS approval_decided_by_user_id VARCHAR,
    ADD COLUMN IF NOT EXISTS outreach_individual_creator BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_person_type_ok BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_size_ok BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_brand_or_clinic BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_eligible BOOLEAN;

ALTER TABLE niche_channels DROP CONSTRAINT IF EXISTS niche_channels_approval_status_check;
ALTER TABLE niche_channels ADD CONSTRAINT niche_channels_approval_status_check
    CHECK (approval_status IS NULL OR approval_status IN ('pending','approved','rejected'));

UPDATE niche_channels
SET approval_status=CASE
    WHEN COALESCE(admin_exclude,FALSE) THEN 'rejected'
    WHEN origin='auto' AND COALESCE(pending_audit,FALSE) THEN 'pending'
    ELSE 'approved'
END
WHERE approval_status IS NULL;

ALTER TABLE niche_channel_audits
    ADD COLUMN IF NOT EXISTS outreach_individual_creator BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_person_type_ok BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_size_ok BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_brand_or_clinic BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_eligible BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_reason TEXT;

CREATE INDEX IF NOT EXISTS idx_niche_channels_approval
    ON niche_channels (niche_id, approval_status, snapshot_date);
