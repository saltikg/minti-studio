from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone
from html import unescape
from typing import Any
from urllib.parse import urlparse

from flask import abort, current_app, redirect, render_template, request, url_for

from app.video_shorts import video_shorts_bp
from app.video_shorts.services.blog_articles import (
    compute_reading_time_minutes,
    ensure_default_blog_articles_seeded,
    get_published_blog_article_by_slug,
    increment_blog_article_view_count,
    list_published_blog_articles,
)
from app.video_shorts.services.blog_markdown import render_markdown


OLD_AI_CLIPPING_COMPARISON_SLUG = "best-ai-video-clipping-tools-2026"
AI_CLIPPING_COMPARISON_SLUG = "best-opusclip-alternatives-for-busy-experts-who-need-less-clipping-work"
OLD_DOCTORS_SHORTS_GUIDE_SLUG = "youtube-shorts-for-doctors-practical-guide-educational-clips-without-extra-admin"
DOCTORS_SHORTS_GUIDE_SLUG = "youtube-shorts-for-doctors-guide"


def _base_url() -> str:
    return (current_app.config.get("BASE_URL") or request.url_root).rstrip("/")


def _absolute_url(path: str) -> str:
    parsed = urlparse(str(path or ""))
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return str(path)
    return f"{_base_url()}{path}"


def _iso_utc(value: Any) -> str:
    if not value:
        return ""
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.replace(microsecond=0).isoformat()


def _heading_anchor(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-") or "section"


def _add_h2_anchors(content_html: str) -> tuple[str, list[dict[str, str]]]:
    toc: list[dict[str, str]] = []
    used_ids: set[str] = set()

    def replace_heading(match: re.Match[str]) -> str:
        attrs = match.group("attrs")
        body = match.group("body")
        title = unescape(re.sub(r"<[^>]+>", "", body)).strip()
        existing_id = re.search(r'\bid=["\']([^"\']+)["\']', attrs, flags=re.IGNORECASE)
        base_id = existing_id.group(1) if existing_id else _heading_anchor(title)
        anchor = base_id
        suffix = 2
        while anchor in used_ids:
            anchor = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(anchor)
        toc.append({"id": anchor, "title": title})
        if existing_id:
            attrs = re.sub(
                r'\bid=["\'][^"\']+["\']',
                f'id="{anchor}"',
                attrs,
                count=1,
                flags=re.IGNORECASE,
            )
        else:
            attrs = f'{attrs} id="{anchor}"'
        return f"<h2{attrs}>{body}</h2>"

    rendered = re.sub(
        r"<h2(?P<attrs>[^>]*)>(?P<body>.*?)</h2>",
        replace_heading,
        content_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return rendered, toc


def _serialize_article(article: dict[str, Any]) -> dict[str, Any]:
    article = dict(article)
    article["reading_time"] = compute_reading_time_minutes(article.get("content"))
    published_at = article["published_at"]
    updated_at = article.get("content_updated_at") or article.get("updated_at")
    article["published_on_iso"] = _iso_utc(published_at)
    article["updated_at_iso"] = _iso_utc(updated_at) or article["published_on_iso"]
    article["published_on_display"] = (
        f"{published_at.strftime('%B')} {published_at.day}, {published_at.year}" if published_at else ""
    )
    updated_date = updated_at.date() if updated_at else None
    published_date = published_at.date() if published_at else None
    article["updated_on_display"] = (
        f"{updated_at.strftime('%B')} {updated_at.day}, {updated_at.year}"
        if updated_at and updated_date != published_date
        else ""
    )
    article["url"] = url_for("video_shorts_bp.blog_article", slug=article["slug"])
    article["canonical_url"] = _absolute_url(article["url"])
    article["cover_image_absolute_url"] = (
        _absolute_url(article["cover_image_url"]) if article.get("cover_image_url") else ""
    )
    content_html = render_markdown(article.get("content") or "")
    article["content_html"], article["table_of_contents"] = _add_h2_anchors(content_html)
    return article


def _article_json_ld(article: dict[str, Any]) -> str:
    payload = {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": article["title"],
        "description": article["meta_description"] or article["summary"],
        "datePublished": article["published_on_iso"],
        "dateModified": article["updated_at_iso"],
        "author": {
            "@type": "Organization",
            "name": article["author_name"],
        },
        "publisher": {
            "@type": "Organization",
            "name": "Minti Studio",
            "url": _absolute_url(url_for("video_shorts_bp.home")),
        },
        "mainEntityOfPage": article["canonical_url"],
        "url": article["canonical_url"],
    }
    if article.get("cover_image_url"):
        payload["image"] = [article["cover_image_absolute_url"]]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _faq_json_ld(article: dict[str, Any]) -> str | None:
    faq = [
        item
        for item in (article.get("faq") or [])
        if isinstance(item, dict) and str(item.get("question") or "").strip() and str(item.get("answer") or "").strip()
    ]
    if not faq:
        return None
    payload = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": str(item["question"]).strip(),
                "acceptedAnswer": {
                    "@type": "Answer",
                    "text": str(item["answer"]).strip(),
                },
            }
            for item in faq
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


# TODO: No sitemap.xml integration point exists in the current app yet.
# Add published blog_articles once a sitemap route/module is introduced.


@video_shorts_bp.route("/blog/", methods=["GET"])
def blog_index():
    ensure_default_blog_articles_seeded()
    articles = [_serialize_article(article) for article in list_published_blog_articles()]
    canonical_url = _absolute_url(url_for("video_shorts_bp.blog_index"))
    return render_template(
        "vs_blog_index.html",
        articles=articles,
        canonical_url=canonical_url,
        meta_title="Minti Studio Blog | Shorts workflow, scheduling, and publishing tips",
        meta_description=(
            "Actionable guides on turning long videos into Shorts, scheduling releases, and building a more consistent short-form publishing workflow."
        ),
    )


@video_shorts_bp.get(f"/blog/{OLD_AI_CLIPPING_COMPARISON_SLUG}/")
def legacy_ai_clipping_comparison_redirect():
    return redirect(
        url_for("video_shorts_bp.blog_article", slug=AI_CLIPPING_COMPARISON_SLUG),
        code=301,
    )


@video_shorts_bp.get(f"/blog/{OLD_DOCTORS_SHORTS_GUIDE_SLUG}/")
def legacy_doctors_shorts_guide_redirect():
    return redirect(
        url_for("video_shorts_bp.blog_article", slug=DOCTORS_SHORTS_GUIDE_SLUG),
        code=301,
    )


@video_shorts_bp.route("/blog/<slug>/", methods=["GET"])
def blog_article(slug: str):
    ensure_default_blog_articles_seeded()
    article = get_published_blog_article_by_slug(slug)
    if not article:
        abort(404)
    article = _serialize_article(article)
    increment_blog_article_view_count(article["id"])
    article["view_count"] = int(article.get("view_count") or 0) + 1
    related_articles = [
        _serialize_article(candidate)
        for candidate in list_published_blog_articles(limit=3)
        if candidate["slug"] != slug
    ][:2]
    return render_template(
        "vs_blog_article.html",
        article=article,
        related_articles=related_articles,
        canonical_url=article["canonical_url"],
        meta_title=article.get("meta_title") or f"{article['title']} | Minti Studio Blog",
        meta_description=article.get("meta_description") or article["summary"],
        article_json_ld=_article_json_ld(article),
        faq_json_ld=_faq_json_ld(article),
    )
