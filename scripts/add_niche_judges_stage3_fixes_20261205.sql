ALTER TABLE niche_channel_judgments
    ADD COLUMN IF NOT EXISTS niche_member BOOLEAN,
    ADD COLUMN IF NOT EXISTS outreach_eligible BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS evidence_format VARCHAR,
    ADD COLUMN IF NOT EXISTS has_long_form_last_60 BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS latency_seconds DOUBLE PRECISION;

UPDATE niche_channel_judgments
SET niche_member = CASE final_verdict WHEN 'IN' THEN TRUE WHEN 'OUT' THEN FALSE ELSE NULL END
WHERE niche_member IS NULL;
