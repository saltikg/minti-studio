ALTER TABLE main.niche_minti_trend_matches
    ADD COLUMN IF NOT EXISTS confidence DOUBLE PRECISION;

ALTER TABLE main.niche_minti_trend_matches
    ADD COLUMN IF NOT EXISTS reason TEXT;

ALTER TABLE main.niche_minti_trend_matches
    ADD COLUMN IF NOT EXISTS evidence TEXT;
