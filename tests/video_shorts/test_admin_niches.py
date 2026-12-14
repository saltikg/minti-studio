from __future__ import annotations

from datetime import datetime
from pathlib import Path

from flask import Flask, g

from app.video_shorts import video_shorts_bp
from app.video_shorts.routes import admin_niches


class _Connection:
    def close(self):
        return None


def _app():
    app = Flask(__name__)
    app.secret_key = "admin-niches-test"

    @app.before_request
    def actor():
        g.vs_current_user = {"id": "admin-1", "role": "admin"}

    app.register_blueprint(video_shorts_bp, url_prefix="/video_shorts")
    return app


def test_legacy_niche_url_redirects_to_detail_route():
    response = _app().test_client().get(
        "/video_shorts/admin/niches?niche=menopause-hormones&tab=top_shorts&cohort=2026-11-09"
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith(
        "/video_shorts/admin/niches/menopause-hormones?tab=working&cohort=2026-11-09"
    )


def test_customer_combobox_search_is_debounced_server_side_to_eight(monkeypatch):
    monkeypatch.setattr(admin_niches, "get_db_readonly", lambda: _Connection())
    monkeypatch.setattr(
        admin_niches,
        "list_customer_brands",
        lambda _conn, _query: [
            {"id": str(index), "name": f"Brand {index}", "email": f"{index}@example.com"}
            for index in range(12)
        ],
    )
    response = _app().test_client().get("/video_shorts/admin/niches/customers?q=shelley")
    assert response.status_code == 200
    assert len(response.get_json()["results"]) == 8


def test_admin_niche_routes_are_separate_list_detail_and_suggestions():
    rules = {rule.rule: rule.endpoint for rule in _app().url_map.iter_rules()}
    assert rules["/video_shorts/admin/niches"] == "video_shorts_bp.admin_niches"
    assert rules["/video_shorts/admin/niches/<slug>"] == "video_shorts_bp.admin_niche_detail"
    assert rules["/video_shorts/admin/niches/suggestions"] == "video_shorts_bp.admin_niche_suggestions"
    assert rules["/video_shorts/admin/niches/outreach/manual-email"] == "video_shorts_bp.admin_niche_manual_email"
    assert rules["/video_shorts/admin/niches/identity/regenerate"] == "video_shorts_bp.admin_niche_identity_regenerate"
    assert rules["/video_shorts/admin/niches/identity/edit"] == "video_shorts_bp.admin_niche_identity_edit"
    assert rules["/video_shorts/admin/niches/labels/import"] == "video_shorts_bp.admin_niche_labels_import"
    assert rules["/video_shorts/admin/niches/labels/delete"] == "video_shorts_bp.admin_niche_label_delete"
    assert rules["/video_shorts/admin/niches/judges/run"] == "video_shorts_bp.admin_niche_judge_run"
    assert rules["/video_shorts/admin/niches/customer-access"] == "video_shorts_bp.admin_niche_customer_access"


def test_channels_tab_uses_compact_controls_and_action_menu():
    template = Path("app/video_shorts/templates/shorts_admin_niches.html").read_text()
    assert "+ Add channels" in template
    assert "Data from {{ snapshot_label }}" in template
    assert 'id="niche-channel-search"' in template
    assert "Filters ▾" in template
    assert "niche-row-detail" in template
    assert "Exclude…" in template and "Include…" in template
    assert "Apply filters" not in template
    assert 'class="niche-reason"' not in template
    assert "const evidence={% if judge_dashboard.judgments %}{{'{'}}" in template
    assert "const details={% if rows %}{{'{'}}" in template


def test_customer_niche_banner_explains_explicit_opening_rule():
    template = Path("app/video_shorts/templates/shorts_admin_niches.html").read_text()
    assert "The customer sees this niche only after you approve members and open it." in template
    assert "admin_niche_customer_access" in template
    assert "Open to customer" in template


def test_outreach_tab_has_manual_public_email_form_without_rendering_addresses():
    template = Path("app/video_shorts/templates/shorts_admin_niches.html").read_text()
    assert "Add a public email manually" in template
    assert 'name="channel"' in template
    assert 'type="email" name="email"' in template
    assert 'name="note"' in template
    assert "admin_niche_manual_email" in template
    assert "row.email" not in template


def test_settings_has_anchor_identity_and_label_import_controls():
    template = Path("app/video_shorts/templates/shorts_admin_niches.html").read_text()
    assert 'name="anchor_channel"' in template
    assert "Regenerate identity" in template
    assert "Niche identity" in template
    assert "Test labels" in template
    assert 'placeholder="https://youtube.com/channel/UC...,IN,Strong match"' in template
    assert 'id="assigned-brand-search"' in template
    assert 'data-label-filter="IN"' in template
    assert "Version history" in template
    assert "Danger zone" in template
    assert "Run judge test" in template
    assert 'data-judge-filter="WRONG"' in template
    assert "A/B agreement" in template
    assert 'name="person_types"' in template
    assert 'name="audience"' in template
    assert 'placeholder="Optional review reason"' in template
    assert 'name="judge_topic_out_threshold"' in template
    assert "Topic share" in template
    assert "Niche member" in template
    assert "Outreach eligible" in template
    assert 'name="growth_youtube_units_budget"' in template
    assert 'name="growth_llm_budget_usd"' in template
    assert 'name="growth_low_yield_threshold"' in template
    assert "Last build report" in template
    assert "Needs decision" in template
    assert "Awaiting approval" in template
    assert "Approve all recommended" in template
    assert "Reject all recommended" in template
    assert "Recommend: Approve" in template
    assert "Recommend: Reject" in template
    assert "audit v{{ item.audit_identity_version" in template
    assert "Approve with override" in template
    assert 'name="override_reason" required' in template


def test_bulk_approval_only_touches_matching_recommendations(monkeypatch):
    class Result:
        def fetchone(self):
            return (7,)

    class Connection:
        def execute(self, sql, params):
            assert "SELECT id FROM niches" in sql
            assert params == ["dental"]
            return Result()

        def close(self):
            return None

    queue = [
        {"channel_id": "UCapprove", "recommendation": "approve", "judge_reason": "Strong fit."},
        {"channel_id": "UCreject", "recommendation": "reject", "judge_reason": "Excluded focus."},
        {"channel_id": "UCunsure", "recommendation": "needs_decision", "judge_reason": "Mixed."},
    ]
    calls = []
    monkeypatch.setattr(admin_niches, "get_db_readonly", lambda: Connection())
    monkeypatch.setattr(admin_niches, "load_approval_queue", lambda _conn, _niche_id: queue)
    monkeypatch.setattr(
        admin_niches, "decide_approval",
        lambda niche_id, channel_ids, decision, user_id, reason="": (
            calls.append((niche_id, channel_ids, decision, user_id, reason)) or len(channel_ids)
        ),
    )
    client = _app().test_client()
    response = client.post(
        "/video_shorts/admin/niches/approval/decide",
        data={"niche": "dental", "decision": "approve", "bulk_recommended": "1"},
    )
    assert response.status_code == 302
    assert calls == [(7, ["UCapprove"], "approve", "admin-1", "")]

    calls.clear()
    response = client.post(
        "/video_shorts/admin/niches/approval/decide",
        data={"niche": "dental", "decision": "reject", "bulk_recommended": "1"},
    )
    assert response.status_code == 302
    assert calls == [(7, ["UCreject"], "reject", "admin-1", "Excluded focus.")]


def test_niche_list_has_build_guide_and_admin_scoped_persistence():
    template = Path("app/video_shorts/templates/shorts_admin_niches_list.html").read_text()
    assert "How niche building works" in template
    assert "Learning loop: Judges → Keyword generation, up to 3 rounds" in template
    assert "Target size is a ceiling" in template
    assert "fewer than 5 audited channels" in template
    assert "More than 10% niche-check audit failures" in template
    assert "build_guide_storage_key" in template
    assert "This month’s niche AI cost" in template


def test_build_history_overview_averages_real_flow_metrics(monkeypatch):
    class HistoryConnection:
        def execute(self, sql, _params=None):
            class Result:
                def fetchall(self_inner):
                    if "JOIN niche_channel_judgments" in sql:
                        return [("1", 1, .6, 50, 2)]
                    if "FROM niche_audit_runs" in sql:
                        return [(.5, 40)]
                    return [
                        (1, 1, {"sources": {}}, datetime.now(), 2, .4, 10),
                        (1, 1, {"sources": {}}, datetime.now(), 4, .8, 20),
                    ]

                def fetchone(self_inner):
                    if "SUM(" in sql:
                        return (.3,)
                    return (7,)

            return Result()

    monkeypatch.setattr(
        admin_niches, "table_columns",
        lambda _conn, table: (
            {"report_json"} if table == "niche_growth_runs" else
            ({"approval_status"} if table == "niche_channels" else {"cost"})
        ),
    )
    monkeypatch.setattr(admin_niches, "niche_daily_youtube_used", lambda: 321)
    monkeypatch.setattr(admin_niches, "niche_daily_youtube_cap", lambda: 4000)
    result = admin_niches._niche_build_history_overview(HistoryConnection())
    judges = result["stages"]["judges"]
    assert judges["samples"] == 1
    assert judges["youtube_units"] == 0.0
    assert round(judges["llm_cost_usd"], 4) == .6
    assert judges["duration_seconds"] == 10.0
    assert result["stages"]["prefilter"]["youtube_units"] == 6.0
    assert result["stages"]["audit"]["llm_cost_usd"] == .5
    assert round(result["month_ai_cost"], 4) == 1.2
    assert result["awaiting_approval"] == 7
    assert result["daily_used"] == 321


def test_brand_channels_have_growth_origin_filters_and_fit_details():
    template = Path("app/video_shorts/templates/shorts_admin_niches.html").read_text()
    assert "Pending audit" in template
    assert "origin_filter='seed'" in template
    assert "origin_filter='auto'" in template
    assert "Fit ${value.score}/100" in template
    assert ">brand?</span>" in template
    assert "· brand channel" not in template


def test_manual_email_route_saves_commits_and_returns_to_outreach(monkeypatch):
    class WriteConnection:
        committed = False
        rolled_back = False

        def commit(self):
            self.committed = True

        def rollback(self):
            self.rolled_back = True

        def close(self):
            return None

    conn = WriteConnection()
    captured = {}
    monkeypatch.setattr(admin_niches, "get_db", lambda: conn)

    def save(_conn, **kwargs):
        captured.update(kwargs)
        return {"channel_name": "Example Creator", "ready": True}

    monkeypatch.setattr(admin_niches, "save_manual_niche_email", save)
    response = _app().test_client().post(
        "/video_shorts/admin/niches/outreach/manual-email",
        data={
            "niche": "menopause-hormones",
            "channel": "Example Creator",
            "email": "public@example.org",
            "note": "Creator website",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith(
        "/video_shorts/admin/niches/menopause-hormones?tab=outreach"
    )
    assert captured["channel_query"] == "Example Creator"
    assert captured["note"] == "Creator website"
    assert conn.committed is True
    assert conn.rolled_back is False
