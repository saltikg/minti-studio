from __future__ import annotations

from typing import Any, Mapping, Optional

from flask import has_request_context, session

from app.video_shorts.services.free_tool_analytics import is_internal_request


PENDING_CLIENT_GA4_EVENTS_SESSION_KEY = "vs_pending_client_ga4_events"
_ALLOWED_EVENT_PARAMS = {
    "sign_up": {"method"},
    "free_tool_generate": set(),
}
_ALLOWED_SIGN_UP_METHODS = {"email", "google"}


def client_ga4_events_enabled(current_user: Optional[Mapping[str, Any]] = None) -> bool:
    return bool(has_request_context() and not is_internal_request(current_user))


def _clean_event(event: object) -> dict[str, object] | None:
    if not isinstance(event, Mapping):
        return None
    name = str(event.get("name") or "").strip()
    if name not in _ALLOWED_EVENT_PARAMS:
        return None
    raw_params = event.get("params")
    params = {
        str(key): str(value).strip()
        for key, value in (raw_params.items() if isinstance(raw_params, Mapping) else [])
        if str(key) in _ALLOWED_EVENT_PARAMS[name] and str(value).strip()
    }
    if name == "sign_up" and params.get("method") not in _ALLOWED_SIGN_UP_METHODS:
        return None
    return {"name": name, "params": params}


def queue_client_ga4_event(
    name: str,
    params: Optional[Mapping[str, object]] = None,
    *,
    current_user: Optional[Mapping[str, Any]] = None,
) -> bool:
    if not client_ga4_events_enabled(current_user):
        return False
    event = _clean_event({"name": name, "params": dict(params or {})})
    if event is None:
        return False
    pending = session.get(PENDING_CLIENT_GA4_EVENTS_SESSION_KEY)
    events = list(pending) if isinstance(pending, list) else []
    events.append(event)
    session[PENDING_CLIENT_GA4_EVENTS_SESSION_KEY] = events
    session.modified = True
    return True


def pop_client_ga4_events() -> list[dict[str, object]]:
    if not has_request_context():
        return []
    pending = session.pop(PENDING_CLIENT_GA4_EVENTS_SESSION_KEY, [])
    session.modified = True
    if not isinstance(pending, list):
        return []
    return [event for item in pending if (event := _clean_event(item)) is not None]
