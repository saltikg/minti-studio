ALTER TABLE youtube_videos
    ADD COLUMN IF NOT EXISTS user_reframed BOOLEAN NOT NULL DEFAULT FALSE;

COMMENT ON COLUMN youtube_videos.user_reframed IS
    'True only when a user directly reframed this source video; inherited crop_locked values do not set it.';

-- Preserve historical manual crops. A later video whose locked box exactly
-- matches an already-saved brand default is the provable inherited case.
UPDATE youtube_videos
SET user_reframed = COALESCE(crop_locked, FALSE);

WITH valid_defaults AS MATERIALIZED (
    SELECT preference.user_id,
           preference.preference_key,
           preference.updated_at,
           CASE
               WHEN pg_input_is_valid(preference.preference_value, 'jsonb')
               THEN preference.preference_value::jsonb
               ELSE NULL
           END AS settings
    FROM shorts_user_preferences AS preference
    WHERE preference.preference_key LIKE 'short_editor_defaults:%'
)
UPDATE youtube_videos AS video
SET user_reframed = FALSE
FROM valid_defaults AS preference
WHERE preference.user_id::text = video.owner_user_id::text
  AND preference.preference_key = 'short_editor_defaults:' || video.brand_id::text
  AND preference.settings IS NOT NULL
  AND video.downloaded_at IS NOT NULL
  AND preference.updated_at < video.downloaded_at
  AND COALESCE(video.crop_locked, FALSE)
  AND COALESCE((preference.settings ->> 'crop_locked')::boolean, FALSE)
  AND abs(video.crop_x_ratio - (preference.settings ->> 'crop_x_ratio')::double precision) < 0.000001
  AND abs(video.crop_y_ratio - (preference.settings ->> 'crop_y_ratio')::double precision) < 0.000001
  AND abs(video.crop_w_ratio - (preference.settings ->> 'crop_w_ratio')::double precision) < 0.000001
  AND abs(video.crop_h_ratio - (preference.settings ->> 'crop_h_ratio')::double precision) < 0.000001;
