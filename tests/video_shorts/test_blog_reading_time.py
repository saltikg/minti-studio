from app.video_shorts.services.blog_articles import compute_reading_time_minutes


def test_reading_time_uses_current_markdown_at_230_words_per_minute():
    assert compute_reading_time_minutes("") == 1
    assert compute_reading_time_minutes("word " * 230) == 1
    assert compute_reading_time_minutes("word " * 231) == 2
    assert compute_reading_time_minutes("[Source](https://example.com/a-long-url)") == 1
