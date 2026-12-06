from datetime import datetime, timezone

from app.video_shorts.services import niche_growth_schedule


class _Result:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class _Connection:
    def __init__(self, *, visible=40, streak=0):
        self.visible = visible
        self.streak = streak
        self.updates = []

    def execute(self, sql, params=None):
        if "SELECT target_size" in sql:
            return _Result((100, self.streak))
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
        5, {"youtube_units": 2000}, {"pass": 2},
    )
    assert result["status"] == "complete"
    assert result["natural_size"] == 44
    assert result["next_build_at"] > datetime.now(timezone.utc)


def test_single_productive_build_stays_growing(monkeypatch):
    connection = _Connection(visible=44, streak=1)
    monkeypatch.setattr(niche_growth_schedule, "get_db", lambda: connection)
    result = niche_growth_schedule.finalize_growth_schedule(
        5, {"youtube_units": 2000}, {"pass": 4},
    )
    assert result["status"] == "growing"
    assert result["low_yield_streak"] == 0
