from datetime import datetime, timedelta, timezone

from app.video_shorts.services import niche_growth_schedule
from app.video_shorts.services import niche_candidate_discovery, brand_owned_niches


class _Result:
    def __init__(self, row=None, rows=None, rowcount=0):
        self.row = row
        self.rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class _Connection:
    def __init__(self, *, visible=40, streak=0, threshold=5):
        self.visible = visible
        self.streak = streak
        self.threshold = threshold
        self.updates = []

    def execute(self, sql, params=None):
        if "SELECT target_size" in sql:
            return _Result((100, self.streak, self.threshold))
        if "COUNT(DISTINCT" in sql:
            return _Result((self.visible,))
        self.updates.append((sql, params))
        return _Result()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_two_consecutive_low_yield_builds_complete_natural_size(monkeypatch):
    connection = _Connection(visible=44, streak=1)
    monkeypatch.setattr(niche_growth_schedule, "get_db", lambda: connection)
    result = niche_growth_schedule.finalize_growth_schedule(
        5, {"youtube_units": 2000, "starting_members": 43}, {"pass": 73, "new_pass": 5},
    )
    assert result["status"] == "complete"
    assert result["natural_size"] == 44
    assert result["next_build_at"] > datetime.now(timezone.utc)


def test_single_productive_build_stays_growing(monkeypatch):
    connection = _Connection(visible=44, streak=1)
    monkeypatch.setattr(niche_growth_schedule, "get_db", lambda: connection)
    result = niche_growth_schedule.finalize_growth_schedule(
        5, {"youtube_units": 2000, "starting_members": 38}, {"pass": 73, "new_pass": 5},
    )
    assert result["status"] == "growing"
    assert result["audited_added"] == 6
    assert result["low_yield_streak"] == 0


def test_three_added_counts_as_low_yield_with_default_threshold(monkeypatch):
    connection = _Connection(visible=43, streak=0, threshold=5)
    monkeypatch.setattr(niche_growth_schedule, "get_db", lambda: connection)
    result = niche_growth_schedule.finalize_growth_schedule(
        5, {"youtube_units": 3000, "starting_members": 40}, None,
    )
    assert result["audited_added"] == 3
    assert result["low_yield_streak"] == 1
    assert result["status"] == "growing"


def test_five_added_does_not_count_as_low_yield(monkeypatch):
    connection = _Connection(visible=45, streak=1, threshold=5)
    monkeypatch.setattr(niche_growth_schedule, "get_db", lambda: connection)
    result = niche_growth_schedule.finalize_growth_schedule(
        5, {"youtube_units": 4000, "starting_members": 40}, None,
    )
    assert result["audited_added"] == 5
    assert result["low_yield_streak"] == 0
    assert result["status"] == "growing"


def test_failed_run_never_changes_low_yield_streak(monkeypatch):
    monkeypatch.setattr(
        niche_growth_schedule, "get_db",
        lambda: (_ for _ in ()).throw(AssertionError("failed runs must not touch scheduling")),
    )

    result = niche_growth_schedule.finalize_growth_schedule(
        5,
        {"run_status": "failed", "youtube_units": 3000, "starting_members": 43},
        None,
    )

    assert result == {"status": "ignored_failed_run", "run_status": "failed"}


def test_deferred_run_never_changes_low_yield_streak(monkeypatch):
    monkeypatch.setattr(
        niche_growth_schedule, "get_db",
        lambda: (_ for _ in ()).throw(AssertionError("deferred runs must not touch scheduling")),
    )

    result = niche_growth_schedule.finalize_growth_schedule(
        5, {"run_status": "deferred", "youtube_units": 0, "starting_members": 43}, None,
    )

    assert result == {"status": "ignored_failed_run", "run_status": "deferred"}


def test_growth_member_count_includes_audited_channels_awaiting_approval():
    connection = _ScheduleConnection()
    niche_growth_schedule._growth_member_count(connection, 5)
    count_sql = connection.updates[0][0]
    assert "approval_status='pending'" in count_sql
    assert "audit_status IN ('passed','unsure')" in count_sql


class _ScheduleConnection:
    def __init__(self, due_rows=None):
        self.due_rows = due_rows or []
        self.updates = []

    def execute(self, sql, params=None):
        self.updates.append((sql, params))
        if "growth_next_build_at IS NULL" in sql:
            return _Result(rowcount=1)
        if "SELECT id,growth_status FROM niches" in sql:
            return _Result(rows=self.due_rows)
        return _Result(rowcount=1)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_null_growth_schedule_is_initialized_for_tomorrow_without_enqueuing(monkeypatch):
    connection = _ScheduleConnection()
    now = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(niche_growth_schedule, "get_db", lambda: connection)
    monkeypatch.setattr(niche_candidate_discovery, "niche_daily_youtube_used", lambda: 0)
    monkeypatch.setattr(niche_candidate_discovery, "niche_daily_youtube_cap", lambda: 4000)
    result = niche_growth_schedule.enqueue_due_growth_builds(now)
    assert result == {"due": 0, "queued": 0, "initialized": 1, "quota_used": 0, "quota_cap": 4000}
    initialization = next(params for sql, params in connection.updates if "growth_next_build_at IS NULL" in sql)
    assert initialization[0] == now + timedelta(days=1)


def test_due_growing_niche_target_count_includes_awaiting_approval(monkeypatch):
    connection = _ScheduleConnection(due_rows=[(6, "growing")])
    queued = []
    monkeypatch.setattr(niche_growth_schedule, "get_db", lambda: connection)
    monkeypatch.setattr(niche_candidate_discovery, "niche_daily_youtube_used", lambda: 0)
    monkeypatch.setattr(niche_candidate_discovery, "niche_daily_youtube_cap", lambda: 4000)
    monkeypatch.setattr(
        brand_owned_niches, "enqueue_niche_build",
        lambda niche_id, mark_change: queued.append((niche_id, mark_change)) or {"kind": "queued"},
    )
    result = niche_growth_schedule.enqueue_due_growth_builds(datetime.now(timezone.utc))
    assert result["queued"] == 1
    assert queued == [(6, True)]
    select_sql = next(sql for sql, _ in connection.updates if "SELECT id,growth_status FROM niches" in sql)
    assert "approval_status='pending'" in select_sql
    assert "audit_status IN ('passed','unsure')" in select_sql
    assert "target_size" in select_sql


def test_daily_quota_stops_due_growth_enqueue(monkeypatch):
    connection = _ScheduleConnection(due_rows=[(6, "growing")])
    monkeypatch.setattr(niche_growth_schedule, "get_db", lambda: connection)
    monkeypatch.setattr(niche_candidate_discovery, "niche_daily_youtube_used", lambda: 4000)
    monkeypatch.setattr(niche_candidate_discovery, "niche_daily_youtube_cap", lambda: 4000)
    result = niche_growth_schedule.enqueue_due_growth_builds(datetime.now(timezone.utc))
    assert result["queued"] == 0
    assert result["quota_used"] == result["quota_cap"] == 4000
