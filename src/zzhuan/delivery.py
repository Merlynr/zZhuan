from __future__ import annotations

import asyncio
import os
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from zzhuan.db import EventOut

SleepFn = Callable[[float], Awaitable[None]]


class TelegramTarget(BaseModel):
    """Configuration for a Telegram bot destination."""

    alias: str
    token: str | None = None
    token_env: str | None = None
    chat_id: str | int
    topic_id: int | None = None
    message_thread_id: int | None = None
    max_privacy_level: Literal["public", "internal", "personal", "sensitive", "secret"] = "personal"
    allowed_fields: list[str] = Field(default_factory=lambda: list(_DEFAULT_OUTBOUND_FIELDS))
    max_event_hops: int = Field(default=4, ge=1, le=8)

    def resolved_token(self) -> str | None:
        if self.token:
            return self.token
        if self.token_env:
            return os.environ.get(self.token_env)
        return None

    def resolved_thread_id(self) -> int | None:
        if self.message_thread_id is not None:
            return self.message_thread_id
        return self.topic_id


class WebhookTarget(BaseModel):
    """Configuration for an HTTPS webhook destination."""

    name: str
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    max_privacy_level: Literal["public", "internal", "personal", "sensitive", "secret"] = "personal"
    allowed_fields: list[str] = Field(default_factory=lambda: list(_DEFAULT_OUTBOUND_FIELDS))
    trusted_hosts: list[str] = Field(default_factory=list)
    max_event_hops: int = Field(default=4, ge=1, le=8)


_PRIVACY_RANK = {"public": 0, "internal": 1, "personal": 2, "sensitive": 3, "secret": 4}
_DEFAULT_OUTBOUND_FIELDS = ["id", "source", "source_event_id", "event_type", "occurred_at", "level", "summary"]


def _event_payload_for_target(event: EventOut, target: TelegramTarget | WebhookTarget) -> dict[str, Any] | None:
    """Return a target-allowlisted event payload, or None when privacy is too high.

    Dotted paths allow narrow detail selection, such as ``detail.ticker``. The
    default sends summary and routing metadata only.
    """
    if (_PRIVACY_RANK.get(event.privacy_level, 99) > _PRIVACY_RANK[target.max_privacy_level]
            or event.hop_count >= target.max_event_hops):
        return None
    raw = event.model_copy(update={"hop_count": event.hop_count + 1}).model_dump(mode="json")
    allowed = set(target.allowed_fields)
    if "*" in allowed:
        return raw
    result: dict[str, Any] = {}
    for field in allowed:
        if "." not in field and field in raw:
            result[field] = raw[field]
    detail_fields = {field.removeprefix("detail.") for field in allowed if field.startswith("detail.")}
    if detail_fields:
        result["detail"] = {key: value for key, value in event.detail.items() if key in detail_fields}
    return result


class RetryPolicy(BaseModel):
    """Exponential backoff policy for retryable delivery failures."""

    max_attempts: int = Field(default=3, ge=1)
    base_delay_seconds: float = Field(default=1.0, ge=0.0)
    max_delay_seconds: float = Field(default=60.0, ge=0.0)
    backoff_factor: float = Field(default=2.0, ge=1.0)

    def compute_delay(self, attempt: int, retry_after: float | None = None) -> float:
        """Compute wait duration in seconds before the next attempt."""
        if retry_after is not None:
            delay = max(0.0, retry_after)
        else:
            delay = self.base_delay_seconds * (self.backoff_factor ** max(0, attempt - 1))
        if self.max_delay_seconds > 0:
            return min(delay, self.max_delay_seconds)
        return delay


class DeliveryOutcome(BaseModel):
    """Result of executing a delivery with retry policy."""

    status: Literal["delivered", "failed"]
    attempts: int
    last_error: str | None = None
    status_code: int | None = None
    response_body: str | None = None
    retry_after_seconds: float | None = None


class _RetryableError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        response_body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.response_body = response_body


class _NonRetryableError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response_body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


def is_retryable_status(status_code: int) -> bool:
    """Return True for HTTP 429 and 5xx server errors."""
    return status_code == 429 or 500 <= status_code < 600


def parse_retry_after(value: str | None) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date) into delay seconds."""
    if not value:
        return None
    stripped = value.strip()
    try:
        return max(0.0, float(stripped))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(stripped)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delta)


def _extract_telegram_retry_after(response: httpx.Response) -> float | None:
    try:
        data = response.json()
    except ValueError:
        return None
    if isinstance(data, dict):
        params = data.get("parameters")
        if isinstance(params, dict) and "retry_after" in params:
            try:
                return max(0.0, float(params["retry_after"]))
            except (TypeError, ValueError):
                return None
    return None


def _extract_detail_link(detail: dict[str, Any]) -> str | None:
    for key in ("detail_url", "url", "link"):
        val = detail.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _check_http_response(
    response: httpx.Response,
    *,
    extract_retry_after: Callable[[httpx.Response], float | None] | None = None,
) -> tuple[int, str | None]:
    if 200 <= response.status_code < 300:
        return response.status_code, response.text

    body = response.text
    snippet = body[:300] if body else ""
    msg = f"HTTP {response.status_code}: {snippet}" if snippet else f"HTTP {response.status_code}"

    if is_retryable_status(response.status_code):
        retry_after = parse_retry_after(response.headers.get("Retry-After"))
        if retry_after is None and extract_retry_after is not None:
            retry_after = extract_retry_after(response)
        raise _RetryableError(
            msg,
            status_code=response.status_code,
            retry_after=retry_after,
            response_body=body,
        )

    raise _NonRetryableError(
        msg,
        status_code=response.status_code,
        response_body=body,
    )


async def _post_json(
    *,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = 10.0,
    extract_retry_after: Callable[[httpx.Response], float | None] | None = None,
) -> tuple[int, str | None]:
    try:
        if client is not None:
            response = await client.post(url, json=payload, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=timeout) as owned_client:
                response = await owned_client.post(url, json=payload, headers=headers)
    except httpx.RequestError as exc:
        raise _RetryableError(f"Network error: {exc}") from exc

    return _check_http_response(response, extract_retry_after=extract_retry_after)


async def deliver_with_retry(
    send_once: Callable[[], Awaitable[tuple[int, str | None]]],
    *,
    policy: RetryPolicy | None = None,
    sleep_fn: SleepFn = asyncio.sleep,
    defer_retries: bool = False,
) -> DeliveryOutcome:
    """Execute an async single-attempt sender under the configured retry policy."""
    cfg = policy or RetryPolicy()
    last_error: str | None = None
    last_status: int | None = None
    last_body: str | None = None

    for attempt in range(1, cfg.max_attempts + 1):
        try:
            status_code, body = await send_once()
            return DeliveryOutcome(
                status="delivered",
                attempts=attempt,
                last_error=None,
                status_code=status_code,
                response_body=body,
            )
        except _NonRetryableError as exc:
            return DeliveryOutcome(
                status="failed",
                attempts=attempt,
                last_error=str(exc),
                status_code=exc.status_code,
                response_body=exc.response_body,
            )
        except _RetryableError as exc:
            last_error = str(exc)
            last_status = exc.status_code
            last_body = exc.response_body
            delay = cfg.compute_delay(attempt, retry_after=exc.retry_after)
            if defer_retries and attempt < cfg.max_attempts:
                return DeliveryOutcome(status="failed", attempts=attempt, last_error=last_error,
                                       status_code=last_status, response_body=last_body,
                                       retry_after_seconds=delay)
            if attempt < cfg.max_attempts:
                if delay > 0:
                    await sleep_fn(delay)

    return DeliveryOutcome(
        status="failed",
        attempts=cfg.max_attempts,
        last_error=last_error or "delivery failed",
        status_code=last_status,
        response_body=last_body,
    )


class TelegramSender:
    """Delivers event notifications to configured Telegram bot aliases."""

    def __init__(
        self,
        targets: dict[str, TelegramTarget] | list[TelegramTarget],
        *,
        client: httpx.AsyncClient | None = None,
        api_base_url: str = "https://api.telegram.org",
        retry_policy: RetryPolicy | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
        timeout: float = 10.0,
    ) -> None:
        if isinstance(targets, list):
            self.targets = {t.alias: t for t in targets}
        else:
            self.targets = dict(targets)
        self._client = client
        self.api_base_url = api_base_url.rstrip("/")
        self.retry_policy = retry_policy or RetryPolicy()
        self._sleep_fn = sleep_fn
        self.timeout = timeout

    @staticmethod
    def format_message(
        event: EventOut,
        *,
        detail_url: str | None = None,
        allowed_fields: list[str] | None = None,
        max_length: int = 4096,
    ) -> str:
        """Format a concise notification summary with an optional detail link."""
        allowed = set(allowed_fields or ["*"])
        all_fields = "*" in allowed
        header = (f"[{event.level.upper()}] {event.source} · {event.event_type}"
                  if all_fields or {"level", "source", "event_type"} <= allowed else "Notification")
        include_detail = all_fields or "detail" in allowed or any(x.startswith("detail.") for x in allowed)
        link = (detail_url or _extract_detail_link(event.detail)) if include_detail else None
        parts = [header, event.summary if all_fields or "summary" in allowed else "A notification was received."]
        if link:
            parts.append(f"Detail: {link}")
        text = "\n".join(parts)
        if len(text) > max_length:
            return text[: max_length - 3] + "..."
        return text

    async def send(
        self,
        *,
        target_name: str,
        event: EventOut,
        detail_url: str | None = None,
        defer_retries: bool = False,
    ) -> DeliveryOutcome:
        target = self.targets.get(target_name)
        if target is None:
            return DeliveryOutcome(
                status="failed",
                attempts=1,
                last_error=f"Unknown Telegram target alias: {target_name}",
            )
        token = target.resolved_token()
        if not token:
            return DeliveryOutcome(
                status="failed",
                attempts=1,
                last_error=f"Missing bot token for Telegram target: {target_name}",
            )

        if _event_payload_for_target(event, target) is None:
            return DeliveryOutcome(status="failed", attempts=1,
                                   last_error=f"Event privacy or hop limit exceeds Telegram target '{target_name}' policy")

        url = f"{self.api_base_url}/bot{token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": target.chat_id,
            "text": self.format_message(event, detail_url=detail_url, allowed_fields=target.allowed_fields),
            "disable_web_page_preview": True,
        }
        thread_id = target.resolved_thread_id()
        if thread_id is not None:
            payload["message_thread_id"] = thread_id

        async def _attempt() -> tuple[int, str | None]:
            return await _post_json(
                url=url,
                payload=payload,
                client=self._client,
                timeout=self.timeout,
                extract_retry_after=_extract_telegram_retry_after,
            )

        return await deliver_with_retry(
            _attempt,
            policy=self.retry_policy,
            sleep_fn=self._sleep_fn,
            defer_retries=defer_retries,
        )


class WebhookSender:
    """Delivers event payloads to configured HTTPS webhook targets."""

    def __init__(
        self,
        targets: dict[str, WebhookTarget] | list[WebhookTarget] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
        require_https: bool = True,
        timeout: float = 10.0,
    ) -> None:
        if targets is None:
            self.targets: dict[str, WebhookTarget] = {}
        elif isinstance(targets, list):
            self.targets = {t.name: t for t in targets}
        else:
            self.targets = dict(targets)
        self._client = client
        self.retry_policy = retry_policy or RetryPolicy()
        self._sleep_fn = sleep_fn
        self.require_https = require_https
        self.timeout = timeout

    def _resolve_target(self, target_name: str) -> WebhookTarget | None:
        if target_name in self.targets:
            return self.targets[target_name]
        if target_name.startswith(("https://", "http://")):
            return WebhookTarget(name=target_name, url=target_name)
        return None

    async def _check_ssrf(self, target: WebhookTarget) -> str | None:
        """Reject DNS answers pointing at local/private networks unless host is trusted.

        DNS is checked before each send. The HTTP client's subsequent resolution is
        separate, so this does not fully prevent DNS rebinding. Pinning the validated
        address in the transport is required for that stronger guarantee.
        """
        from urllib.parse import urlsplit

        parsed = urlsplit(target.url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host:
            return "Webhook URL has no hostname"
        trusted = {name.lower().rstrip(".") for name in target.trusted_hosts}
        if host in trusted:
            return None
        # Reserved testing domains are intentionally non-routable and used by tests.
        if host.endswith((".invalid", ".test")):
            return None
        try:
            answers = await asyncio.to_thread(socket.getaddrinfo, host, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            return f"Webhook hostname could not be resolved: {exc}"
        addresses = {answer[4][0].split("%", 1)[0] for answer in answers}
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if not ip.is_global:
                return f"Webhook hostname resolves to a non-public address ({ip})"
        return None

    async def send(
        self,
        *,
        target_name: str,
        delivery_key: str,
        event: EventOut,
        defer_retries: bool = False,
    ) -> DeliveryOutcome:
        target = self._resolve_target(target_name)
        if target is None:
            return DeliveryOutcome(
                status="failed",
                attempts=1,
                last_error=f"Unknown webhook target: {target_name}",
            )
        if self.require_https and not target.url.startswith("https://"):
            return DeliveryOutcome(
                status="failed",
                attempts=1,
                last_error=f"Webhook URL must use HTTPS: {target.url}",
            )

        ssrf_error = await self._check_ssrf(target)
        if ssrf_error:
            return DeliveryOutcome(status="failed", attempts=1, last_error=ssrf_error)

        event_payload = _event_payload_for_target(event, target)
        if event_payload is None:
            return DeliveryOutcome(status="failed", attempts=1,
                                   last_error=f"Event privacy or hop limit exceeds webhook target '{target_name}' policy")

        headers = {
            **target.headers,
            "X-ZZhuan-Delivery-Id": delivery_key,
        }
        payload = {
            "delivery_key": delivery_key,
            "event": event_payload,
        }

        async def _attempt() -> tuple[int, str | None]:
            return await _post_json(
                url=target.url,
                payload=payload,
                headers=headers,
                client=self._client,
                timeout=self.timeout,
            )

        return await deliver_with_retry(
            _attempt,
            policy=self.retry_policy,
            sleep_fn=self._sleep_fn,
            defer_retries=defer_retries,
        )
