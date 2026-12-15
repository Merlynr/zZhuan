"""Small reusable primitives for authenticated third-party webhook ingestion.

The signature format is ``sha256=<hex HMAC>`` over
``timestamp.replay_id.raw_body``. The replay guard is intentionally injectable
so a route can replace the in-memory default with durable shared storage.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import ValidationError

from zzhuan.db import Database, EventConflictError, EventIn


class WebhookVerificationError(ValueError):
    """A webhook failed authentication, freshness, or replay checks."""


class WebhookPayloadError(ValueError):
    """A webhook body or field mapping cannot produce a valid event."""


class ReplayStore(Protocol):
    def accept_once(self, replay_key: str, expires_at: float, now: float) -> bool: ...


@dataclass
class InMemoryReplayGuard:
    """Bounded, thread-safe replay guard suitable for one-process deployments."""

    max_entries: int = 100_000
    _entries: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def accept_once(self, replay_key: str, expires_at: float, now: float) -> bool:
        with self._lock:
            expired = [key for key, expiry in self._entries.items() if expiry <= now]
            for key in expired:
                del self._entries[key]
            if replay_key in self._entries:
                return False
            if len(self._entries) >= self.max_entries:
                return False
            self._entries[replay_key] = expires_at
            return True


@dataclass(frozen=True)
class WebhookFieldMapping:
    """Map standard event fields to dot-separated paths in a JSON object."""

    field_paths: dict[str, str]
    defaults: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        allowed = set(EventIn.model_fields) - {"source"}
        invalid = set(self.field_paths) - allowed
        if invalid:
            raise ValueError(f"Unsupported or reserved event fields in mapping: {sorted(invalid)}")
        if "source" in self.defaults:
            raise ValueError("source is assigned by the trusted webhook route")
        if set(self.defaults) - allowed:
            raise ValueError("defaults contain unsupported or reserved event fields")


def signing_message(timestamp: str, replay_id: str, body: bytes) -> bytes:
    return timestamp.encode("ascii") + b"." + replay_id.encode("utf-8") + b"." + body


def sign_webhook_payload(secret: str | bytes, timestamp: str, replay_id: str, body: bytes) -> str:
    """Return the canonical SHA-256 signature header value for a request."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    digest = hmac.new(secret_bytes, signing_message(timestamp, replay_id, body), hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    *,
    secret: str | bytes,
    timestamp: str,
    replay_id: str,
    signature: str,
    body: bytes,
    replay_guard: ReplayStore,
    max_skew_seconds: int = 300,
    now: float | None = None,
) -> None:
    """Verify timestamp-bound HMAC and reject duplicate IDs within the freshness window."""
    if max_skew_seconds < 1:
        raise ValueError("max_skew_seconds must be positive")
    if not replay_id or len(replay_id) > 256 or any(ord(c) < 32 for c in replay_id):
        raise WebhookVerificationError("invalid replay ID")
    try:
        timestamp_seconds = int(timestamp)
    except (TypeError, ValueError) as exc:
        raise WebhookVerificationError("invalid timestamp") from exc
    current = time.time() if now is None else now
    if abs(current - timestamp_seconds) > max_skew_seconds:
        raise WebhookVerificationError("timestamp outside allowed window")

    supplied = signature.removeprefix("sha256=").strip().lower()
    if len(supplied) != hashlib.sha256().digest_size * 2:
        raise WebhookVerificationError("invalid signature format")
    expected = sign_webhook_payload(secret, timestamp, replay_id, body).removeprefix("sha256=")
    if not hmac.compare_digest(supplied, expected):
        raise WebhookVerificationError("signature mismatch")

    if not replay_guard.accept_once(replay_id, timestamp_seconds + max_skew_seconds, current):
        raise WebhookVerificationError("replayed request or replay guard is full")


def _lookup_path(payload: dict[str, Any], path: str) -> Any:
    value: Any = payload
    for part in path.split("."):
        if not part or not isinstance(value, dict) or part not in value:
            raise KeyError(path)
        value = value[part]
    return value


def map_webhook_event(payload: dict[str, Any], *, source: str, mapping: WebhookFieldMapping) -> EventIn:
    """Convert a verified JSON object into the shared event model."""
    values = dict(mapping.defaults)
    for event_field, path in mapping.field_paths.items():
        try:
            values[event_field] = _lookup_path(payload, path)
        except KeyError as exc:
            if event_field not in values:
                raise WebhookPayloadError(f"required mapped field is missing: {event_field}") from exc
    values["source"] = source
    if "detail" not in values:
        values["detail"] = {}
    try:
        return EventIn.model_validate(values)
    except ValidationError as exc:
        raise WebhookPayloadError("mapped webhook event is invalid") from exc


class _NamespacedReplayStore:
    def __init__(self, store: ReplayStore, namespace: str) -> None:
        self.store = store
        self.namespace = namespace

    def accept_once(self, replay_key: str, expires_at: float, now: float) -> bool:
        return self.store.accept_once(f"{self.namespace}:{replay_key}", expires_at, now)


def create_inbound_webhook_router(
    settings: Any,
    get_db: Callable[[], Database],
    govern: Callable[[EventIn, Database], EventIn | None] | None = None,
) -> APIRouter:
    """Build POST /v1/webhooks/{name} routes from trusted settings.

    The host application supplies its Database dependency and governance function
    so the route uses the same event filters and forwarding policy as REST intake.
    """
    router = APIRouter()
    configs = {config.name: config for config in settings.inbound_webhooks}
    if len(configs) != len(settings.inbound_webhooks):
        raise ValueError("Inbound webhook names must be unique")
    mappings: dict[str, WebhookFieldMapping] = {}
    for name, config in configs.items():
        try:
            mappings[name] = WebhookFieldMapping(
                field_paths=config.field_paths, defaults=config.defaults
            )
        except ValueError as exc:
            raise ValueError(f"Invalid field mapping for inbound webhook '{name}': {exc}") from exc

    @router.post("/v1/webhooks/{name}", status_code=status.HTTP_201_CREATED)
    async def receive_webhook(name: str, request: Request, response: Response) -> dict[str, Any]:
        config = configs.get(name)
        if config is None:
            raise HTTPException(status_code=404, detail="Unknown inbound webhook")
        secret = config.resolved_secret()
        if not secret:
            raise HTTPException(status_code=503, detail="Webhook signing secret is not configured")
        content_length = request.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > 1_048_576:
            raise HTTPException(status_code=413, detail="Webhook body exceeds 1 MiB")
        body = await request.body()
        if len(body) > 1_048_576:
            raise HTTPException(status_code=413, detail="Webhook body exceeds 1 MiB")
        timestamp = request.headers.get("x-webhook-timestamp", "")
        replay_id = request.headers.get("x-webhook-id", "")
        signature = request.headers.get("x-webhook-signature", "")
        db = get_db()
        try:
            event = verify_and_map_webhook(
                body,
                source=config.source,
                mapping=mappings[name],
                secret=secret,
                timestamp=timestamp,
                replay_id=replay_id,
                signature=signature,
                replay_guard=_NamespacedReplayStore(db, name),
                max_skew_seconds=config.max_skew_seconds,
            )
        except WebhookVerificationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except WebhookPayloadError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if govern is not None:
            event = govern(event, db)
            if event is None:
                return {"created": False, "dropped": True, "reason": "data rule"}
        matched_rules = settings.match_forward_rules(event.source, event.event_type, event.level)
        try:
            stored, created, deliveries_created = db.ingest_event(event, matched_rules)
        except EventConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not created:
            response.status_code = status.HTTP_200_OK
        return {
            "event": stored.model_dump(),
            "created": created,
            "deduplicated": not created,
            "deliveries_created": deliveries_created,
        }
    return router


def verify_and_map_webhook(
    body: bytes,
    *,
    source: str,
    mapping: WebhookFieldMapping,
    secret: str | bytes,
    timestamp: str,
    replay_id: str,
    signature: str,
    replay_guard: ReplayStore,
    max_skew_seconds: int = 300,
    now: float | None = None,
) -> EventIn:
    """Authenticate raw bytes before parsing and mapping their JSON payload."""
    verify_webhook_signature(
        secret=secret, timestamp=timestamp, replay_id=replay_id, signature=signature,
        body=body, replay_guard=replay_guard, max_skew_seconds=max_skew_seconds, now=now,
    )
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WebhookPayloadError("body must contain valid JSON") from exc
    if not isinstance(payload, dict):
        raise WebhookPayloadError("webhook JSON root must be an object")
    return map_webhook_event(payload, source=source, mapping=mapping)
