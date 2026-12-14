from app.video_shorts.services import niche_outreach_phase_a as phase_a


def test_verify_public_email_accepts_provider_verified_role_address(monkeypatch):
    monkeypatch.setattr(phase_a, "_mx_exists", lambda _domain: True)
    result = phase_a.verify_public_email("info@example.org", "deliverable", "role")
    assert result == {
        "accepted": True,
        "status": "deliverable",
        "mx_valid": True,
        "role": "role",
        "generic": True,
    }


def test_verify_public_email_rejects_invalid_and_missing_mx(monkeypatch):
    monkeypatch.setattr(phase_a, "_mx_exists", lambda _domain: False)
    assert phase_a.verify_public_email("not-an-email")["status"] == "invalid_syntax"
    result = phase_a.verify_public_email("person@example.org")
    assert result["accepted"] is False
    assert result["status"] == "mx_missing"


def test_public_evidence_requires_public_non_login_url():
    assert phase_a._public_evidence_url("https://creator.example/about", "website", "") == "https://creator.example/about"
    assert phase_a._public_evidence_url("https://creator.example/login", "website", "") == ""
    assert phase_a._public_evidence_url("", "youtube_description", "https://youtube.com/channel/UC1") == "https://youtube.com/channel/UC1"
    assert phase_a._public_evidence_url("", "video_desc", "", "video-1") == "https://www.youtube.com/watch?v=video-1"


def test_trakk_provider_page_is_not_public_evidence_but_creator_page_is():
    assert phase_a._is_public_evidence_page("https://trakk.io/results/creator") is False
    assert phase_a._is_public_evidence_page("https://console.apify.com/actors/trakk") is False
    assert phase_a._is_public_evidence_page("https://creator.example/contact") is True


def test_out_of_scope_size_starts_at_100k():
    assert phase_a._is_out_of_scope_size(100_000) is False
    assert phase_a._is_out_of_scope_size(200_000) is False
    assert phase_a._is_out_of_scope_size(200_001) is True
    assert phase_a._is_out_of_scope_size("250000") is True
    assert phase_a._is_out_of_scope_size(None) is False


def test_ready_rule_requires_verified_enrichment_status():
    assert phase_a._is_ready([], "verified", "mx_valid", True) is True
    assert phase_a._is_ready([], "missing_public_evidence", "mx_valid", True) is False
    assert phase_a._is_ready(["already_emailed"], "verified", "mx_valid", True) is False


def test_quality_score_rewards_fit_activity_and_longform():
    assert phase_a._quality_score(icp_fit=True, longform_60d=3, last_upload_at="2026-12-01", generic_email=False) == 100
    assert phase_a._quality_score(icp_fit=False, longform_60d=0, last_upload_at=None, generic_email=True) == 30


def test_discovery_quality_only_seeds_before_current_gate_runs():
    assert phase_a._should_seed_discovery_quality(True, None) is True
    assert phase_a._should_seed_discovery_quality(False, None) is True
    assert phase_a._should_seed_discovery_quality(None, None) is False
    assert phase_a._should_seed_discovery_quality(True, "2026-12-03T10:00:00Z") is False


def test_discovery_sync_preserves_verified_cohort_email_evidence():
    assert phase_a._should_sync_discovery_email("verified") is False
    assert phase_a._should_sync_discovery_email("no_email_found") is True
    assert phase_a._should_sync_discovery_email(None) is True


def test_enrichment_timeout_is_retryable_not_no_email():
    status, detail = phase_a._failed_enrichment_result(
        email="", evidence_url="", verification_status="", error_detail="actor timeout"
    )
    assert (status, detail) == ("enrichment_error", "actor timeout")


def test_clean_enrichment_miss_is_no_email_found():
    status, detail = phase_a._failed_enrichment_result(
        email="", evidence_url="", verification_status="", error_detail=""
    )
    assert (status, detail) == ("no_email_found", "no_email_found")


def test_enrichment_selection_avoids_postgres_question_mark_operator(monkeypatch):
    class EmptyResult:
        @staticmethod
        def fetchall():
            return []

    class FakeConnection:
        backend_name = "postgres"

        def execute(self, sql, params=None):
            assert "?|" not in sql
            assert "'no_email_found'" in sql
            assert "COALESCE(al.creator_email, '') = ''" not in sql
            assert sql.count("?") == len(params or [])
            return EmptyResult()

        @staticmethod
        def commit():
            return None

    monkeypatch.setattr(phase_a, "require_cohort_schema", lambda _conn: None)
    result = phase_a.enrich_missing_public_emails(FakeConnection())
    assert result == {"selected": 0, "cost_estimate_mills": 0}


def test_ever_emailed_checks_intro_followup_and_scheduled_delivery_evidence():
    class OneResult:
        @staticmethod
        def fetchone():
            return [1]

    class FakeConnection:
        def execute(self, sql, params):
            assert params == ["lead-1"]
            assert "first_email_provider_message_id" in sql
            assert "followup_provider_message_id" in sql
            assert "ose.sent_at IS NOT NULL" in sql
            assert "ose.provider_message_id" in sql
            return OneResult()

    assert phase_a._lead_ever_emailed(FakeConnection(), "lead-1") is True
