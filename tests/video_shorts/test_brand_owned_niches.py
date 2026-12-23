from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

from app.video_shorts.services.brand_owned_niches import (
    BrandNicheError,
    _parse_channel_input,
    ensure_brand_niche_own_channel,
)
from app.video_shorts.services.niches import is_final_niche_pool_row
from app.video_shorts.services.niches import niche_views_floor
from app.video_shorts.services import brand_niches, brand_owned_niches, niche_outliers


def test_clean_niche_name_trims_wrapping_quotes_and_whitespace():
    assert brand_owned_niches.clean_niche_name(
        '  "  Dental School & Dentistry Careers  "  '
    ) == "Dental School & Dentistry Careers"
    assert brand_owned_niches.clean_niche_name("  Women’s Health  ") == "Women’s Health"


def test_brand_owned_niche_includes_every_non_removed_channel():
    niche = {"owner_type": "brand"}
    unclassified = {
        "classification_status": "no_titles", "language": "other",
        "entity": "company_clinic", "presenter": "faceless",
        "admin_include": False, "admin_exclude": False,
    }
    assert is_final_niche_pool_row(unclassified, niche) is True
    assert is_final_niche_pool_row({**unclassified, "admin_exclude": True}, niche) is False


def test_brand_owned_niche_uses_its_configured_view_floor():
    assert niche_views_floor({"owner_type": "brand", "shorts_views_floor": 3_000}) == 3_000
    assert niche_views_floor({"owner_type": "brand"}) == 1_000
    assert niche_views_floor({"owner_type": "minti", "shorts_views_floor": 50_000}) == 50_000


def test_build_result_converts_nested_dates_for_worker_json():
    result = brand_owned_niches._json_safe_build_result({
        "identity": {"created_at": datetime(2026, 12, 5, 1, 2, tzinfo=timezone.utc)},
        "snapshots": [date(2026, 12, 4)],
    })

    assert result["identity"]["created_at"] == "2026-12-05T01:02:00+00:00"
    assert result["snapshots"] == ["2026-12-04"]
    json.dumps(result)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("UC1234567890123456789012", ("UC1234567890123456789012", "")),
        ("@creator", ("", "creator")),
        ("https://youtube.com/@creator", ("", "creator")),
        ("https://www.youtube.com/channel/UC123", ("UC123", "")),
    ],
)
def test_direct_channel_resolution_never_needs_search(value, expected):
    assert _parse_channel_input(value) == expected


def test_direct_channel_resolution_rejects_search_terms():
    with pytest.raises(BrandNicheError):
        _parse_channel_input("some channel name")


def test_brand_niche_short_topic_classification_is_not_skipped(monkeypatch):
    monkeypatch.setattr(niche_outliers, "_topic_overrides", lambda _niche_id: {})
    class Completions:
        @staticmethod
        def create(**_kwargs):
            message = type("Message", (), {"content": '{"in_category": false}'})()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 10, "completion_tokens": 2})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {
        "chat": type("Chat", (), {"completions": Completions()})(),
    })()
    result = {
        "niche_id": 9,
        "definition": {
            "name": "Brand niche", "description": "Defined niche",
            "core_topics": ["topic"], "adjacent_topics": [],
            "excluded_topics": [], "definition_version": 1,
        },
        "rows": [{"video_id": "abc", "title": "Anything"}],
    }
    usage = niche_outliers.classify_niche_outlier_topics(result, client=client)
    assert "classification_skipped" not in usage
    assert result["rows"][0]["in_category"] is False


def test_connected_channel_is_inserted_as_system_without_using_peer_slot(monkeypatch):
    class Result:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

    class Connection:
        def __init__(self, phase):
            self.phase = phase
            self.statements = []

        def execute(self, sql, params=None):
            self.statements.append((sql, params))
            if "SELECT CAST(n.owner_brand_id" in sql:
                return Result(("brand-1", "owner-1"))
            if "SELECT MAX(snapshot_date)" in sql:
                return Result(("2026-11-28",))
            if "SELECT title,subscriber_count,country" in sql:
                return Result(None)
            return Result()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    lookup_connection = Connection("lookup")
    write_connection = Connection("insert")
    connections = [lookup_connection, write_connection]
    monkeypatch.setattr(brand_owned_niches, "get_db", lambda: connections.pop(0))
    monkeypatch.setattr(brand_niches, "brand_publishing_channel_id", lambda *_args: "UC-OWN")
    monkeypatch.setattr(
        brand_owned_niches, "resolve_channel",
        lambda value: {"channel_id": value, "title": "Own", "subscribers": 123, "country": "US"},
    )

    result = ensure_brand_niche_own_channel(7)

    assert result["channel_id"] == "UC-OWN"
    insert = next(item for item in write_connection.statements if "INSERT INTO niche_channels" in item[0])
    assert insert[1][-4] == "system"
    assert insert[1][-2:] == ["customer_channel", None]


def test_finished_build_atomically_queues_latest_requested_revision(monkeypatch):
    """Metin regression: revision 13 must follow revision 5 after job completion."""

    class Result:
        def __init__(self, row=None, rows=None):
            self.row = row
            self.rows = rows or []

        def fetchone(self):
            return self.row

        def fetchall(self):
            return self.rows

    class Connection:
        backend_name = "postgres"

        def __init__(self):
            self.statements = []
            self.committed = False

        def execute(self, sql, params=None):
            self.statements.append((sql, params or []))
            if "SELECT requested_revision,completed_revision,status" in sql:
                return Result((13, 5, "queued"))
            if "SELECT CAST(n.owner_brand_id" in sql:
                return Result(("brand-metin", "admin-1"))
            if "SELECT id,payload_json,status FROM shorts_render_jobs" in sql:
                return Result(rows=[])
            return Result()

        def commit(self):
            self.committed = True

        def rollback(self):
            raise AssertionError("The regression path must not roll back")

        def close(self):
            pass

    connection = Connection()
    monkeypatch.setattr(brand_owned_niches, "get_db", lambda: connection)
    monkeypatch.setattr(
        brand_owned_niches, "table_columns", lambda _conn, table: {"progress_json"}
        if table == "niche_build_state" else set(),
    )

    result = brand_owned_niches.enqueue_pending_niche_build_after_completion(42)

    assert result["kind"] == "queued"
    assert result["revision"] == 13
    advisory = next(
        (sql, params) for sql, params in connection.statements
        if "pg_advisory_xact_lock" in sql
    )
    assert advisory[1] == [brand_owned_niches.NICHE_BUILD_ADVISORY_LOCK_ID]
    assert advisory[1] != [746192442]  # Reserved by the scheduler worker.
    insert = next(
        (sql, params) for sql, params in connection.statements
        if "INSERT INTO shorts_render_jobs" in sql
    )
    assert '"revision": 13' in insert[1][3]
    assert connection.committed is True
