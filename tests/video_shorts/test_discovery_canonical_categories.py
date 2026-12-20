import json
from types import SimpleNamespace

from app.video_shorts.services.discovery_canonical_categories import (
    classify_discovery_channel_categories,
    normalize_active_categories,
)


class _Completions:
    def __init__(self):
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        content = json.dumps({
            "assignments": [
                {
                    "id": "12", "category": "dental", "reason": "Orthodontic education.",
                    "commercial_or_org": False, "commercial_reason": "",
                },
                {
                    "id": "13", "category": "Pain management", "reason": "Product-led pain channel.",
                    "commercial_or_org": True, "commercial_reason": "Primarily promotes its own massage devices.",
                },
            ]
        })
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def test_content_classifier_uses_active_taxonomy_maps_aliases_and_does_not_send_keyword():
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
        categories=["dental", "Pain management", "mental_health"],
    )
    assert result == {
        "12": {
            "category": "Dental & oral health",
            "reason": "Orthodontic education.",
            "commercial_or_org": False,
            "commercial_reason": "",
        },
        "13": {
            "category": "Pain management",
            "reason": "Product-led pain channel.",
            "commercial_or_org": True,
            "commercial_reason": "Primarily promotes its own massage devices.",
        },
    }
    prompt = completions.kwargs["messages"][1]["content"]
    assert "this must never be sent" not in prompt
    assert "Dental & oral health" in prompt
    assert "Psychiatry & mental health" in prompt
    assert "commercial_or_org" in prompt
    assert "commercial_basis" in prompt
    assert "A named individual is false" in prompt
    assert "book, course" in prompt


def test_individual_educator_basis_cannot_be_marked_commercial():
    completions = _Completions()
    completions.create = lambda **kwargs: SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=json.dumps({"assignments": [{
            "id": "21",
            "category": "Dermatology & skin",
            "reason": "A physician teaches skin care.",
            "commercial_or_org": True,
            "commercial_basis": "individual_educator",
            "commercial_reason": "The physician owns a private practice.",
        }]})),
    )])
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))

    result = classify_discovery_channel_categories(
        client,
        model="test-model",
        channels=[{"id": 21, "channel_title": "Dr Skin", "channel_description": "Educational videos"}],
        categories=["Dermatology & skin"],
    )

    assert result["21"]["commercial_or_org"] is False


def test_duplicate_taxonomy_labels_normalize_to_main_names():
    assert normalize_active_categories([
        "mental_health", "Psychiatry & mental health", "gastro", "dental",
    ]) == [
        "Psychiatry & mental health", "Gastroenterology & gut health", "Dental & oral health",
    ]
