import json
from types import SimpleNamespace

from app.video_shorts.services.discovery_canonical_categories import (
    CANONICAL_DISCOVERY_CATEGORIES,
    classify_discovery_channel_categories,
)


class _Completions:
    def __init__(self):
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        content = json.dumps({
            "assignments": [
                {"id": "12", "category": "dental", "reason": "Orthodontic education."},
                {"id": "13", "category": "not_a_category", "reason": "Bad output."},
            ]
        })
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def test_content_classifier_uses_fixed_taxonomy_and_does_not_send_keyword():
    completions = _Completions()
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    result = classify_discovery_channel_categories(
        client,
        model="test-model",
        channels=[
            {
                "id": 12,
                "channel_title": "Dr Teeth",
                "channel_description": "Orthodontics for patients",
                "recent_video_titles": ["Do braces require extractions?"],
                "matched_keyword": "this must never be sent",
            },
            {"id": 13, "channel_title": "Other", "recent_video_titles": []},
        ],
    )
    assert result == {"12": {"category": "dental", "reason": "Orthodontic education."}}
    prompt = completions.kwargs["messages"][1]["content"]
    assert "this must never be sent" not in prompt
    assert all(category in prompt for category in CANONICAL_DISCOVERY_CATEGORIES)
