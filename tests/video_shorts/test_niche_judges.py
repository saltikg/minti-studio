from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.video_shorts.services import niche_judges


def _identity():
    return {
        "summary": "Credentialed experts discussing a focused subject.",
        "topics": [{"name": "subject", "weight": 1.0}],
        "core_terms": ["subject"], "exclusions": ["unrelated"],
        "person_types": ["expert"], "language": "en",
        "format": {"individual": True, "on_camera": True, "long_form": True},
        "subscriber_range": {"min": 1000, "max": 100000},
    }


def _channel():
    return {
        "channel_id": "UC123", "name": "Example", "description": "Focused expert",
        "subscribers": 5000,
        "videos": [{
            "title": "A focused title", "description": "Useful detail",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }] * 30,
    }


def test_agreeing_judges_skip_tiebreaker_and_compute_rubric(monkeypatch):
    calls = []

    def judge(model, system, user, max_tokens=500):
        calls.append((model, system, user))
        if len(calls) == 1:
            return {"score": 91, "verdict": "IN", "reason": "Strong recurring fit."}, .01
        return {
            "topic_match": 45, "person_format_match": 25,
            "exclusion_hit": 0, "language": 20, "verdict": "IN",
            "reason": "Rubric fit.",
        }, .02

    monkeypatch.setattr(niche_judges, "_judge", judge)
    result = niche_judges._run_judges(_channel(), _identity())

    assert len(calls) == 2
    assert calls[0][0] == niche_judges.MODEL_A
    assert calls[1][0] == niche_judges.MODEL_B
    assert result["judge_b_score"] == 90
    assert result["final_verdict"] == "IN"
    assert result["judge_c_verdict"] is None
    assert result["cost_usd"] == .03


def test_disagreement_uses_richer_tiebreaker(monkeypatch):
    outputs = iter([
        ({"score": 80, "verdict": "IN", "reason": "Holistic fit."}, .01),
        ({"topic_match": 20, "person_format_match": 15, "exclusion_hit": 0,
          "language": 20, "verdict": "OUT", "reason": "Weak rubric fit."}, .02),
        ({"score": 50, "verdict": "UNSURE", "reason": "Mixed evidence."}, .03),
    ])
    monkeypatch.setattr(niche_judges, "_judge", lambda *args, **kwargs: next(outputs))

    result = niche_judges._run_judges(_channel(), _identity())

    assert result["judge_b_score"] == 55
    assert result["judge_c_verdict"] == "UNSURE"
    assert result["final_verdict"] == "UNSURE"
    assert result["cost_usd"] == .06


def test_size_and_activity_are_deterministic_and_separate():
    size_ok, active_ok = niche_judges._deterministic_checks(_channel(), _identity())
    assert size_ok is True
    assert active_ok is True

    channel = _channel()
    channel["subscribers"] = 200000
    channel["videos"][0]["published_at"] = (
        datetime.now(timezone.utc) - timedelta(days=90)
    ).isoformat()
    channel["videos"] = channel["videos"][:1]
    size_ok, active_ok = niche_judges._deterministic_checks(channel, _identity())
    assert size_ok is False
    assert active_ok is False


def test_judge_implementation_and_prompts_are_niche_generic():
    source = Path("app/video_shorts/services/niche_judges.py").read_text().lower()
    assert "menopause" not in source
    assert "women's hormones" not in source
    assert "subscriber size or activity" in source


def test_migration_contains_run_and_channel_judgment_storage():
    migration = Path("scripts/add_niche_judges_20261204.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS niche_judge_runs" in migration
    assert "CREATE TABLE IF NOT EXISTS niche_channel_judgments" in migration
    assert "judge_b_topic_score" in migration
    assert "size_ok BOOLEAN" in migration
