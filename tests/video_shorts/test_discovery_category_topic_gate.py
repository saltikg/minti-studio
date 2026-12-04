from flask import Flask

from app.video_shorts.routes import api


class _Conn:
    class _Result:
        @staticmethod
        def fetchone():
            return None

    def execute(self, _sql, _params=None):
        return self._Result()

    def close(self):
        pass


def test_menopause_topic_gate_moves_non_target_focus_out(monkeypatch):
    monkeypatch.setattr(api, "get_db_readonly", lambda: _Conn())
    monkeypatch.setattr(api, "load_niche_definition", lambda _conn, slug: {"slug": slug})
    monkeypatch.setattr(
        api,
        "classify_niche_focus",
        lambda **_kwargs: (
            {"primary_focus": "fitness_training", "reason": "Mainly workouts."},
            object(),
        ),
    )
    monkeypatch.setattr(api, "_store_discovery_icp_llm_usage", lambda **_kwargs: None)
    row = {
        "channel_id": "UC1",
        "channel_title": "Workout Channel",
        "channel_description": "Fitness for women over 40",
        "recent_video_titles": ["Strength workout", "Build muscle after 50"],
        "category": api.MENOPAUSE_DISCOVERY_CATEGORY,
    }
    with Flask(__name__).app_context():
        result = api._apply_discovery_category_topic_gate(
            api.MENOPAUSE_DISCOVERY_CATEGORY,
            row,
        )
    assert result["primary_focus"] == "fitness_training"
    assert result["category_topic_status"] == "off_topic"
    assert result["category_topic_tag"] == "off_topic_for_category"
    assert result["category"] == ""


def test_non_gated_category_is_unchanged():
    row = {"category": "Sleep Medicine"}
    assert api._apply_discovery_category_topic_gate("Sleep Medicine", row) == row


def test_admin_override_wins_without_reclassifying(monkeypatch):
    class OverrideConn(_Conn):
        class _Result:
            @staticmethod
            def fetchone():
                return (True,)

    monkeypatch.setattr(api, "get_db_readonly", lambda: OverrideConn())
    monkeypatch.setattr(api, "load_niche_definition", lambda _conn, slug: {"slug": slug})
    monkeypatch.setattr(
        api,
        "classify_niche_focus",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("classifier should not run")),
    )
    row = {"channel_id": "UC1", "category": ""}
    result = api._apply_discovery_category_topic_gate(
        api.MENOPAUSE_DISCOVERY_CATEGORY,
        row,
    )
    assert result["category_topic_status"] == "kept"
    assert result["category_topic_tag"] == ""
    assert result["category"] == api.MENOPAUSE_DISCOVERY_CATEGORY
