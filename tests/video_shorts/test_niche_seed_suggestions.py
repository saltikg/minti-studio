from datetime import datetime, timezone

from app.video_shorts.services import niche_seed_suggestions as suggestions


def _view(index: int) -> dict:
    return {
        "channel_id": f"UC{index:022d}",
        "name": f"Creator {index}",
        "subscribers": 1000 + index,
        "last_upload_at": datetime.now(timezone.utc),
        "shorts_90d": index,
        "recent_titles": ["Practical dental health advice"],
        "description": "Dental health education for families",
        "source": "outreach_db",
    }


def test_anchor_terms_combine_category_keyword_and_titles():
    terms = suggestions._anchor_terms({
        "category": "Dental",
        "matched_keyword": "family dentist",
        "title": "Dr Example",
        "description": "Oral health educator",
        "recent_titles": ["How to prevent cavities"],
    })
    assert terms[:2] == ["Dental", "family dentist"]
    assert "cavities" in terms


def test_company_channels_are_excluded_by_name_or_description():
    assert suggestions._looks_like_company({"name": "Example Health System", "description": ""})
    assert suggestions._looks_like_company({"name": "Example", "description": "Official company channel"})
    assert not suggestions._looks_like_company({"name": "Dr Example", "description": "I teach dental health"})


def test_rank_uses_one_cheap_call_over_at_most_forty(monkeypatch):
    calls = []

    def fake_judge(model, system, payload, max_tokens):
        calls.append((model, payload, max_tokens))
        return {
            "ranked": [
                {"channel_id": row["channel_id"], "score": 90 - index, "why": "Same audience."}
                for index, row in enumerate(payload["candidates"])
            ]
        }, 0.0123

    monkeypatch.setattr(suggestions, "_judge", fake_judge)
    ranked, cost = suggestions._rank_with_llm({"title": "Anchor"}, [_view(i) for i in range(45)])
    assert len(calls) == 1
    assert calls[0][0] == suggestions.TOPIC_MODEL
    assert len(calls[0][1]["candidates"]) == suggestions.MAX_SHORTLIST
    assert len(ranked) == suggestions.MAX_RESULTS
    assert cost == 0.0123


class _Rows:
    def fetchall(self):
        return [("UCknown",), ("UCcustomer",)]


class _Connection:
    def __init__(self):
        self.sql = ""
        self.params = []

    def execute(self, sql, params):
        self.sql = sql
        self.params = params
        return _Rows()


def test_top_up_exclusions_check_discovery_autopilot_and_niche_members():
    conn = _Connection()
    known = suggestions._known_channel_ids(conn, ["UCknown", "UCcustomer", "UCnew"])
    assert known == {"UCknown", "UCcustomer"}
    assert "FROM discovery_leads" in conn.sql
    assert "FROM autopilot_leads" in conn.sql
    assert "FROM niche_channels" in conn.sql
    assert len(conn.params) == 9
