from __future__ import annotations

import os
from typing import Any

import httpx


class UpstreamError(Exception):
    """Base error for upstream HTTP client failures."""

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


class UpstreamTimeoutError(UpstreamError):
    """Raised on timeouts or ambiguous network failures where outcome is unknown."""


class UpstreamHTTPError(UpstreamError):
    """Raised on definite 4xx/5xx HTTP responses from an upstream service."""


class _BaseAsyncClient:
    """Shared async httpx client wrapper with bearer auth and error mapping."""

    def __init__(
        self,
        base_url: str = "",
        *,
        token: str | None = None,
        token_env: str | None = None,
        timeout_seconds: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.token_env = token_env
        self.timeout_seconds = timeout_seconds
        self._client = client

    def resolved_token(self) -> str | None:
        """Return explicit token or fall back to configured environment variable."""
        if self.token:
            return self.token
        if self.token_env:
            return os.environ.get(self.token_env)
        return None

    def _build_url(self, path: str) -> str:
        clean_path = "/" + path.lstrip("/")
        if self.base_url:
            return f"{self.base_url}{clean_path}"
        if self._client is not None:
            return clean_path
        raise ValueError("base_url is required when no httpx.AsyncClient is injected")

    def _build_headers(self, operation_id: str | None = None) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        token = self.resolved_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if operation_id:
            headers["Idempotency-Key"] = operation_id
        return headers

    async def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        operation_id: str | None = None,
    ) -> Any:
        url = self._build_url(path)
        headers = self._build_headers(operation_id=operation_id)

        try:
            if self._client is not None:
                response = await self._client.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=self.timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    response = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(f"Upstream request timed out: {exc}") from exc
        except httpx.RequestError as exc:
            # Network/protocol errors leave write outcome ambiguous; treat as timeout-class.
            raise UpstreamTimeoutError(f"Ambiguous upstream network failure: {exc}") from exc

        if response.status_code >= 400:
            raise UpstreamHTTPError(
                f"Upstream returned HTTP {response.status_code}",
                status_code=response.status_code,
                response_body=response.text[:1000] if response.text else None,
            )

        if not response.content:
            return {}
        return response.json()


class NowledgeMemClient(_BaseAsyncClient):
    """Async REST client for Nowledge Mem memory search and creation."""

    def __init__(
        self,
        base_url: str = "",
        *,
        token: str | None = None,
        token_env: str | None = None,
        default_space: str | None = None,
        timeout_seconds: float = 10.0,
        search_path: str = "/api/memories/search",
        create_path: str = "/api/memories",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            base_url,
            token=token,
            token_env=token_env,
            timeout_seconds=timeout_seconds,
            client=client,
        )
        self.default_space = default_space
        self.search_path = search_path
        self.create_path = create_path

    async def search_memories(
        self,
        query: str,
        space: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search Nowledge Mem and return normalized memory items."""
        effective_space = space if space is not None else self.default_space
        payload: dict[str, Any] = {"query": query, "limit": limit}
        if effective_space is not None:
            payload["space"] = effective_space

        data = await self._post_json(self.search_path, payload)
        raw_items = _extract_items(data)
        return [_normalize_memory_item(item, default_space=effective_space) for item in raw_items]

    async def create_memory(
        self,
        content: str,
        title: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        space: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a memory entry with optional Idempotency-Key and return memory_id + raw."""
        effective_space = space if space is not None else self.default_space
        payload: dict[str, Any] = {"content": content}
        if title is not None:
            payload["title"] = title
        if category is not None:
            payload["category"] = category
        if tags is not None:
            payload["tags"] = list(tags)
        if effective_space is not None:
            payload["space"] = effective_space

        data = await self._post_json(
            self.create_path,
            payload,
            operation_id=operation_id,
        )
        memory_id = _extract_id(data, ("memory_id", "id"), nested_key="memory")
        return {"memory_id": memory_id, "raw": data}


class HellomanQuestClient(_BaseAsyncClient):
    """Async REST client for dispatching quests to Helloman."""

    def __init__(
        self,
        base_url: str = "",
        *,
        token: str | None = None,
        token_env: str | None = None,
        timeout_seconds: float = 10.0,
        dispatch_path: str = "/api/quests",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            base_url,
            token=token,
            token_env=token_env,
            timeout_seconds=timeout_seconds,
            client=client,
        )
        self.dispatch_path = dispatch_path

    async def dispatch_quest(
        self,
        title: str,
        description: str = "",
        priority: str = "normal",
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch a quest with Idempotency-Key; raises UpstreamTimeoutError on timeout."""
        payload: dict[str, Any] = {
            "title": title,
            "description": description,
            "priority": priority,
        }
        data = await self._post_json(
            self.dispatch_path,
            payload,
            operation_id=operation_id,
        )
        quest_id = _extract_id(data, ("quest_id", "id"), nested_key="quest")
        return {"quest_id": quest_id, "raw": data}


def _extract_items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("memories", "items", "results", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _extract_id(
    data: Any,
    keys: tuple[str, ...],
    *,
    nested_key: str,
) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if value is not None:
            return str(value)
    nested = data.get(nested_key)
    if isinstance(nested, dict):
        for key in keys:
            value = nested.get(key)
            if value is not None:
                return str(value)
    return None


def _normalize_memory_item(
    item: dict[str, Any],
    *,
    default_space: str | None,
) -> dict[str, Any]:
    labels = item.get("labels")
    if labels is None:
        labels = item.get("tags")
    return {
        "memory_id": str(item["memory_id"]) if item.get("memory_id") is not None else (
            str(item["id"]) if item.get("id") is not None else None
        ),
        "title": item.get("title"),
        "content": item.get("content") or item.get("text") or item.get("summary"),
        "labels": list(labels) if isinstance(labels, (list, tuple)) else [],
        "space": item.get("space") if item.get("space") is not None else default_space,
        "updated_at": item.get("updated_at") or item.get("created_at"),
    }
