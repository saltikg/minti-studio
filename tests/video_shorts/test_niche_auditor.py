from pathlib import Path

from app.video_shorts.services import niche_auditor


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


def test_inactive_channel_fails_without_llm(monkeypatch):
    monkeypatch.setattr(niche_auditor, "_channel_input", lambda session, channel_id: _channel(recent=False))
    monkeypatch.setattr(
        niche_auditor, "_judge",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("LLM must not run")),
    )
    result = niche_auditor._audit_channel("UCtest", {})
    assert result["verdict"] == "FAIL"
    assert result["failed_check"] == "activity"
    assert result["cost_usd"] == 0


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
