BEGIN;

ALTER TABLE main.discovery_leads
    ADD COLUMN IF NOT EXISTS category_topic_admin_override BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS category_topic_admin_override_reason TEXT,
    ADD COLUMN IF NOT EXISTS category_topic_admin_override_at TIMESTAMP;

UPDATE main.discovery_leads
SET category_topic_admin_override = TRUE,
    category_topic_admin_override_reason = 'Admin override: selfcaredoctor is in the menopause niche.',
    category_topic_admin_override_at = CURRENT_TIMESTAMP,
    category_topic_status = 'kept',
    category_topic_reason = 'Admin override: keep in menopause category.',
    category_topic_tag = '',
    category = 'Women''s Hormones & Midlife Health',
    icp_fit = NULL,
    icp_reason = 'Admin override restored this lead to the normal email and quality flow.',
    status = CASE WHEN status='disqualified' THEN 'discovered' ELSE status END
WHERE youtube_channel_id = 'UCbMiXuEuRn0zuGmZzE5PTGQ';

COMMIT;
