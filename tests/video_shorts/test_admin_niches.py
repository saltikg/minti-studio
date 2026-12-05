from __future__ import annotations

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
    assert 'name="judge_topic_out_threshold"' in template
    assert "Topic share" in template
    assert "Niche member" in template
    assert "Outreach eligible" in template
    assert 'name="growth_youtube_units_budget"' in template
    assert 'name="growth_llm_budget_usd"' in template
    assert "Last build report" in template
    assert "Needs decision" in template


def test_brand_channels_have_growth_origin_filters_and_fit_details():
    template = Path("app/video_shorts/templates/shorts_admin_niches.html").read_text()
    assert "Pending audit" in template
    assert "origin_filter='seed'" in template
    assert "origin_filter='auto'" in template
    assert "Fit ${value.score}/100" in template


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
