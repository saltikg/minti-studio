import json

from app.video_shorts.services import niche_policy


def test_policy_classifier_is_driven_by_supplied_niche_metadata():
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            message = type("Message", (), {"content": json.dumps({
                "sensitive_domain": "finance",
                "broad_labels": ["Personal finance", "Money advice"],
            })})()
            choice = type("Choice", (), {"message": message})()
            return type("Response", (), {"choices": [choice]})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = niche_policy.classify_niche_policy({
        "name": "Independent Money Education",
        "description": "Creators discuss personal money decisions.",
        "category": "education",
    }, client=client)

    assert result["sensitive_domain"] == "finance"
    assert "Independent Money Education" in result["banned_theme_labels"]
    assert "Money advice" in result["banned_theme_labels"]
    request = json.loads(calls[0]["messages"][1]["content"])
    assert request["name"] == "Independent Money Education"


def test_theme_breadth_uses_per_niche_labels_not_global_terms():
    banned = ["Outdoor Photography", "Nature photography"]

    assert niche_policy.theme_is_broad("Nature photography", banned)
    assert not niche_policy.theme_is_broad("Golden-hour portraits", banned)
    assert not niche_policy.theme_is_broad("health", banned)
