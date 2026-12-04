BEGIN;

ALTER TABLE main.discovery_leads
    ADD COLUMN IF NOT EXISTS primary_focus TEXT,
    ADD COLUMN IF NOT EXISTS category_topic_status TEXT,
    ADD COLUMN IF NOT EXISTS category_topic_reason TEXT,
    ADD COLUMN IF NOT EXISTS category_topic_tag TEXT,
    ADD COLUMN IF NOT EXISTS category_topic_checked_at TIMESTAMP;

UPDATE main.keyword_queue
SET priority = 1000,
    created_at = CURRENT_TIMESTAMP,
    notes = CASE
        WHEN COALESCE(notes, '') LIKE '%deferred_to_end%' THEN notes
        WHEN COALESCE(notes, '') = '' THEN 'deferred_to_end'
        ELSE notes || ';deferred_to_end'
    END,
    updated_at = CURRENT_TIMESTAMP
WHERE status = 'queued'
  AND lower(keyword) IN (
      lower('how much protein after 50'),
      lower('creatine for women over 40'),
      lower('fasting makes menopause worse'),
      lower('always hungry after 45'),
      lower('what to eat during perimenopause'),
      lower('magnesium for menopause sleep'),
      lower('bloating worse during perimenopause'),
      lower('gut changes in my 40s'),
      lower('hormones causing stomach problems'),
      lower('reflux worse during menopause'),
      lower('can''t lose weight after 45'),
      lower('belly fat after perimenopause')
  );

COMMIT;
