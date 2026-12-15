from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import EventIn

SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password|cookie)\s*[:=]\s*)[^\s,;]+"),
    re.compile(r"\b\d{17}[\dXx]\b"),
    re.compile(r"\b1[3-9]\d{9}\b"),
    re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"),
)


def redact_text(value: str) -> str:
    text = value
    text = SECRET_PATTERNS[0].sub(r"\1[REDACTED]", text)
    text = SECRET_PATTERNS[1].sub(r"\1[REDACTED]", text)
    text = SECRET_PATTERNS[2].sub("[ID_REDACTED]", text)
    text = SECRET_PATTERNS[3].sub("[PHONE_REDACTED]", text)
    text = SECRET_PATTERNS[4].sub("[EMAIL_REDACTED]", text)
    return text


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if re.search(r"(?i)(api[_-]?key|token|secret|password|cookie|authorization)", str(key)):
                result[key] = "[REDACTED]"
            else:
                result[key] = redact(item)
        return result
    return value


RETENTION_DAYS = {"ephemeral": 1, "short": 7, "standard": 30, "important": 90, "archive": 3650}


def _filter_detail(value: Any, allowed_paths: set[tuple[str, ...]], prefix: tuple[str, ...] = ()) -> Any:
    if prefix in allowed_paths:
        return value
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            child = (*prefix, str(key))
            if child in allowed_paths:
                result[key] = item
            elif any(path[:len(child)] == child for path in allowed_paths):
                filtered = _filter_detail(item, allowed_paths, child)
                if filtered not in ({}, [], None):
                    result[key] = filtered
        return result
    if isinstance(value, list):
        return [_filter_detail(item, allowed_paths, prefix) for item in value]
    return None


def sanitize_event_fields(event: Any, allowed_fields: Any) -> dict[str, Any]:
    """Serialize an event using explicit top-level and dotted detail field permissions."""
    data = event.model_dump(mode="json") if hasattr(event, "model_dump") else dict(event)
    allowed = {str(field) for field in allowed_fields}
    if "*" in allowed:
        return data
    result = {key: value for key, value in data.items() if key != "detail" and key in allowed}
    if "detail" in allowed:
        result["detail"] = data.get("detail", {})
    else:
        paths = {tuple(field.split(".")[1:]) for field in allowed if field.startswith("detail.")}
        detail = _filter_detail(data.get("detail", {}), paths)
        if detail:
            result["detail"] = detail
    return result


def govern_event(event: "EventIn", *, now: datetime | None = None) -> "EventIn":
    """Normalize an event, remove common secrets and apply a bounded retention class."""
    data = event.model_dump()
    data["summary"] = redact_text(data["summary"])
    data["detail"] = redact(data["detail"])
    data["privacy_level"] = data.get("privacy_level") or "personal"
    data["retention_class"] = data.get("retention_class") or (
        "important" if event.level in {"error", "critical"} else "standard"
    )
    days = RETENTION_DAYS[data["retention_class"]]
    timestamp = now or datetime.now(timezone.utc)
    data["expires_at"] = (timestamp + timedelta(days=days)).isoformat()
    return event.__class__.model_validate(data)
