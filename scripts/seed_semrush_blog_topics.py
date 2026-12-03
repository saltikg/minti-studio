#!/home/ubuntu/apps/minti_studio/.venv/bin/python
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.video_shorts.services.db import get_db  # noqa: E402


SEEDS: tuple[dict[str, str], ...] = (
    {
        "title": "How Long Can YouTube Shorts Be? 2026 Limits and the Length That Works",
        "primary_keyword": "how long can youtube shorts be",
        "brief": (
            "Answer first in one sentence: up to 3 minutes for vertical or square videos uploaded on or after October 15, 2024 "
            "(before that, 60 seconds). No official minimum. Then: max vs ideal length; for talking-head creators, one idea per "
            "Short, ending when the point ends; longer only if the story holds attention. How to choose clip length when cutting from "
            "a long video. Minti link: Minti picks complete moments from long videos so each Short makes one point. Also use naturally: "
            '"youtube shorts length", "youtube shorts maximum length". '
            "Source: https://support.google.com/youtube/answer/15424877"
        ),
    },
    {
        "title": "Best Time to Post YouTube Shorts (and Why Consistency Matters More)",
        "primary_keyword": "best time to post youtube shorts",
        "brief": (
            "No universal best time; any study figure would be a generalization, so do not quote one. Show how to find your own: "
            'YouTube Studio > Analytics > Audience > "When your viewers are on YouTube". Shorts are recommended to people beyond '
            "your subscribers, so timing matters less than posting steadily. Suggest a 2–4 week test with fixed slots, then compare. "
            "How to schedule in YouTube Studio. Minti link: schedule Shorts in advance so they go out on time, or let Minti's "
            "done-for-you service post them weekly."
        ),
    },
    {
        "title": "YouTube Shorts Ideas for Educators, Coaches and Experts: 20 Ideas From Videos You Already Have",
        "primary_keyword": "youtube shorts ideas",
        "brief": (
            "For talking-head creators. Each idea maps to a type of moment inside a long video (a myth you correct, a 3-step answer, "
            "a common mistake, a client question, a strong opinion, a quick definition, a before/after story...). Give 20 ideas in "
            "groups, each with a one-line example. Close with: your long videos already contain these moments; Minti's free YouTube "
            "clip maker finds them (/tools/youtube-to-shorts)."
        ),
    },
    {
        "title": "YouTube Shorts Monetization in 2026: How Shorts Pay and What Changes in 2027",
        "primary_keyword": "youtube shorts monetization",
        "brief": (
            "Facts to use exactly: today YPP ad revenue needs 1,000 subscribers plus either 4,000 valid public watch hours in 12 months "
            "or 10 million valid public Shorts views in 90 days. Shorts ad revenue goes into a Creator Pool (after music licensing costs); "
            "creators keep 45% of what is allocated to them. Fan funding tier: 500 subscribers, 3 uploads in 90 days, and 3,000 watch "
            "hours or 3 million Shorts views. From February 1, 2027: new applicants need 8,000 watch hours or 20 million Shorts views; "
            "to earn Shorts revenue a channel must keep 10 million qualified Shorts views in the last 90 days (existing YPP members stay "
            "in the program). Do not quote RPM numbers. Angle for experts: Shorts ad revenue is small; the bigger value is reach that "
            'brings clients, students and long-form viewers. Also answer "how much does youtube pay for shorts". Sources: '
            "https://blog.youtube/news-and-events/youtube-partner-program-updates-2027-new-opportunities-earn/ and "
            "https://support.google.com/youtube/answer/72857"
        ),
    },
    {
        "title": "YouTube Shorts Thumbnail: How to Set One and Does It Matter?",
        "primary_keyword": "youtube shorts thumbnail",
        "brief": (
            "Thumbnails show where Shorts appear outside the Shorts feed (search, channel page, home, subscriptions); in the feed the "
            "video plays directly. Ways to set one: pick a frame at upload; custom image upload in YouTube Studio on desktop (Content > "
            "Shorts > Thumbnail > Upload file) — rolled out first to YPP creators in July 2026 and now described for verified accounts, "
            "so tell readers to check their own Studio. Use a 9:16 image; a 16:9 image on a vertical video can be replaced by an "
            "auto-generated thumbnail on some pages. Tips: one clear promise the first seconds deliver, big readable text, face if relevant. "
            "Minti link: Minti creates Shorts covers for you. Source: https://support.google.com/youtube/answer/72431"
        ),
    },
)


def _normalized(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _published_keyword_match(conn, keyword: str) -> str | None:
    topic = conn.execute(
        """
        SELECT title
        FROM blog_topics
        WHERE status = 'published'
          AND LOWER(primary_keyword) = LOWER(?)
        LIMIT 1
        """,
        [keyword],
    ).fetchone()
    if topic:
        return str(topic[0])
    needle = _normalized(keyword)
    rows = conn.execute(
        """
        SELECT title, slug, meta_title
        FROM blog_articles
        WHERE status = 'published'
        """
    ).fetchall()
    for title, slug, meta_title in rows:
        if any(needle in _normalized(value) for value in (title, slug, meta_title)):
            return str(title or slug)
    return None


def seed_semrush_topics(conn) -> dict[str, list[dict[str, Any]]]:
    seeded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for seed in SEEDS:
        keyword = seed["primary_keyword"]
        published_match = _published_keyword_match(conn, keyword)
        if published_match:
            skipped.append({"keyword": keyword, "reason": f"published article already targets keyword: {published_match}"})
            continue
        existing = conn.execute(
            """
            SELECT id, status, title, source_type
            FROM blog_topics
            WHERE LOWER(primary_keyword) = LOWER(?)
              AND status IN ('queued', 'in_production', 'draft_ready', 'published')
            ORDER BY id
            LIMIT 1
            """,
            [keyword],
        ).fetchone()
        if existing:
            topic_id, status, existing_title, source_type = existing
            if status != "queued":
                skipped.append(
                    {
                        "keyword": keyword,
                        "reason": f"active topic {int(topic_id)} ({status}) cannot be reseeded safely: {existing_title}",
                    }
                )
                continue
            conn.execute(
                """
                UPDATE blog_topics
                SET title = ?,
                    category = 'craft',
                    intent = 'informational',
                    source_type = 'semrush',
                    source_name = 'Semrush',
                    source_url = ?,
                    source_title = ?,
                    fit_score = 95,
                    judge_reason = 'keyword-targeted Semrush seed',
                    brief = ?,
                    cluster_slug = 'general'
                WHERE id = ?
                  AND status = 'queued'
                """,
                [
                    seed["title"],
                    f"semrush://{keyword.replace(' ', '-')}",
                    seed["title"],
                    seed["brief"],
                    int(topic_id),
                ],
            )
            action = "already_seeded" if source_type == "semrush" and existing_title == seed["title"] else "updated_queued_topic"
            seeded.append({"id": int(topic_id), "action": action, "keyword": keyword, "title": seed["title"]})
            continue
        row = conn.execute(
            """
            INSERT INTO blog_topics (
                title, primary_keyword, category, intent, source_type, source_name,
                source_url, source_title, fit_score, status, judge_reason, brief, cluster_slug
            )
            VALUES (?, ?, 'craft', 'informational', 'semrush', 'Semrush', ?, ?, 95, 'queued',
                    'keyword-targeted Semrush seed', ?, 'general')
            ON CONFLICT (primary_keyword)
                WHERE status IN ('queued', 'in_production', 'draft_ready', 'published')
                  AND primary_keyword IS NOT NULL
                DO NOTHING
            RETURNING id
            """,
            [
                seed["title"],
                keyword,
                f"semrush://{keyword.replace(' ', '-')}",
                seed["title"],
                seed["brief"],
            ],
        ).fetchone()
        if row:
            seeded.append({"id": int(row[0]), "action": "inserted", "keyword": keyword, "title": seed["title"]})
        else:
            existing = conn.execute(
                """
                SELECT id, status, title
                FROM blog_topics
                WHERE LOWER(primary_keyword) = LOWER(?)
                  AND status IN ('queued', 'in_production', 'draft_ready', 'published')
                ORDER BY id
                LIMIT 1
                """,
                [keyword],
            ).fetchone()
            reason = "active topic already uses keyword"
            if existing:
                reason = f"active topic {int(existing[0])} ({existing[1]}): {existing[2]}"
            skipped.append({"keyword": keyword, "reason": reason})
    return {"seeded": seeded, "skipped": skipped}


def main() -> int:
    conn = get_db()
    try:
        result = seed_semrush_topics(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
