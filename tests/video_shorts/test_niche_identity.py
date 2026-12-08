from __future__ import annotations

from pathlib import Path

from app.video_shorts.services import niche_identity


def test_identity_generation_defines_audience_from_anchor_first():
    source = Path("app/video_shorts/services/niche_identity.py").read_text()
    assert '"anchor_channel"' in source
    assert '"seed_channels"' in source
    assert "primarily from the ANCHOR channel's audience" in source


class _Result:
    def __init__(self, row=None, rows=None):
        self.row = row
        self.rows = rows or []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


def test_unchanged_identity_source_is_reused_without_llm(monkeypatch):
    class Connection:
        def close(self):
            pass

    latest = {
        "version": 3, "payload": {"core_terms": ["menopause"]},
        "source_hash": "same", "source_channel_ids": ["UC1"],
        "source_title_counts": {"UC1": 50}, "model": "gpt-4.1-mini",
        "input_tokens": 10, "output_tokens": 5, "cost_usd": .01, "source": "build",
    }
    monkeypatch.setattr(niche_identity, "get_db_readonly", Connection)
    monkeypatch.setattr(
        niche_identity, "_identity_source",
        lambda _conn, _niche_id: ({"force": False}, [], "same"),
    )
    monkeypatch.setattr(niche_identity, "latest_niche_identity", lambda *_args: latest)

    result = niche_identity.ensure_niche_identity(7)

    assert result["cached"] is True
    assert result["version"] == 3


def test_label_import_accepts_channel_urls_without_lookup(monkeypatch):
    class Connection:
        backend_name = "postgres"

        def __init__(self):
            self.statements = []

        def execute(self, sql, params=None):
            self.statements.append((sql, params or []))
            return _Result()

        def commit(self):
            pass

        def rollback(self):
            raise AssertionError("valid labels must not roll back")

        def close(self):
            pass

    connection = Connection()
    monkeypatch.setattr(niche_identity, "get_db", lambda: connection)

    result = niche_identity.import_niche_labels(
        9,
        lines=[
            "https://youtube.com/channel/UC123,IN,close peer",
            "UC456,OUT,general fitness",
        ],
        source="gokhan_dec3",
    )

    assert result == {
        "saved": 2, "unmatched": [], "imported": 2, "updated": 0,
        "in": 1, "out": 1,
    }
    inserts = [params for sql, params in connection.statements if "INSERT INTO niche_labels" in sql]
    assert inserts[0][1:4] == ["UC123", "IN", "gokhan_dec3"]
    assert inserts[1][1:4] == ["UC456", "OUT", "gokhan_dec3"]
