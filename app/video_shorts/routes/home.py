from flask import current_app, jsonify, render_template, request, url_for

from app.video_shorts import video_shorts_bp
from app.video_shorts.services.blog_articles import ensure_default_blog_articles_seeded, list_published_blog_articles
from app.video_shorts.services.db import ensure_pricing_interest_schema, get_db
from app.video_shorts.pricing_catalog import (
    DEFAULT_AUTOPILOT_OFFER,
    get_autopilot_plans,
    get_diy_plans,
)


@video_shorts_bp.route("/", methods=["GET"])
def home():
    ensure_default_blog_articles_seeded()
    latest_articles = []
    for article in list_published_blog_articles(limit=3):
        published_at = article["published_at"]
        latest_articles.append(
            {
                "slug": article["slug"],
                "title": article["title"],
                "summary": article["summary"],
                "published_on_display": (
                    f"{published_at.strftime('%B')} {published_at.day}, {published_at.year}" if published_at else ""
                ),
                "url": url_for("video_shorts_bp.blog_article", slug=article["slug"]),
            }
        )
    pricing_plans = get_diy_plans()
    self_serve_tiers = [
        {
            "plan_id": plan["plan_id"],
            "shorts": plan["exports"],
            "source_hours": plan["source_hours"],
            "price": plan["monthly_price"],
            "note": "Free forever" if plan["monthly_price"] == 0 else "",
            "register_url": url_for("video_shorts_bp.register", intent="self", plan=plan["plan_id"]),
        }
        for plan in pricing_plans
    ]
    return render_template(
        "vs_home.html",
        self_serve_tiers=self_serve_tiers,
        register_base_url=url_for("video_shorts_bp.register"),
        latest_blog_articles=latest_articles,
        canonical_url=f"{(current_app.config.get('BASE_URL') or request.url_root).rstrip('/')}{url_for('video_shorts_bp.home')}",
    )


def render_autopilot_landing():
    tracking_params = {
        key: str(request.args.get(key) or "")[:200]
        for key in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
        if request.args.get(key)
    }
    return render_template(
        "vs_autopilot_landing.html",
        autopilot_register_url=url_for(
            "video_shorts_bp.register",
            intent="autopilot",
            tier=15,
            offer=DEFAULT_AUTOPILOT_OFFER,
            **tracking_params,
        ),
        autopilot_offer=DEFAULT_AUTOPILOT_OFFER,
        autopilot_pricing=get_autopilot_plans(DEFAULT_AUTOPILOT_OFFER),
        canonical_url=f"{(current_app.config.get('BASE_URL') or request.url_root).rstrip('/')}{url_for('autopilot_landing')}",
    )


def render_short_form_video_editing_service():
    autopilot_pricing = get_autopilot_plans(DEFAULT_AUTOPILOT_OFFER)
    return render_template(
        "short_form_video_editing_service.html",
        locale="en",
        canonical_url="https://mintistudio.com/services/short-form-video-editing",
        autopilot_register_url=url_for(
            "video_shorts_bp.register",
            intent="autopilot",
            tier=15,
            offer=DEFAULT_AUTOPILOT_OFFER,
        ),
        free_tool_url="/tools/youtube-to-shorts",
        pricing_url=f"{url_for('video_shorts_bp.home')}#pricing",
        autopilot_pricing=autopilot_pricing,
        done_for_you_guide_url=(
            "/video_shorts/blog/done-for-you-vs-diy-video-clipping/"
        ),
        weekly_workflow_guide_url=(
            "/video_shorts/blog/weekly-shorts-workflow-for-busy-creators/"
        ),
        repurposing_guide_url=(
            "/video_shorts/blog/how-to-repurpose-long-videos-into-short-clips/"
        ),
    )


@video_shorts_bp.route("/pricing/autopilot-interest", methods=["POST"])
def capture_autopilot_interest():
    payload = request.get_json(silent=True) or request.form
    email = str((payload or {}).get("email") or "").strip().lower()
    source = str((payload or {}).get("source") or "pricing").strip() or "pricing"
    try:
        monthly_shorts = int((payload or {}).get("monthly_shorts") or 0)
        monthly_price = int((payload or {}).get("monthly_price") or 0)
        compare_price = int((payload or {}).get("compare_price") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_tier"}), 400
    valid_tiers = {
        15: (20, 50),
        30: (40, 100),
        45: (60, 150),
        60: (80, 200),
    }
    expected = valid_tiers.get(monthly_shorts)
    if not email or "@" not in email or "." not in email.rsplit("@", 1)[-1]:
        return jsonify({"ok": False, "error": "invalid_email"}), 400
    if not expected or expected[0] != monthly_price or expected[1] != compare_price:
        return jsonify({"ok": False, "error": "invalid_tier"}), 400
    conn = get_db()
    try:
        ensure_pricing_interest_schema(conn)
        conn.execute(
            """
            INSERT INTO pricing_autopilot_leads (
                email,
                monthly_shorts,
                monthly_price,
                compare_price,
                source
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            [email, monthly_shorts, monthly_price, compare_price, source],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        current_app.logger.exception(
            "Failed to capture autopilot interest email=%s monthly_shorts=%s",
            email,
            monthly_shorts,
        )
        return jsonify({"ok": False, "error": "save_failed"}), 500
    finally:
        conn.close()
    return jsonify({"ok": True})
