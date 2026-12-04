BEGIN;

INSERT INTO main.discovery_categories (name, status, source, created_at)
VALUES ('Women''s Hormones & Midlife Health', 'active', 'manual', CURRENT_TIMESTAMP)
ON CONFLICT (name) DO NOTHING;

WITH pilot_keywords(keyword, queue_priority, pilot_group) AS (
    VALUES
        ('should I start HRT', 1, 'priority_1'),
        ('HRT stopped working', 1, 'priority_1'),
        ('HRT after age 60', 1, 'priority_1'),
        ('is this perimenopause at 40', 1, 'priority_1'),
        ('perimenopause symptoms come and go', 1, 'priority_1'),
        ('why do I feel different at 45', 1, 'priority_1'),
        ('menopause symptoms getting worse', 1, 'priority_1'),
        ('can''t lose weight after 45', 1, 'priority_1'),
        ('GLP-1 during menopause', 1, 'priority_1'),
        ('belly fat after perimenopause', 1, 'priority_1'),
        ('insulin resistance after menopause', 1, 'priority_1'),
        ('painful sex after 45', 1, 'priority_1'),
        ('recurring UTIs after menopause', 1, 'priority_1'),
        ('sudden anxiety in my 40s', 1, 'priority_1'),
        ('brain fog getting worse', 1, 'priority_1'),
        ('night sweats waking me up', 1, 'priority_1'),
        ('tired after a full night', 1, 'priority_1'),
        ('how much protein after 50', 1, 'priority_1'),
        ('creatine for women over 40', 1, 'priority_1'),
        ('partner doesn''t understand menopause', 1, 'priority_1'),
        ('no intimacy after menopause', 1, 'priority_1'),
        ('lost myself during menopause', 1, 'priority_1'),
        ('what to eat during perimenopause', 1, 'priority_1'),
        ('fasting makes menopause worse', 1, 'priority_1'),
        ('magnesium for menopause sleep', 1, 'priority_1'),
        ('always hungry after 45', 1, 'priority_1'),
        ('bloating worse during perimenopause', 1, 'priority_1'),
        ('gut changes in my 40s', 1, 'priority_1'),
        ('hormones causing stomach problems', 1, 'priority_1'),
        ('reflux worse during menopause', 1, 'priority_1'),
        ('heart racing during menopause', 2, 'priority_2'),
        ('blood pressure rising in perimenopause', 2, 'priority_2'),
        ('weak bones after menopause', 2, 'priority_2'),
        ('getting weaker after menopause', 2, 'priority_2'),
        ('normal TSH still exhausted', 2, 'priority_2'),
        ('perimenopause or low thyroid', 2, 'priority_2'),
        ('menopause after breast cancer', 2, 'priority_2'),
        ('flooding periods in perimenopause', 2, 'priority_2')
), category AS (
    SELECT id
    FROM main.discovery_categories
    WHERE lower(name) = lower('Women''s Hormones & Midlife Health')
    ORDER BY id
    LIMIT 1
)
INSERT INTO main.keyword_queue (
    keyword,
    source,
    status,
    priority,
    category_id,
    next_run_at,
    notes,
    created_at,
    updated_at
)
SELECT
    pilot_keywords.keyword,
    'manual',
    'queued',
    pilot_keywords.queue_priority,
    category.id,
    CURRENT_TIMESTAMP,
    'batch:shelley_seed_pilot;group:' || pilot_keywords.pilot_group,
    CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP
FROM pilot_keywords
CROSS JOIN category
WHERE NOT EXISTS (
    SELECT 1
    FROM main.keyword_queue existing
    WHERE lower(existing.keyword) = lower(pilot_keywords.keyword)
)
ORDER BY pilot_keywords.queue_priority;

UPDATE main.discovery_automation_control
SET max_trakk_per_cycle = 13,
    updated_at = CURRENT_TIMESTAMP
WHERE id = 1;

COMMIT;
