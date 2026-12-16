from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from app.video_shorts.services import niche_judges


def _identity():
    return {
        "summary": "Credentialed experts discussing a focused subject.",
        "audience": "Adults navigating the focused life-stage need.",
        "topics": [{"name": "subject", "weight": 1.0}],
        "core_terms": ["subject"], "exclusions": ["unrelated"],
        "person_types": ["expert"], "language": "en",
        "format": {"individual": True, "on_camera": True, "long_form": True},
        "subscriber_range": {"min": 1000, "max": 100000},
    }


def _channel():
    channel = {
        "channel_id": "UC123", "name": "Example", "description": "Focused expert",
        "subscribers": 5000,
        "videos": [{
            "title": "A focused title", "description": "Useful detail",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }] * 30,
    }
    channel["uploads"] = channel["videos"]
    channel["shorts"] = []
    return channel


def test_duplicate_judgment_write_is_idempotent(monkeypatch):
    state = {"inserted": False, "insert_sql": ""}

    class Result:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

    class Connection:
        backend_name = "postgres"

        def execute(self, sql, _params):
            if "INSERT INTO niche_channel_judgments" in sql:
                state["insert_sql"] = sql
                if state["inserted"]:
                    return Result(None)
                state["inserted"] = True
                return Result((42,))
            if "SELECT id FROM niche_channel_judgments" in sql:
                return Result((42,))
            raise AssertionError(sql)

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(niche_judges, "get_db", Connection)
    result = {"final_verdict": "IN", "niche_member": True}
    first = niche_judges._save_judgment(6, "run-1", 3, None, _channel(), result, True, True)
    second = niche_judges._save_judgment(6, "run-1", 3, None, _channel(), result, True, True)
    assert first == (42, True)
    assert second == (42, False)
    assert "ON CONFLICT(run_id,youtube_channel_id) DO NOTHING" in state["insert_sql"]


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


def test_topic_share_classifier_returns_stored_title_evidence(monkeypatch):
    monkeypatch.setattr(
        niche_judges, "_judge",
        lambda *args, **kwargs: ({"results": [{"index": index, "on_topic": index % 2 == 0,
                                                "reason": "classified"} for index in range(15)]}, .01),
    )
    result = niche_judges._classify_topic_share(_channel()["videos"], _identity())
    assert len(result["results"]) == 15
    assert result["share"] == 8 / 15
    assert result["results"][0]["title"] == "A focused title"


def test_no_titles_returns_null_share_without_classifier_call(monkeypatch):
    monkeypatch.setattr(niche_judges, "_judge", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError()))
    result = niche_judges._classify_topic_share([], _identity())
    assert result == {"results": [], "share": None, "model": None, "cost_usd": 0.0}


def test_fewer_than_five_long_form_titles_uses_shorts_and_upload_activity():
    now = datetime.now(timezone.utc).isoformat()
    channel = _channel()
    channel["videos"] = channel["videos"][:4]
    channel["shorts"] = [{"title": f"Short {index}", "published_at": now, "description": ""}
                         for index in range(20)]
    channel["uploads"] = channel["videos"] + channel["shorts"]
    plan = niche_judges._evidence_plan(channel)
    assert plan["format"] == "shorts_only"
    assert len(plan["videos"]) == 15
    assert plan["active_ok"] is True
    assert plan["has_long_form_last_60"] is True


def test_null_share_skips_share_rule(monkeypatch):
    outputs = iter([
        ({"score": 90, "verdict": "IN", "reason": "Fit."}, .01),
        ({"topic_match": 45, "person_format_match": 25, "exclusion_hit": 0,
          "language": 20, "reason": "Fit."}, .02),
    ])
    monkeypatch.setattr(niche_judges, "_judge", lambda *args, **kwargs: next(outputs))
    result = niche_judges._run_judges(_channel(), _identity(), on_topic_share=None)
    assert result["final_verdict"] == "IN"
    assert "Forced OUT" not in result["decision_reason"]


def test_evaluation_separates_niche_membership_from_outreach(monkeypatch):
    channel = _channel()
    channel["videos"] = []
    channel["shorts"] = [{"title": "A focused short", "published_at": datetime.now(timezone.utc).isoformat(),
                          "description": ""}] * 15
    channel["uploads"] = channel["shorts"]
    monkeypatch.setattr(niche_judges, "_channel_input", lambda *_args: channel)
    monkeypatch.setattr(
        niche_judges, "_classify_topic_share",
        lambda *_args: {"results": [], "share": .8, "model": "topic", "cost_usd": .01},
    )
    monkeypatch.setattr(
        niche_judges, "_run_judges",
        lambda *_args, **_kwargs: {"final_verdict": "IN", "cost_usd": .02},
    )
    _channel_row, result, _size_ok, active_ok = niche_judges._evaluate_channel("UC123", _identity(), {})
    assert active_ok is True
    assert result["niche_member"] is True
    assert result["evidence_format"] == "shorts_only"
    assert result["outreach_eligible"] is False
    assert result["latency_seconds"] >= 0


def test_inactive_channel_skips_topic_share(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    channel = _channel()
    channel["videos"] = []
    channel["shorts"] = [{"title": "Old short", "published_at": old, "description": ""}] * 15
    channel["uploads"] = channel["shorts"]
    monkeypatch.setattr(niche_judges, "_channel_input", lambda *_args: channel)
    monkeypatch.setattr(
        niche_judges, "_classify_topic_share",
        lambda *_args: (_ for _ in ()).throw(AssertionError("classifier must not run")),
    )
    monkeypatch.setattr(
        niche_judges, "_run_judges",
        lambda *_args, **kwargs: {"final_verdict": "IN", "cost_usd": 0,
                                  "on_topic_share": kwargs["on_topic_share"]},
    )
    _channel_row, result, _size_ok, active_ok = niche_judges._evaluate_channel("UC123", _identity(), {})
    assert active_ok is False
    assert result["on_topic_share"] is None
    assert result["outreach_eligible"] is False


def test_openai_429_is_retried(monkeypatch):
    class RateLimited(Exception):
        status_code = 429

    calls = {"count": 0}

    def create(**_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RateLimited()
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"score": 90}'))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(niche_judges, "_openai_client", client)
    monkeypatch.setattr(niche_judges.time, "sleep", lambda _seconds: None)
    result, _cost = niche_judges._judge("gpt-4.1-mini", "system", {})
    assert result["score"] == 90
    assert calls["count"] == 2


def test_judge_prompt_serializes_datetime_evidence_as_iso(monkeypatch):
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"score": 90}'))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(niche_judges, "_openai_client", client)

    result, _cost = niche_judges._judge(
        "gpt-4.1-mini", "system",
        {"published_at": datetime(2026, 12, 15, 23, 19, tzinfo=timezone.utc)},
    )

    assert result["score"] == 90
    assert "2026-12-15T23:19:00+00:00" in captured["messages"][1]["content"]


def test_judge_persistence_json_serializes_datetime_evidence_as_iso():
    encoded = niche_judges._json_dumps({
        "title_topic_results": [{
            "published_at": datetime(2026, 12, 15, 23, 19, tzinfo=timezone.utc),
        }],
    })

    assert "2026-12-15T23:19:00+00:00" in encoded


def test_low_topic_share_forces_out_even_when_judges_agree_in(monkeypatch):
    outputs = iter([
        ({"score": 95, "verdict": "IN", "reason": "Fit."}, .01),
        ({"topic_match": 50, "person_format_match": 30, "exclusion_hit": 0,
          "language": 20, "reason": "Fit."}, .02),
    ])
    monkeypatch.setattr(niche_judges, "_judge", lambda *args, **kwargs: next(outputs))
    result = niche_judges._run_judges(_channel(), _identity(), on_topic_share=.20)
    assert result["final_verdict"] == "OUT"
    assert result["judge_c_verdict"] is None
    assert "below 25%" in result["decision_reason"]


def test_review_band_uses_c_even_when_a_and_b_agree(monkeypatch):
    outputs = iter([
        ({"score": 90, "verdict": "IN", "reason": "Fit."}, .01),
        ({"topic_match": 45, "person_format_match": 25, "exclusion_hit": 0,
          "language": 20, "reason": "Fit."}, .02),
        ({"score": 40, "verdict": "OUT", "reason": "Not primary."}, .03),
    ])
    monkeypatch.setattr(niche_judges, "_judge", lambda *args, **kwargs: next(outputs))
    result = niche_judges._run_judges(_channel(), _identity(), on_topic_share=.30)
    assert result["judge_c_verdict"] == "OUT"
    assert result["final_verdict"] == "OUT"


def test_agreed_low_confidence_in_uses_c(monkeypatch):
    outputs = iter([
        ({"score": 72, "verdict": "IN", "reason": "Borderline."}, .01),
        ({"topic_match": 35, "person_format_match": 15, "exclusion_hit": 0,
          "language": 20, "reason": "Borderline."}, .02),
        ({"score": 50, "verdict": "UNSURE", "reason": "Mixed."}, .03),
    ])
    monkeypatch.setattr(niche_judges, "_judge", lambda *args, **kwargs: next(outputs))
    result = niche_judges._run_judges(_channel(), _identity(), on_topic_share=.60)
    assert result["judge_c_verdict"] == "UNSURE"


def test_human_policy_uses_visual_audience_and_does_not_force_low_share_out(monkeypatch):
    calls = []
    outputs = iter([
        ({"score": 88, "verdict": "IN", "reason": "Audience and recurring focus match."}, .01),
        ({"topic_match": 30, "audience_match": 28, "person_format_match": 8,
          "exclusion_hit": 0, "commercial_marketing": 0, "language": 20,
          "verdict": "IN", "reason": "Strong audience fit."}, .02),
        ({"score": 86, "verdict": "IN", "reason": "Visual and content evidence establish centrality."}, .03),
    ])

    def judge(*args, **kwargs):
        calls.append((args, kwargs))
        return next(outputs)

    monkeypatch.setattr(niche_judges, "_judge", judge)
    visual = {"summary": {"presenter_type": "individual", "apparent_target_audience": "matching adults"}}
    examples = [{"channel_id": "UCother", "channel_name": "Reviewed", "decision": "IN",
                 "reason": "Audience match."}]
    result = niche_judges._run_judges(
        _channel(), _identity(), on_topic_share=.10, visual=visual, admin_examples=examples,
        settings={"review_policy_version": "human_v2"},
    )
    assert result["final_verdict"] == "IN"
    assert result["judge_c_verdict"] == "IN"
    assert calls[0][0][2]["channel"]["visual_evidence"]["presenter_type"] == "individual"
    assert calls[0][0][2]["recent_admin_decisions_for_this_niche"][0]["decision"] == "IN"
    assert "low share cannot force" in calls[0][0][1].lower()


def test_human_judge_keeps_brand_channel_informational(monkeypatch):
    outputs = iter([
        ({"score": 90, "verdict": "IN", "reason": "Topic fit."}, .01),
        ({"topic_match": 38, "audience_match": 28, "person_format_match": 8,
          "exclusion_hit": 0, "commercial_marketing": -5, "language": 20,
          "brand_channel": True, "brand_reason": "Commercial app brand, not a creator.",
          "reason": "Commercial app."}, .02),
    ])
    monkeypatch.setattr(niche_judges, "_judge", lambda *args, **kwargs: next(outputs))
    brand = niche_judges._run_judges(
        _channel(), _identity(), settings={"review_policy_version": "human_v2"},
    )
    assert brand["final_verdict"] == "IN"
    assert brand["brand_channel"] is True
    assert "agreed" in brand["decision_reason"].lower()

    outputs = iter([
        ({"score": 90, "verdict": "IN", "reason": "Person-led fit."}, .01),
        ({"topic_match": 38, "audience_match": 28, "person_format_match": 8,
          "exclusion_hit": 0, "commercial_marketing": -5, "language": 20,
          "brand_channel": False, "brand_reason": "Person-led creator with a side program.",
          "reason": "Person-led."}, .02),
    ])
    creator = niche_judges._run_judges(
        _channel(), _identity(), settings={"review_policy_version": "human_v2"},
    )
    assert creator["final_verdict"] == "IN"
    assert creator["brand_channel"] is False


def test_text_policy_does_not_receive_admin_calibration_examples(monkeypatch):
    seen = []

    def judge(_model, _system, user, max_tokens=500):
        seen.append(user)
        if len(seen) == 1:
            return {"score": 90, "verdict": "IN", "reason": "Fit."}, 0
        return {"topic_match": 50, "person_format_match": 30, "exclusion_hit": 0,
                "language": 20, "reason": "Fit."}, 0

    monkeypatch.setattr(niche_judges, "_judge", judge)
    niche_judges._run_judges(
        _channel(), _identity(), admin_examples=[{"channel_id": "UCx", "decision": "OUT"}],
    )
    assert seen[0]["recent_admin_decisions_for_this_niche"] == []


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
    assert "unless the identity explicitly lists them" in source
    assert "classify by meaning, not literal keyword matching" in source
    assert "shorts-only creators may belong as niche peers" in source
    assert "max_workers=judge_concurrency" in source
    assert "anchor's audience" in source


def test_migration_contains_run_and_channel_judgment_storage():
    migration = Path("scripts/add_niche_judges_20261204.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS niche_judge_runs" in migration
    assert "CREATE TABLE IF NOT EXISTS niche_channel_judgments" in migration
    assert "judge_b_topic_score" in migration
    assert "size_ok BOOLEAN" in migration
    iteration = Path("scripts/add_niche_judges_iteration2_20261204.sql").read_text()
    assert "on_topic_share" in iteration
    assert "title_topic_results_json" in iteration
    assert "judge_topic_out_threshold" in iteration
    fixes = Path("scripts/add_niche_judges_stage3_fixes_20261205.sql").read_text()
    assert "niche_member BOOLEAN" in fixes
    assert "outreach_eligible BOOLEAN" in fixes
    assert "latency_seconds" in fixes
