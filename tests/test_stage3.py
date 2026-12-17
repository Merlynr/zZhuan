from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import (
    NowledgeMemConfig,
    Settings,
    SourceCredential,
    UpstreamSyncConfig,
)
from zzhuan.mcp import MCP_PROTOCOL_VERSION, MCP_SESSION_HEADER


def _make_stage3_settings(db_path: Path) -> Settings:
    return Settings(
        timezone="Asia/Shanghai",
        db_path=str(db_path),
        credentials=[
            SourceCredential(
                name="ingestor",
                token="token-ingest",
                allowed_write_sources=["helloman", "stock-web"],
                allowed_read_sources=["helloman", "stock-web"],
                scopes=["events:write", "events:read"],
                allowed_event_fields=["*"],
            ),
            SourceCredential(
                name="reader-helloman",
                token="token-reader-helloman",
                allowed_write_sources=[],
                allowed_read_sources=["helloman"],
                scopes=["events:read"],
                allowed_event_fields=["*"],
            ),
            SourceCredential(
                name="reader-stock",
                token="token-reader-stock",
                allowed_write_sources=[],
                allowed_read_sources=["stock-web"],
                scopes=["events:read"],
                allowed_event_fields=["*"],
            ),
            SourceCredential(
                name="mcp-writer",
                token="token-mcp-writer",
                allowed_write_sources=["helloman", "stock-web"],
                allowed_read_sources=["*"],
                scopes=["events:read", "events:write", "mcp:write"],
                allowed_event_fields=["*"],
            ),
        ],
        helloman=UpstreamSyncConfig(
            enabled=False,
            base_url="https://helloman.example.invalid",
            token="helloman-upstream-token",
            quest_path="/api/quests",
        ),
        nowledge_mem=NowledgeMemConfig(
            base_url="https://nowledge.example.invalid",
            token="nowledge-upstream-token",
            default_space="personal",
            timeout_seconds=5.0,
        ),
    )


def _auth_headers(token: str, *, session_id: str | None = None, accept: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    if session_id is not None:
        headers[MCP_SESSION_HEADER] = session_id
    if accept is not None:
        headers["Accept"] = accept
    return headers


def _rpc(method: str, params: dict[str, Any] | None = None, req_id: int | str | None = 1) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    return payload


def _parse_sse_jsonrpc(text: str) -> dict[str, Any]:
    data_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
    assert data_lines, f"Expected SSE data line in response: {text!r}"
    return json.loads("\n".join(data_lines))


def _seed_sample_events(client: TestClient) -> None:
    events = [
        {
            "source": "helloman",
            "source_event_id": "hm-task-1",
            "event_type": "quest.created",
            "level": "info",
            "title": "Finish Stage 3 review",
            "summary": "Prepare cross-app review context",
            "occurred_at": "2026-12-14T08:00:00Z",
            "payload": {"quest_id": "q-1", "status": "open"},
        },
        {
            "source": "helloman",
            "source_event_id": "hm-task-2",
            "event_type": "quest.completed",
            "level": "info",
            "title": "Verify MCP SSE",
            "summary": "Streamable HTTP verified",
            "occurred_at": "2026-12-14T09:00:00Z",
            "payload": {"quest_id": "q-2", "status": "done"},
        },
        {
            "source": "stock-web",
            "source_event_id": "sw-alert-1",
            "event_type": "price.alert",
            "level": "warn",
            "title": "AAPL crossed threshold",
            "summary": "Secret stock-web event",
            "occurred_at": "2026-12-14T09:30:00Z",
            "payload": {"symbol": "AAPL", "price": 245.5},
        },
    ]
    for ev in events:
        res = client.post(
            "/v1/events",
            json=ev,
            headers=_auth_headers("token-ingest"),
        )
        assert res.status_code == 201, res.text


def test_mcp_streamable_http_protocol_json_sse_and_session_lifecycle(tmp_path: Path) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_stage3_settings(db_file)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "nowledge.example.invalid" and request.url.path in ("/memories/search", "/api/memories/search"):
            return httpx.Response(
                200,
                json={
                    "memories": [
                        {
                            "id": "mem-101",
                            "title": "MCP Protocol Notes",
                            "content": "Streamable HTTP uses Mcp-Session-Id",
                            "tags": ["mcp", "stage3"],
                            "space": "personal",
                            "updated_at": "2026-12-14T08:30:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"detail": "unexpected"})

    transport = httpx.MockTransport(handler)
    async_client = httpx.AsyncClient(transport=transport)
    app = create_app(settings, http_client=async_client)

    with TestClient(app) as client:
        _seed_sample_events(client)

        # 1. initialize -> issues Mcp-Session-Id
        init_res = client.post(
            "/mcp",
            json=_rpc(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "clientInfo": {"name": "stage3-test", "version": "1.0"},
                },
                req_id=1,
            ),
            headers=_auth_headers("token-reader-helloman"),
        )
        assert init_res.status_code == 200, init_res.text
        session_id = init_res.headers.get(MCP_SESSION_HEADER)
        assert session_id
        init_body = init_res.json()
        assert init_body["jsonrpc"] == "2.0"
        assert init_body["id"] == 1
        assert init_body["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
        assert "tools" in init_body["result"]["capabilities"]

        # 2. notifications/initialized -> 202
        notif_res = client.post(
            "/mcp",
            json=_rpc("notifications/initialized", {}, req_id=None),
            headers=_auth_headers("token-reader-helloman", session_id=session_id),
        )
        assert notif_res.status_code == 202
        assert notif_res.headers.get(MCP_SESSION_HEADER) == session_id

        # 3. tools/list
        list_res = client.post(
            "/mcp",
            json=_rpc("tools/list", {}, req_id=2),
            headers=_auth_headers("token-reader-helloman", session_id=session_id),
        )
        assert list_res.status_code == 200
        tools = {t["name"]: t for t in list_res.json()["result"]["tools"]}
        assert set(tools.keys()) == {
            "query_events",
            "search_events",
            "query_snapshots",
            "query_related_events",
            "event_volume",
            "call_external_tool",
            "get_review_context",
            "list_helloman_tasks",
            "search_memories",
            "dispatch_quest",
            "save_memory",
            "sync_stock_position",
        }
        assert tools["sync_stock_position"]["annotations"]["requiredScope"] == "mcp:write"
        assert tools["dispatch_quest"]["annotations"]["requiredScope"] == "mcp:write"
        assert tools["query_events"]["annotations"]["requiredScope"] == "events:read"

        # 4. tools/call in application/json mode
        json_call = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "search_memories", "arguments": {"query": "MCP", "limit": 5}},
                req_id=3,
            ),
            headers=_auth_headers(
                "token-reader-helloman",
                session_id=session_id,
                accept="application/json",
            ),
        )
        assert json_call.status_code == 200
        assert json_call.headers["content-type"].startswith("application/json")
        json_payload = json_call.json()
        assert json_payload["id"] == 3
        assert json_payload["result"]["isError"] is False
        assert json_payload["result"]["structuredContent"]["count"] == 1
        assert json_payload["result"]["structuredContent"]["items"][0]["memory_id"] == "mem-101"

        # 5. tools/call in Accept: text/event-stream SSE mode
        sse_call = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "list_helloman_tasks", "arguments": {"limit": 10}},
                req_id=4,
            ),
            headers=_auth_headers(
                "token-reader-helloman",
                session_id=session_id,
                accept="text/event-stream",
            ),
        )
        assert sse_call.status_code == 200
        assert sse_call.headers["content-type"].startswith("text/event-stream")
        assert sse_call.headers.get(MCP_SESSION_HEADER) == session_id
        sse_payload = _parse_sse_jsonrpc(sse_call.text)
        assert sse_payload["id"] == 4
        assert sse_payload["result"]["isError"] is False
        assert sse_payload["result"]["structuredContent"]["total"] == 2

        # 6. DELETE /mcp tears down session
        del_res = client.delete(
            "/mcp",
            headers=_auth_headers("token-reader-helloman", session_id=session_id),
        )
        assert del_res.status_code == 204

        after_del = client.post(
            "/mcp",
            json=_rpc("tools/list", {}, req_id=5),
            headers=_auth_headers("token-reader-helloman", session_id=session_id),
        )
        assert after_del.status_code == 404
        assert after_del.json()["error"]["code"] == -32001


def test_permission_boundaries_and_cross_app_review_context(tmp_path: Path) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_stage3_settings(db_file)
    write_upstream_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "nowledge.example.invalid" and request.url.path in ("/memories/search", "/api/memories/search"):
            return httpx.Response(
                200,
                json={
                    "memories": [
                        {
                            "memory_id": "mem-rev-1",
                            "title": "Weekly Review",
                            "content": "Focus on MCP Stage 3 verification",
                            "labels": ["review"],
                            "space": "personal",
                            "updated_at": "2026-12-14T10:00:00Z",
                        }
                    ]
                },
            )
        write_upstream_calls.append(f"{request.method} {request.url}")
        return httpx.Response(200, json={"id": "unexpected"})

    transport = httpx.MockTransport(handler)
    async_client = httpx.AsyncClient(transport=transport)
    app = create_app(settings, http_client=async_client)

    with TestClient(app) as client:
        _seed_sample_events(client)

        # Unauthenticated requests -> 401
        assert client.post("/mcp", json=_rpc("tools/list", {}, req_id=1)).status_code == 401
        assert client.delete("/mcp", headers={MCP_SESSION_HEADER: "abc"}).status_code == 401
        assert client.get("/v1/operations/op-1").status_code == 401

        # Read-only caller (allowed_read_sources=["helloman"], no mcp:write)
        q_res = client.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "query_events", "arguments": {}}, req_id=10),
            headers=_auth_headers("token-reader-helloman"),
        )
        assert q_res.status_code == 200
        q_data = q_res.json()["result"]["structuredContent"]
        assert q_data["total"] == 2
        assert {item["source"] for item in q_data["items"]} == {"helloman"}

        search_res = client.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "search_events", "arguments": {"query": "review context"}}, req_id=10),
            headers=_auth_headers("token-reader-helloman"),
        )
        assert search_res.status_code == 200
        search_data = search_res.json()["result"]["structuredContent"]
        assert search_data["total"] == 1
        assert search_data["items"][0]["source_event_id"] == "hm-task-1"

        hm_res = client.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "list_helloman_tasks", "arguments": {}}, req_id=11),
            headers=_auth_headers("token-reader-helloman"),
        )
        assert hm_res.status_code == 200
        assert hm_res.json()["result"]["structuredContent"]["total"] == 2

        mem_res = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "search_memories", "arguments": {"query": "review"}},
                req_id=12,
            ),
            headers=_auth_headers("token-reader-helloman"),
        )
        assert mem_res.status_code == 200
        assert mem_res.json()["result"]["structuredContent"]["items"][0]["memory_id"] == "mem-rev-1"

        # get_review_context matches REST /v1/summary facts + timestamps + memory IDs, no leak
        rest_summary = client.get(
            "/v1/summary",
            headers=_auth_headers("token-reader-helloman"),
        )
        assert rest_summary.status_code == 200
        rest_summary_data = rest_summary.json()

        rev_res = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "get_review_context", "arguments": {"query": "review"}},
                req_id=13,
            ),
            headers=_auth_headers("token-reader-helloman"),
        )
        assert rev_res.status_code == 200
        rev = rev_res.json()["result"]["structuredContent"]
        assert rev["events_summary"] == rest_summary_data
        assert "stock-web" not in rev["events_summary"]["by_source"]
        assert rev["citations"]["event_sources"] == ["helloman"]
        assert len(rev["citations"]["helloman_event_ids"]) == 2
        assert all(
            c["id"] and c["source_event_id"] and c["occurred_at"]
            for c in rev["citations"]["helloman_event_ids"]
        )
        assert rev["citations"]["memory_ids"] == [
            {"memory_id": "mem-rev-1", "updated_at": "2026-12-14T10:00:00Z"}
        ]
        assert rev["generated_at"]

        # Reader restricted to stock-web must NOT see helloman tasks in get_review_context
        stock_rev_res = client.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "get_review_context", "arguments": {}}, req_id=14),
            headers=_auth_headers("token-reader-stock"),
        )
        assert stock_rev_res.status_code == 200
        stock_rev = stock_rev_res.json()["result"]["structuredContent"]
        assert stock_rev["citations"]["event_sources"] == ["stock-web"]
        assert stock_rev["helloman_tasks"] == []
        assert stock_rev["citations"]["helloman_event_ids"] == []

        # Write tools rejected without mcp:write (403, -32003)
        for idx, (tool_name, args) in enumerate(
            [
                (
                    "dispatch_quest",
                    {"operation_id": "op-unauth-1", "title": "Nope", "confirmed": True},
                ),
                (
                    "save_memory",
                    {"operation_id": "op-unauth-2", "content": "Nope", "confirmed": True},
                ),
            ],
            start=20,
        ):
            deny_res = client.post(
                "/mcp",
                json=_rpc("tools/call", {"name": tool_name, "arguments": args}, req_id=idx),
                headers=_auth_headers("token-reader-helloman"),
            )
            assert deny_res.status_code == 403
            assert deny_res.json()["error"]["code"] == -32003

        assert write_upstream_calls == []


def test_write_tools_confirmation_idempotency_across_restart_and_conflict(tmp_path: Path) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_stage3_settings(db_file)
    upstream_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        upstream_calls.append(
            {
                "url": str(request.url),
                "idempotency_key": request.headers.get("Idempotency-Key"),
                "body": body,
            }
        )
        if request.url.host == "helloman.example.invalid":
            return httpx.Response(201, json={"quest_id": "quest-888", "title": body.get("title")})
        if request.url.host == "nowledge.example.invalid":
            return httpx.Response(201, json={"memory_id": "mem-999", "content": body.get("content")})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    # First app instance: validation errors, initial writes, conflict check
    app1 = create_app(settings, http_client=httpx.AsyncClient(transport=transport))
    with TestClient(app1) as client1:
        # Missing confirmed=True or operation_id -> -32602, no upstream call
        bad_confirm = client1.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {
                    "name": "dispatch_quest",
                    "arguments": {"operation_id": "op-bad-1", "title": "Need confirm", "confirmed": False},
                },
                req_id=1,
            ),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert bad_confirm.status_code == 200
        assert bad_confirm.json()["error"]["code"] == -32602

        missing_op = client1.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {
                    "name": "save_memory",
                    "arguments": {"operation_id": "   ", "content": "Missing op", "confirmed": True},
                },
                req_id=2,
            ),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert missing_op.status_code == 200
        assert missing_op.json()["error"]["code"] == -32602
        assert len(upstream_calls) == 0

        # Valid dispatch_quest
        dq_args = {
            "operation_id": "op-quest-1",
            "title": "Review portfolio",
            "description": "Check weekly alerts",
            "priority": "high",
            "confirmed": True,
        }
        dq_res = client1.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "dispatch_quest", "arguments": dq_args}, req_id=3),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert dq_res.status_code == 200
        dq_data = dq_res.json()["result"]["structuredContent"]
        assert dq_data["status"] == "completed"
        assert dq_data["quest_id"] == "quest-888"
        assert dq_data["deduplicated"] is False

        # Valid save_memory
        sm_args = {
            "operation_id": "op-mem-1",
            "content": "Stage 3 idempotency verified",
            "title": "Stage 3",
            "category": "learning",
            "tags": ["mcp", "idempotency"],
            "space": "personal",
            "confirmed": True,
        }
        sm_res = client1.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "save_memory", "arguments": sm_args}, req_id=4),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert sm_res.status_code == 200
        sm_data = sm_res.json()["result"]["structuredContent"]
        assert sm_data["status"] == "completed"
        assert sm_data["memory_id"] == "mem-999"
        assert sm_data["deduplicated"] is False

        assert len(upstream_calls) == 2
        assert upstream_calls[0]["idempotency_key"] == "op-quest-1"
        assert upstream_calls[1]["idempotency_key"] == "op-mem-1"

        # Conflict: reuse operation_id with different arguments -> -32009
        conflict_res = client1.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {
                    "name": "dispatch_quest",
                    "arguments": {**dq_args, "title": "Different title"},
                },
                req_id=5,
            ),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert conflict_res.status_code == 200
        assert conflict_res.json()["error"]["code"] == -32009
        assert len(upstream_calls) == 2

    # Second app instance (simulating restart on same SQLite DB): replay must deduplicate without upstream call
    app2 = create_app(settings, http_client=httpx.AsyncClient(transport=transport))
    with TestClient(app2) as client2:
        dq_replay = client2.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "dispatch_quest", "arguments": dq_args}, req_id=6),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert dq_replay.status_code == 200
        dq_replay_data = dq_replay.json()["result"]["structuredContent"]
        assert dq_replay_data["status"] == "completed"
        assert dq_replay_data["quest_id"] == "quest-888"
        assert dq_replay_data["deduplicated"] is True

        sm_replay = client2.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "save_memory", "arguments": sm_args}, req_id=7),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert sm_replay.status_code == 200
        sm_replay_data = sm_replay.json()["result"]["structuredContent"]
        assert sm_replay_data["status"] == "completed"
        assert sm_replay_data["memory_id"] == "mem-999"
        assert sm_replay_data["deduplicated"] is True

        # Conflict still enforced after restart
        cross_type_conflict = client2.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {
                    "name": "save_memory",
                    "arguments": {"operation_id": "op-quest-1", "content": "Reuse id", "confirmed": True},
                },
                req_id=8,
            ),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert cross_type_conflict.status_code == 200
        assert cross_type_conflict.json()["error"]["code"] == -32009

        # Still only the original 2 upstream calls!
        assert len(upstream_calls) == 2


def test_write_tool_upstream_timeout_persists_pending_verification_and_prevents_blind_resend(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_stage3_settings(db_file)
    timeout_attempts = {"quest": 0, "memory": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "helloman.example.invalid":
            timeout_attempts["quest"] += 1
            raise httpx.ReadTimeout("helloman timed out", request=request)
        if request.url.host == "nowledge.example.invalid":
            timeout_attempts["memory"] += 1
            raise httpx.ConnectTimeout("nowledge timed out", request=request)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    app1 = create_app(settings, http_client=httpx.AsyncClient(transport=transport))

    quest_args = {
        "operation_id": "op-timeout-quest-1",
        "title": "Slow quest",
        "description": "Triggers timeout",
        "priority": "normal",
        "confirmed": True,
    }
    mem_args = {
        "operation_id": "op-timeout-mem-1",
        "content": "Slow memory save",
        "confirmed": True,
    }

    with TestClient(app1) as client1:
        q_res = client1.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "dispatch_quest", "arguments": quest_args}, req_id=1),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert q_res.status_code == 200
        q_data = q_res.json()["result"]["structuredContent"]
        assert q_data["status"] == "pending_verification"
        assert q_data["operation_id"] == "op-timeout-quest-1"
        assert q_data["deduplicated"] is False

        m_res = client1.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "save_memory", "arguments": mem_args}, req_id=2),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert m_res.status_code == 200
        m_data = m_res.json()["result"]["structuredContent"]
        assert m_data["status"] == "pending_verification"
        assert m_data["operation_id"] == "op-timeout-mem-1"
        assert m_data["deduplicated"] is False

        # Observable via GET /v1/operations/{operation_id} and GET /v1/operations?status=pending_verification
        op_res = client1.get(
            "/v1/operations/op-timeout-quest-1",
            headers=_auth_headers("token-reader-helloman"),
        )
        assert op_res.status_code == 200
        op_body = op_res.json()
        assert op_body["operation_id"] == "op-timeout-quest-1"
        assert op_body["status"] == "pending_verification"
        assert op_body["action_type"] == "dispatch_quest"

        list_ops = client1.get(
            "/v1/operations",
            params={"status": "pending_verification"},
            headers=_auth_headers("token-reader-helloman"),
        )
        assert list_ops.status_code == 200
        pending_ids = {item["operation_id"] for item in list_ops.json()["items"]}
        assert {"op-timeout-quest-1", "op-timeout-mem-1"}.issubset(pending_ids)

    # Restart app on same SQLite DB and replay same operation_ids: must NOT blindly re-send upstream
    app2 = create_app(settings, http_client=httpx.AsyncClient(transport=transport))
    with TestClient(app2) as client2:
        q_replay = client2.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "dispatch_quest", "arguments": quest_args}, req_id=3),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert q_replay.status_code == 200
        q_replay_data = q_replay.json()["result"]["structuredContent"]
        assert q_replay_data["status"] == "pending_verification"
        assert q_replay_data["deduplicated"] is True

        m_replay = client2.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "save_memory", "arguments": mem_args}, req_id=4),
            headers=_auth_headers("token-mcp-writer"),
        )
        assert m_replay.status_code == 200
        m_replay_data = m_replay.json()["result"]["structuredContent"]
        assert m_replay_data["status"] == "pending_verification"
        assert m_replay_data["deduplicated"] is True

    assert timeout_attempts == {"quest": 1, "memory": 1}
