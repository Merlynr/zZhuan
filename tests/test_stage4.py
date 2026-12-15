from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from zzhuan.ai import ModelAliasConfig
from zzhuan.app import create_app
from zzhuan.config import (
    NowledgeMemConfig,
    Settings,
    SourceCredential,
    UpstreamSyncConfig,
    load_settings,
)


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_stage4_settings(
    db_path: Path,
    *,
    brief_max_requests: int | None = 5,
    brief_max_concurrency: int = 4,
    brief_allowed_sources: list[str] | None = None,
    brief_allowed_fields: list[str] | None = None,
) -> Settings:
    return Settings(
        timezone="Asia/Shanghai",
        db_path=str(db_path),
        credentials=[
            SourceCredential(
                name="app-alpha",
                token="token-alpha",
                allowed_write_sources=["stock-web", "helloman", "private-journal"],
                allowed_read_sources=["stock-web", "helloman", "private-journal"],
                scopes=["events:write", "events:read", "ai:use"],
                allowed_event_fields=["*"],
            ),
            SourceCredential(
                name="app-beta",
                token="token-beta",
                allowed_write_sources=["helloman"],
                allowed_read_sources=["helloman"],
                scopes=["events:read", "ai:use"],
                allowed_event_fields=["*"],
            ),
            SourceCredential(
                name="no-ai-app",
                token="token-no-ai",
                allowed_write_sources=["stock-web"],
                allowed_read_sources=["stock-web"],
                scopes=["events:read", "events:write"],
                allowed_event_fields=["*"],
            ),
            SourceCredential(
                name="admin-app",
                token="token-admin",
                allowed_write_sources=["*"],
                allowed_read_sources=["*"],
                scopes=["*"],
                allowed_event_fields=["*"],
            ),
        ],
        stock_web=UpstreamSyncConfig(
            enabled=False,
            base_url="https://stock-web.example.invalid",
            token="stock-upstream-token",
        ),
        helloman=UpstreamSyncConfig(
            enabled=False,
            base_url="https://helloman.example.invalid",
            token="helloman-upstream-token",
        ),
        nowledge_mem=NowledgeMemConfig(
            base_url="https://nowledge.example.invalid",
            token="nowledge-upstream-token",
            default_space="personal",
            timeout_seconds=5.0,
        ),
        ai_models=[
            ModelAliasConfig(
                alias="brief-default",
                base_url="https://llm-primary.example.invalid/v1",
                model="gpt-4o-mini-2025",
                allowed_privacy_levels=["public", "internal", "personal"],
                api_key="sk-primary-inline",
                timeout_seconds=10.0,
                max_output_tokens=120,
                allowed_apps=["app-alpha", "admin-app"],
                allowed_sources=brief_allowed_sources or ["stock-web", "helloman"],
                allowed_fields=brief_allowed_fields
                or [
                    "id",
                    "source",
                    "source_event_id",
                    "event_type",
                    "occurred_at",
                    "summary",
                    "level",
                    "detail.state",
                    "detail.rule_name",
                ],
                max_concurrency=brief_max_concurrency,
                max_requests_per_app=brief_max_requests,
            ),
            ModelAliasConfig(
                alias="local-private",
                base_url="http://127.0.0.1:11434/v1",
                model="qwen2.5:14b",
                allowed_privacy_levels=["public", "internal", "personal", "sensitive"],
                api_key_env="LOCAL_PRIVATE_API_KEY",
                timeout_seconds=15.0,
                max_output_tokens=512,
                allowed_apps=["*"],
                allowed_sources=["*"],
                allowed_fields=[
                    "id",
                    "source",
                    "source_event_id",
                    "event_type",
                    "occurred_at",
                    "summary",
                    "level",
                    "detail",
                ],
                max_concurrency=2,
            ),
        ],
    )


def _seed_review_data(client: TestClient) -> dict[str, Any]:
    # 1. Stock-web alerts (via sync endpoint to populate sync_cursor + gap flag)
    sync_res = client.post(
        "/v1/sync/stock-web/run",
        headers=_auth_headers("token-admin"),
    )
    assert sync_res.status_code == 200

    # 2. Additional stock-web alert with sensitive detail fields
    stock_ev = client.post(
        "/v1/events",
        headers=_auth_headers("token-alpha"),
        json={
            "source": "stock-web",
            "source_event_id": "sw-alert-extra-1",
            "event_type": "stock.alert",
            "occurred_at": "2026-12-14T09:15:00+08:00",
            "summary": "600519 triggered MA20 breakout alert",
            "level": "warn",
            "detail": {
                "rule_name": "MA20_BREAKOUT",
                "stock_code": "600519",
                "amount": 185000,
                "secret_note": "do-not-leak-stock-note",
            },
        },
    )
    assert stock_ev.status_code == 201
    stock_ev_id = stock_ev.json()["event"]["id"]

    # 3. Helloman tasks via /v1/sync/helloman/tasks (with sensitive diary_text & amount)
    task_res = client.post(
        "/v1/sync/helloman/tasks",
        headers=_auth_headers("token-alpha"),
        json=[
            {
                "task_id": "hm-101",
                "state": "done",
                "title": "Review weekly portfolio rules",
                "occurred_at": "2026-12-14T10:00:00+08:00",
                "source_event_id": "hm-sync-101",
                "diary_text": "SENSITIVE_DIARY_ALPHA_DO_NOT_SEND",
                "amount": 99999,
            },
            {
                "task_id": "hm-102",
                "state": "undone",
                "title": "Rebalance cash reserve",
                "occurred_at": "2026-12-14T11:00:00+08:00",
                "source_event_id": "hm-sync-102",
                "diary_text": "SENSITIVE_DIARY_BETA_DO_NOT_SEND",
            },
            {
                "task_id": "hm-103",
                "state": "cancelled",
                "title": "Old expired alert check",
                "occurred_at": "2026-12-14T12:00:00+08:00",
                "source_event_id": "hm-sync-103",
            },
        ],
    )
    assert task_res.status_code == 201
    task_ids = [item["event"]["id"] for item in task_res.json()["items"]]

    # 4. Unauthorized source event for brief-default (private-journal)
    priv_res = client.post(
        "/v1/events",
        headers=_auth_headers("token-alpha"),
        json={
            "source": "private-journal",
            "source_event_id": "pj-1",
            "event_type": "journal.entry",
            "occurred_at": "2026-12-14T13:00:00+08:00",
            "summary": "CONFIDENTIAL_JOURNAL_SUMMARY_SECRET",
            "level": "info",
            "detail": {
                "diary_text": "CONFIDENTIAL_JOURNAL_BODY_SECRET",
                "amount": 123456,
            },
        },
    )
    assert priv_res.status_code == 201
    priv_id = priv_res.json()["event"]["id"]

    return {
        "stock_ev_id": stock_ev_id,
        "task_ids": task_ids,
        "private_ev_id": priv_id,
    }


def _make_upstream_http_mock(
    *,
    nowledge_status: int = 200,
    memories: list[dict[str, Any]] | None = None,
) -> httpx.MockTransport:
    mem_items = memories if memories is not None else [
        {
            "memory_id": "mem-rule-1",
            "title": "仓位与止损铁律",
            "content": "单票不超过总仓位 20%，跌破 20 日线必须复核。",
            "labels": ["原则", "规则"],
            "space": "personal",
            "updated_at": "2026-12-10T08:00:00Z",
        },
        {
            "memory_id": "mem-goal-2",
            "title": "年度复盘目标",
            "content": "每周日完成一次跨源复盘并清理 undone 任务。",
            "labels": ["目标"],
            "space": "personal",
            "updated_at": "2026-12-12T08:00:00Z",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stock-web.example.invalid":
            return httpx.Response(
                200,
                json={
                    "alerts": [
                        {
                            "uid": "sw-poll-1",
                            "event_type": "stock.alert",
                            "occurred_at": "2026-12-14T08:30:00+08:00",
                            "summary": "000001 RSI oversold alert",
                            "level": "warn",
                            "stock_code": "000001",
                            "amount": 55000,
                        }
                    ],
                    "next_cursor": "cursor-sw-1",
                    "more": False,
                    "gap": True,
                },
            )
        if request.url.host == "nowledge.example.invalid":
            if nowledge_status >= 400:
                return httpx.Response(nowledge_status, json={"error": "nowledge down"})
            return httpx.Response(200, json={"memories": mem_items})
        return httpx.Response(404, json={"error": "unexpected upstream host"})

    return httpx.MockTransport(handler)


def test_stage4_toml_config_and_model_alias_authorization(tmp_path: Path) -> None:
    toml_file = tmp_path / "config.toml"
    db_file = tmp_path / "stage4_cfg.db"
    toml_file.write_text(
        f"""
timezone = "Asia/Shanghai"
db_path = "{db_file.as_posix()}"

[[ai_models]]
alias = "brief-default"
base_url = "https://llm.example.invalid/v1"
model = "gpt-4o-mini"
api_key = "sk-brief-from-toml"
max_output_tokens = 800
allowed_apps = ["app-alpha"]
allowed_sources = ["stock-web", "helloman"]
allowed_fields = ["id", "source", "summary", "level"]
max_concurrency = 3
max_requests_per_app = 10

[[ai_models]]
alias = "local-private"
base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5:14b"
api_key_env = "LOCAL_LLM_KEY"
max_output_tokens = 2048
allowed_apps = ["*"]
allowed_sources = ["*"]
allowed_fields = ["id", "source", "summary", "detail"]
max_concurrency = 2

[[credentials]]
name = "app-alpha"
token = "token-alpha"
allowed_read_sources = ["*"]
scopes = ["events:read", "ai:use"]

[[credentials]]
name = "app-beta"
token = "token-beta"
allowed_read_sources = ["helloman"]
scopes = ["events:read", "ai:use"]

[[credentials]]
name = "no-ai-app"
token = "token-no-ai"
allowed_read_sources = ["stock-web"]
scopes = ["events:read"]
""",
        encoding="utf-8",
    )

    loaded = load_settings(toml_file)
    assert [m.alias for m in loaded.ai_models] == ["brief-default", "local-private"]
    assert loaded.ai_models[0].resolved_api_key() == "sk-brief-from-toml"

    app = create_app(loaded)
    with TestClient(app) as client:
        # Unauthenticated -> 401
        assert client.get("/v1/models").status_code == 401

        # Missing ai:use scope -> 403
        no_scope_models = client.get("/v1/models", headers=_auth_headers("token-no-ai"))
        assert no_scope_models.status_code == 403
        no_scope_chat = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("token-no-ai"),
            json={"model": "local-private", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert no_scope_chat.status_code == 403
        no_scope_usage = client.get("/v1/ai/usage", headers=_auth_headers("token-no-ai"))
        assert no_scope_usage.status_code == 403

        # app-alpha sees both brief-default and local-private
        alpha_models = client.get("/v1/models", headers=_auth_headers("token-alpha"))
        assert alpha_models.status_code == 200
        alpha_body = alpha_models.json()
        assert alpha_body["object"] == "list"
        assert [m["id"] for m in alpha_body["data"]] == ["brief-default", "local-private"]

        # app-beta sees only local-private (not brief-default)
        beta_models = client.get("/v1/models", headers=_auth_headers("token-beta"))
        assert beta_models.status_code == 200
        assert [m["id"] for m in beta_models.json()["data"]] == ["local-private"]

        # app-beta calling unauthorized alias brief-default -> 403
        forbidden_alias = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("token-beta"),
            json={"model": "brief-default", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert forbidden_alias.status_code == 403

        # Unknown alias -> 404
        unknown_alias = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("token-alpha"),
            json={"model": "unknown-alias", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert unknown_alias.status_code == 404


def test_stage4_chat_completions_json_sse_limits_and_usage_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCAL_PRIVATE_API_KEY", "sk-local-from-env")
    settings = _make_stage4_settings(tmp_path / "stage4_chat.db", brief_max_requests=2)

    captured_requests: list[dict[str, Any]] = []

    def ai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(
            {
                "url": str(request.url),
                "authorization": request.headers.get("Authorization"),
                "body": body,
            }
        )
        if body.get("stream"):
            sse_chunks = [
                {
                    "id": "chatcmpl-sse-1",
                    "object": "chat.completion.chunk",
                    "model": "qwen2.5:14b-instruct",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello "}, "finish_reason": None}],
                },
                {
                    "id": "chatcmpl-sse-1",
                    "object": "chat.completion.chunk",
                    "model": "qwen2.5:14b-instruct",
                    "choices": [{"index": 0, "delta": {"content": "world!"}, "finish_reason": "stop"}],
                },
                {
                    "id": "chatcmpl-sse-1",
                    "object": "chat.completion.chunk",
                    "model": "qwen2.5:14b-instruct",
                    "choices": [],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
                },
            ]
            lines = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in sse_chunks) + "data: [DONE]\n\n"
            return httpx.Response(
                200,
                content=lines.encode("utf-8"),
                headers={"content-type": "text/event-stream"},
            )

        if body.get("messages") and body["messages"][0].get("content") == "trigger-500":
            return httpx.Response(500, json={"error": {"message": "upstream failure"}})

        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-json-1",
                "object": "chat.completion",
                "model": "gpt-4o-mini-2025-01",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Brief summary ready."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 25, "completion_tokens": 15, "total_tokens": 40},
            },
        )

    ai_client = httpx.AsyncClient(transport=httpx.MockTransport(ai_handler))
    app = create_app(settings, ai_client=ai_client)

    with TestClient(app) as client:
        # 1. Standard JSON completion on brief-default: verifies API key injection + max_output_tokens capping
        res1 = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("token-alpha"),
            json={
                "model": "brief-default",
                "messages": [{"role": "user", "content": "Summarize week"}],
                "max_tokens": 9999,
            },
        )
        assert res1.status_code == 200
        assert res1.json()["choices"][0]["message"]["content"] == "Brief summary ready."
        assert captured_requests[0]["url"] == "https://llm-primary.example.invalid/v1/chat/completions"
        assert captured_requests[0]["authorization"] == "Bearer sk-primary-inline"
        assert captured_requests[0]["body"]["model"] == "gpt-4o-mini-2025"
        assert captured_requests[0]["body"]["max_tokens"] == 120
        assert captured_requests[0]["body"]["stream"] is False

        # 2. Second JSON call on brief-default with max_completion_tokens > 120 -> capped to 120
        res2 = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("token-alpha"),
            json={
                "model": "brief-default",
                "messages": [{"role": "user", "content": "Second call"}],
                "max_completion_tokens": 450,
            },
        )
        assert res2.status_code == 200
        assert captured_requests[1]["body"]["max_completion_tokens"] == 120

        # 3. Third call by app-alpha on brief-default hits max_requests_per_app=2 -> 429
        res3_rate_limited = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("token-alpha"),
            json={
                "model": "brief-default",
                "messages": [{"role": "user", "content": "Over quota"}],
            },
        )
        assert res3_rate_limited.status_code == 429

        # 4. SSE stream=True on local-private by app-beta: verifies env API key + stream_options + chunking
        stream_events: list[str] = []
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=_auth_headers("token-beta"),
            json={
                "model": "local-private",
                "stream": True,
                "messages": [{"role": "user", "content": "Stream hello"}],
            },
        ) as stream_res:
            assert stream_res.status_code == 200
            assert "text/event-stream" in stream_res.headers["content-type"]
            raw_sse = stream_res.read().decode("utf-8")

        for line in raw_sse.splitlines():
            if line.startswith("data: "):
                stream_events.append(line[6:])

        assert any("Hello " in ev for ev in stream_events)
        assert any("world!" in ev for ev in stream_events)
        assert stream_events[-1] == "[DONE]"
        assert captured_requests[2]["url"] == "http://127.0.0.1:11434/v1/chat/completions"
        assert captured_requests[2]["authorization"] == "Bearer sk-local-from-env"
        assert captured_requests[2]["body"]["model"] == "qwen2.5:14b"
        assert captured_requests[2]["body"]["max_tokens"] == 512
        assert captured_requests[2]["body"]["stream"] is True
        assert captured_requests[2]["body"]["stream_options"]["include_usage"] is True

        # 5. Upstream 500 error mapped to 502 and recorded as status="error"
        err_res = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("token-beta"),
            json={
                "model": "local-private",
                "messages": [{"role": "user", "content": "trigger-500"}],
            },
        )
        assert err_res.status_code == 502

        # 6. GET /v1/ai/usage verification & caller isolation
        alpha_usage = client.get("/v1/ai/usage", headers=_auth_headers("token-alpha"))
        assert alpha_usage.status_code == 200
        alpha_data = alpha_usage.json()
        assert alpha_data["total"] == 3
        assert all(item["app_name"] == "app-alpha" for item in alpha_data["items"])
        alpha_statuses = [item["status"] for item in alpha_data["items"]]
        assert alpha_statuses.count("ok") == 2
        assert alpha_statuses.count("rate_limited") == 1
        ok_alpha = next(item for item in alpha_data["items"] if item["status"] == "ok")
        assert ok_alpha["actual_model"] == "gpt-4o-mini-2025-01"
        assert ok_alpha["latency_ms"] >= 0.0
        assert ok_alpha["prompt_tokens"] == 25
        assert ok_alpha["completion_tokens"] == 15
        assert ok_alpha["total_tokens"] == 40
        assert alpha_data["aggregates"]["prompt_tokens"] == 50
        assert alpha_data["aggregates"]["completion_tokens"] == 30
        assert alpha_data["aggregates"]["total_tokens"] == 80

        # Non-wildcard caller app-alpha cannot read app-beta's usage logs
        cross_query = client.get(
            "/v1/ai/usage",
            params={"app_name": "app-beta"},
            headers=_auth_headers("token-alpha"),
        )
        assert cross_query.status_code == 200
        assert cross_query.json()["total"] == 0
        assert cross_query.json()["items"] == []

        # Non-wildcard caller app-beta sees only its own SSE + error usage records
        beta_usage = client.get("/v1/ai/usage", headers=_auth_headers("token-beta"))
        assert beta_usage.status_code == 200
        beta_data = beta_usage.json()
        assert beta_data["total"] == 2
        assert all(item["app_name"] == "app-beta" for item in beta_data["items"])
        sse_record = next(item for item in beta_data["items"] if item["stream"] is True)
        assert sse_record["status"] == "ok"
        assert sse_record["actual_model"] == "qwen2.5:14b-instruct"
        assert sse_record["prompt_tokens"] == 11
        assert sse_record["completion_tokens"] == 7
        assert sse_record["total_tokens"] == 18
        assert sse_record["latency_ms"] >= 0.0
        err_record = next(item for item in beta_data["items"] if item["status"] == "error")
        assert "500" in (err_record["error_message"] or "")

        # Wildcard admin caller sees all 5 records across both callers
        admin_usage = client.get("/v1/ai/usage", headers=_auth_headers("token-admin"))
        assert admin_usage.status_code == 200
        assert admin_usage.json()["total"] == 5
        assert set(admin_usage.json()["aggregates"]["by_app"].keys()) == {"app-alpha", "app-beta"}


def test_stage4_weekly_report_outbound_field_allowlisting(tmp_path: Path) -> None:
    settings = _make_stage4_settings(tmp_path / "stage4_allowlist.db")
    upstream_http = _make_upstream_http_mock()
    captured_ai_payloads: list[dict[str, Any]] = []

    def ai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_ai_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-allow-1",
                "object": "chat.completion",
                "model": "gpt-4o-mini-2025",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "# AI 周报\n- 告警处理 [event:1] [memory:mem-rule-1]",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
            },
        )

    app = create_app(
        settings,
        http_client=httpx.AsyncClient(transport=upstream_http),
        ai_client=httpx.AsyncClient(transport=httpx.MockTransport(ai_handler)),
    )

    with TestClient(app) as client:
        _seed_review_data(client)

        res = client.post(
            "/v1/reports/weekly",
            headers=_auth_headers("token-alpha"),
            json={"use_ai": True, "model_alias": "brief-default"},
        )
        assert res.status_code == 200
        report = res.json()
        assert report["ai_used"] is True
        assert report["degraded"] is False
        assert report["outbound_policy"]["model_alias"] == "brief-default"
        assert report["outbound_policy"]["allowed_sources"] == ["stock-web", "helloman"]
        assert report["outbound_policy"]["total_events_considered"] == 6
        assert report["outbound_policy"]["sent_event_count"] == 5
        assert report["outbound_policy"]["filtered_out_event_count"] == 1

        # Verify exact serialized outbound context sent to the upstream model
        assert len(captured_ai_payloads) == 1
        raw_outbound_text = json.dumps(captured_ai_payloads[0], ensure_ascii=False)
        outbound_ctx = json.loads(captured_ai_payloads[0]["messages"][1]["content"])

        # Unauthorized source event (private-journal) must be completely absent
        assert "private-journal" not in outbound_ctx["sources"]
        assert "private-journal" not in outbound_ctx["event_counts_by_source"]
        assert "CONFIDENTIAL_JOURNAL_SUMMARY_SECRET" not in raw_outbound_text
        assert "CONFIDENTIAL_JOURNAL_BODY_SECRET" not in raw_outbound_text
        assert "123456" not in raw_outbound_text

        # Non-allowlisted sensitive detail fields must be stripped from stock-web & helloman events
        assert "SENSITIVE_DIARY_ALPHA_DO_NOT_SEND" not in raw_outbound_text
        assert "SENSITIVE_DIARY_BETA_DO_NOT_SEND" not in raw_outbound_text
        assert "do-not-leak-stock-note" not in raw_outbound_text
        assert "185000" not in raw_outbound_text
        assert "99999" not in raw_outbound_text
        assert "55000" not in raw_outbound_text

        sent_events = outbound_ctx["events"]
        assert len(sent_events) == 5
        assert {ev["source"] for ev in sent_events} == {"stock-web", "helloman"}
        for ev in sent_events:
            detail = ev.get("detail") or {}
            assert "amount" not in detail
            assert "diary_text" not in detail
            assert "stock_code" not in detail
            assert "secret_note" not in detail

        # Allowlisted detail fields (detail.state, detail.rule_name) ARE preserved
        stock_extra = next(ev for ev in sent_events if ev["source_event_id"] == "sw-alert-extra-1")
        assert stock_extra["detail"] == {"rule_name": "MA20_BREAKOUT"}
        hm_done = next(ev for ev in sent_events if ev["source_event_id"] == "hm-sync-101")
        assert hm_done["detail"] == {"state": "done"}


def test_stage4_cited_weekly_report_and_failure_degradation(tmp_path: Path) -> None:
    settings = _make_stage4_settings(tmp_path / "stage4_report.db")
    upstream_http = _make_upstream_http_mock()
    ai_mode = {"behavior": "ok"}

    def ai_handler(request: httpx.Request) -> httpx.Response:
        if ai_mode["behavior"] == "500":
            return httpx.Response(500, json={"error": "model overloaded"})
        if ai_mode["behavior"] == "timeout":
            raise httpx.ReadTimeout("upstream read timed out", request=request)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-report-ok",
                "object": "chat.completion",
                "model": "gpt-4o-mini-2025",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": (
                                "# AI 复盘摘要\n"
                                "- stock-web 告警：600519 突破 20 日线 [event:sw-alert-extra-1]\n"
                                "- helloman 任务：done=1, undone=1, cancelled=1\n"
                                "- 遵守规则 [memory:mem-rule-1] 与目标 [memory:mem-goal-2]"
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 55, "total_tokens": 175},
            },
        )

    app = create_app(
        settings,
        http_client=httpx.AsyncClient(transport=upstream_http),
        ai_client=httpx.AsyncClient(transport=httpx.MockTransport(ai_handler)),
    )

    with TestClient(app) as client:
        seeded = _seed_review_data(client)

        # 1. Structured report without AI (GET /v1/reports/weekly?use_ai=false)
        structured_res = client.get(
            "/v1/reports/weekly",
            headers=_auth_headers("token-alpha"),
            params={"date_from": "2026-12-14", "date_to": "2026-12-14", "use_ai": "false"},
        )
        assert structured_res.status_code == 200
        structured = structured_res.json()
        assert structured["ai_used"] is False
        assert structured["degraded"] is False
        assert structured["degrade_reason"] is None
        assert structured["memories_status"] == "ok"
        assert structured["summary"]["total"] == 6
        assert structured["summary"]["by_source"]["stock-web"] == 2
        assert structured["summary"]["by_source"]["helloman"] == 3
        assert structured["highlights"]["helloman_task_counts"] == {
            "done": 1,
            "undone": 1,
            "cancelled": 1,
        }
        assert len(structured["highlights"]["stock_alerts"]) == 2
        assert structured["sync_status"]["has_gaps"] is True
        assert "stock-web" in structured["sync_status"]["gap_sources"]
        assert set(structured["citations"]["memory_ids"]) == {"mem-rule-1", "mem-goal-2"}
        assert seeded["stock_ev_id"] in structured["citations"]["event_ids"]
        for tid in seeded["task_ids"]:
            assert tid in structured["citations"]["event_ids"]
        assert "[event:" in structured["draft"]
        assert "[memory:mem-rule-1]" in structured["draft"]
        assert "[memory:mem-goal-2]" in structured["draft"]
        deterministic_draft = structured["draft"]

        # 2. Cited AI draft (POST /v1/reports/weekly with use_ai=true)
        ai_ok_res = client.post(
            "/v1/reports/weekly",
            headers=_auth_headers("token-alpha"),
            json={"date_from": "2026-12-14", "date_to": "2026-12-14", "use_ai": True},
        )
        assert ai_ok_res.status_code == 200
        ai_ok = ai_ok_res.json()
        assert ai_ok["ai_used"] is True
        assert ai_ok["degraded"] is False
        assert ai_ok["degrade_reason"] is None
        assert ai_ok["model_alias"] == "brief-default"
        assert ai_ok["ai_model"] == "gpt-4o-mini-2025"
        assert ai_ok["ai_usage"]["total_tokens"] == 175
        assert "# AI 复盘摘要" in ai_ok["draft"]
        assert "[memory:mem-rule-1]" in ai_ok["draft"]
        assert ai_ok["fallback_draft"] == deterministic_draft

        # 3. Upstream AI returns 500 -> /v1/reports/weekly still returns 200 with degraded=True
        ai_mode["behavior"] = "500"
        deg_500_res = client.post(
            "/v1/reports/weekly",
            headers=_auth_headers("token-alpha"),
            json={"date_from": "2026-12-14", "date_to": "2026-12-14", "use_ai": True},
        )
        assert deg_500_res.status_code == 200
        deg_500 = deg_500_res.json()
        assert deg_500["ai_used"] is False
        assert deg_500["degraded"] is True
        assert "500" in (deg_500["degrade_reason"] or "")
        assert deg_500["summary"]["total"] == 6
        assert deg_500["sync_status"]["has_gaps"] is True
        assert deg_500["draft"] == deterministic_draft
        assert deg_500["fallback_draft"] == deterministic_draft
        assert set(deg_500["citations"]["memory_ids"]) == {"mem-rule-1", "mem-goal-2"}

        # 4. Upstream AI times out -> /v1/reports/weekly still returns 200 with degraded=True
        ai_mode["behavior"] = "timeout"
        deg_timeout_res = client.get(
            "/v1/reports/weekly",
            headers=_auth_headers("token-alpha"),
            params={"date_from": "2026-12-14", "date_to": "2026-12-14", "use_ai": "true"},
        )
        assert deg_timeout_res.status_code == 200
        deg_timeout = deg_timeout_res.json()
        assert deg_timeout["ai_used"] is False
        assert deg_timeout["degraded"] is True
        assert "timed out" in (deg_timeout["degrade_reason"] or "").lower()
        assert deg_timeout["summary"]["by_source"]["helloman"] == 3
        assert deg_timeout["sync_status"]["cursors"][0]["source"] == "stock-web"
        assert deg_timeout["draft"] == deterministic_draft
        assert deg_timeout["fallback_draft"] == deterministic_draft
