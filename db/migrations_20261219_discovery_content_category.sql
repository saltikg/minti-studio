ALTER TABLE discovery_leads ADD COLUMN IF NOT EXISTS content_category TEXT;
ALTER TABLE discovery_leads ADD COLUMN IF NOT EXISTS commercial_or_org BOOLEAN;
ALTER TABLE discovery_leads ADD COLUMN IF NOT EXISTS commercial_or_org_reason TEXT;
ALTER TABLE discovery_leads ADD COLUMN IF NOT EXISTS content_category_classification_error TEXT;
ALTER TABLE discovery_leads ADD COLUMN IF NOT EXISTS content_category_classified_at TIMESTAMP;
