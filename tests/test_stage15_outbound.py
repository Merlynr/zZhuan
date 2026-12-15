from __future__ import annotations

import asyncio
import socket
from datetime import datetime, timedelta, timezone

import httpx

from zzhuan.db import EventOut
from zzhuan.delivery import WebhookSender, WebhookTarget
from zzhuan.digest import DigestBuffer


def _event(event_id: str) -> EventOut:
    return EventOut(
        id=1, source="app", source_event_id=event_id, event_type="alert",
        occurred_at="2026-12-15T00:00:00+00:00", occurred_ts=1765756800,
        summary="alert", level="warn", visibility="shared", detail={},
        schema_version="1.0", created_at="2026-12-15T00:00:00+00:00",
    )


def test_webhook_rejects_private_dns_answer(monkeypatch) -> None:
    calls = []
    def fake_getaddrinfo(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.2", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sender = WebhookSender([WebhookTarget(name="target", url="https://public.example/hook")], client=client)
            result = await sender.send(target_name="target", delivery_key="d1", event=_event("e1"))
            assert result.status == "failed"
            assert "non-public address" in result.last_error
    asyncio.run(run())
    assert not calls


def test_webhook_allows_explicit_trusted_private_host(monkeypatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.2", 443))
    ])
    calls = []
    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sender = WebhookSender([WebhookTarget(name="target", url="https://private.example/hook",
                                                  trusted_hosts=["private.example"])], client=client)
            result = await sender.send(target_name="target", delivery_key="d1", event=_event("e1"))
            assert result.status == "delivered"
    asyncio.run(run())
    assert len(calls) == 1


def test_digest_buffer_deduplicates_and_flushes_windowed_batches() -> None:
    start = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    buffer = DigestBuffer(window_seconds=60)
    assert buffer.add("ops", _event("e1"), start)
    assert not buffer.add("ops", _event("e1"), start + timedelta(seconds=10))
    assert buffer.add("ops", _event("e2"), start + timedelta(seconds=20))
    assert buffer.flush_due(start + timedelta(seconds=59)) == []
    batches = buffer.flush_due(start + timedelta(seconds=60))
    assert len(batches) == 1
    assert batches[0].target_name == "ops"
    assert len(batches[0].events) == 2
    assert buffer.flush_due(start + timedelta(seconds=120)) == []
