from __future__ import annotations

import base64
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from PIL import Image, ImageOps

from app.video_shorts.config import _openai_client
from app.video_shorts.services.db import get_db, get_db_readonly


MODEL = "gpt-4.1-mini"
CACHE_DAYS = 30


class NicheVisualEvidenceError(RuntimeError):
    pass


def _usage_cost(response: Any) -> float:
    usage = response.usage
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or getattr(usage, "output_tokens", 0) or 0)
    return (input_tokens * 0.40 + output_tokens * 1.60) / 1_000_000


def _download(url: str, *, timeout: float = 12.0) -> Image.Image | None:
    if not str(url or "").startswith("https://"):
        return None
    try:
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        image = Image.open(io.BytesIO(response.content))
        image.load()
        return image.convert("RGB")
    except Exception:
        return None


def _data_url(image: Image.Image, size: tuple[int, int]) -> str:
    output = io.BytesIO()
    ImageOps.fit(image, size, method=Image.Resampling.LANCZOS).save(
        output, format="JPEG", quality=82, optimize=True,
    )
    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _thumbnail_collage(urls: list[str]) -> Image.Image | None:
    images = [image for image in (_download(url) for url in urls[:6]) if image is not None]
    if not images:
        return None
    cell = (320, 180)
    canvas = Image.new("RGB", (cell[0] * 3, cell[1] * 2), "white")
    for index, image in enumerate(images[:6]):
        canvas.paste(
            ImageOps.fit(image, cell, method=Image.Resampling.LANCZOS),
            ((index % 3) * cell[0], (index // 3) * cell[1]),
        )
    return canvas


def _cached(channel_id: str) -> dict[str, Any] | None:
    conn = get_db_readonly()
    try:
        row = conn.execute(
            """SELECT summary_json,model,cost_usd,refreshed_at,expires_at
                 FROM niche_channel_visual_evidence
                WHERE youtube_channel_id=? AND expires_at>CURRENT_TIMESTAMP""",
            [channel_id],
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    payload = row[0] if isinstance(row[0], dict) else json.loads(row[0] or "{}")
    return {
        "summary": payload, "model": str(row[1] or ""), "cost_usd": 0.0,
        "source_cost_usd": float(row[2] or 0), "refreshed_at": row[3],
        "expires_at": row[4], "cached": True,
    }


def visual_evidence(channel: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    channel_id = str(channel.get("channel_id") or "").strip()
    if not channel_id:
        raise NicheVisualEvidenceError("Channel ID is required for visual evidence.")
    if not force:
        cached = _cached(channel_id)
        if cached:
            return cached
    if _openai_client is None:
        raise NicheVisualEvidenceError("OpenAI is not configured.")
    banner = _download(str(channel.get("banner_url") or ""))
    avatar = _download(str(channel.get("avatar_url") or ""))
    collage = _thumbnail_collage([
        str(item.get("thumbnail_url") or "") for item in (channel.get("uploads") or [])
    ])
    images = [("channel banner", banner, (1060, 176)), ("channel avatar", avatar, (256, 256)),
              ("latest six video thumbnails", collage, (960, 360))]
    content: list[dict[str, Any]] = [{
        "type": "text",
        "text": (
            "Review the supplied YouTube channel visuals without assuming any particular niche. Return JSON only: "
            '{"banner_tagline_text":"visible words or empty","presenter_type":"individual|team|brand|mixed|unclear",'
            '"apparent_target_audience":"concise audience description","commercial_signals":["signal"],'
            '"commercial_intensity":"none|light|moderate|heavy","summary":"one concise evidence summary"}. '
            "Describe only visible evidence. Product packaging, storefront language, repeated product shots, ads, "
            "sponsor-heavy thumbnails, and press badges are commercial signals. Do not decide niche membership."
        ),
    }]
    for label, image, size in images:
        if image is not None:
            content.extend([
                {"type": "text", "text": label},
                {"type": "image_url", "image_url": {"url": _data_url(image, size), "detail": "low"}},
            ])
    if len(content) == 1:
        summary = {
            "banner_tagline_text": "", "presenter_type": "unclear",
            "apparent_target_audience": "Visual assets unavailable.", "commercial_signals": [],
            "commercial_intensity": "none", "summary": "No visual evidence was available.",
        }
        model, cost = "unavailable", 0.0
    else:
        response = _openai_client.chat.completions.create(
            model=MODEL, temperature=0, max_tokens=450,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": content}],
        )
        try:
            summary = json.loads(response.choices[0].message.content or "{}")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise NicheVisualEvidenceError("Vision model returned invalid JSON.") from exc
        model, cost = MODEL, _usage_cost(response)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=CACHE_DAYS)
    conn = get_db()
    try:
        json_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""INSERT INTO niche_channel_visual_evidence
                (youtube_channel_id,summary_json,model,cost_usd,refreshed_at,expires_at)
                VALUES (?,{json_sql},?,?,?,?)
                ON CONFLICT(youtube_channel_id) DO UPDATE SET summary_json=EXCLUDED.summary_json,
                  model=EXCLUDED.model,cost_usd=EXCLUDED.cost_usd,
                  refreshed_at=EXCLUDED.refreshed_at,expires_at=EXCLUDED.expires_at""",
            [channel_id, json.dumps(summary), model, cost, now, expires],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "summary": summary, "model": model, "cost_usd": cost,
        "source_cost_usd": cost, "refreshed_at": now, "expires_at": expires, "cached": False,
    }
