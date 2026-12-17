from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from zzhuan.adapters import NowledgeMemAdapter
from zzhuan.app import _ensure_default_workers
from zzhuan.auth import Principal
from zzhuan.config import NowledgeMemConfig, Settings
from zzhuan.db import Database
from zzhuan.nowledge import NowledgeMemClient
from zzhuan.review import build_structured_review, distill_review_to_nowledge


def test_nowledge_client_and_adapter_backfill_and_incremental() -> None:
    calls: list[tuple[str, str]] = []
    wm_content = "# Daily Briefing\nFocus on zZhuan deployment."

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/memories" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "memories": [
                        {
                            "id": "mem-1",
                            "title": "FastAPI Lifespan",
                            "content": "Background workers start in lifespan.",
                            "unit_type": "learning",
                            "importance": 0.8,
                            "labels": ["python"],
                            "updated_at": "2026-12-15T01:00:00Z",
                        }
                    ]
                },
            )
        if request.url.path == "/threads" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "threads": [
                        {
                            "id": "thr-1",
                            "title": "VPS Upgrade",
                            "source": "antigravity",
                            "message_count": 12,
                            "updated_at": "2026-12-15T02:00:00Z",
                        }
                    ]
                },
            )
        if request.url.path == "/agent/working-memory" and request.method == "GET":
            return httpx.Response(
                200,
                json={"content": wm_content, "space_id": "default", "updated_at": "2026-12-15T03:00:00Z"},
            )
        if request.url.path == "/memories/search" and request.method == "POST":
            return httpx.Response(200, json={"memories": []})
        if request.url.path == "/memories" and request.method == "POST":
            return httpx.Response(201, json={"id": "mem-distilled-1"})
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="https://nowmem.example.invalid",
            transport=httpx.MockTransport(handler),
        ) as http:
            client = NowledgeMemClient("https://nowmem.example.invalid", token="sec", client=http)
            adapter = NowledgeMemAdapter(client, default_space="default")

            first = await adapter.poll(cursor=None)
            assert first.is_backfill is True
            assert len(first.events) == 3
            assert first.memories_fetched == 1
            assert first.threads_fetched == 1
            assert first.working_memory_fetched is True

            # Second poll with unchanged data produces 0 new events
            second = await adapter.poll(cursor=first.cursor)
            assert second.is_backfill is False
            assert len(second.events) == 0

            # Distill review back to Nowledge Mem
            res = await distill_review_to_nowledge(
                client,
                {"date_from": "2026-12-14", "date_to": "2026-12-15", "draft": "Summary text"},
                space="default",
                operation_id="op-distill-1",
            )
            assert res is not None
            assert res["memory_id"] == "mem-distilled-1"

    asyncio.run(_run())
    assert ("GET", "/memories") in calls
    assert ("GET", "/threads") in calls
    assert ("GET", "/agent/working-memory") in calls
    assert ("POST", "/memories") in calls


def test_review_includes_working_memory_and_threads(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    db.init_schema()

    class FakeNowledge:
        async def search_memories(self, query: str, space: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
            return [{"memory_id": "m1", "title": "Goal", "content": "Ship zZhuan", "space": "default", "updated_at": "2026-12-15T00:00:00Z"}]

        async def get_working_memory(self, space: str | None = None) -> dict[str, Any]:
            return {"content": "Today: verify Nowledge sync.", "space": "default", "updated_at": "2026-12-15T01:00:00Z"}

        async def list_threads(self, space: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
            return [{"thread_id": "t1", "title": "zZhuan setup", "source": "antigravity", "updated_at": "2026-12-15T02:00:00Z"}]

    principal = Principal(
        name="tester",
        allowed_write_sources=frozenset(),
        allowed_read_sources=frozenset({"*"}),
        scopes=frozenset({"events:read"}),
        allowed_privacy_levels=frozenset({"public", "internal", "personal"}),
    )
    report = asyncio.run(
        build_structured_review(
            db,
            principal,
            timezone.utc,
            nowledge_client=FakeNowledge(),
        )
    )
    assert report["working_memory"]["content"] == "Today: verify Nowledge sync."
    assert len(report["recent_threads"]) == 1
    assert report["recent_threads"][0]["thread_id"] == "t1"
    db.close()


def test_ensure_default_workers_seeds_once(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    db.init_schema()
    settings = Settings(
        db_path=str(tmp_path / "hub.db"),
        nowledge_mem=NowledgeMemConfig(base_url="https://nowmem.example.invalid"),
    )
    _ensure_default_workers(db, settings)
    digests = db.get_schedule("process-digests")
    daily = db.get_schedule("daily-nowledge-review")
    assert digests is not None and digests["enabled"] is True
    assert daily is not None and daily["action"] == "ai_review"

    # Existing schedule edits must not be overwritten
    db.upsert_schedule(
        {
            "name": "process-digests",
            "kind": "interval",
            "action": "process_digests",
            "interval_seconds": 7200,
            "run_at": None,
            "payload": {},
            "enabled": False,
        },
        datetime.now(timezone.utc).isoformat(),
    )
    _ensure_default_workers(db, settings)
    updated = db.get_schedule("process-digests")
    assert updated is not None and updated["interval_seconds"] == 7200 and updated["enabled"] is False
    db.close()


def test_nowledge_filtering_and_early_stop_pagination() -> None:
    from zzhuan.config import ExternalMcpServer
    from zzhuan.external_mcp import ExternalMcpProxy
    from zzhuan.review import generate_review_report

    pages_called: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/memories" and request.method == "GET":
            offset = int(request.url.params.get("offset", "0"))
            pages_called.append(offset)
            return httpx.Response(
                200,
                json={
                    "memories": [
                        {
                            "id": "m-low",
                            "title": "Minor note",
                            "content": "Low importance",
                            "unit_type": "fact",
                            "importance": 0.3,
                            "updated_at": "2026-12-15T05:00:00Z",
                        },
                        {
                            "id": "m-high",
                            "title": "Key decision",
                            "content": "Important rule",
                            "unit_type": "decision",
                            "importance": 0.9,
                            "updated_at": "2026-12-15T06:00:00Z",
                        },
                    ]
                },
            )
        if request.url.path == "/threads":
            return httpx.Response(200, json={"threads": []})
        if request.url.path == "/agent/working-memory":
            return httpx.Response(404)
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="https://nowmem.example.invalid",
            transport=httpx.MockTransport(handler),
        ) as http:
            client = NowledgeMemClient("https://nowmem.example.invalid", token="sec", client=http)
            adapter = NowledgeMemAdapter(
                client,
                sync_working_memory=False,
                min_importance=0.0,
                push_min_importance=0.7,
            )
            res = await adapter.poll(cursor=None)
            by_id = {ev.detail["memory_id"]: ev for ev in res.events}
            # Low-importance memory is retained silently (level=debug, retain_only=True)
            assert by_id["m-low"].level == "debug"
            assert by_id["m-low"].detail["retain_only"] is True
            # High-importance decision is push-worthy (level=info, retain_only=False)
            assert by_id["m-high"].level == "info"
            assert by_id["m-high"].detail["retain_only"] is False
            assert pages_called == [0]

    asyncio.run(_run())


def test_external_mcp_tools_discovery_and_ai_tool_loop(tmp_path: Path) -> None:
    import json
    from zzhuan.config import ExternalMcpServer
    from zzhuan.external_mcp import ExternalMcpProxy
    from zzhuan.review import generate_review_report

    def mcp_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(200, headers={"Mcp-Session-Id": "sid-1"}, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [
                            {"name": "memory_search", "description": "Search memories", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}}},
                            {"name": "memory_add", "description": "Write memory", "inputSchema": {"type": "object"}},
                        ]
                    },
                },
            )
        if method == "tools/call":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"items": [{"id": "m-99", "content": "Rule X"}]}},
            )
        return httpx.Response(404)

    class FakeAiGateway:
        def __init__(self) -> None:
            self.calls = 0

        async def chat_completions(self, principal: Principal, payload: dict[str, Any], *, stream: bool = False) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                assert any(t["function"]["name"] == "mcp__nm__memory_search" for t in payload.get("tools", []))
                assert not any("memory_add" in t["function"]["name"] for t in payload.get("tools", []))
                return {
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "tc-1",
                                "type": "function",
                                "function": {"name": "mcp__nm__memory_search", "arguments": "{\"query\":\"Rule X\"}"},
                            }],
                        }
                    }]
                }
            return {"choices": [{"message": {"role": "assistant", "content": "Final review citing m-99"}}]}

    db = Database(tmp_path / "hub.db")
    db.init_schema()
    principal = Principal(
        name="tester",
        allowed_write_sources=frozenset(),
        allowed_read_sources=frozenset({"*"}),
        scopes=frozenset({"events:read", "ai:use", "mcp:read"}),
        allowed_privacy_levels=frozenset({"public", "internal", "personal"}),
    )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(mcp_handler)) as http:
            proxy = ExternalMcpProxy(
                [ExternalMcpServer(name="nm", url="https://mcp.example.invalid/mcp", allowed_tools=["memory_search", "memory_add"], write_tools=["memory_add"])],
                client=http,
                audit=db.record_external_mcp_audit,
            )
            report = await generate_review_report(
                db,
                principal,
                timezone.utc,
                use_ai=True,
                ai_gateway=FakeAiGateway(),
                external_mcp_proxy=proxy,
            )
            assert report["ai_used"] is True
            assert "m-99" in report["draft"]
            assert report["mcp_tool_calls"] == [{"server": "nm", "tool": "memory_search", "ok": True}]

    asyncio.run(_run())
    db.close()


def test_admin_ai_api_key_write_only_secret_store(tmp_path: Path) -> None:
    from zzhuan.app import AdminRuntimeConfig, _apply_runtime_config
    from zzhuan.config import Settings

    db = Database(tmp_path / "hub.db")
    db.init_schema()
    db.set_admin_secret("ai_model:openai", "sk-secret-value-123")
    assert db.get_admin_secret("ai_model:openai") == "sk-secret-value-123"

    body = AdminRuntimeConfig.model_validate({
        "ai_models": [{
            "alias": "openai",
            "base_url": "https://api.example.invalid/v1",
            "model": "gpt-4o-mini",
            "api_key": "sk-new-secret-456",
            "allowed_sources": ["*"],
            "allowed_privacy_levels": ["public", "internal", "personal"],
        }]
    })
    values = body.model_dump(mode="json")
    for item in values["ai_models"]:
        item.pop("api_key", None)
    db.save_admin_config_revision(values, actor="admin", action="update")
    rev = db.get_active_admin_config()
    assert rev is not None
    assert "api_key" not in rev["settings"]["ai_models"][0]

    settings = Settings(db_path=str(tmp_path / "hub.db"))
    _apply_runtime_config(settings, rev["settings"], db=db)
    assert settings.ai_models[0].resolved_api_key() == "sk-secret-value-123"
    assert settings.ai_models[0].allowed_privacy_levels == ["public", "internal", "personal"]
    db.close()


def test_admin_write_only_tokens_storage_resolution_and_non_leakage(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from zzhuan.app import create_app
    from zzhuan.config import SourceCredential

    def _make_settings(db_path: Path) -> Settings:
        return Settings(
            db_path=str(db_path),
            credentials=[
                SourceCredential(
                    name="operator",
                    token="admin-token",
                    allowed_write_sources=["*"],
                    allowed_read_sources=["*"],
                    scopes=["admin:manage", "events:read", "events:write"],
                )
            ],
        )

    db_path = tmp_path / "hub.db"
    headers = {"Authorization": "Bearer admin-token"}
    secrets = ("nmem-secret-123", "mcp-secret-456", "tg-secret-789")
    payload = {
        "nowledge_mem": {
            "base_url": "https://nm.example.invalid",
            "token": secrets[0],
        },
        "external_mcp_servers": [
            {
                "name": "nm-mcp",
                "url": "https://mcp.example.invalid/mcp",
                "token": secrets[1],
                "allowed_tools": ["memory_search"],
            }
        ],
        "telegram_bots": [
            {
                "alias": "ops-bot",
                "token": secrets[2],
                "chat_id": "123456",
            }
        ],
    }

    settings = _make_settings(db_path)
    app = create_app(settings)
    with TestClient(app) as client:
        put_resp = client.put("/v1/admin/config", headers=headers, json=payload)
        assert put_resp.status_code == 200, put_resp.text
        put_data = put_resp.json()
        assert put_data["nowledge_mem_has_token"] is True
        assert put_data["external_mcp_secret_names"] == ["nm-mcp"]
        assert put_data["telegram_bot_secret_aliases"] == ["ops-bot"]
        assert "token" not in put_data["settings"]["nowledge_mem"]
        assert "token" not in put_data["settings"]["external_mcp_servers"][0]
        assert "token" not in put_data["settings"]["telegram_bots"][0]

        get_resp = client.get("/v1/admin/config", headers=headers)
        assert get_resp.status_code == 200
        get_data = get_resp.json()
        assert get_data["nowledge_mem_has_token"] is True
        assert get_data["external_mcp_secret_names"] == ["nm-mcp"]
        assert get_data["telegram_bot_secret_aliases"] == ["ops-bot"]

        rev_resp = client.get(f"/v1/admin/config/revisions/{put_data['revision_id']}", headers=headers)
        assert rev_resp.status_code == 200

        for body_text in (put_resp.text, get_resp.text, rev_resp.text):
            for secret in secrets:
                assert secret not in body_text

        assert settings.nowledge_mem.resolved_token() == secrets[0]
        assert settings.external_mcp_servers[0].resolved_token() == secrets[1]
        assert settings.telegram_bots[0].resolved_token() == secrets[2]
        assert app.state.nowledge_client.resolved_token() == secrets[0]
        assert app.state.external_mcp_proxy.servers["nm-mcp"].resolved_token() == secrets[1]
        assert app.state.telegram_sender_factory().targets["ops-bot"].resolved_token() == secrets[2]

        # Updating without tokens keeps existing secrets intact.
        update_without_tokens = {
            "nowledge_mem": {"base_url": "https://nm.example.invalid"},
            "external_mcp_servers": [
                {"name": "nm-mcp", "url": "https://mcp.example.invalid/mcp", "allowed_tools": ["memory_search"]}
            ],
            "telegram_bots": [{"alias": "ops-bot", "chat_id": "123456"}],
        }
        put2_resp = client.put("/v1/admin/config", headers=headers, json=update_without_tokens)
        assert put2_resp.status_code == 200
        assert put2_resp.json()["nowledge_mem_has_token"] is True
        assert put2_resp.json()["external_mcp_secret_names"] == ["nm-mcp"]
        assert put2_resp.json()["telegram_bot_secret_aliases"] == ["ops-bot"]

    # Restart restores secrets from admin_secrets without leaking them in GET /v1/admin/config.
    restarted_settings = _make_settings(db_path)
    restarted_app = create_app(restarted_settings)
    with TestClient(restarted_app) as restarted:
        current = restarted.get("/v1/admin/config", headers=headers)
        assert current.status_code == 200
        assert current.json()["nowledge_mem_has_token"] is True
        assert current.json()["external_mcp_secret_names"] == ["nm-mcp"]
        assert current.json()["telegram_bot_secret_aliases"] == ["ops-bot"]
        for secret in secrets:
            assert secret not in current.text
        assert restarted_settings.nowledge_mem.resolved_token() == secrets[0]
        assert restarted_settings.external_mcp_servers[0].resolved_token() == secrets[1]
        assert restarted_settings.telegram_bots[0].resolved_token() == secrets[2]
