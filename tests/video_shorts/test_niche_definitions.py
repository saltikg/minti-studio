import json

from app.video_shorts.services import niche_definitions


class Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class Connection:
    def execute(self, sql, _params=None):
        if "FROM niches" in sql:
            return Result((
                6, "pilot", "Pilot", "", "[]", "[]", "[]", 1,
                "en", "customer", "[]", "[]", "active", None, None,
                "health", True, "[]", "hash",
            ))
        if "FROM niche_identity" in sql:
            return Result((5, json.dumps({
                "summary": "Hormone health for midlife women",
                "audience": "women 40–65",
                "topics": [{"name": "Menopause", "weight": .7}],
                "core_terms": ["HRT"],
                "exclusions": ["pregnancy"],
                "person_types": ["clinician"],
            })))
        raise AssertionError(sql)


def test_latest_identity_overlays_empty_legacy_definition(monkeypatch):
    columns = {
        "description", "core_topics", "adjacent_topics", "excluded_topics", "definition_version",
        "language", "target_focus", "focus_options", "search_queries", "status",
        "channel_type_options", "allowed_channel_types", "sensitive_domain",
        "sensitive_domain_override", "pattern_banned_labels", "pattern_banned_labels_source_hash",
    }
    monkeypatch.setattr(
        niche_definitions, "table_columns",
        lambda _conn, table: {"payload_json"} if table == "niche_identity" else columns,
    )

    definition = niche_definitions.load_niche_definition(Connection(), niche_id=6)

    assert definition["description"] == "Hormone health for midlife women Audience: women 40–65"
    assert definition["core_topics"] == ["Menopause", "HRT"]
    assert definition["excluded_topics"] == ["pregnancy"]
    assert definition["identity_version"] == 5
    prompt = json.loads(niche_definitions.definition_prompt(definition))
    assert prompt["audience"] == "women 40–65"
