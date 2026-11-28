CREATE TABLE IF NOT EXISTS niche_month_end_snapshots (
    brand_id VARCHAR NOT NULL,
    report_month DATE NOT NULL,
    snapshot_date DATE NOT NULL,
    niche_id VARCHAR NOT NULL,
    rank INTEGER,
    pool_size INTEGER NOT NULL DEFAULT 0,
    subscribers BIGINT,
    next_milestone_rank INTEGER,
    next_milestone_subscribers BIGINT,
    next_milestone_gap BIGINT,
    youtube_avg_score INTEGER,
    instagram_avg_score INTEGER,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (brand_id, report_month)
);

CREATE INDEX IF NOT EXISTS idx_niche_month_end_snapshots_month
    ON niche_month_end_snapshots (report_month, niche_id);

CREATE TABLE IF NOT EXISTS niche_monthly_winners (
    niche_id VARCHAR NOT NULL,
    report_month DATE NOT NULL,
    youtube_channel_id VARCHAR NOT NULL,
    channel_name VARCHAR,
    video_id VARCHAR NOT NULL,
    title VARCHAR NOT NULL,
    published_at TIMESTAMP NOT NULL,
    duration_s INTEGER NOT NULL,
    views BIGINT NOT NULL,
    baseline DOUBLE PRECISION NOT NULL,
    ratio DOUBLE PRECISION NOT NULL,
    in_category BOOLEAN NOT NULL DEFAULT TRUE,
    possibly_promoted BOOLEAN NOT NULL DEFAULT FALSE,
    computed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (niche_id, report_month, video_id)
);

CREATE INDEX IF NOT EXISTS idx_niche_monthly_winners_rank
    ON niche_monthly_winners (niche_id, report_month, ratio DESC);

ALTER TABLE autopilot_monthly_reports ADD COLUMN IF NOT EXISTS period_start DATE;
ALTER TABLE autopilot_monthly_reports ADD COLUMN IF NOT EXISTS period_end DATE;

CREATE TABLE IF NOT EXISTS niche_report_period_snapshots (
    brand_id VARCHAR NOT NULL,
    period_start DATE NOT NULL,
    period_end DATE NOT NULL,
    snapshot_date DATE NOT NULL,
    niche_id VARCHAR NOT NULL,
    rank INTEGER,
    pool_size INTEGER NOT NULL DEFAULT 0,
    subscribers BIGINT,
    next_milestone_rank INTEGER,
    next_milestone_subscribers BIGINT,
    next_milestone_gap BIGINT,
    youtube_avg_score INTEGER,
    instagram_avg_score INTEGER,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (brand_id, period_start, period_end)
);
