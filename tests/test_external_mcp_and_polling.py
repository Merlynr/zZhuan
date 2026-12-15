from __future__ import annotations

import asyncio

import httpx
import pytest

from zzhuan.auth import Principal
from zzhuan.config import ExternalMcpServer
from zzhuan.external_mcp import ExternalMcpError, ExternalMcpProxy
from zzhuan.db import Database, EventIn
from zzhuan.polling import PollAdapterRegistry, PollBatch, poll_and_ingest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def _principal(*scopes: str) -> Principal:
    return Principal("tester", frozenset({"*"}), frozenset({"*"}), frozenset(scopes),
                     frozenset({"public", "internal", "personal"}))


def test_external_mcp_allowlist_scopes_confirmation_and_audit() -> None:
    audits = []
    server = ExternalMcpServer(name="memory", url="https://mcp.example.test/mcp",
                               allowed_tools=["search", "create"], read_tools=["search"], write_tools=["create"])
    seen = []
    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.read())
        return httpx.Response(200, json={"jsonrpc":"2.0","id":"op-1","result":{"content":[]}})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            proxy = ExternalMcpProxy([server], client=client, audit=lambda **row: audits.append(row))
            with pytest.raises(ExternalMcpError, match="not allowlisted"):
                await proxy.call(server_name="memory", tool_name="delete", arguments={}, principal=_principal("mcp:read"))
            with pytest.raises(ExternalMcpError, match="mcp:read"):
                await proxy.call(server_name="memory", tool_name="search", arguments={}, principal=_principal("events:read"))
            result = await proxy.call(server_name="memory", tool_name="search", arguments={"q":"x"}, principal=_principal("mcp:read"))
            assert result["result"] == {"content": []}
            with pytest.raises(ExternalMcpError, match="confirmed=true"):
                await proxy.call(server_name="memory", tool_name="create", arguments={}, principal=_principal("mcp:write"))
            with pytest.raises(ExternalMcpError, match="mcp:write"):
                await proxy.call(server_name="memory", tool_name="create", arguments={}, principal=_principal(), confirmed=True, operation_id="op-1")
            await proxy.call(server_name="memory", tool_name="create", arguments={"content":"ok"},
                             principal=_principal("mcp:write"), confirmed=True, operation_id="op-1")
    asyncio.run(run())
    assert len(seen) == 2
    assert [a["status"] for a in audits] == ["started", "completed", "started", "completed"]
    assert all("request_hash" in a for a in audits)


def test_external_mcp_failure_is_audited_without_arguments() -> None:
    audits = []
    server = ExternalMcpServer(name="memory", url="https://mcp.example.test/mcp",
                               allowed_tools=["search"], read_tools=["search"])
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            proxy = ExternalMcpProxy([server], client=client, audit=lambda **row: audits.append(row))
            with pytest.raises(ExternalMcpError):
                await proxy.call(server_name="memory", tool_name="search", arguments={"secret":"private"},
                                 principal=_principal("mcp:read"))
    asyncio.run(run())
    assert [a["status"] for a in audits] == ["started", "failed"]
    assert all("private" not in str(a) for a in audits)


def test_external_mcp_decodes_streamable_http_sse_response() -> None:
    server = ExternalMcpServer(name="memory", url="https://mcp.example.test/mcp",
                               allowed_tools=["search"], read_tools=["search"])
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type":"text/event-stream"}, text=(
            "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":\"read-call\","
            "\"result\":{\"content\":[{\"type\":\"text\",\"text\":\"found\"}]}}\n\n"
        ))
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            proxy = ExternalMcpProxy([server], client=client)
            return await proxy.call(server_name="memory", tool_name="search", arguments={},
                                    principal=_principal("mcp:read"))
    result = asyncio.run(run())
    assert result["result"]["content"][0]["text"] == "found"


def test_poll_adapter_protocol_and_registry() -> None:
    class Adapter:
        name = "fixture"
        async def poll(self, cursor=None):
            return PollBatch(cursor="next", has_gap=False)
    registry = PollAdapterRegistry()
    adapter = Adapter()
    registry.register(adapter)
    assert registry.get("fixture") is adapter
    assert registry.names() == ("fixture",)
    with pytest.raises(ValueError, match="already registered"):
        registry.register(adapter)
    assert asyncio.run(adapter.poll("old")).cursor == "next"


def test_generic_poll_cycle_commits_events_and_cursor_together(tmp_path) -> None:
    class Adapter:
        name = "fixture"
        async def poll(self, cursor=None):
            assert cursor is None
            return PollBatch(cursor="c1", events=[EventIn(
                source="fixture", source_event_id="e1", event_type="sample",
                occurred_at=datetime.now(timezone.utc), summary="sample",
            )])
    db = Database(tmp_path / "poll.db")
    db.init_schema()
    result = asyncio.run(poll_and_ingest(Adapter(), db, source="fixture"))
    assert result["created"] == 1
    assert db.get_sync_cursor("fixture")["cursor"] == "c1"
    assert db.query_events(allowed_sources=frozenset({"fixture"}), zone=ZoneInfo("UTC"))["total"] == 1
    db.close()
