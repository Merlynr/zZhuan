from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
from datetime import datetime, timezone
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, model_validator

from zzhuan.auth import Principal

DEFAULT_ALLOWED_FIELDS: tuple[str, ...] = (
    "source",
    "source_event_id",
    "event_type",
    "occurred_at",
    "summary",
    "level",
)


class AiError(Exception):
    """Base error raised by the centralized AI gateway."""

    def __init__(self, message: str, *, status_code: int = 500) -> None:
        super().__init__(message)
        self.status_code = status_code


class AiNotFoundError(AiError):
    """Raised when a requested model alias does not exist."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=404)


class AiPermissionError(AiError):
    """Raised when a caller is not authorized to use a model alias."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=403)


class AiRateLimitError(AiError):
    """Raised when per-app concurrency or request quota is exceeded."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=429)


class AiUpstreamError(AiError):
    """Raised when forwarding to the upstream model provider fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        upstream_status_code: int | None = None,
        response_body: str | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.upstream_status_code = upstream_status_code
        self.response_body = response_body


class ModelAliasConfig(BaseModel):
    """Configuration for a centrally managed AI model alias."""

    alias: str
    base_url: str
    model: str
    locality: Literal["local", "cloud"] = "cloud"
    allowed_privacy_levels: list[Literal["public", "internal", "personal", "sensitive", "secret"]] | None = None
    api_key: str | None = None
    api_key_env: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0.0)
    max_output_tokens: int | None = Field(default=None, ge=1)
    allowed_apps: list[str] = Field(default_factory=list)
    allowed_sources: list[str] = Field(default_factory=list)
    allowed_fields: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_FIELDS))
    # Memory bodies are more sensitive than event summaries. Only metadata is sent by default.
    allowed_memory_fields: list[str] = Field(default_factory=lambda: ["memory_id", "title", "labels", "updated_at"])
    max_concurrency: int = Field(default=4, ge=1)
    max_requests_per_app: int | None = Field(default=None, ge=0)
    request_budget_per_app: dict[str, int] = Field(default_factory=dict)
    max_requests_per_task: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def set_privacy_defaults(self):
        if self.allowed_privacy_levels is None:
            self.allowed_privacy_levels = (
                ["public", "internal"] if self.locality == "cloud"
                else ["public", "internal", "personal", "sensitive"]
            )
        return self

    def resolved_api_key(self) -> str | None:
        """Return explicit API key or fall back to the configured environment variable."""
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.environ.get(self.api_key_env)
        return None

    def allows_app(self, app_name: str) -> bool:
        """Return True when the given app/principal name is authorized for this alias."""
        return "*" in self.allowed_apps or app_name in self.allowed_apps


class AiUsageRecord(BaseModel):
    """Structured usage and error record for a single AI gateway call."""

    app_name: str
    alias: str
    actual_model: str
    stream: bool = False
    status: Literal["ok", "error", "rate_limited"]
    latency_ms: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    error_message: str | None = None


UsageRecorder = Callable[[AiUsageRecord], Awaitable[None] | None]


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 2)


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    return None


def _extract_usage(usage: Any) -> tuple[int | None, int | None, int | None]:
    if not isinstance(usage, Mapping):
        return None, None, None
    return (
        _int_or_none(usage.get("prompt_tokens")),
        _int_or_none(usage.get("completion_tokens")),
        _int_or_none(usage.get("total_tokens")),
    )


def _parse_sse_event_metadata(
    event_lines: Sequence[str],
) -> tuple[str | None, tuple[int | None, int | None, int | None] | None]:
    data_parts: list[str] = []
    for line in event_lines:
        if line.startswith("data:"):
            data_parts.append(line[6:] if line.startswith("data: ") else line[5:])
    if not data_parts:
        return None, None

    raw_data = "\n".join(data_parts).strip()
    if not raw_data or raw_data == "[DONE]":
        return None, None

    try:
        parsed = json.loads(raw_data)
    except ValueError:
        return None, None

    if not isinstance(parsed, dict):
        return None, None

    model_name = parsed.get("model")
    actual_model = model_name if isinstance(model_name, str) and model_name else None
    usage_raw = parsed.get("usage")
    usage = _extract_usage(usage_raw) if isinstance(usage_raw, Mapping) else None
    return actual_model, usage


class AiGateway:
    """Centralized OpenAI-compatible AI gateway with per-alias auth, limits, and usage logging."""

    def __init__(
        self,
        aliases: Sequence[ModelAliasConfig] | Mapping[str, ModelAliasConfig] = (),
        *,
        client: httpx.AsyncClient | None = None,
        record_usage: UsageRecorder | None = None,
        reserve_budget: Callable[[str, str, str | None, int | None, int | None], bool | Awaitable[bool]] | None = None,
    ) -> None:
        if isinstance(aliases, Mapping):
            self._aliases = dict(aliases)
        else:
            self._aliases = {cfg.alias: cfg for cfg in aliases}
        self._client = client
        self._record_usage = record_usage
        self._reserve_budget = reserve_budget
        self.usage_records: list[AiUsageRecord] = []
        self._in_flight: dict[tuple[str, str], int] = {}
        self._request_counts: dict[tuple[str, str], int] = {}
        self._lock = asyncio.Lock()

    @property
    def aliases(self) -> dict[str, ModelAliasConfig]:
        """Return configured model aliases keyed by alias name."""
        return dict(self._aliases)

    def get_authorized_alias(self, principal: Principal, alias: str) -> ModelAliasConfig:
        """Look up an alias and verify the principal is allowed to invoke it."""
        cfg = self._aliases.get(alias)
        if cfg is None:
            raise AiNotFoundError(f"Unknown model alias: {alias}")
        if not cfg.allows_app(principal.name):
            raise AiPermissionError(
                f"App '{principal.name}' is not authorized to use model alias '{alias}'"
            )
        return cfg

    def list_models(self, principal: Principal) -> dict[str, Any]:
        """Return OpenAI-compatible model list filtered to aliases allowed for principal."""
        data = [
            {
                "id": cfg.alias,
                "object": "model",
                "owned_by": "zzhuan",
                "upstream_model": cfg.model,
                "max_output_tokens": cfg.max_output_tokens,
                "allowed_sources": list(cfg.allowed_sources),
                "allowed_fields": list(cfg.allowed_fields),
                "locality": cfg.locality,
                "allowed_privacy_levels": list(cfg.allowed_privacy_levels or []),
                "request_budget_per_app": dict(cfg.request_budget_per_app),
                "max_requests_per_task": cfg.max_requests_per_task,
            }
            for cfg in self._aliases.values()
            if cfg.allows_app(principal.name)
        ]
        return {"object": "list", "data": data}

    async def chat_completions(
        self,
        principal: Principal,
        payload: dict[str, Any],
        stream: bool = False,
    ) -> dict[str, Any] | AsyncIterator[bytes]:
        """Validate permissions and quotas, then forward a chat completion request upstream."""
        alias_name = payload.get("model")
        if not isinstance(alias_name, str) or not alias_name.strip():
            raise AiNotFoundError("Missing or invalid 'model' alias in payload")

        cfg = self.get_authorized_alias(principal, alias_name)
        effective_stream = bool(stream or payload.get("stream", False))

        privacy_level = payload.get("zzhuan_privacy_level", "personal")
        if privacy_level not in {"public", "internal", "personal", "sensitive", "secret"}:
            raise AiPermissionError("Invalid zzhuan_privacy_level")
        if privacy_level not in (cfg.allowed_privacy_levels or []):
            raise AiPermissionError(
                f"Alias '{cfg.alias}' is not permitted to receive {privacy_level} data"
            )

        budget_day = datetime.now(timezone.utc).date().isoformat()
        key = (cfg.alias, principal.name)
        task_id = payload.get("zzhuan_task_id")
        request_key = (cfg.alias, principal.name, budget_day)
        task_key = (cfg.alias, principal.name, budget_day, str(task_id)) if task_id else None
        rate_limit_error: str | None = None
        async with self._lock:
            active = self._in_flight.get(key, 0)
            used = self._request_counts.get(request_key, 0)
            app_budget = cfg.request_budget_per_app.get(
                principal.name, cfg.request_budget_per_app.get("*", cfg.max_requests_per_app)
            )
            task_used = self._request_counts.get(task_key, 0) if task_key else 0
            if active >= cfg.max_concurrency:
                rate_limit_error = (
                    f"Concurrency limit ({cfg.max_concurrency}) reached for app "
                    f"'{principal.name}' on alias '{cfg.alias}'"
                )
            elif app_budget is not None and used >= app_budget:
                rate_limit_error = (
                    f"Request quota ({app_budget}) exceeded for app "
                    f"'{principal.name}' on alias '{cfg.alias}'"
                )
            elif task_key and cfg.max_requests_per_task is not None and task_used >= cfg.max_requests_per_task:
                rate_limit_error = f"Request quota ({cfg.max_requests_per_task}) exceeded for task '{task_id}'"
            else:
                self._in_flight[key] = active + 1
                self._request_counts[request_key] = used + 1
                if task_key:
                    self._request_counts[task_key] = task_used + 1

        if rate_limit_error is None and self._reserve_budget is not None:
            app_budget = cfg.request_budget_per_app.get(
                principal.name, cfg.request_budget_per_app.get("*", cfg.max_requests_per_app)
            )
            try:
                reserved = self._reserve_budget(
                    principal.name, cfg.alias, str(task_id) if task_id else None,
                    app_budget, cfg.max_requests_per_task,
                )
                if inspect.isawaitable(reserved):
                    reserved = await reserved
                if not reserved:
                    rate_limit_error = "Persistent AI request budget exceeded"
            except Exception as exc:
                rate_limit_error = f"Persistent AI request budget unavailable: {type(exc).__name__}"
            if rate_limit_error is not None:
                await self._release_concurrency(key)

        if rate_limit_error is not None:
            await self._emit_usage(
                AiUsageRecord(
                    app_name=principal.name,
                    alias=cfg.alias,
                    actual_model=cfg.model,
                    stream=effective_stream,
                    status="rate_limited",
                    latency_ms=0.0,
                    error_message=rate_limit_error,
                )
            )
            raise AiRateLimitError(rate_limit_error)

        started = time.perf_counter()
        if not cfg.base_url.strip():
            await self._release_concurrency(key)
            msg = f"Model alias '{cfg.alias}' has an empty base_url"
            await self._emit_usage(
                AiUsageRecord(
                    app_name=principal.name,
                    alias=cfg.alias,
                    actual_model=cfg.model,
                    stream=effective_stream,
                    status="error",
                    latency_ms=_elapsed_ms(started),
                    error_message=msg,
                )
            )
            raise AiUpstreamError(msg, status_code=502)

        forward_payload = self._prepare_payload(payload, cfg, effective_stream)
        url = f"{cfg.base_url.rstrip('/')}/chat/completions"
        headers = self._build_headers(cfg)

        if effective_stream:
            return await self._start_streaming_completion(
                principal=principal,
                cfg=cfg,
                key=key,
                started=started,
                url=url,
                headers=headers,
                forward_payload=forward_payload,
            )
        return await self._run_json_completion(
            principal=principal,
            cfg=cfg,
            key=key,
            started=started,
            url=url,
            headers=headers,
            forward_payload=forward_payload,
        )

    def _prepare_payload(
        self,
        payload: dict[str, Any],
        cfg: ModelAliasConfig,
        stream: bool,
    ) -> dict[str, Any]:
        forward = dict(payload)
        forward.pop("zzhuan_privacy_level", None)
        forward.pop("zzhuan_task_id", None)
        forward["model"] = cfg.model
        forward["stream"] = stream

        if cfg.max_output_tokens is not None:
            if forward.get("max_completion_tokens") is not None:
                forward["max_completion_tokens"] = min(
                    int(forward["max_completion_tokens"]),
                    cfg.max_output_tokens,
                )
            elif forward.get("max_tokens") is not None:
                forward["max_tokens"] = min(
                    int(forward["max_tokens"]),
                    cfg.max_output_tokens,
                )
            else:
                forward["max_tokens"] = cfg.max_output_tokens

        if stream:
            stream_options = dict(forward.get("stream_options") or {})
            stream_options.setdefault("include_usage", True)
            forward["stream_options"] = stream_options
        else:
            forward.pop("stream_options", None)

        return forward

    def _build_headers(self, cfg: ModelAliasConfig) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key := cfg.resolved_api_key():
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _get_client(self, timeout_seconds: float) -> tuple[httpx.AsyncClient, bool]:
        if self._client is not None:
            return self._client, False
        return httpx.AsyncClient(timeout=timeout_seconds), True

    async def _release_concurrency(self, key: tuple[str, str]) -> None:
        async with self._lock:
            current = self._in_flight.get(key, 0)
            if current <= 1:
                self._in_flight.pop(key, None)
            else:
                self._in_flight[key] = current - 1

    async def _emit_usage(self, record: AiUsageRecord) -> None:
        self.usage_records.append(record)
        if self._record_usage is not None:
            result = self._record_usage(record)
            if inspect.isawaitable(result):
                await result

    async def _run_json_completion(
        self,
        *,
        principal: Principal,
        cfg: ModelAliasConfig,
        key: tuple[str, str],
        started: float,
        url: str,
        headers: dict[str, str],
        forward_payload: dict[str, Any],
    ) -> dict[str, Any]:
        client, owns_client = self._get_client(cfg.timeout_seconds)
        try:
            try:
                response = await client.post(
                    url,
                    json=forward_payload,
                    headers=headers,
                    timeout=cfg.timeout_seconds,
                )
            finally:
                if owns_client:
                    await client.aclose()

            latency_ms = _elapsed_ms(started)
            if response.status_code >= 400:
                error_text = response.text
                await self._emit_usage(
                    AiUsageRecord(
                        app_name=principal.name,
                        alias=cfg.alias,
                        actual_model=cfg.model,
                        stream=False,
                        status="error",
                        latency_ms=latency_ms,
                        error_message=f"Upstream HTTP {response.status_code}: {error_text[:500]}",
                    )
                )
                raise AiUpstreamError(
                    f"Upstream returned HTTP {response.status_code}",
                    status_code=502,
                    upstream_status_code=response.status_code,
                    response_body=error_text,
                )

            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Upstream JSON response must be an object")

            actual_model = str(data.get("model") or cfg.model)
            prompt_tokens, completion_tokens, total_tokens = _extract_usage(data.get("usage"))
            await self._emit_usage(
                AiUsageRecord(
                    app_name=principal.name,
                    alias=cfg.alias,
                    actual_model=actual_model,
                    stream=False,
                    status="ok",
                    latency_ms=latency_ms,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                )
            )
            return data
        except AiError:
            raise
        except httpx.TimeoutException as exc:
            await self._emit_usage(
                AiUsageRecord(
                    app_name=principal.name,
                    alias=cfg.alias,
                    actual_model=cfg.model,
                    stream=False,
                    status="error",
                    latency_ms=_elapsed_ms(started),
                    error_message=f"Upstream timeout: {exc}",
                )
            )
            raise AiUpstreamError(f"Upstream request timed out: {exc}", status_code=504) from exc
        except (httpx.HTTPError, ValueError) as exc:
            await self._emit_usage(
                AiUsageRecord(
                    app_name=principal.name,
                    alias=cfg.alias,
                    actual_model=cfg.model,
                    stream=False,
                    status="error",
                    latency_ms=_elapsed_ms(started),
                    error_message=f"Upstream error: {exc}",
                )
            )
            raise AiUpstreamError(f"Upstream request failed: {exc}", status_code=502) from exc
        finally:
            await self._release_concurrency(key)

    async def _start_streaming_completion(
        self,
        *,
        principal: Principal,
        cfg: ModelAliasConfig,
        key: tuple[str, str],
        started: float,
        url: str,
        headers: dict[str, str],
        forward_payload: dict[str, Any],
    ) -> AsyncIterator[bytes]:
        client, owns_client = self._get_client(cfg.timeout_seconds)
        stream_cm = client.stream(
            "POST",
            url,
            json=forward_payload,
            headers=headers,
            timeout=cfg.timeout_seconds,
        )
        response: httpx.Response | None = None
        handed_off = False
        try:
            response = await stream_cm.__aenter__()
            if response.status_code >= 400:
                body_bytes = await response.aread()
                error_text = body_bytes.decode("utf-8", errors="replace")
                await self._emit_usage(
                    AiUsageRecord(
                        app_name=principal.name,
                        alias=cfg.alias,
                        actual_model=cfg.model,
                        stream=True,
                        status="error",
                        latency_ms=_elapsed_ms(started),
                        error_message=f"Upstream HTTP {response.status_code}: {error_text[:500]}",
                    )
                )
                raise AiUpstreamError(
                    f"Upstream returned HTTP {response.status_code}",
                    status_code=502,
                    upstream_status_code=response.status_code,
                    response_body=error_text,
                )

            handed_off = True
            return self._stream_sse_events(
                principal=principal,
                cfg=cfg,
                key=key,
                started=started,
                client=client,
                owns_client=owns_client,
                stream_cm=stream_cm,
                response=response,
            )
        except AiError:
            raise
        except httpx.TimeoutException as exc:
            await self._emit_usage(
                AiUsageRecord(
                    app_name=principal.name,
                    alias=cfg.alias,
                    actual_model=cfg.model,
                    stream=True,
                    status="error",
                    latency_ms=_elapsed_ms(started),
                    error_message=f"Upstream stream timeout: {exc}",
                )
            )
            raise AiUpstreamError(f"Upstream stream timed out: {exc}", status_code=504) from exc
        except httpx.HTTPError as exc:
            await self._emit_usage(
                AiUsageRecord(
                    app_name=principal.name,
                    alias=cfg.alias,
                    actual_model=cfg.model,
                    stream=True,
                    status="error",
                    latency_ms=_elapsed_ms(started),
                    error_message=f"Upstream stream error: {exc}",
                )
            )
            raise AiUpstreamError(f"Upstream stream failed: {exc}", status_code=502) from exc
        finally:
            if not handed_off:
                if response is not None:
                    await stream_cm.__aexit__(None, None, None)
                if owns_client:
                    await client.aclose()
                await self._release_concurrency(key)

    async def _stream_sse_events(
        self,
        *,
        principal: Principal,
        cfg: ModelAliasConfig,
        key: tuple[str, str],
        started: float,
        client: httpx.AsyncClient,
        owns_client: bool,
        stream_cm: Any,
        response: httpx.Response,
    ) -> AsyncIterator[bytes]:
        actual_model = cfg.model
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        total_tokens: int | None = None
        status: Literal["ok", "error"] = "ok"
        error_message: str | None = None
        event_lines: list[str] = []

        try:
            async for line in response.aiter_lines():
                if line == "":
                    if event_lines:
                        model_hit, usage_hit = _parse_sse_event_metadata(event_lines)
                        if model_hit:
                            actual_model = model_hit
                        if usage_hit is not None:
                            prompt_tokens, completion_tokens, total_tokens = usage_hit
                        yield ("\n".join(event_lines) + "\n\n").encode("utf-8")
                        event_lines.clear()
                else:
                    event_lines.append(line)

            if event_lines:
                model_hit, usage_hit = _parse_sse_event_metadata(event_lines)
                if model_hit:
                    actual_model = model_hit
                if usage_hit is not None:
                    prompt_tokens, completion_tokens, total_tokens = usage_hit
                yield ("\n".join(event_lines) + "\n\n").encode("utf-8")
        except asyncio.CancelledError as exc:
            status = "error"
            error_message = "Stream cancelled"
            raise exc
        except Exception as exc:
            status = "error"
            error_message = str(exc)
            raise AiUpstreamError(f"Stream interrupted: {exc}", status_code=502) from exc
        finally:
            try:
                await stream_cm.__aexit__(None, None, None)
            finally:
                if owns_client:
                    await client.aclose()
                await self._release_concurrency(key)
                await self._emit_usage(
                    AiUsageRecord(
                        app_name=principal.name,
                        alias=cfg.alias,
                        actual_model=actual_model,
                        stream=True,
                        status=status,
                        latency_ms=_elapsed_ms(started),
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=total_tokens,
                        error_message=error_message,
                    )
                )
