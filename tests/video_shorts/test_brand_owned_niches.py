from __future__ import annotations

import pytest

from app.video_shorts.services.brand_owned_niches import BrandNicheError, _parse_channel_input
from app.video_shorts.services.niches import is_final_niche_pool_row
from app.video_shorts.services import niche_outliers


def test_brand_owned_niche_includes_every_non_removed_channel():
    niche = {"owner_type": "brand"}
    unclassified = {
        "classification_status": "no_titles", "language": "other",
        "entity": "company_clinic", "presenter": "faceless",
        "admin_include": False, "admin_exclude": False,
    }
    assert is_final_niche_pool_row(unclassified, niche) is True
    assert is_final_niche_pool_row({**unclassified, "admin_exclude": True}, niche) is False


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


def test_brand_niche_short_topic_classification_is_skipped(monkeypatch):
    class Connection:
        def execute(self, *_args, **_kwargs):
            class Result:
                @staticmethod
                def fetchone():
                    return ("brand",)
            return Result()

        def close(self):
            pass

    monkeypatch.setattr(niche_outliers, "get_db_readonly", Connection)
    monkeypatch.setattr(niche_outliers, "table_columns", lambda *_args: {"owner_type"})
    result = {"niche_id": 9, "rows": [{"video_id": "abc", "title": "Anything"}]}
    usage = niche_outliers.classify_niche_outlier_topics(result, client=None)
    assert usage["classification_skipped"] is True
    assert result["rows"][0]["in_category"] is True
