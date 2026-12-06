ALTER TABLE main.onboarding_magic_links
    ADD COLUMN IF NOT EXISTS autopilot_lead_id VARCHAR,
    ADD COLUMN IF NOT EXISTS purpose VARCHAR,
    ADD COLUMN IF NOT EXISTS landing VARCHAR;

CREATE INDEX IF NOT EXISTS idx_onboarding_magic_links_lead_purpose
    ON main.onboarding_magic_links(autopilot_lead_id, purpose);
