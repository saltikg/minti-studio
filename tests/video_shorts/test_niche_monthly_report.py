from datetime import date

from app.video_shorts.services import niche_monthly_report as monthly


def test_month_helpers_cross_year_boundary():
    assert monthly._previous_month(date(2026, 1, 15)) == date(2025, 12, 1)
    assert monthly._month_end(date(2026, 2, 1)) == date(2026, 2, 28)


def test_month_start_accepts_datetime():
    from datetime import datetime

    assert monthly._month_start(datetime(2026, 10, 19, 12, 30)) == date(2026, 10, 1)


def test_scheduler_only_runs_after_five_on_first(monkeypatch):
    class Morning:
        @staticmethod
        def now(_timezone):
            from datetime import datetime
            return datetime(2026, 11, 1, 4, 59)

    monkeypatch.setattr(monthly, "datetime", Morning)
    assert monthly.run_month_end_snapshot_if_due(today=date(2026, 11, 1)) is None


def test_title_display_strips_hashtags():
    assert monthly._display_title("HRT safety explained #menopause #doctor") == "HRT safety explained"


def test_compact_number_drops_trailing_zero():
    assert monthly._compact(698_000) == "698K"
    assert monthly._compact(7_000) == "7K"
    assert monthly._compact(7_500) == "7.5K"


def test_snapshot_closest_to_report_end_prefers_earlier_on_tie():
    class Result:
        def fetchall(self):
            return [(date(2026, 11, 26),), (date(2026, 11, 30),), (date(2026, 11, 20),)]

    class Connection:
        def execute(self, *_args, **_kwargs):
            return Result()

    assert monthly._snapshot_closest_to(Connection(), "niche-1", date(2026, 11, 28)) == "2026-11-26"


def test_previous_report_rank_requires_a_stored_prior_period(monkeypatch):
    class Result:
        def fetchone(self):
            return (36,)

    class Connection:
        def execute(self, sql, params):
            assert "period_end <" in sql
            assert params == ["brand-1", date(2026, 10, 30)]
            return Result()

    monkeypatch.setattr(monthly, "table_columns", lambda *_args: {"brand_id", "period_end", "rank"})
    assert monthly._previous_report_rank(Connection(), "brand-1", date(2026, 10, 30)) == 36

    monkeypatch.setattr(monthly, "table_columns", lambda *_args: set())
    assert monthly._previous_report_rank(Connection(), "brand-1", date(2026, 10, 30)) is None
