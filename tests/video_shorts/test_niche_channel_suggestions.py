from app.video_shorts.services import niche_channel_suggestions as suggestions


def test_channel_input_accepts_handle_and_channel_url_without_search():
    assert suggestions.normalize_channel_input("@DrExample") == "@DrExample"
    assert suggestions.normalize_channel_input(
        "https://www.youtube.com/channel/UC1234567890123456789012"
    ) == "https://youtube.com/channel/UC1234567890123456789012"


def test_channel_input_rejects_plain_names_and_video_urls():
    for value in ("Dr Example", "https://youtube.com/watch?v=abc"):
        try:
            suggestions.normalize_channel_input(value)
        except suggestions.SuggestionError:
            pass
        else:
            raise AssertionError(f"expected rejection for {value}")


def test_candidate_verdict_uses_v31_fields():
    row = suggestions._candidate_row({
        "classification_status": "classified",
        "primary_focus": "hormones_midlife_health",
        "language": "en",
        "entity": "individual",
        "presenter": "real_person",
        "channel_type": None,
    })
    assert row["in_niche"] == "yes"
    assert row["primary_focus"] == "hormones_midlife_health"
    assert row["admin_include"] is False


def test_decision_notifications_use_existing_bell_copy(monkeypatch):
    class Result:
        def fetchall(self):
            return [
                ("one", "Creator A", "approved", "Suggested by Brand", "2026-11-28 10:00:00"),
                ("two", "Creator B", "rejected", "Too broad", "2026-11-28 09:00:00"),
            ]

    class Connection:
        def execute(self, _sql, params):
            assert params == ["brand-1", "user-1"]
            return Result()

    monkeypatch.setattr(suggestions, "table_columns", lambda *_args: {"id", "status"})
    items = suggestions.decision_notifications(
        Connection(), brand_id="brand-1", user_id="user-1"
    )
    assert items[0]["message"] == "Creator A was added to your niche ✓"
    assert items[1]["message"] == "Creator B wasn't added: Too broad"
