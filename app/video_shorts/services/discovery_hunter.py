from __future__ import annotations

import html
import ipaddress
import json
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Iterable, Optional
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4

import requests

from app.video_shorts.config import (
    DISCOVERY_WEBSITE_PLATFORM_DOMAINS,
    HUNTER_API_KEY,
    HUNTER_MONTHLY_CREDIT_LIMIT,
)
from app.video_shorts.services.db import get_db, table_columns
from app.video_shorts.services.discovery_email_priority import (
    TIER_EXCLUDED,
    enrichment_oldest_order_sql,
    enrichment_tier,
    mark_blocked_enrichment,
    refresh_enrichment_priorities,
)
from app.video_shorts.services.outreach_category_policy import load_blocked_outreach_categories


HUNTER_DOMAIN_SEARCH_URL = "https://api.hunter.io/v2/domain-search"
HUNTER_USAGE_TABLE = "discovery_hunter_usage"
HUNTER_TIMEOUT_SECONDS = 20
HUNTER_RESULT_LIMIT = 10  # Domain Search charges at most one credit for ten results.
HUNTER_MIN_CONFIDENCE = 80
HUNTER_MAX_429_RETRIES = 3
HUNTER_MIN_CALL_INTERVAL_SECONDS = max(0.0, float(os.getenv("HUNTER_MIN_CALL_INTERVAL_SECONDS", "1.1")))
HUNTER_SKIPPED_DOMAINS = frozenset(DISCOVERY_WEBSITE_PLATFORM_DOMAINS) | frozenset(
    {
        "linkedin.com", "buymeacoffee.com", "ko-fi.com", "a.co", "amzn.to",
        "pin.it", "bit.ly", "tinyurl.com", "linktr.ee", "beacons.ai",
        "stan.store", "docs.google.com", "drive.google.com", "forms.google.com",
        "youtube.com", "youtu.be", "instagram.com", "facebook.com", "tiktok.com",
        "x.com", "twitter.com", "patreon.com",
    }
)
_HUNTER_THROTTLE_LOCK = threading.Lock()
_HUNTER_LAST_CALL_AT = 0.0
GENERIC_LOCAL_PARTS = ("info", "hello", "contact")
REJECTED_LOCAL_PART_PREFIXES = (
    "support", "noreply", "no-reply", "do-not-reply", "donotreply", "abuse", "privacy",
)
URL_RE = re.compile(r"https?://[^\s<>\]\[()\"']+", re.I)
WWW_RE = re.compile(r"(?<![\w@])www\.[a-z0-9.-]+\.[a-z]{2,}(?:/[^\s<>\]\[()\"']*)?", re.I)


class HunterLimitReached(RuntimeError):
    pass


def _clean(value: Any) -> str:
    return str(value or "").strip()


def ensure_hunter_schema(conn) -> None:
    lead_columns = table_columns(conn, "discovery_leads")
    additions = {
        "hunter_attempted_at": "TIMESTAMP",
        "hunter_status": "VARCHAR",
        "hunter_candidate_email": "VARCHAR",
        "hunter_confidence": "INTEGER",
        "hunter_verification": "VARCHAR",
        "hunter_source_url": "TEXT",
    }
    for column, column_type in additions.items():
        if column not in lead_columns:
            conn.execute(f"ALTER TABLE discovery_leads ADD COLUMN {column} {column_type}")
    credit_type = "DOUBLE PRECISION" if getattr(conn, "backend_name", "") == "postgres" else "DOUBLE"
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {HUNTER_USAGE_TABLE} (
            id VARCHAR PRIMARY KEY,
            month_key VARCHAR NOT NULL,
            lead_id BIGINT,
            domain VARCHAR NOT NULL,
            credits_reserved {credit_type} NOT NULL DEFAULT 1,
            credits_used {credit_type} NOT NULL DEFAULT 0,
            status VARCHAR NOT NULL,
            error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            finished_at TIMESTAMP
        )
        """
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_discovery_hunter_usage_month ON {HUNTER_USAGE_TABLE}(month_key, created_at)"
    )


def _month_key(now: Optional[datetime] = None) -> str:
    value = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return value.strftime("%Y-%m")


def hunter_usage_status(conn, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    if not table_columns(conn, HUNTER_USAGE_TABLE):
        return {
            "month_key": _month_key(now), "calls": 0, "credits_used": 0.0,
            "credits_reserved": 0.0, "credits_guarded": 0.0, "limit": HUNTER_MONTHLY_CREDIT_LIMIT,
            "remaining": float(HUNTER_MONTHLY_CREDIT_LIMIT), "limit_reached": False,
        }
    month = _month_key(now)
    row = conn.execute(
        f"""
        SELECT COUNT(*), COALESCE(SUM(credits_used), 0),
               COALESCE(SUM(CASE WHEN status='reserved' THEN credits_reserved ELSE 0 END), 0)
        FROM {HUNTER_USAGE_TABLE}
        WHERE month_key = ?
        """,
        [month],
    ).fetchone()
    calls = int((row[0] if row else 0) or 0)
    used = float((row[1] if row else 0) or 0)
    reserved = float((row[2] if row else 0) or 0)
    guarded = used + reserved
    limit = float(HUNTER_MONTHLY_CREDIT_LIMIT)
    return {
        "month_key": month,
        "calls": calls,
        "credits_used": used,
        "credits_reserved": reserved,
        "credits_guarded": guarded,
        "limit": HUNTER_MONTHLY_CREDIT_LIMIT,
        "remaining": max(0.0, limit - guarded),
        "limit_reached": guarded >= limit if limit > 0 else True,
    }


def _reserve_hunter_credit(conn, *, lead_id: Any, domain: str) -> Optional[str]:
    ensure_hunter_schema(conn)
    if getattr(conn, "backend_name", "") == "postgres":
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('discovery_hunter_credit_guard'))")
    usage = hunter_usage_status(conn)
    if usage["limit_reached"] or usage["remaining"] < 1:
        return None
    usage_id = str(uuid4())
    conn.execute(
        f"""
        INSERT INTO {HUNTER_USAGE_TABLE}
            (id, month_key, lead_id, domain, credits_reserved, credits_used, status, created_at)
        VALUES (?, ?, ?, ?, 1, 0, 'reserved', CURRENT_TIMESTAMP)
        """,
        [usage_id, usage["month_key"], lead_id, domain],
    )
    return usage_id


def _finish_hunter_usage(conn, usage_id: str, *, status: str, credits_used: float, error: str = "") -> None:
    conn.execute(
        f"""
        UPDATE {HUNTER_USAGE_TABLE}
        SET status=?, credits_used=?, error=?, finished_at=CURRENT_TIMESTAMP
        WHERE id=?
        """,
        [status, max(0.0, float(credits_used or 0)), _clean(error)[:500], usage_id],
    )


def is_platform_domain(hostname: str, blocked_domains: Iterable[str] = HUNTER_SKIPPED_DOMAINS) -> bool:
    host = _clean(hostname).lower().rstrip(".").lstrip(".")
    if not host or host == "localhost" or "." not in host:
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return any(host == domain or host.endswith("." + domain) for domain in blocked_domains)


def normalize_real_website(value: Any) -> str:
    raw = html.unescape(_clean(value)).rstrip(".,;:)]}")
    if not raw:
        return ""
    if raw.lower().startswith("www."):
        raw = "https://" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    if is_platform_domain(parsed.hostname):
        return ""
    return parsed._replace(fragment="").geturl()


def _urls_from_description(description: Any) -> list[str]:
    text = _clean(description)
    return [*URL_RE.findall(text), *("https://" + value for value in WWW_RE.findall(text))]


def _youtube_about_links(channel_id: str, *, session=requests) -> list[str]:
    response = session.get(
        f"https://www.youtube.com/channel/{channel_id}/about",
        headers={"User-Agent": "Mozilla/5.0 (compatible; MintiStudioDiscovery/1.0)"},
        timeout=HUNTER_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    text = response.text.replace("\\u0026", "&").replace("\\/", "/")
    links: list[str] = []
    for raw_array in re.findall(r'"sameAs":(\[[^\]]*\])', text):
        try:
            values = json.loads(raw_array)
        except (TypeError, ValueError):
            continue
        for value in values:
            if isinstance(value, str) and value not in links:
                links.append(value)
    for block in re.findall(r"channelExternalLinkViewModel.{0,2200}", text):
        for encoded in re.findall(r"[?&]q=(https?%3A%2F%2F[^&\"\\]+)", block):
            value = unquote(encoded)
            if value not in links:
                links.append(value)
        for redirect_url in re.findall(r'https://www\.youtube\.com/redirect\?[^"\\]+', block):
            query_value = parse_qs(urlparse(redirect_url).query).get("q", [])
            if query_value and query_value[0] not in links:
                links.append(query_value[0])
    return links


def find_channel_website(channel_id: str, description: Any, *, session=requests) -> str:
    candidates: list[str] = []
    try:
        candidates.extend(_youtube_about_links(channel_id, session=session))
    except requests.RequestException:
        pass
    candidates.extend(_urls_from_description(description))
    for candidate in candidates:
        website = normalize_real_website(candidate)
        if website:
            return website
    return ""


def website_domain(website: str) -> str:
    hostname = (urlparse(normalize_real_website(website)).hostname or "").lower()
    return hostname[4:] if hostname.startswith("www.") else hostname


def _name_tokens(*values: Any) -> set[str]:
    text = " ".join(_clean(value) for value in values)
    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    ignored = {"dr", "doctor", "md", "phd", "official", "channel", "the", "with"}
    return {token for token in re.findall(r"[a-z]{2,}", normalized) if token not in ignored}


def _hunter_verification(item: Dict[str, Any]) -> str:
    verification = item.get("verification")
    if isinstance(verification, dict):
        return _clean(verification.get("status")).lower()
    return _clean(verification).lower()


def select_hunter_email(
    emails: Iterable[Dict[str, Any]], *, creator_name: str = "", channel_title: str = ""
) -> Optional[Dict[str, Any]]:
    target_tokens = _name_tokens(creator_name, channel_title)
    ranked: list[tuple[int, int, int, Dict[str, Any]]] = []
    for item in emails:
        if not isinstance(item, dict):
            continue
        email = _clean(item.get("value") or item.get("email")).lower()
        if "@" not in email:
            continue
        local, email_domain = email.split("@", 1)
        if is_platform_domain(email_domain):
            continue
        if any(local.startswith(prefix) for prefix in REJECTED_LOCAL_PART_PREFIXES):
            continue
        confidence = max(0, min(100, int(item.get("confidence") or 0)))
        verification = _hunter_verification(item)
        accepted = verification == "valid" or confidence >= HUNTER_MIN_CONFIDENCE
        item_type = _clean(item.get("type")).lower()
        person_tokens = _name_tokens(item.get("first_name"), item.get("last_name"), local)
        personal_match = item_type == "personal" and bool(target_tokens & person_tokens)
        generic = item_type == "generic" and local in GENERIC_LOCAL_PARTS
        if not personal_match and not generic:
            continue
        preference = 2 if personal_match else 1
        ranked.append((preference, 1 if accepted else 0, confidence, {**item, "email": email, "verification_status": verification, "accepted": accepted, "generic": generic}))
    if not ranked:
        return None
    ranked.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    return ranked[0][3]


def _throttle_hunter_call(*, sleep=time.sleep) -> None:
    global _HUNTER_LAST_CALL_AT
    with _HUNTER_THROTTLE_LOCK:
        now = time.monotonic()
        wait_seconds = max(0.0, HUNTER_MIN_CALL_INTERVAL_SECONDS - (now - _HUNTER_LAST_CALL_AT))
        if wait_seconds:
            sleep(wait_seconds)
        _HUNTER_LAST_CALL_AT = time.monotonic()


def _retry_after_seconds(value: Any, *, now: Optional[datetime] = None) -> Optional[float]:
    clean = _clean(value)
    if not clean:
        return None
    try:
        return max(0.0, float(clean))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(clean)
        current = now or datetime.now(timezone.utc)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - current).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _call_hunter_domain_search(domain: str, *, session=requests, sleep=time.sleep) -> tuple[Dict[str, Any], float]:
    for attempt in range(HUNTER_MAX_429_RETRIES + 1):
        _throttle_hunter_call(sleep=sleep)
        response = session.get(
            HUNTER_DOMAIN_SEARCH_URL,
            params={"domain": domain, "limit": HUNTER_RESULT_LIMIT},
            headers={"X-API-KEY": HUNTER_API_KEY, "Accept": "application/json"},
            timeout=HUNTER_TIMEOUT_SECONDS,
        )
        credits_used = float(response.headers.get("X-Credits-Used") or 0)
        if response.status_code != 429:
            response.raise_for_status()
            payload = response.json()
            return payload if isinstance(payload, dict) else {}, credits_used
        if attempt >= HUNTER_MAX_429_RETRIES:
            response.raise_for_status()
        retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
        sleep(retry_after if retry_after is not None else float(2 ** (attempt + 1)))
    raise RuntimeError("Hunter retry loop ended unexpectedly.")


def _mark_hunter_limit(conn, lead_id: Any) -> None:
    conn.execute(
        """
        UPDATE discovery_leads
        SET hunter_status='limit_reached', email_enrichment_error='hunter_limit_reached'
        WHERE id=? AND COALESCE(creator_email, '')=''
        """,
        [lead_id],
    )


def run_hunter_for_lead(lead_id: Any, *, session=requests) -> Dict[str, Any]:
    conn = get_db()
    try:
        ensure_hunter_schema(conn)
        row = conn.execute(
            """
            SELECT id, youtube_channel_id, channel_title, creator_name, channel_description,
                   website, creator_email, icp_fit, category
            FROM discovery_leads WHERE id=? LIMIT 1
            """,
            [lead_id],
        ).fetchone()
        if not row or row[6] or row[7] is not True:
            conn.commit()
            return {"status": "skipped", "hunter_called": False, "website_found": False}
        tier = enrichment_tier(
            category=row[8],
            channel_title=row[2],
            creator_name=row[3],
            channel_description=row[4],
            blocked_categories=load_blocked_outreach_categories(conn),
        )
        if tier == TIER_EXCLUDED:
            mark_blocked_enrichment(conn, lead_id)
            conn.execute(
                "UPDATE discovery_leads SET hunter_status='held_category' WHERE id=?",
                [lead_id],
            )
            conn.commit()
            return {"status": "held_category", "hunter_called": False, "website_found": False}
        website = normalize_real_website(row[5]) or find_channel_website(row[1], row[4], session=session)
        if website and website != _clean(row[5]):
            conn.execute("UPDATE discovery_leads SET website=? WHERE id=?", [website, lead_id])
        domain = website_domain(website)
        if not domain:
            conn.execute(
                "UPDATE discovery_leads SET hunter_status='no_website' WHERE id=?",
                [lead_id],
            )
            conn.commit()
            return {"status": "no_website", "hunter_called": False, "website_found": False}
        if not HUNTER_API_KEY:
            conn.execute("UPDATE discovery_leads SET hunter_status='not_configured' WHERE id=?", [lead_id])
            conn.commit()
            return {"status": "not_configured", "hunter_called": False, "website_found": True, "website": website}
        usage_id = _reserve_hunter_credit(conn, lead_id=lead_id, domain=domain)
        if not usage_id:
            _mark_hunter_limit(conn, lead_id)
            conn.commit()
            return {"status": "limit_reached", "hunter_called": False, "website_found": True, "website": website}
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    credits_used = 0.0
    try:
        payload, credits_used = _call_hunter_domain_search(domain, session=session)
        emails = ((payload.get("data") or {}).get("emails") or []) if isinstance(payload.get("data"), dict) else []
        selected = select_hunter_email(emails, creator_name=_clean(row[3]), channel_title=_clean(row[2]))
        status = "found_verified" if selected and selected.get("accepted") else "unverified" if selected else "not_found"
        error = ""
    except Exception as exc:
        selected = None
        status = "error"
        error = f"{type(exc).__name__}: {_clean(exc)}"[:500]

    conn = get_db()
    try:
        ensure_hunter_schema(conn)
        _finish_hunter_usage(conn, usage_id, status=status, credits_used=credits_used, error=error)
        if status == "found_verified" and selected:
            verification = _clean(selected.get("verification_status"))
            confidence = int(selected.get("confidence") or 0)
            conn.execute(
                """
                UPDATE discovery_leads
                SET creator_email=?, email_source='hunter', email_source_url=?,
                    email_confidence=?, email_validation=?, email_validation_scope='hunter',
                    email_role=?, is_generic_email=?, email_enriched_at=CURRENT_TIMESTAMP,
                    enrichment_attempted_at=COALESCE(enrichment_attempted_at, CURRENT_TIMESTAMP),
                    email_enrichment_error=NULL, status='email_enriched',
                    hunter_attempted_at=CURRENT_TIMESTAMP, hunter_status='found_verified',
                    hunter_candidate_email=NULL, hunter_confidence=?, hunter_verification=?,
                    hunter_source_url=?
                WHERE id=? AND COALESCE(creator_email, '')=''
                """,
                [
                    selected["email"], f"https://{domain}", confidence,
                    "valid" if verification == "valid" else "verified",
                    _clean(selected.get("position")), bool(selected.get("generic")),
                    confidence, verification, f"https://{domain}", lead_id,
                ],
            )
        elif status == "unverified" and selected:
            conn.execute(
                """
                UPDATE discovery_leads
                SET hunter_attempted_at=CURRENT_TIMESTAMP, hunter_status='unverified',
                    hunter_candidate_email=?, hunter_confidence=?, hunter_verification=?,
                    hunter_source_url=?, email_enrichment_error='hunter_unverified'
                WHERE id=? AND COALESCE(creator_email, '')=''
                """,
                [selected["email"], int(selected.get("confidence") or 0), _clean(selected.get("verification_status")), f"https://{domain}", lead_id],
            )
        else:
            conn.execute(
                """
                UPDATE discovery_leads
                SET hunter_attempted_at=CURRENT_TIMESTAMP, hunter_status=?,
                    hunter_candidate_email=NULL, hunter_confidence=NULL,
                    hunter_verification=NULL, hunter_source_url=?,
                    email_enrichment_error=?
                WHERE id=? AND COALESCE(creator_email, '')=''
                """,
                [status, f"https://{domain}", "hunter_error" if status == "error" else "no_email_found", lead_id],
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "status": status,
        "hunter_called": True,
        "website_found": True,
        "website": website,
        "email_found": bool(selected),
        "verified": bool(selected and selected.get("accepted")),
        "credits_used": credits_used,
        "error": error,
    }


def run_hunter_backfill() -> Dict[str, Any]:
    conn = get_db()
    try:
        ensure_hunter_schema(conn)
        refresh_enrichment_priorities(conn)
        oldest_order = enrichment_oldest_order_sql(conn)
        rows = conn.execute(
            f"""
            SELECT id
            FROM discovery_leads
            WHERE icp_fit IS TRUE
              AND COALESCE(creator_email, '')=''
              AND COALESCE(hunter_status, '') NOT IN ('found_verified', 'unverified', 'not_found')
              AND COALESCE(CAST(autopilot_lead_id AS VARCHAR), '')=''
              AND COALESCE(email_enrichment_excluded, false)=false
            ORDER BY COALESCE(email_enrichment_priority, 2) ASC,
                     {oldest_order}
            """
        ).fetchall()
        conn.commit()
    finally:
        conn.close()
    summary = {"leads_processed": 0, "websites_found": 0, "hunter_calls": 0, "emails_verified": 0, "emails_unverified": 0, "credits_used": 0.0, "limit_reached": False}
    for row in rows:
        result = run_hunter_for_lead(row[0])
        summary["leads_processed"] += 1
        summary["websites_found"] += int(bool(result.get("website_found")))
        summary["hunter_calls"] += int(bool(result.get("hunter_called")))
        summary["emails_verified"] += int(result.get("status") == "found_verified")
        summary["emails_unverified"] += int(result.get("status") == "unverified")
        summary["credits_used"] += float(result.get("credits_used") or 0)
        if result.get("status") == "limit_reached":
            summary["limit_reached"] = True
            break
    summary["credits_used"] = round(summary["credits_used"], 3)
    return summary
