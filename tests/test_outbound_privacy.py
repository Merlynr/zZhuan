from __future__ import annotations

import asyncio

import httpx

from zzhuan.db import EventOut
from zzhuan.delivery import WebhookSender, WebhookTarget


def _event(privacy_level: str = "personal") -> EventOut:
    return EventOut(
        id=1, source="private-app", source_event_id="e-1", event_type="note",
        occurred_at="2026-12-15T00:00:00+00:00", occurred_ts=1765756800,
        summary="private summary", level="info", visibility="shared",
        detail={"ticker": "ABC", "account": "secret-account"},
        privacy_level=privacy_level, retention_class="standard", expires_at=None,
        tags=[], correlation_id=None, cause_event_id=None, hop_count=0,
        schema_version="1.0", created_at="2026-12-15T00:00:00+00:00",
    )


def test_webhook_denies_sensitive_data_by_default() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sender = WebhookSender([WebhookTarget(name="hook", url="https://example.test/hook")], client=client)
            result = await sender.send(target_name="hook", delivery_key="d1", event=_event("sensitive"))
            assert result.status == "failed"

    asyncio.run(run())
    assert seen == []


def test_default_webhook_fields_exclude_detail() -> None:
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.read().decode())
        return httpx.Response(200)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sender = WebhookSender([WebhookTarget(name="hook", url="https://example.test/hook")], client=client)
            result = await sender.send(target_name="hook", delivery_key="d1", event=_event())
            assert result.status == "delivered"

    asyncio.run(run())
    import json
    payload = json.loads(seen[0])
    assert payload["event"]["summary"] == "private summary"
    assert "detail" not in payload["event"]


def test_webhook_field_allowlist_projects_nested_detail() -> None:
    seen: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.read().decode())
        return httpx.Response(200)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sender = WebhookSender([WebhookTarget(
                name="hook", url="https://example.test/hook",
                allowed_fields=["source", "summary", "detail.ticker"],
            )], client=client)
            result = await sender.send(target_name="hook", delivery_key="d1", event=_event())
            assert result.status == "delivered"

    asyncio.run(run())
    import json
    payload = json.loads(seen[0])
    assert payload["event"] == {"source": "private-app", "summary": "private summary", "detail": {"ticker": "ABC"}}
