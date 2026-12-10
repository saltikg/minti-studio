ALTER TABLE discovery_leads
    ADD COLUMN IF NOT EXISTS manual_email_lookup_source VARCHAR(32);

CREATE TABLE IF NOT EXISTS discovery_email_lookup_summary_cache (
    id INTEGER PRIMARY KEY,
    payload JSONB NOT NULL,
    refreshed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_discovery_leads_category_lower
    ON discovery_leads (lower(category));

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_discovery_leads_matched_keyword_lower
    ON discovery_leads (lower(matched_keyword));

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_discovery_leads_manual_lookup_daily
    ON discovery_leads (manual_email_lookup_at, manual_email_lookup_source)
    WHERE manual_email_lookup_status IN ('saved', 'no_email_manual');

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_outreach_niche_cohort_youtube_channel
    ON outreach_niche_cohort (youtube_channel_id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_short_share_links_declined_recipient
    ON short_share_links (lower(trim(recipient_email)))
    WHERE declined IS TRUE;
