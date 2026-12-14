CREATE TABLE IF NOT EXISTS shorts_youtube_thumbnail_jobs (
    id VARCHAR PRIMARY KEY,
    generated_video_id BIGINT NOT NULL UNIQUE,
    schedule_id VARCHAR NOT NULL UNIQUE,
    user_id VARCHAR NOT NULL,
    brand_id VARCHAR NOT NULL,
    youtube_video_id VARCHAR NOT NULL,
    status VARCHAR NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'set', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMP NOT NULL,
    deadline_at TIMESTAMP NOT NULL,
    image_source VARCHAR,
    image_key TEXT,
    last_error TEXT,
    set_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_shorts_youtube_thumbnail_jobs_due
    ON shorts_youtube_thumbnail_jobs(status, next_attempt_at);
