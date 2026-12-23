from pathlib import Path

from app.video_shorts.services import niche_auditor, niche_visual_evidence


def _channel(*, recent=True):
    published = "2026-12-04T12:00:00Z" if recent else "2025-01-01T12:00:00Z"
    videos = [
        {"title": f"Video {index}", "published_at": published, "description": "Details", "duration_s": 600}
        for index in range(30)
    ]
    return {
        "channel_id": "UCtest", "name": "Test Creator", "description": "Bio https://creator.example/about",
        "subscribers": 12000, "videos": videos, "shorts": [], "uploads": videos,
    }


def test_auditor_uses_strict_independent_prompt(monkeypatch):
    seen = {}
    monkeypatch.setattr(niche_auditor, "_channel_input", lambda session, channel_id: _channel())

    def fake_judge(model, system, user, max_tokens=500):
        seen.update(model=model, system=system, user=user)
        return {"verdict": "PASS", "failed_check": "none", "reason": "Primary topic fit.",
                "outreach": {"individual_creator": False, "person_type_ok": False,
                             "reason": "Organization; not an outreach target."}}, .02

    monkeypatch.setattr(niche_auditor, "_judge", fake_judge)
    result = niche_auditor._audit_channel("UCtest", {
        "summary": "Test niche", "topics": [], "core_terms": [], "exclusions": ["pregnancy"],
        "audience": "Adults with a focused recurring need.",
        "person_types": ["educator"], "language": "English", "format": {"individual": True},
    })
    assert result["verdict"] == "PASS"
    assert result["evidence"]["format"] == "long_form"
    assert len(seen["user"]["channel"]["last_30_titles"]) == 30
    assert seen["user"]["channel"]["about_links"] == ["https://creator.example/about"]
    assert "independent quality auditor" in seen["system"]
    assert "every supplied exclusion" in seen["system"]
    assert "Shorts-only channels are valid peer members" in seen["system"]
    assert "must never change the membership verdict" in seen["system"]
    assert "only exclusions about the subject/content itself" in seen["system"].lower()
    assert result["outreach"]["eligible"] is False


def test_auditor_rejects_an_unrequested_failed_check(monkeypatch):
    monkeypatch.setattr(niche_auditor, "_channel_input", lambda session, channel_id: _channel())
    monkeypatch.setattr(
        niche_auditor, "_judge",
        lambda *args, **kwargs: (
            {"verdict": "FAIL", "failed_check": "evidence_format", "reason": "No long-form."}, .01
        ),
    )
    try:
        niche_auditor._audit_channel("UCtest", {})
    except niche_auditor.NicheAuditError as exc:
        assert "invalid failed_check" in str(exc)
    else:
        raise AssertionError("Unrequested failed checks must not be accepted")


def test_creator_type_exclusions_are_removed_from_membership_identity():
    membership, outreach = niche_auditor._audit_identity({
        "exclusions": ["Pregnancy-focused content", "Clinics, brands, or supplement companies"],
        "topics": [], "core_terms": [],
    })
    assert membership["exclusions"] == ["Pregnancy-focused content"]
    assert outreach == ["Clinics, brands, or supplement companies"]


def test_inactive_channel_is_judged_for_topic_but_activity_is_separate(monkeypatch):
    monkeypatch.setattr(niche_auditor, "_channel_input", lambda session, channel_id: _channel(recent=False))
    monkeypatch.setattr(
        niche_auditor, "_judge",
        lambda *args, **kwargs: (
            {"verdict": "PASS", "failed_check": "none", "reason": "Topic and audience fit.",
             "outreach": {"individual_creator": True, "person_type_ok": True,
                          "reason": "Creator fit."}}, .01
        ),
    )
    result = niche_auditor._audit_channel("UCtest", {})
    assert result["verdict"] == "PASS"
    assert result["activity_ok"] is False
    assert result["outreach"]["eligible"] is False


def test_human_auditor_uses_visuals_audience_and_same_niche_examples(monkeypatch):
    seen = {}
    monkeypatch.setattr(niche_auditor, "_channel_input", lambda *_args: _channel())
    monkeypatch.setattr(
        niche_visual_evidence, "visual_evidence",
        lambda _channel: {"summary": {"commercial_intensity": "heavy"}, "model": "vision",
                          "cost_usd": .004},
    )

    def fake_judge(model, system, user, max_tokens=500):
        seen.update(system=system, user=user)
        return {"verdict": "FAIL", "failed_check": "primary_focus",
                "reason": "Primarily product marketing.",
                "outreach": {"individual_creator": False, "person_type_ok": False,
                             "reason": "Brand channel."}}, .02

    monkeypatch.setattr(niche_auditor, "_judge", fake_judge)
    result = niche_auditor._audit_channel(
        "UCtest", {"audience": "Adults with the need", "topics": [], "core_terms": [],
                   "exclusions": [], "person_types": [], "language": "English", "format": {}},
        policy_version="human_v2",
        admin_examples=[{"channel_id": "UCpeer", "channel_name": "Peer", "decision": "OUT",
                         "reason": "Product marketing."}],
    )
    assert result["verdict"] == "FAIL"
    assert result["cost_usd"] == .024
    assert seen["user"]["channel"]["visual_evidence"]["commercial_intensity"] == "heavy"
    assert seen["user"]["recent_admin_decisions_for_this_niche"][0]["decision"] == "OUT"
    assert "audience matches" in seen["system"].lower()
    assert "anchor's audience" in seen["system"].lower()
    assert "product or brand marketing channels must fail" in seen["system"].lower()


def test_short_only_evidence_uses_thirty_short_titles():
    channel = _channel()
    channel["videos"] = channel["videos"][:4]
    channel["shorts"] = [
        {"title": f"Short {index}", "published_at": "2026-12-04T12:00:00Z", "description": "Short details"}
        for index in range(30)
    ]
    channel["uploads"] = channel["shorts"]
    evidence = niche_auditor._audit_evidence(channel)
    assert evidence["format"] == "shorts_only"
    assert len(evidence["titles"]) == 30


def test_approval_recommendation_uses_new_judge_verdict_and_stale_audit():
    assert niche_auditor.approval_recommendation("IN", "passed") == "approve"
    assert niche_auditor.approval_recommendation("OUT", "passed") == "reject"
    assert niche_auditor.approval_recommendation("UNSURE", "passed") == "needs_decision"
    assert niche_auditor.approval_recommendation("IN", "unsure") == "needs_decision"
    assert niche_auditor.approval_recommendation(
        "", "passed", audit_is_stale=True,
    ) == "needs_decision"
    assert niche_auditor.approval_recommendation(
        "IN", "passed", prior_admin_reject=True,
    ) == "needs_decision"


def test_reject_recommendation_requires_explicit_approval_override_reason():
    try:
        niche_auditor._approval_override_values("approve", "reject")
    except niche_auditor.NicheAuditError as exc:
        assert "explicit override" in str(exc).lower()
    else:
        raise AssertionError("Reject recommendations must not be approved silently")
    assert niche_auditor._approval_override_values(
        "approve", "reject", override=True, override_reason="Known peer exception.",
    ) == (True, "Known peer exception.")
    assert niche_auditor._approval_override_values("approve", "approve") == (False, None)


def test_auditor_keeps_brand_channel_informational(monkeypatch):
    monkeypatch.setattr(niche_auditor, "_channel_input", lambda *_args: _channel())
    monkeypatch.setattr(
        niche_visual_evidence, "visual_evidence",
        lambda _channel: {"summary": {}, "model": "vision", "cost_usd": 0},
    )
    outputs = iter([
        ({"verdict": "PASS", "failed_check": "none", "reason": "Topic fit.",
          "brand_channel": True, "brand_reason": "Paid app brand, not a person-led creator.",
          "outreach": {"individual_creator": True, "person_type_ok": True, "reason": "Fits."}}, .01),
        ({"verdict": "PASS", "failed_check": "none", "reason": "Topic fit.",
          "brand_channel": False, "brand_reason": "Person-led creator with a side course.",
          "outreach": {"individual_creator": True, "person_type_ok": True, "reason": "Creator."}}, .01),
    ])
    monkeypatch.setattr(niche_auditor, "_judge", lambda *args, **kwargs: next(outputs))
    brand = niche_auditor._audit_channel("UCbrand", {}, policy_version="human_v2")
    creator = niche_auditor._audit_channel("UCcreator", {}, policy_version="human_v2")
    assert brand["verdict"] == "PASS"
    assert brand["failed_check"] == "none"
    assert brand["brand_channel"] is True
    assert brand["outreach"]["eligible"] is True
    assert creator["verdict"] == "PASS"
    assert creator["brand_channel"] is False


def test_approval_queue_marks_old_audit_stale_and_keeps_versions():
    class Result:
        def fetchall(self):
            return [(
                "UCtest", "Test channel", 12000, 3, "mid", .6, 88, "passed", "Old audit",
                True, True, True, False, True, 1, 2, "OUT", "New judge reason", 2,
                True, "Commercial app brand.", False, "", "",
            )]

    class Connection:
        def __init__(self):
            self.sql = ""

        def execute(self, sql, params):
            self.sql = sql
            assert params == [7]
            return Result()

    connection = Connection()
    queue = niche_auditor.load_approval_queue(connection, 7)
    assert queue[0]["recommendation"] == "reject"
    assert queue[0]["audit_is_stale"] is True
    assert queue[0]["audit_identity_version"] == 1
    assert queue[0]["judge_identity_version"] == 2
    assert queue[0]["shorts_90d"] == 3
    assert queue[0]["brand_channel"] is True
    assert queue[0]["prior_admin_reject"] is False
    assert "audit_run.identity_version" in connection.sql
    assert "prior_reject.label='OUT'" in connection.sql
    assert "COALESCE(judge_run.run_type,'')<>'test'" in connection.sql


def test_scheduled_audit_scopes_to_new_acceptances_or_changed_identity():
    class Result:
        def fetchall(self):
            return [("UCnew", None)]

    class Connection:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params):
            self.calls.append((sql, params))
            return Result()

    connection = Connection()
    rows = niche_auditor._member_audit_rows(connection, 6, 4, 9)
    sql, params = connection.calls[0]
    assert rows == [("UCnew", None)]
    assert "JOIN niche_channel_judgments" in sql
    assert "growth.revision=?" in sql
    assert "prior.identity_version" in sql
    assert params == [6, 9, 4]


def test_manual_audit_still_checks_all_pending_channels():
    class Result:
        def fetchall(self):
            return [("UCpending", None)]

    class Connection:
        def __init__(self):
            self.sql = ""

        def execute(self, sql, params):
            self.sql = sql
            assert params == [6]
            return Result()

    connection = Connection()
    rows = niche_auditor._member_audit_rows(connection, 6, 4, None)
    assert rows == [("UCpending", None)]
    assert "niche_growth_runs" not in connection.sql


def test_auditor_migration_and_build_hook_exist():
    migration = Path("scripts/add_niche_auditor_20261205.sql").read_text()
    build = Path("app/video_shorts/services/brand_owned_niches.py").read_text()
    assert "CREATE TABLE IF NOT EXISTS niche_audit_runs" in migration
    assert "CREATE TABLE IF NOT EXISTS niche_channel_audits" in migration
    assert "quality_alert" in migration
    assert "run_pending_audit" in build
    assert 'stage="audit"' in build


def test_approval_and_outreach_scope_migration_is_generic():
    migration = Path("scripts/add_niche_growth_approval_20261206.sql").read_text()
    source = Path("app/video_shorts/services/niche_auditor.py").read_text().lower()
    assert "auto_publish" in migration
    assert "approval_status" in migration
    assert "outreach_eligible" in migration
    assert "organizations, clinics, brands, teams, journalists, podcasts" in source
    assert "menopause" not in source


def test_human_review_migration_and_prompts_are_generic():
    migration = Path("scripts/add_niche_human_review_20261208.sql").read_text()
    judge_source = Path("app/video_shorts/services/niche_judges.py").read_text().lower()
    audit_source = Path("app/video_shorts/services/niche_auditor.py").read_text().lower()
    assert "review_policy_version" in migration
    assert "niche_channel_visual_evidence" in migration
    assert "visual_evidence_json" in migration
    assert "commercial_marketing" in judge_source
    assert "product or brand marketing" in audit_source
    assert "women's hormones" not in judge_source + audit_source
    assert "menopause" not in judge_source + audit_source


def test_approved_channels_are_protected_from_automatic_audit_removal():
    source = Path("app/video_shorts/services/niche_auditor.py").read_text()
    assert "Review: new auditor disagrees" in source
    assert 'str(approval[0]) == "approved"' in source
    assert "already_approved" in source
    migration = Path("scripts/add_niche_anchor_audience_20261208.sql").read_text()
    assert "activity_ok" in migration
