from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from zzhuan.ai import ModelAliasConfig
from zzhuan.app import create_app
from zzhuan.backup import BackupError, restore_sqlite, verify_sqlite_integrity
from zzhuan.config import (
    ForwardRule,
    NowledgeMemConfig,
    Settings,
    SourceCredential,
    UpstreamSyncConfig,
)
from zzhuan.db import Database, EventIn
from zzhuan.delivery import TelegramTarget, WebhookTarget
from zzhuan.mcp import MCP_PROTOCOL_VERSION, MCP_SESSION_HEADER


def _auth_headers(
    token: str,
    *,
    session_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    if session_id is not None:
        headers[MCP_SESSION_HEADER] = session_id
    if request_id is not None:
        headers["X-Request-Id"] = request_id
    return headers


def _rpc(
    method: str,
    params: dict[str, Any] | None = None,
    req_id: int | str | None = 1,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    return payload


def _init_mcp_session(client: TestClient, token: str) -> str:
    init_res = client.post(
        "/mcp",
        json=_rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "clientInfo": {"name": "stage5-verifier", "version": "1.0"},
            },
            req_id=1,
        ),
        headers=_auth_headers(token),
    )
    assert init_res.status_code == 200, init_res.text
    session_id = init_res.headers.get(MCP_SESSION_HEADER)
    assert session_id

    notif_res = client.post(
        "/mcp",
        json=_rpc("notifications/initialized", {}, req_id=None),
        headers=_auth_headers(token, session_id=session_id),
    )
    assert notif_res.status_code == 202
    return session_id


def test_fourth_app_homelab_ups_expansion_via_settings_only(tmp_path: Path) -> None:
    """Verify a 4th app (`homelab-ups`) works purely via Settings with zero core changes."""
    db_path = tmp_path / "stage5_expansion.db"
    settings = Settings(
        timezone="Asia/Shanghai",
        db_path=str(db_path),
        credentials=[
            SourceCredential(
                name="homelab-ups",
                token="token-ups",
                allowed_write_sources=["homelab-ups"],
                allowed_read_sources=["homelab-ups"],
                scopes=["events:write", "events:read"],
            ),
            SourceCredential(
                name="stock-reader",
                token="token-stock-reader",
                allowed_write_sources=["stock-web"],
                allowed_read_sources=["stock-web"],
                scopes=["events:write", "events:read"],
            ),
            SourceCredential(
                name="hub-admin",
                token="token-hub-admin",
                allowed_write_sources=["*"],
                allowed_read_sources=["*"],
                scopes=["*"],
            ),
        ],
        forward_rules=[
            ForwardRule(
                name="ups-webhook-rule",
                sources=["homelab-ups"],
                levels=["warn", "error", "critical"],
                target_type="webhook",
                target_name="ups-webhook",
            ),
            ForwardRule(
                name="ups-telegram-rule",
                sources=["homelab-ups"],
                levels=["error", "critical"],
                target_type="telegram",
                target_name="ops-bot",
            ),
        ],
        webhook_targets=[
            WebhookTarget(
                name="ups-webhook",
                url="https://ups-hook.example.invalid/events",
                headers={"X-UPS-Secret": "ups-s3cr3t"},
            ),
        ],
        telegram_bots=[
            TelegramTarget(
                alias="ops-bot",
                token="tg-ops-token",
                chat_id="-100777",
                topic_id=12,
                allowed_fields=["id", "source", "event_type", "level", "summary", "detail.url"],
            ),
        ],
    )

    captured_deliveries: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_deliveries.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "json": body,
            }
        )
        if request.url.host == "api.telegram.org":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})
        return httpx.Response(200, json={"accepted": True})

    app = create_app(
        settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with TestClient(app) as client:
        # 1. Cross-source write rejected (403)
        spoofed = client.post(
            "/v1/events",
            headers=_auth_headers("token-ups"),
            json={
                "source": "stock-web",
                "source_event_id": "ups-spoof-1",
                "event_type": "power.outage",
                "occurred_at": "2026-12-14T12:00:00+08:00",
                "summary": "Unauthorized cross-source write",
                "level": "error",
            },
        )
        assert spoofed.status_code == 403

        # 2. Seed homelab-ups event + stock-web event
        ups_ev = client.post(
            "/v1/events",
            headers=_auth_headers("token-ups"),
            json={
                "source": "homelab-ups",
                "source_event_id": "ups-batt-low-1",
                "event_type": "ups.battery_low",
                "occurred_at": "2026-12-14T12:05:00+08:00",
                "summary": "Rack UPS switched to battery (18% remaining)",
                "level": "error",
                "detail": {"battery_pct": 18, "url": "https://ups.local/status"},
            },
        )
        assert ups_ev.status_code == 201
        assert ups_ev.json()["created"] is True
        assert ups_ev.json()["deliveries_created"] == 2

        stock_ev = client.post(
            "/v1/events",
            headers=_auth_headers("token-stock-reader"),
            json={
                "source": "stock-web",
                "source_event_id": "sw-isolated-1",
                "event_type": "price.alert",
                "occurred_at": "2026-12-14T12:06:00+08:00",
                "summary": "Stock-web private alert",
                "level": "warn",
            },
        )
        assert stock_ev.status_code == 201

        # 3. Cross-source read isolation across REST /v1/events, /v1/summary, and /mcp
        stock_list = client.get(
            "/v1/events",
            params={"source": "homelab-ups"},
            headers=_auth_headers("token-stock-reader"),
        )
        assert stock_list.status_code == 200
        assert stock_list.json()["total"] == 0
        assert stock_list.json()["items"] == []

        stock_summary = client.get("/v1/summary", headers=_auth_headers("token-stock-reader"))
        assert stock_summary.status_code == 200
        assert stock_summary.json()["total"] == 1
        assert "homelab-ups" not in stock_summary.json()["by_source"]

        ups_list = client.get("/v1/events", headers=_auth_headers("token-ups"))
        assert ups_list.status_code == 200
        assert ups_list.json()["total"] == 1
        assert ups_list.json()["items"][0]["source"] == "homelab-ups"

        ups_summary = client.get("/v1/summary", headers=_auth_headers("token-ups"))
        assert ups_summary.status_code == 200
        assert ups_summary.json()["total"] == 1
        assert ups_summary.json()["by_source"] == {"homelab-ups": 1}

        admin_summary = client.get("/v1/summary", headers=_auth_headers("token-hub-admin"))
        assert admin_summary.status_code == 200
        assert admin_summary.json()["total"] == 2
        assert admin_summary.json()["by_source"] == {"homelab-ups": 1, "stock-web": 1}

        # MCP query isolation
        ups_mcp_res = client.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "query_events", "arguments": {}}, req_id=10),
            headers=_auth_headers("token-ups"),
        )
        assert ups_mcp_res.status_code == 200
        ups_mcp_data = ups_mcp_res.json()["result"]["structuredContent"]
        assert ups_mcp_data["total"] == 1
        assert {item["source"] for item in ups_mcp_data["items"]} == {"homelab-ups"}

        stock_mcp_res = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "query_events", "arguments": {"source": "homelab-ups"}},
                req_id=11,
            ),
            headers=_auth_headers("token-stock-reader"),
        )
        assert stock_mcp_res.status_code == 200
        assert stock_mcp_res.json()["result"]["structuredContent"]["total"] == 0

        admin_mcp_res = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "query_events", "arguments": {"source": "homelab-ups"}},
                req_id=12,
            ),
            headers=_auth_headers("token-hub-admin"),
        )
        assert admin_mcp_res.status_code == 200
        assert admin_mcp_res.json()["result"]["structuredContent"]["total"] == 1

        # 4. Delivery reuse: process webhook + Telegram forwarding for homelab-ups
        proc_res = client.post(
            "/v1/deliveries/process",
            headers=_auth_headers("token-hub-admin"),
        )
        assert proc_res.status_code == 200
        proc_body = proc_res.json()
        assert proc_body["processed"] == 2
        assert proc_body["sent"] == 2
        assert proc_body["failed"] == 0

        by_url = {req["url"]: req for req in captured_deliveries}
        assert "https://ups-hook.example.invalid/events" in by_url
        wh_req = by_url["https://ups-hook.example.invalid/events"]
        assert wh_req["headers"]["x-ups-secret"] == "ups-s3cr3t"
        assert wh_req["headers"]["x-zzhuan-delivery-id"]
        assert wh_req["json"]["delivery_key"] == wh_req["headers"]["x-zzhuan-delivery-id"]
        assert wh_req["json"]["event"]["source"] == "homelab-ups"
        assert wh_req["json"]["event"]["source_event_id"] == "ups-batt-low-1"

        tg_url = "https://api.telegram.org/bottg-ops-token/sendMessage"
        assert tg_url in by_url
        tg_req = by_url[tg_url]
        assert tg_req["json"]["chat_id"] == "-100777"
        assert tg_req["json"]["message_thread_id"] == 12
        assert "homelab-ups" in tg_req["json"]["text"]
        assert "https://ups.local/status" in tg_req["json"]["text"]


def test_access_logging_admin_backup_retention_prune_and_restore_across_restart(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify X-Request-Id + access logs, backup/prune scopes & behavior, and restore across restart."""
    db_path = tmp_path / "hub.db"
    backup_dir = tmp_path / "backups"
    explicit_backup = tmp_path / "explicit" / "hub-snapshot.db"
    settings = Settings(
        timezone="Asia/Shanghai",
        db_path=str(db_path),
        retention_days=90,
        backup_dir=str(backup_dir),
        credentials=[
            SourceCredential(
                name="ops-admin",
                token="token-ops-admin",
                allowed_write_sources=["*"],
                allowed_read_sources=["*"],
                scopes=["*"],
            ),
            SourceCredential(
                name="standard-writer",
                token="token-standard",
                allowed_write_sources=["stock-web"],
                allowed_read_sources=["stock-web"],
                scopes=["events:write", "events:read", "deliveries:read", "deliveries:write"],
            ),
        ],
        forward_rules=[
            ForwardRule(
                name="stock-hook-rule",
                sources=["stock-web"],
                levels=["error"],
                target_type="webhook",
                target_name="primary-hook",
            ),
        ],
        webhook_targets=[
            WebhookTarget(
                name="primary-hook",
                url="https://hook.example.invalid/ingest",
            ),
        ],
        helloman=UpstreamSyncConfig(
            enabled=False,
            base_url="https://helloman.example.invalid",
            token="hm-upstream-token",
            quest_path="/api/quests",
        ),
    )

    quest_calls = {"count": 0}

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "helloman.example.invalid" and request.url.path == "/api/quests":
            quest_calls["count"] += 1
            return httpx.Response(201, json={"quest_id": "quest-backup-1", "title": "Backup Quest"})
        return httpx.Response(200, json={"ok": True})

    now_utc = datetime.now(timezone.utc)
    recent_dt = now_utc - timedelta(days=2)
    expired_dt = now_utc - timedelta(days=120)

    app1 = create_app(
        settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler)),
    )

    with caplog.at_level(logging.INFO, logger="zzhuan.access"):
        with TestClient(app1) as client1:
            # 1. X-Request-Id generation & echo + zzhuan.access log verification
            caplog.clear()
            gen_res = client1.get("/health")
            assert gen_res.status_code == 200
            gen_req_id = gen_res.headers.get("X-Request-Id")
            assert gen_req_id
            assert str(uuid.UUID(gen_req_id)) == gen_req_id

            echo_res = client1.get("/health", headers={"X-Request-Id": "req-stage5-trace-001"})
            assert echo_res.status_code == 200
            assert echo_res.headers.get("X-Request-Id") == "req-stage5-trace-001"

            access_records = [r for r in caplog.records if r.name == "zzhuan.access"]
            assert len(access_records) >= 2
            by_req_id = {getattr(r, "request_id", None): r for r in access_records}
            assert gen_req_id in by_req_id
            assert "req-stage5-trace-001" in by_req_id
            rec = by_req_id["req-stage5-trace-001"]
            assert getattr(rec, "method", None) == "GET"
            assert getattr(rec, "path", None) == "/health"
            assert getattr(rec, "status_code", None) == 200
            assert getattr(rec, "latency_ms", -1) >= 0.0

            # 2. Seed recent + expired events (with deliveries), cursors, AI logs, and operations
            r_recent = client1.post(
                "/v1/events",
                headers=_auth_headers("token-standard"),
                json={
                    "source": "stock-web",
                    "source_event_id": "sw-recent-1",
                    "event_type": "alert",
                    "occurred_at": recent_dt.isoformat(),
                    "summary": "Recent stock-web alert",
                    "level": "error",
                },
            )
            assert r_recent.status_code == 201
            assert r_recent.json()["deliveries_created"] == 1

            r_old = client1.post(
                "/v1/events",
                headers=_auth_headers("token-standard"),
                json={
                    "source": "stock-web",
                    "source_event_id": "sw-expired-1",
                    "event_type": "alert",
                    "occurred_at": expired_dt.isoformat(),
                    "summary": "Expired stock-web alert",
                    "level": "error",
                    "retention_class": "archive",
                },
            )
            assert r_old.status_code == 201
            assert r_old.json()["deliveries_created"] == 1

            # Seed sync_cursors
            db1: Database = client1.app.state.db
            db1.ingest_batch_with_cursor(
                "stock-web",
                [],
                "cur-stage5-backup",
                None,
                create_deliveries=False,
                status="ok",
            )
            db1.ingest_batch_with_cursor(
                "helloman",
                [],
                None,
                None,
                create_deliveries=False,
                status="ok",
            )

            # Seed one real idempotent operation via MCP dispatch_quest
            q_res = client1.post(
                "/mcp",
                json=_rpc(
                    "tools/call",
                    {
                        "name": "dispatch_quest",
                        "arguments": {
                            "operation_id": "op-keep-recent",
                            "title": "Persist across backup/restore",
                            "confirmed": True,
                        },
                    },
                    req_id=21,
                ),
                headers=_auth_headers("token-ops-admin"),
            )
            assert q_res.status_code == 200
            assert q_res.json()["result"]["structuredContent"]["status"] == "completed"
            assert quest_calls["count"] == 1

            # Seed AI usage logs and old terminal/pending idempotent operations for prune verification
            raw_conn = sqlite3.connect(str(db_path))
            try:
                raw_conn.execute(
                    """
                    INSERT INTO ai_usage_logs (
                        app_name, alias, actual_model, stream, status, latency_ms,
                        prompt_tokens, completion_tokens, total_tokens, error_message, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "ops-admin",
                        "brief-default",
                        "gpt-4o-mini",
                        0,
                        "ok",
                        12.5,
                        10,
                        5,
                        15,
                        None,
                        recent_dt.isoformat(),
                    ),
                )
                raw_conn.execute(
                    """
                    INSERT INTO ai_usage_logs (
                        app_name, alias, actual_model, stream, status, latency_ms,
                        prompt_tokens, completion_tokens, total_tokens, error_message, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "ops-admin",
                        "brief-default",
                        "gpt-4o-mini",
                        0,
                        "ok",
                        15.0,
                        20,
                        10,
                        30,
                        None,
                        expired_dt.isoformat(),
                    ),
                )
                for op_id, op_status in (
                    ("op-expired-succeeded", "succeeded"),
                    ("op-expired-failed", "failed"),
                    ("op-expired-pending-verif", "pending_verification"),
                ):
                    raw_conn.execute(
                        """
                        INSERT INTO idempotent_operations (
                            operation_id, action_type, actor, payload_hash, status,
                            result_json, external_id, error_message, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            op_id,
                            "dispatch_quest",
                            "ops-admin",
                            f"hash-{op_id}",
                            op_status,
                            json.dumps({"status": op_status, "operation_id": op_id}),
                            None,
                            None,
                            expired_dt.isoformat(),
                            expired_dt.isoformat(),
                        ),
                    )
                raw_conn.commit()
            finally:
                raw_conn.close()

            # 3. Admin endpoints require admin:manage (401 unauth, 403 missing scope)
            assert client1.post("/v1/admin/backup").status_code == 401
            assert client1.post("/v1/admin/retention/prune").status_code == 401
            assert (
                client1.post("/v1/admin/backup", headers=_auth_headers("token-standard")).status_code
                == 403
            )
            assert (
                client1.post(
                    "/v1/admin/retention/prune",
                    headers=_auth_headers("token-standard"),
                ).status_code
                == 403
            )

            # 4. Create backups BEFORE pruning (default backup_dir + explicit target_path)
            bkp_default = client1.post("/v1/admin/backup", headers=_auth_headers("token-ops-admin"))
            assert bkp_default.status_code == 200
            bkp_default_body = bkp_default.json()
            assert bkp_default_body["integrity_ok"] is True
            assert Path(bkp_default_body["path"]).parent == backup_dir
            assert verify_sqlite_integrity(bkp_default_body["path"]) == (True, "ok")

            bkp_explicit = client1.post(
                "/v1/admin/backup",
                headers=_auth_headers("token-ops-admin"),
                json={"target_path": str(explicit_backup)},
            )
            assert bkp_explicit.status_code == 200
            assert bkp_explicit.json()["integrity_ok"] is True
            assert Path(bkp_explicit.json()["path"]) == explicit_backup
            assert verify_sqlite_integrity(explicit_backup) == (True, "ok")

            # 5. Retention prune dry_run=True then dry_run=False
            dry_res = client1.post(
                "/v1/admin/retention/prune",
                headers=_auth_headers("token-ops-admin"),
                json={"retention_days": 90, "dry_run": True},
            )
            assert dry_res.status_code == 200
            dry_body = dry_res.json()
            assert dry_body["dry_run"] is True
            assert dry_body["retention_days"] == 90
            assert dry_body["deleted"] == {
                "events": 0,
                "deliveries": 0,
                "ai_usage_logs": 1,
                "idempotent_operations": 2,
            }
            # Nothing deleted during dry_run
            assert client1.get("/v1/events", headers=_auth_headers("token-ops-admin")).json()["total"] == 2

            prune_res = client1.post(
                "/v1/admin/retention/prune",
                headers=_auth_headers("token-ops-admin"),
                json={"dry_run": False},
            )
            assert prune_res.status_code == 200
            prune_body = prune_res.json()
            assert prune_body["dry_run"] is False
            assert prune_body["retention_days"] == 90
            assert prune_body["deleted"] == {
                "events": 0,
                "deliveries": 0,
                "ai_usage_logs": 1,
                "idempotent_operations": 2,
            }

            # Archive retention protects old events from the global 90-day setting.
            events_after_prune = client1.get(
                "/v1/events", headers=_auth_headers("token-ops-admin")
            ).json()
            assert events_after_prune["total"] == 2
            assert {item["source_event_id"] for item in events_after_prune["items"]} == {
                "sw-recent-1", "sw-expired-1"
            }
            assert client1.get("/v1/deliveries", headers=_auth_headers("token-ops-admin")).json()["total"] == 2

            # Expired terminal ops deleted; recent succeeded & expired pending_verification preserved
            ops_after_prune = client1.get(
                "/v1/operations", headers=_auth_headers("token-ops-admin")
            ).json()
            remaining_op_ids = {item["operation_id"] for item in ops_after_prune["items"]}
            assert remaining_op_ids == {"op-keep-recent", "op-expired-pending-verif"}

    # 6. Simulate data deletion + physical DB corruption + stale WAL/SHM sidecars
    bad_backup = tmp_path / "corrupt-backup.db"
    bad_backup.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE")
    with pytest.raises(BackupError):
        restore_sqlite(bad_backup, db_path)

    db_path.write_bytes(b"CORRUPTED_PRIMARY_DB_BYTES")
    Path(f"{db_path}-wal").write_bytes(b"stale-wal-bytes")
    Path(f"{db_path}-shm").write_bytes(b"stale-shm-bytes")
    ok_corrupt, _ = verify_sqlite_integrity(db_path)
    assert ok_corrupt is False

    # Restore from pre-prune explicit backup
    restore_meta = restore_sqlite(explicit_backup, db_path)
    assert restore_meta["integrity_ok"] is True
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()
    assert verify_sqlite_integrity(db_path) == (True, "ok")

    # 7. Restart via create_app on restored DB and verify all records + idempotency
    app2 = create_app(
        settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler)),
    )
    with TestClient(app2) as client2:
        assert client2.get("/health").json() == {"ok": True}
        health = client2.get("/v1/admin/health", headers=_auth_headers("token-ops-admin")).json()
        assert health["events_total"] == 2
        assert health["pending_deliveries"] == 2

        restored_events = client2.get(
            "/v1/events", headers=_auth_headers("token-ops-admin")
        ).json()
        assert restored_events["total"] == 2
        assert {item["source_event_id"] for item in restored_events["items"]} == {
            "sw-recent-1",
            "sw-expired-1",
        }

        restored_deliveries = client2.get(
            "/v1/deliveries", headers=_auth_headers("token-ops-admin")
        ).json()
        assert restored_deliveries["total"] == 2

        db2: Database = client2.app.state.db
        assert db2.get_sync_cursor("stock-web")["cursor"] == "cur-stage5-backup"
        assert db2.get_sync_cursor("helloman")["status"] == "ok"

        restored_ops = client2.get(
            "/v1/operations", headers=_auth_headers("token-ops-admin")
        ).json()
        assert {item["operation_id"] for item in restored_ops["items"]} == {
            "op-keep-recent",
            "op-expired-succeeded",
            "op-expired-failed",
            "op-expired-pending-verif",
        }

        # Replaying pre-backup operation_id after restore is deduplicated without hitting upstream
        replay_res = client2.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {
                    "name": "dispatch_quest",
                    "arguments": {
                        "operation_id": "op-keep-recent",
                        "title": "Persist across backup/restore",
                        "confirmed": True,
                    },
                },
                req_id=30,
            ),
            headers=_auth_headers("token-ops-admin"),
        )
        assert replay_res.status_code == 200
        replay_data = replay_res.json()["result"]["structuredContent"]
        assert replay_data["status"] == "completed"
        assert replay_data["deduplicated"] is True
        assert quest_calls["count"] == 1


def test_stage5_full_e2e_implementation_plan_flow(tmp_path: Path) -> None:
    """Execute the full IMPLEMENTATION_PLAN.md E2E flow from sync through Telegram delivery."""
    db_path = tmp_path / "stage5_e2e.db"
    settings = Settings(
        timezone="Asia/Shanghai",
        db_path=str(db_path),
        credentials=[
            SourceCredential(
                name="hub-e2e-operator",
                token="token-e2e",
                allowed_write_sources=["*"],
                allowed_read_sources=["*"],
                scopes=["*"],
            ),
        ],
        forward_rules=[
            ForwardRule(
                name="stock-alert-to-briefing-bot",
                sources=["stock-web"],
                levels=["error", "critical"],
                target_type="telegram",
                target_name="briefing-bot",
            ),
            ForwardRule(
                name="weekly-briefing-to-briefing-bot",
                sources=["hub-briefing"],
                event_types=["report.weekly_briefing"],
                levels=["info", "warn", "error"],
                target_type="telegram",
                target_name="briefing-bot",
            ),
        ],
        telegram_bots=[
            TelegramTarget(
                alias="briefing-bot",
                token="tg-e2e-brief-token",
                chat_id="-100888",
                topic_id=99,
            ),
        ],
        stock_web=UpstreamSyncConfig(
            enabled=False,
            base_url="https://stock-web.example.invalid",
            token="sw-e2e-secret",
        ),
        helloman=UpstreamSyncConfig(
            enabled=False,
            base_url="https://helloman.example.invalid",
            token="hm-e2e-secret",
            quest_path="/api/quests",
        ),
        nowledge_mem=NowledgeMemConfig(
            base_url="https://nowledge.example.invalid",
            token="nm-e2e-secret",
            default_space="personal",
            timeout_seconds=5.0,
        ),
        ai_models=[
            ModelAliasConfig(
                alias="brief-default",
                base_url="https://llm-e2e.example.invalid/v1",
                model="gpt-4o-mini-e2e",
                allowed_privacy_levels=["public", "internal", "personal"],
                api_key="sk-e2e-secret",
                timeout_seconds=10.0,
                max_output_tokens=400,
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
                    "detail.state",
                    "detail.rule_name",
                    "detail.task_id",
                ],
            ),
        ],
    )

    stock_round = {"phase": "backfill"}
    quest_dispatches: list[dict[str, Any]] = []
    telegram_deliveries: list[dict[str, Any]] = []
    ai_payloads: list[dict[str, Any]] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "stock-web.example.invalid" and request.url.path == "/api/positions":
            return httpx.Response(200, json={"list": []})
        if request.url.host == "stock-web.example.invalid" and request.url.path == "/api/monitor/state":
            cursor = request.url.params.get("cursor")
            if stock_round["phase"] == "backfill":
                assert cursor == "initial"
                return httpx.Response(
                    200,
                    json={
                        "more": False,
                        "next_cursor": "sw-cur-1",
                        "gap": False,
                        "alerts": [
                            {
                                "uid": "sw-base-1",
                                "summary": "600519 baseline watch initialized",
                                "level": "info",
                                "occurred_at": "2026-12-14T09:30:00+08:00",
                            }
                        ],
                    },
                )
            assert cursor == "sw-cur-1"
            return httpx.Response(
                200,
                json={
                    "more": False,
                    "next_cursor": "sw-cur-2",
                    "gap": False,
                    "alerts": [
                        {
                            "uid": "sw-alert-e2e-1",
                            "summary": "600519 跌破风控预警线",
                            "level": "error",
                            "rule_name": "RISK_STOP_LINE",
                            "occurred_at": "2026-12-14T10:15:00+08:00",
                        }
                    ],
                },
            )

        if request.url.host == "helloman.example.invalid":
            if request.url.path == "/api/context":
                return httpx.Response(
                    200,
                    json={
                        "updated_at": "2026-12-14T11:00:00+08:00",
                        "stage_plan": {
                            "id": "stage-e2e-plan",
                            "summary": "本周完成复盘闭环与风控跟进",
                            "updated_at": "2026-12-14T11:00:00+08:00",
                        },
                        "quests": [
                            {
                                "id": "q-existing-1",
                                "title": "盘后核对持仓敞口",
                                "status": "in_progress",
                                "level": "info",
                                "updated_at": "2026-12-14T11:05:00+08:00",
                            }
                        ],
                    },
                )
            if request.url.path == "/api/quests" and request.method == "POST":
                body = json.loads(request.content.decode("utf-8"))
                quest_dispatches.append(
                    {
                        "idempotency_key": request.headers.get("Idempotency-Key"),
                        "body": body,
                    }
                )
                return httpx.Response(
                    201,
                    json={"quest_id": "quest-e2e-99", "title": body.get("title")},
                )

        if request.url.host == "nowledge.example.invalid" and request.url.path in ("/memories/search", "/api/memories/search"):
            return httpx.Response(
                200,
                json={
                    "memories": [
                        {
                            "id": "mem-rule-e2e-1",
                            "title": "风控告警当日复盘原则",
                            "content": "触发持仓或价格告警时，必须在当日复盘并派发核对 Quest。",
                            "tags": ["rule", "risk"],
                            "space": "personal",
                            "updated_at": "2026-12-14T09:00:00+08:00",
                        }
                    ]
                },
            )

        if request.url.host == "api.telegram.org":
            body = json.loads(request.content.decode("utf-8"))
            telegram_deliveries.append({"url": str(request.url), "json": body})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 700 + len(telegram_deliveries)}})

        return httpx.Response(404, json={"detail": f"Unhandled mock URL: {request.url}"})

    def ai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        ai_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-e2e-1",
                "object": "chat.completion",
                "model": "gpt-4o-mini-e2e",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": (
                                "# 周报复盘草案\n"
                                "- stock-web 告警：600519 跌破风控预警线 [event:sw-alert-e2e-1]\n"
                                "- 人生 Online 任务：task-e2e-done 已完成 [event:hm-e2e-task-1]\n"
                                "- 关联个人规则：风控告警当日复盘原则 [memory:mem-rule-e2e-1]\n"
                                "- 建议动作：确认并派发“核对 600519 止损仓位”Quest。"
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 90, "completion_tokens": 60, "total_tokens": 150},
            },
        )

    app = create_app(
        settings,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler)),
        ai_client=httpx.AsyncClient(transport=httpx.MockTransport(ai_handler)),
    )

    with TestClient(app) as client:
        # Step 1: Initial stock-web backfill saves cursor, then incremental sync fetches live alert & triggers forwarding
        backfill_res = client.post("/v1/sync/stock-web/run", headers=_auth_headers("token-e2e"))
        assert backfill_res.status_code == 200
        assert backfill_res.json()["is_backfill"] is True
        assert backfill_res.json()["cursor"] == "sw-cur-1"
        assert backfill_res.json()["deliveries_created"] == 0

        stock_round["phase"] = "incremental"
        inc_res = client.post("/v1/sync/stock-web/run", headers=_auth_headers("token-e2e"))
        assert inc_res.status_code == 200
        inc_body = inc_res.json()
        assert inc_body["is_backfill"] is False
        assert inc_body["created"] == 1
        assert inc_body["cursor"] == "sw-cur-2"
        assert inc_body["deliveries_created"] == 1

        # Step 2: Sync helloman context + Android task status
        hm_ctx_res = client.post("/v1/sync/helloman/run", headers=_auth_headers("token-e2e"))
        assert hm_ctx_res.status_code == 200
        assert hm_ctx_res.json()["created"] == 2

        hm_task_res = client.post(
            "/v1/sync/helloman/tasks",
            headers=_auth_headers("token-e2e"),
            json={
                "task_id": "task-e2e-done",
                "state": "done",
                "title": "完成每日行情巡检",
                "source_event_id": "hm-e2e-task-1",
                "updated_at": "2026-12-14T11:30:00+08:00",
            },
        )
        assert hm_task_res.status_code == 201
        assert hm_task_res.json()["created"] == 1

        # Step 3 & 4: Associate Nowledge Mem rule and verify REST /v1/summary == MCP get_review_context
        rest_summary_res = client.get("/v1/summary", headers=_auth_headers("token-e2e"))
        assert rest_summary_res.status_code == 200
        rest_summary = rest_summary_res.json()
        assert rest_summary["total"] == 5
        assert rest_summary["by_source"] == {"stock-web": 2, "helloman": 3}

        session_id = _init_mcp_session(client, "token-e2e")
        mcp_ctx_res = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {
                    "name": "get_review_context",
                    "arguments": {"query": "风控 复盘 规则"},
                },
                req_id=2,
            ),
            headers=_auth_headers("token-e2e", session_id=session_id),
        )
        assert mcp_ctx_res.status_code == 200
        mcp_ctx = mcp_ctx_res.json()["result"]["structuredContent"]

        # Exact REST vs MCP consistency on facts, counts, cursors, and timestamps
        assert mcp_ctx["events_summary"] == rest_summary
        rest_hm_events = client.get(
            "/v1/events",
            params={"source": "helloman"},
            headers=_auth_headers("token-e2e"),
        ).json()["items"]
        rest_hm_ts = {item["source_event_id"]: item["occurred_at"] for item in rest_hm_events}
        mcp_hm_ts = {item["source_event_id"]: item["occurred_at"] for item in mcp_ctx["helloman_tasks"]}
        assert mcp_hm_ts == rest_hm_ts
        assert mcp_ctx["citations"]["memory_ids"] == [
            {"memory_id": "mem-rule-e2e-1", "updated_at": "2026-12-14T09:00:00+08:00"}
        ]
        assert mcp_ctx["memories"][0]["title"] == "风控告警当日复盘原则"

        # Step 5: Generate cited weekly review draft with use_ai=True
        report_res = client.post(
            "/v1/reports/weekly",
            headers=_auth_headers("token-e2e"),
            json={
                "date_from": "2026-12-14",
                "date_to": "2026-12-14",
                "use_ai": True,
                "model_alias": "brief-default",
                "memory_query": "风控 复盘 规则",
            },
        )
        assert report_res.status_code == 200
        report = report_res.json()
        assert report["ai_used"] is True
        assert report["degraded"] is False
        assert report["memories_status"] == "ok"
        assert report["summary"]["total"] == rest_summary["total"]
        assert report["summary"]["by_source"] == rest_summary["by_source"]
        assert "mem-rule-e2e-1" in report["citations"]["memory_ids"]
        cited_source_event_ids = {ev["source_event_id"] for ev in report["citations"]["events"]}
        assert "sw-alert-e2e-1" in cited_source_event_ids
        assert "hm-e2e-task-1" in cited_source_event_ids
        assert set(report["citations"]["event_ids"]) == {
            ev["id"] for ev in report["citations"]["events"]
        }
        assert "[event:sw-alert-e2e-1]" in report["draft"]
        assert "[memory:mem-rule-e2e-1]" in report["draft"]
        assert len(ai_payloads) == 1

        # Step 6: User confirms and dispatches a Quest once via MCP dispatch_quest (+ replay idempotency)
        quest_args = {
            "operation_id": "e2e-quest-op-1",
            "title": "核对 600519 止损仓位",
            "description": "依据 [event:sw-alert-e2e-1] 与 [memory:mem-rule-e2e-1] 完成当日复盘",
            "priority": "high",
            "confirmed": True,
        }
        q_first = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "dispatch_quest", "arguments": quest_args},
                req_id=3,
            ),
            headers=_auth_headers("token-e2e", session_id=session_id),
        )
        assert q_first.status_code == 200
        q_first_data = q_first.json()["result"]["structuredContent"]
        assert q_first_data["status"] == "completed"
        assert q_first_data["deduplicated"] is False
        assert q_first_data["quest_id"] == "quest-e2e-99"

        q_replay = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "dispatch_quest", "arguments": quest_args},
                req_id=4,
            ),
            headers=_auth_headers("token-e2e", session_id=session_id),
        )
        assert q_replay.status_code == 200
        q_replay_data = q_replay.json()["result"]["structuredContent"]
        assert q_replay_data["status"] == "completed"
        assert q_replay_data["deduplicated"] is True
        assert q_replay_data["quest_id"] == "quest-e2e-99"
        assert len(quest_dispatches) == 1
        assert quest_dispatches[0]["idempotency_key"] == "e2e-quest-op-1"

        # Step 7: Emit weekly briefing event & process deliveries to designated Telegram bot
        briefing_ev = client.post(
            "/v1/events",
            headers=_auth_headers("token-e2e"),
            json={
                "source": "hub-briefing",
                "source_event_id": "brief-2026-12-14",
                "event_type": "report.weekly_briefing",
                "occurred_at": "2026-12-14T20:00:00+08:00",
                "summary": report["draft"],
                "level": "info",
                "detail": {
                    "quest_id": q_first_data["quest_id"],
                    "citations": report["citations"],
                },
            },
        )
        assert briefing_ev.status_code == 201
        assert briefing_ev.json()["deliveries_created"] == 1

        proc_res = client.post("/v1/deliveries/process", headers=_auth_headers("token-e2e"))
        assert proc_res.status_code == 200
        proc_body = proc_res.json()
        assert proc_body["processed"] == 2
        assert proc_body["sent"] == 2
        assert proc_body["failed"] == 0

        sent_list = client.get(
            "/v1/deliveries",
            params={"status": "sent"},
            headers=_auth_headers("token-e2e"),
        ).json()
        assert sent_list["total"] == 2

        assert len(telegram_deliveries) == 2
        expected_tg_url = "https://api.telegram.org/bottg-e2e-brief-token/sendMessage"
        assert all(d["url"] == expected_tg_url for d in telegram_deliveries)
        assert all(d["json"]["chat_id"] == "-100888" for d in telegram_deliveries)
        assert all(d["json"]["message_thread_id"] == 99 for d in telegram_deliveries)
        texts = [d["json"]["text"] for d in telegram_deliveries]
        assert any("600519 跌破风控预警线" in t for t in texts)
        assert any("周报复盘草案" in t and "[memory:mem-rule-e2e-1]" in t for t in texts)

