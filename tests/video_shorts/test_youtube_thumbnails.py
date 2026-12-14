from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from app.video_shorts.services import youtube_thumbnails


class YouTubeThumbnailTest(unittest.TestCase):
    def test_cover_is_preferred_over_poster_and_enqueue_is_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="youtube-thumbnail-test-") as directory:
            db_path = str(Path(directory) / "thumbnail-jobs.duckdb")
            poster_key = "shorts/posters/clip-v1.jpg"
            with duckdb.connect(db_path) as conn:
                conn.execute("""
                    CREATE TABLE shorts_generated_videos (
                        id BIGINT PRIMARY KEY,user_id VARCHAR,brand_id VARCHAR,
                        clip_filename VARCHAR,raw_plan_entry_json TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                conn.execute("""
                    CREATE TABLE shorts_clip_covers (
                        generated_video_id BIGINT,owner_user_id VARCHAR,brand_id VARCHAR,
                        storage_key TEXT,status VARCHAR
                    )
                """)
                conn.execute("""
                    CREATE TABLE shorts_storage_assets (
                        file_key VARCHAR,user_id VARCHAR,brand_id VARCHAR,file_type VARCHAR,
                        file_path TEXT,status VARCHAR
                    )
                """)
                conn.execute("""
                    CREATE TABLE shorts_youtube_thumbnail_jobs (
                        id VARCHAR PRIMARY KEY,generated_video_id BIGINT UNIQUE,schedule_id VARCHAR UNIQUE,
                        user_id VARCHAR,brand_id VARCHAR,youtube_video_id VARCHAR,status VARCHAR,
                        attempts INTEGER,next_attempt_at TIMESTAMP,deadline_at TIMESTAMP,
                        image_source VARCHAR,image_key TEXT,last_error TEXT,set_at TIMESTAMP,
                        created_at TIMESTAMP,updated_at TIMESTAMP
                    )
                """)
                conn.execute(
                    "INSERT INTO shorts_generated_videos VALUES (42,'owner','brand','clip.mp4',?,CURRENT_TIMESTAMP)",
                    [json.dumps({"poster_filename": "clip-v1.jpg"})],
                )
                conn.execute(
                    "INSERT INTO shorts_clip_covers VALUES (42,'owner','brand','brands/brand/private/cover.jpg','ready')"
                )
                conn.execute(
                    "INSERT INTO shorts_storage_assets VALUES (?,'owner','brand','short_poster',?,'active')",
                    [poster_key, f"s3://{poster_key}"],
                )

            with patch.object(youtube_thumbnails, "get_db", side_effect=lambda: duckdb.connect(db_path)):
                first = youtube_thumbnails.enqueue_after_upload(
                    schedule_id="schedule-1", user_id="owner", brand_id="brand",
                    youtube_video_id="youtube-1", filename="clip.mp4",
                )
                second = youtube_thumbnails.enqueue_after_upload(
                    schedule_id="schedule-1", user_id="owner", brand_id="brand",
                    youtube_video_id="youtube-1", filename="clip.mp4",
                )

            with duckdb.connect(db_path) as conn:
                self.assertEqual(first, second)
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM shorts_youtube_thumbnail_jobs").fetchone()[0], 1,
                )
                self.assertEqual(
                    youtube_thumbnails.select_thumbnail_image(
                        conn, generated_video_id=42, user_id="owner", brand_id="brand",
                    ),
                    {"source": "cover", "storage_key": "brands/brand/private/cover.jpg"},
                )
                conn.execute("DELETE FROM shorts_clip_covers")
                self.assertEqual(
                    youtube_thumbnails.select_thumbnail_image(
                        conn, generated_video_id=42, user_id="owner", brand_id="brand",
                    ),
                    {"source": "poster", "storage_key": poster_key},
                )


if __name__ == "__main__":
    unittest.main()
