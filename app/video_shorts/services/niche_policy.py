from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

from app.video_shorts.config import _openai_client
from app.video_shorts.services.db import get_db, get_db_readonly, table_columns


MODEL = "gpt-4.1-mini"
SENSITIVE_DOMAINS = {"none", "health", "finance", "legal"}


class NichePolicyError(RuntimeError):
    pass


def normalize_theme(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(re.findall(r"[\w]+", text, flags=re.UNICODE))


def _json_list(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            value = []
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(
        " ".join(str(item or "").split()) for item in value if str(item or "").strip()
    ))


def _source(niche: dict[str, Any]) -> dict[str, str]:
    return {
        "name": " ".join(str(niche.get("name") or "").split()),
        "description": " ".join(str(niche.get("description") or "").split()),
        "category": " ".join(str(niche.get("category") or "").split()),
    }


def policy_source_hash(niche: dict[str, Any]) -> str:
    payload = json.dumps(_source(niche), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _derived_labels(niche: dict[str, Any]) -> list[str]:
    source = _source(niche)
    labels = [source["name"], source["category"]]
    labels.extend(
        part.strip() for part in re.split(r"[&/|,:;()]+", source["name"]) if part.strip()
    )
    return list(dict.fromkeys(label for label in labels if normalize_theme(label)))


def classify_niche_policy(niche: dict[str, Any], *, client: Any = None) -> dict[str, Any]:
    selected_client = client or _openai_client
    if selected_client is None:
        raise NichePolicyError("OpenAI client is not configured")
    source = _source(niche)
    response = selected_client.chat.completions.create(
        model=MODEL,
        temperature=0,
        max_tokens=240,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": (
                    "Classify one creator niche using only its supplied name, description and category. "
                    "Return JSON only: {\"sensitive_domain\":\"none|health|finance|legal\","
                    "\"broad_labels\":[\"...\"]}. sensitive_domain is health for medical/clinical "
                    "or wellness advice, finance for money/investment/tax advice, legal for law/legal advice, "
                    "otherwise none. broad_labels are the niche name plus obvious names, translations, "
                    "abbreviations and synonyms that would be too broad to describe a specific winning Short. "
                    "Do not include narrow subtopics, questions, claims, practices or problems. Return at most "
                    "20 concise labels in the niche's own language(s)."
                ),
            },
            {"role": "user", "content": json.dumps(source, ensure_ascii=False)},
        ],
    )
    content = response.choices[0].message.content if response.choices else "{}"
    try:
        parsed = json.loads(str(content or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise NichePolicyError("niche policy classifier returned invalid JSON") from exc
    domain = str(parsed.get("sensitive_domain") or "none").strip().casefold()
    if domain not in SENSITIVE_DOMAINS:
        raise NichePolicyError("niche policy classifier returned invalid sensitive_domain")
    labels = list(dict.fromkeys([*_derived_labels(niche), *_json_list(parsed.get("broad_labels"))]))
    return {"sensitive_domain": domain, "banned_theme_labels": labels[:30]}


def ensure_niche_policy(
    niche_id: Any, *, client: Any = None, force: bool = False,
) -> dict[str, Any]:
    conn = get_db_readonly()
    try:
        columns = table_columns(conn, "niches")
        required = {
            "sensitive_domain", "sensitive_domain_override", "pattern_banned_labels",
            "pattern_banned_labels_source_hash",
        }
        if not required.issubset(columns):
            raise NichePolicyError("niche policy migration has not been applied")
        result = conn.execute(
            """SELECT id,name,description,category,sensitive_domain,sensitive_domain_override,
                      pattern_banned_labels,pattern_banned_labels_source_hash
               FROM niches WHERE id=? LIMIT 1""",
            [niche_id],
        )
        names = [str(item[0]) for item in (result.description or [])]
        row = result.fetchone()
        if not row:
            raise NichePolicyError("unknown niche")
        niche = dict(zip(names, row))
    finally:
        conn.close()
    source_hash = policy_source_hash(niche)
    cached_labels = _json_list(niche.get("pattern_banned_labels"))
    if not force and cached_labels and str(niche.get("pattern_banned_labels_source_hash") or "") == source_hash:
        return {
            "sensitive_domain": str(niche.get("sensitive_domain") or "none"),
            "banned_theme_labels": cached_labels,
            "cached": True,
        }
    classified = classify_niche_policy(niche, client=client)
    domain = (
        str(niche.get("sensitive_domain") or "none")
        if bool(niche.get("sensitive_domain_override"))
        else classified["sensitive_domain"]
    )
    conn = get_db()
    try:
        conn.execute(
            """UPDATE niches SET sensitive_domain=?,pattern_banned_labels=?,
                      pattern_banned_labels_source_hash=? WHERE id=?""",
            [domain, json.dumps(classified["banned_theme_labels"], ensure_ascii=False), source_hash, niche_id],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {**classified, "sensitive_domain": domain, "cached": False}


def set_sensitive_domain_override(niche_id: Any, value: str, *, client: Any = None) -> dict[str, Any]:
    domain = str(value or "").strip().casefold()
    if domain == "auto":
        conn = get_db()
        try:
            conn.execute(
                "UPDATE niches SET sensitive_domain_override=FALSE WHERE id=?", [niche_id]
            )
            conn.commit()
        finally:
            conn.close()
        return ensure_niche_policy(niche_id, client=client, force=True)
    if domain not in SENSITIVE_DOMAINS:
        raise ValueError("Choose Auto, None, Health, Finance, or Legal.")
    conn = get_db()
    try:
        conn.execute(
            "UPDATE niches SET sensitive_domain=?,sensitive_domain_override=TRUE WHERE id=?",
            [domain, niche_id],
        )
        conn.commit()
    finally:
        conn.close()
    return {"sensitive_domain": domain, "cached": True}


def theme_is_broad(label: Any, banned_labels: list[str]) -> bool:
    normalized = normalize_theme(label)
    if not normalized:
        return True
    banned = {normalize_theme(item) for item in banned_labels if normalize_theme(item)}
    return normalized in banned
