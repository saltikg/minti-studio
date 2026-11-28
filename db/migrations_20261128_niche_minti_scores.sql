CREATE TABLE IF NOT EXISTS main.niche_minti_trend_matches (
    brand_id VARCHAR NOT NULL,
    niche_id BIGINT NOT NULL REFERENCES main.niches(id) ON DELETE CASCADE,
    cohort_start DATE NOT NULL,
    platform VARCHAR NOT NULL,
    video_id VARCHAR NOT NULL,
    matched BOOLEAN NOT NULL DEFAULT FALSE,
    theme_label TEXT,
    computed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (brand_id, niche_id, cohort_start, platform, video_id)
);

CREATE INDEX IF NOT EXISTS idx_niche_minti_trend_matches_brand
    ON main.niche_minti_trend_matches(brand_id, niche_id, cohort_start DESC);
