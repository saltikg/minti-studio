ALTER TABLE main.short_share_links
    ADD COLUMN IF NOT EXISTS outreach_subject_id VARCHAR;

ALTER TABLE main.short_share_links
    ADD COLUMN IF NOT EXISTS outreach_variant_ids VARCHAR;

CREATE TABLE IF NOT EXISTS main.outreach_seed_sends (
    id BIGSERIAL PRIMARY KEY,
    seed_date DATE NOT NULL,
    sending_mailbox VARCHAR NOT NULL,
    recipient_email VARCHAR NOT NULL,
    subject_id VARCHAR,
    variant_ids VARCHAR,
    provider_message_id VARCHAR,
    status VARCHAR NOT NULL DEFAULT 'processing',
    error VARCHAR,
    sent_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(seed_date, sending_mailbox, recipient_email)
);
