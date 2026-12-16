from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from app.video_shorts.services import niche_candidate_discovery as discovery
from app.video_shorts.services import niche_judges
from app.video_shorts.services.customer_niche import _ranked_pool


def _identity():
    return {
        "summary": "A generic focused niche.",
        "topics": [{"name": "focused subject", "weight": 1.0}],
        "core_terms": ["focused subject", "core phrase"],
        "exclusions": ["excluded subject"],
        "language": "en",
        "subscriber_range": {"min": 2000, "max": 50000},
    }


def _channel(*, subscribers=5000, days_old=2, name="Individual Creator", languages=None):
    published = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    upload = {"title": "Focused title", "description": "", "published_at": published}
    return {
        "channel_id": "UC123", "name": name, "description": "", "subscribers": subscribers,
        "videos": [upload] * 15, "shorts": [], "uploads": [upload],
        "observed_languages": languages or ["en"],
    }


def test_growth_subscriber_range_overrides_identity_range():
    channel = _channel(subscribers=75000)
    size_ok, _active = niche_judges._deterministic_checks(
        channel, _identity(), {"subscriber_min": 1000, "subscriber_max": 100000},
    )
    assert size_ok is True


def test_empty_growth_range_falls_back_to_identity_range():
    channel = _channel(subscribers=75000)
    size_ok, _active = niche_judges._deterministic_checks(
        channel, _identity(), {"subscriber_min": None, "subscriber_max": None},
    )
    assert size_ok is False


def test_prefilter_is_cheap_and_deterministic():
    settings = {"subscriber_min": 1000, "subscriber_max": 100000, "language": "en"}
    assert discovery._prefilter_reason(_channel(), settings, _identity()) == ""
    assert discovery._prefilter_reason(_channel(subscribers=2_000_000), settings, _identity()) == ""
    assert discovery._prefilter_reason(_channel(subscribers=999), settings, _identity()) == "below_min_subscribers"
    assert discovery._prefilter_reason(_channel(days_old=61), settings, _identity()) == "inactive_60_days"
    assert discovery._prefilter_reason(_channel(languages=["tr"]), settings, _identity()) == "language_mismatch"
    assert discovery._prefilter_reason(_channel(name="Example Medical Center"), settings, _identity()) == ""
    assert discovery._outreach_brand_or_clinic(_channel(name="Example Medical Center")) is True
    assert discovery._outreach_brand_or_clinic(_channel(name="Example Hormone Society")) is True
    assert discovery._outreach_brand_or_clinic(_channel(name="Example Health")) is True


def test_generated_query_must_contain_a_core_term():
    core_terms = _identity()["core_terms"]
    assert discovery._query_has_core_term("why focused subject changes", core_terms) is True
    assert discovery._query_has_core_term("a loosely related viewer problem", core_terms) is False


def test_build_budget_never_allows_an_over_budget_call():
    budget = discovery.BuildBudget(youtube_limit=3000, llm_limit=5)
    budget.reserve_youtube(2900)
    with pytest.raises(discovery.BuildBudgetExhausted):
        budget.reserve_youtube(101)
    budget.add_llm(4.95)
    assert budget.can_judge(1) is False
    with pytest.raises(discovery.BuildBudgetExhausted):
        budget.add_llm(.06)


def test_growth_run_report_serializes_datetimes_as_iso_strings(monkeypatch):
    class Result:
        pass

    class Connection:
        backend_name = "postgres"

        def __init__(self):
            self.calls = []

        def execute(self, sql, params):
            self.calls.append((sql, params))
            return Result()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    connection = Connection()
    monkeypatch.setattr(discovery, "get_db", lambda: connection)
    budget = discovery.BuildBudget(youtube_limit=100, llm_limit=1)
    report = {
        "accepted": [], "unsure": [],
        "observed_at": datetime(2026, 12, 15, 23, 19, tzinfo=timezone.utc),
        "snapshot_date": date(2026, 12, 15),
    }

    discovery._finish_runs("growth-1", "judge-1", report, budget, 1.0, "done")

    persisted = connection.calls[0][1][0]
    assert '"observed_at": "2026-12-15T23:19:00+00:00"' in persisted
    assert '"snapshot_date": "2026-12-15"' in persisted


def test_unavailable_featured_sections_do_not_fail_discovery():
    class Client:
        def get(self, *_args, **_kwargs):
            raise requests.HTTPError("unavailable")

    candidates = {}
    discovery._featured_channels(Client(), ["UCbad"], candidates, {})
    assert candidates == {}


def test_failed_build_candidates_can_be_reused_after_search_quota_exhaustion():
    class Result:
        def fetchall(self):
            return [("UCone", '["keywords"]'), ("UCtwo", ["snowball", "guests"])]

    class Connection:
        def execute(self, sql, params):
            assert "niche_growth_candidates" in sql
            assert params == [6]
            return Result()

    candidates = discovery._reusable_candidates(Connection(), 6)
    assert candidates["UCone"]["sources"] == ["keywords"]
    assert candidates["UCtwo"]["sources"] == ["snowball", "guests"]


def test_target_member_context_includes_channels_awaiting_approval():
    class Result:
        def __init__(self, *, row=None, rows=None):
            self.row = row
            self.rows = rows or []

        def fetchone(self):
            return self.row

        def fetchall(self):
            return self.rows

    class Connection:
        def __init__(self):
            self.sql = []

        def execute(self, sql, _params):
            self.sql.append(sql)
            if "MAX(snapshot_date)" in sql:
                return Result(row=("2026-12-06",))
            return Result(rows=[("UCapproved",), ("UCawaiting",)])

    connection = Connection()
    _snapshot, member_ids, member_count = discovery._member_context(connection, 6)
    member_sql = connection.sql[1]
    assert member_ids == ["UCapproved", "UCawaiting"]
    assert member_count == 2
    assert "approval_status='pending'" in member_sql
    assert "audit_status IN ('passed','unsure')" in member_sql


def test_completed_revision_is_reused_without_spending_again(monkeypatch):
    class Result:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

    class Connection:
        def execute(self, sql, _params=None):
            if "FROM niches" in sql:
                return Result((100, 1000, None, "en", 3000, 5.0, .25, .4, 75, 20))
            if "COUNT(DISTINCT youtube_channel_id)" in sql:
                return Result(("2026-12-04", [], 6))
            if "status='completed'" in sql:
                return Result(({"stop_reason": "sources_exhausted", "accepted": []},))
            if "SUM(youtube_units)" in sql:
                return Result((0, 0.0))
            return Result(None)

        def close(self):
            pass

    monkeypatch.setattr(discovery, "get_db_readonly", Connection)
    monkeypatch.setattr(discovery, "_member_context", lambda *_args: ("2026-12-04", [], 6))
    monkeypatch.setattr(discovery, "_existing_exclusions", lambda *_args: set())
    monkeypatch.setattr(discovery, "_reusable_candidates", lambda *_args: {})
    monkeypatch.setattr(discovery, "_new_runs", lambda *_args: (_ for _ in ()).throw(AssertionError("must reuse")))

    result = discovery.run_candidate_discovery(6, 4, {"version": 3, "payload": _identity()})

    assert result["stop_reason"] == "sources_exhausted"


def test_customer_pool_hides_pending_audit_channels():
    niche = {"owner_type": "brand"}
    visible = {"youtube_channel_id": "UC1", "title": "Visible", "subscriber_count": 10, "admin_exclude": False}
    pending = {"youtube_channel_id": "UC2", "title": "Pending", "subscriber_count": 20,
               "admin_exclude": False, "pending_audit": True}
    assert [row["title"] for row in _ranked_pool([visible, pending], niche)] == ["Visible"]


def test_stage4_is_generic_and_migration_has_required_storage():
    source = Path("app/video_shorts/services/niche_candidate_discovery.py").read_text().lower()
    assert "menopause" not in source
    assert "women's hormones" not in source
    assert '"keywords", "snowball", "guests"' in source
    migration = Path("scripts/add_niche_candidate_discovery_20261205.sql").read_text()
    assert "growth_youtube_units_budget" in migration
    assert "growth_llm_budget_usd" in migration
    assert "pending_audit" in migration
    assert "CREATE TABLE IF NOT EXISTS niche_growth_runs" in migration
    assert "CREATE TABLE IF NOT EXISTS niche_growth_candidates" in migration
    assert 'reason="youtube_unavailable"' in source


def test_stage5_migration_and_learning_loop_are_generic():
    source = Path("app/video_shorts/services/niche_candidate_discovery.py").read_text().lower()
    migration = Path("scripts/add_niche_learning_loop_20261205.sql").read_text()
    assert "menopause" not in source
    assert "MAX_KEYWORD_ROUNDS = 3" in Path("app/video_shorts/services/niche_candidate_discovery.py").read_text()
    assert "CREATE TABLE IF NOT EXISTS niche_growth_yields" in migration
    assert "youtube_units" in migration and "llm_cost_usd" in migration


def test_internal_size_tiers_and_balance_cap_schema():
    assert discovery.size_tier(1_000) == "small"
    assert discovery.size_tier(10_000) == "mid"
    assert discovery.size_tier(100_000) == "large"
    assert discovery.size_tier(1_000_000) == "mega"
    migration = Path("scripts/add_niche_size_rules_20261205.sql").read_text()
    assert "growth_large_channel_percent" in migration
    assert "skipped_size_cap" in migration
    assert "size_tier" in migration


def test_description_collaborators_resolve_links_and_mentions():
    class Budget:
        youtube_remaining = 100

    class Client:
        budget = Budget()

        def get(self, endpoint, method, params, **_kwargs):
            assert endpoint == "channels"
            assert method == "channels.list"
            return {"items": [{"id": "UCresolved123456789012345"}]}

    candidates = {}
    performance = {}
    members = [{
        "description": "With @peercreator and https://youtube.com/channel/UCdirect1234567890123456",
        "uploads": [],
    }]
    stats = discovery._description_collaborators(
        Client(), members, candidates, round_number=2, performance=performance,
    )
    assert stats["direct_links"] == 1
    assert stats["handles_resolved"] == 1
    assert "UCdirect1234567890123456" in candidates
    assert "UCresolved123456789012345" in candidates
    assert all(item["round"] == 2 for candidate in candidates.values() for item in candidate["attributions"])


def test_daily_niche_cap_blocks_call_before_api(monkeypatch):
    budget = discovery.BuildBudget(youtube_limit=3000, llm_limit=5)
    client = discovery.YoutubeBuildClient(budget)
    monkeypatch.setattr(discovery, "niche_daily_youtube_cap", lambda: 4000)
    monkeypatch.setattr(discovery, "niche_daily_youtube_used", lambda: 3950)
    try:
        with pytest.raises(discovery.NicheDailyBudgetExhausted):
            client.get("search", "search.list", {}, units=100)
    finally:
        client.close()


def test_keyword_performance_tracks_yield_and_cost():
    performance = {}
    candidate = {"sources": ["keywords"], "source_details": ["core problem"],
                 "attributions": [{"round": 1, "source": "keywords", "detail": "core problem"}]}
    discovery._credit_candidate(performance, candidate, "judged")
    discovery._credit_candidate(performance, candidate, "accepted")
    discovery._credit_candidate(performance, candidate, "llm_cost_usd", .02)
    row = performance[(1, "keywords", "core problem")]
    assert row["judged"] == 1
    assert row["accepted"] == 1
    assert row["llm_cost_usd"] == pytest.approx(.02)


def _outreach_row(channel_id, *, title="Focused subject creator", discovered_days=1):
    discovered = datetime.now(timezone.utc) - timedelta(days=discovered_days)
    return (
        channel_id, title, "Practical education", 5000, 3,
        datetime.now(timezone.utc) - timedelta(days=2), discovered, "Education",
        "focused subject", {"recent_video_titles": ["Focused subject explained"]},
    )


class _OutreachResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _OutreachConnection:
    def __init__(self, rows):
        self.rows = rows
        self.sql = ""
        self.params = []

    def execute(self, sql, params):
        self.sql = sql
        self.params = params
        return _OutreachResult(self.rows)


def test_outreach_db_matching_uses_core_terms_across_stored_fields():
    assert discovery._outreach_identity_matches(
        {"channel_title": "Focused Subject Lab", "raw_json": {}}, _identity(),
    ) is True
    assert discovery._outreach_identity_matches(
        {"channel_title": "Unrelated", "raw_json": {"recent_video_titles": ["A core phrase guide"]}},
        _identity(),
    ) is True
    assert discovery._outreach_identity_matches(
        {"channel_title": "Unrelated", "raw_json": {"recent_video_titles": ["Another topic"]}},
        _identity(),
    ) is False


def test_outreach_db_query_excludes_existing_customers_tests_and_dnc():
    conn = _OutreachConnection([])
    discovery._load_outreach_db_candidates(conn, 8, _identity())
    normalized = " ".join(conn.sql.split())
    assert "NOT EXISTS (SELECT 1 FROM niche_channels" in normalized
    assert "NOT EXISTS ( SELECT 1 FROM niche_growth_candidates" in normalized
    assert "NOT EXISTS (SELECT 1 FROM niche_channel_judgments" in normalized
    assert "NOT EXISTS ( SELECT 1 FROM autopilot_leads" in normalized
    assert "short_share_links" in normalized and "declined" in normalized
    assert "email_subscriptions" in normalized and "unsubscribed" in normalized
    assert "mintistudio.com" in normalized


def test_outreach_db_keeps_failed_unjudged_candidates_eligible():
    conn = _OutreachConnection([])

    discovery._load_outreach_db_candidates(conn, 8, _identity())

    normalized = " ".join(conn.sql.split())
    assert "LEFT JOIN niche_growth_runs ngr ON ngr.id=ngc.growth_run_id" in normalized
    assert "ngc.judgment_id IS NULL" in normalized
    assert "lower(COALESCE(ngr.status,''))='failed'" in normalized


def test_outreach_db_candidates_are_deduplicated_and_capped():
    rows = [_outreach_row(f"UC{index:022d}") for index in range(160)]
    rows.insert(1, rows[0])
    conn = _OutreachConnection(rows)
    candidates = discovery._load_outreach_db_candidates(conn, 8, _identity())
    ids = [item["candidate"]["channel_id"] for item in candidates]
    assert len(ids) == discovery.MAX_OUTREACH_DB_CANDIDATES
    assert len(ids) == len(set(ids))
    assert all(item["candidate"]["sources"] == ["outreach_db"] for item in candidates)


def test_outreach_db_refreshes_only_activity_older_than_fourteen_days():
    conn = _OutreachConnection([
        _outreach_row("UCfresh", discovered_days=13),
        _outreach_row("UCstale", discovered_days=15),
    ])
    now = datetime.now(timezone.utc)
    candidates = discovery._load_outreach_db_candidates(conn, 8, _identity(), now=now)
    by_id = {item["candidate"]["channel_id"]: item for item in candidates}
    assert by_id["UCfresh"]["needs_refresh"] is False
    assert by_id["UCstale"]["needs_refresh"] is True


def test_outreach_db_prefilters_before_applying_candidate_cap():
    ineligible = [_outreach_row(f"UCbad{index:018d}") for index in range(700)]
    ineligible = [(*row[:3], 999, *row[4:]) for row in ineligible]
    eligible = [_outreach_row(f"UCgood{index:017d}") for index in range(150)]
    candidates = discovery._load_outreach_db_candidates(
        _OutreachConnection(ineligible + eligible), 8, _identity(),
        prefilter_settings={"subscriber_min": 1000, "language": "en"},
    )
    assert len(candidates) == discovery.MAX_OUTREACH_DB_CANDIDATES
    assert all(item["channel"]["subscribers"] >= 1000 for item in candidates)
