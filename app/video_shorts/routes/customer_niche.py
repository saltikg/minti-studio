from __future__ import annotations

from flask import abort, g, jsonify, render_template, request, session, url_for

from app.video_shorts import video_shorts_bp
from app.video_shorts.services.admin_operation_scope import request_admin_operation_scope
from app.video_shorts.services.brands import load_brand_context
from app.video_shorts.services.customer_niche import load_customer_niche_page
from app.video_shorts.services.db import get_db_readonly, table_columns
from app.video_shorts.services.brand_owned_niches import (
    BrandNicheError, add_brand_niche_channel, remove_brand_niche_channel,
)
from app.video_shorts.services.niche_channel_suggestions import (
    SuggestionError,
    decision_notifications,
    submit_channel_suggestion,
)


def _resolve_customer_niche_tenant(conn) -> tuple[str, str, bool]:
    scope = request_admin_operation_scope()
    if scope:
        if scope["workspace_kind"] != "customer":
            abort(404)
        return scope["owner_user_id"], scope["brand_id"], True

    current_user = getattr(g, "vs_current_user", None) or {}
    owner_user_id = str(current_user.get("id") or "").strip()
    if not owner_user_id:
        abort(404)
    brand, brands = load_brand_context(
        user_id=owner_user_id,
        user_name=current_user.get("name") or current_user.get("username"),
        requested_brand_id=session.get("vs_brand_id"),
    )
    if not brand:
        abort(404)
    g.vs_current_brand = brand
    g.vs_brands = brands
    session["vs_brand_id"] = brand["id"]
    return owner_user_id, str(brand["id"]), False


@video_shorts_bp.app_context_processor
def inject_customer_niche_navigation():
    scope = request_admin_operation_scope()
    brand_id = str((scope or {}).get("brand_id") or session.get("vs_brand_id") or "").strip()
    current_user = getattr(g, "vs_current_user", None) or {}
    owner_user_id = str((scope or {}).get("owner_user_id") or current_user.get("id") or "").strip()
    if not brand_id or not owner_user_id:
        return {"vs_niche_available": False, "vs_niche_url": ""}
    conn = get_db_readonly()
    notifications = []
    try:
        if "niche_id" not in table_columns(conn, "shorts_brands"):
            return {"vs_niche_available": False, "vs_niche_url": ""}
        row = conn.execute(
            """
            SELECT 1 FROM shorts_brands b
            JOIN niches n ON n.id=b.niche_id
            WHERE CAST(b.id AS VARCHAR) = CAST(? AS VARCHAR)
              AND CAST(b.owner_user_id AS VARCHAR) = CAST(? AS VARCHAR)
              AND COALESCE(n.status,'active')='active'
            LIMIT 1
            """,
            [brand_id, owner_user_id],
        ).fetchone()
        if row and not scope:
            try:
                notifications = decision_notifications(
                    conn, brand_id=brand_id, user_id=owner_user_id
                )
            except Exception:
                notifications = []
    finally:
        conn.close()
    if not row:
        return {"vs_niche_available": False, "vs_niche_url": ""}
    values = {}
    if scope:
        values = {
            "admin_operation_brand": scope["brand_id"],
            "admin_operation_kind": scope["workspace_kind"],
        }
    return {
        "vs_niche_available": True,
        "vs_niche_url": url_for("video_shorts_bp.customer_niche_page", **values),
        "vs_niche_notifications": notifications,
    }


@video_shorts_bp.route("/niche", methods=["GET"])
def customer_niche_page():
    conn = get_db_readonly()
    try:
        owner_user_id, brand_id, is_admin_operation = _resolve_customer_niche_tenant(conn)
        page = load_customer_niche_page(
            conn,
            owner_user_id=owner_user_id,
            brand_id=brand_id,
            cohort_start=str(request.args.get("week") or "").strip(),
            ranking=str(request.args.get("ranking") or "weekly_views").strip(),
            include_hidden=is_admin_operation,
        )
    finally:
        conn.close()
    if not page:
        abort(404)
    return render_template(
        "customer_niche.html",
        niche_page=page,
        niche_admin_operation=is_admin_operation,
    )


@video_shorts_bp.route("/niche/suggestions", methods=["POST"])
def customer_niche_suggestion_submit():
    conn = get_db_readonly()
    try:
        owner_user_id, brand_id, is_admin_operation = _resolve_customer_niche_tenant(conn)
    finally:
        conn.close()
    if is_admin_operation:
        return jsonify(ok=False, message="Suggestions must be submitted by the customer."), 403
    data = request.get_json(silent=True) or request.form
    try:
        result = submit_channel_suggestion(
            owner_user_id=owner_user_id,
            brand_id=brand_id,
            channel_input=data.get("channel"),
            note=data.get("note"),
        )
    except SuggestionError as exc:
        return jsonify(ok=False, message=str(exc)), 400
    return jsonify(ok=True, message="Thanks! Our editors will review it.", suggestion=result)


def _owned_niche_for_customer(owner_user_id: str, brand_id: str):
    conn = get_db_readonly()
    try:
        return conn.execute(
            """SELECT n.id FROM shorts_brands b JOIN niches n ON n.id=b.niche_id
               WHERE CAST(b.id AS VARCHAR)=CAST(? AS VARCHAR)
                 AND CAST(b.owner_user_id AS VARCHAR)=CAST(? AS VARCHAR)
                 AND COALESCE(n.status,'active')='active'
                 AND n.owner_type='brand' AND CAST(n.owner_brand_id AS VARCHAR)=CAST(b.id AS VARCHAR)
               LIMIT 1""", [brand_id, owner_user_id],
        ).fetchone()
    finally:
        conn.close()


@video_shorts_bp.route("/niche/channels", methods=["POST"])
def customer_brand_niche_add_channel():
    conn = get_db_readonly()
    try:
        owner_user_id, brand_id, is_admin_operation = _resolve_customer_niche_tenant(conn)
    finally:
        conn.close()
    if is_admin_operation:
        return jsonify(ok=False, message="Use the admin niche page to add channels."), 403
    niche = _owned_niche_for_customer(owner_user_id, brand_id)
    if not niche:
        return jsonify(ok=False, message="This niche is managed by Minti."), 403
    data = request.get_json(silent=True) or request.form
    try:
        result = add_brand_niche_channel(
            niche_id=niche[0], channel_input=data.get("channel"), added_by="customer",
            user_id=owner_user_id,
        )
    except BrandNicheError as exc:
        return jsonify(ok=False, message=str(exc)), 400
    return jsonify(ok=True, message="Channel added. Building your niche…", channel=result)


@video_shorts_bp.route("/niche/channels/<channel_id>", methods=["DELETE"])
def customer_brand_niche_remove_channel(channel_id: str):
    conn = get_db_readonly()
    try:
        owner_user_id, brand_id, is_admin_operation = _resolve_customer_niche_tenant(conn)
    finally:
        conn.close()
    if is_admin_operation:
        return jsonify(ok=False, message="Use the admin niche page to remove channels."), 403
    niche = _owned_niche_for_customer(owner_user_id, brand_id)
    if not niche:
        return jsonify(ok=False, message="This niche is managed by Minti."), 403
    try:
        remove_brand_niche_channel(niche_id=niche[0], channel_id=channel_id)
    except BrandNicheError as exc:
        return jsonify(ok=False, message=str(exc)), 400
    return jsonify(ok=True, message="Channel removed. Rebuilding your niche…")
