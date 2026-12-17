from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import (
    ForwardRule,
    Settings,
    SourceCredential,
    UpstreamSyncConfig,
)
from zzhuan.db import Database
from zzhuan.delivery import RetryPolicy, TelegramTarget, WebhookTarget


def _make_stage2_settings(
    db_path: Path,
    *,
    forward_rules: list[ForwardRule] | None = None,
    retry_policy: RetryPolicy | None = None,
) -> Settings:
    return Settings(
        timezone="Asia/Shanghai",
        db_path=str(db_path),
        credentials=[
            SourceCredential(
                name="stock-sync",
                token="token-stock",
                allowed_write_sources=["stock-web"],
                allowed_read_sources=["stock-web"],
                scopes=["events:write", "events:read"],
                allowed_event_fields=["*"],
            ),
            SourceCredential(
                name="helloman-app",
                token="token-helloman",
                allowed_write_sources=["helloman"],
                allowed_read_sources=["helloman"],
                scopes=["events:write", "events:read"],
                allowed_event_fields=["*"],
            ),
            SourceCredential(
                name="admin",
                token="token-admin",
                allowed_write_sources=["test-source"],
                allowed_read_sources=["*"],
                scopes=[
                    "events:write",
                    "events:read",
                    "deliveries:read",
                    "deliveries:write",
                ],
                allowed_event_fields=["*"],
            ),
        ],
        forward_rules=forward_rules
        if forward_rules is not None
        else [
            ForwardRule(
                name="stock-urgent-hook",
                sources=["stock-web"],
                levels=["error", "critical"],
                target_type="webhook",
                target_name="primary-hook",
            ),
        ],
        telegram_bots=[
            TelegramTarget(
                alias="ops-bot",
                token="tg-token-ops",
                chat_id="-100111",
            ),
            TelegramTarget(
                alias="topic-bot",
                token="tg-token-topic",
                chat_id="-100222",
                topic_id=42,
            ),
        ],
        webhook_targets=[
            WebhookTarget(
                name="primary-hook",
                url="https://hook.example.invalid/events",
                headers={"X-Hook-Secret": "s3cr3t"},
            ),
        ],
        retry_policy=retry_policy
        or RetryPolicy(
            max_attempts=3,
            base_delay_seconds=1.0,
            max_delay_seconds=10.0,
            backoff_factor=2.0,
        ),
        stock_web=UpstreamSyncConfig(
            enabled=True,
            base_url="https://stock.example.invalid",
            token="stock-upstream-secret",
        ),
        helloman=UpstreamSyncConfig(
            enabled=True,
            base_url="https://helloman.example.invalid",
            token="helloman-upstream-secret",
        ),
    )


def test_stock_web_sync_pagination_dedup_gap_backfill_and_restart_recovery(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_stage2_settings(db_file)

    requests_seen: list[tuple[str, dict[str, str], str | None]] = []
    round_state = {"phase": "backfill"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/positions":
            return httpx.Response(200, json={"list": []})
        params = dict(request.url.params)
        requests_seen.append(
            (str(request.url.path), params, request.headers.get("Authorization"))
        )
        assert request.url.path == "/api/monitor/state"
        assert params.get("pet") == "1"
        assert request.headers.get("Authorization") == "Bearer stock-upstream-secret"

        cursor = params.get("cursor")
        if round_state["phase"] == "backfill":
            if cursor == "initial":
                return httpx.Response(
                    200,
                    json={
                        "more": True,
                        "next_cursor": "cur-1",
                        "gap": False,
                        "alerts": [
                            {
                                "uid": "u1",
                                "summary": "backfill alert 1",
                                "level": "error",
                                "occurred_at": "2026-12-14T08:00:00Z",
                            },
                            {
                                "uid": "u2",
                                "summary": "backfill alert 2",
                                "level": "warn",
                                "occurred_at": "2026-12-14T08:01:00Z",
                            },
                        ],
                    },
                )
            assert cursor == "cur-1"
            return httpx.Response(
                200,
                json={
                    "more": False,
                    "next_cursor": "cur-2",
                    "gap": True,
                    "alerts": [
                        # Duplicate uid across pages must be deduplicated
                        {
                            "uid": "u2",
                            "summary": "backfill alert 2",
                            "level": "warn",
                            "occurred_at": "2026-12-14T08:01:00Z",
                        },
                        {
                            "uid": "u3",
                            "summary": "backfill alert 3 after gap",
                            "level": "critical",
                            "occurred_at": "2026-12-14T08:05:00Z",
                        },
                    ],
                },
            )

        # Incremental round after restart
        assert cursor == "cur-2"
        return httpx.Response(
            200,
            json={
                "more": False,
                "next_cursor": "cur-3",
                "gap": False,
                "alerts": [
                    {
                        "uid": "u4",
                        "summary": "live error alert 4",
                        "level": "error",
                        "occurred_at": "2026-12-14T09:00:00Z",
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async_client = httpx.AsyncClient(transport=transport)

    # First run: initial backfill (no saved cursor)
    with TestClient(create_app(settings, http_client=async_client)) as client:
        res1 = client.post(
            "/v1/sync/stock-web/run",
            headers={"Authorization": "Bearer token-stock"},
        )
        assert res1.status_code == 200
        body1 = res1.json()
        assert body1["created"] == 3
        assert body1["deliveries_created"] == 0
        assert body1["is_backfill"] is True
        assert body1["has_gap"] is True
        assert body1["pages_fetched"] == 2
        assert body1["cursor"] == "cur-2"

        # Verify gap & is_backfill markers persisted on events and NO deliveries created
        ev_res = client.get(
            "/v1/events?source=stock-web",
            headers={"Authorization": "Bearer token-stock"},
        ).json()
        assert ev_res["total"] == 3
        by_uid = {item["source_event_id"]: item for item in ev_res["items"]}
        assert by_uid["u1"]["detail"]["gap"] is False
        assert by_uid["u1"]["detail"]["is_backfill"] is True
        assert by_uid["u3"]["detail"]["gap"] is True
        assert by_uid["u3"]["detail"]["is_backfill"] is True

        dlv_res = client.get(
            "/v1/deliveries",
            headers={"Authorization": "Bearer token-admin"},
        ).json()
        assert dlv_res["total"] == 0

    # Restart app on the same SQLite database and run incremental sync
    round_state["phase"] = "incremental"
    async_client2 = httpx.AsyncClient(transport=transport)
    with TestClient(create_app(settings, http_client=async_client2)) as restarted:
        res2 = restarted.post(
            "/v1/sync/stock-web/run",
            headers={"Authorization": "Bearer token-stock"},
        )
        assert res2.status_code == 200
        body2 = res2.json()
        assert body2["created"] == 1
        assert body2["deliveries_created"] == 1
        assert body2["is_backfill"] is False
        assert body2["has_gap"] is False
        assert body2["cursor"] == "cur-3"

        dlv_res2 = restarted.get(
            "/v1/deliveries?status=pending",
            headers={"Authorization": "Bearer token-admin"},
        ).json()
        assert dlv_res2["total"] == 1
        assert dlv_res2["items"][0]["target_name"] == "primary-hook"


def test_helloman_context_sync_and_android_room_tasks(tmp_path: Path) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_stage2_settings(
        db_file,
        forward_rules=[
            ForwardRule(
                name="helloman-all",
                sources=["helloman"],
                levels=["*"],
                target_type="webhook",
                target_name="primary-hook",
            )
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/context"
        assert request.headers.get("Authorization") == "Bearer helloman-upstream-secret"
        return httpx.Response(
            200,
            json={
                "updated_at": "2026-12-14T10:00:00Z",
                "stage_plan": {
                    "id": "stage-2",
                    "summary": "Complete Stage 2 verification",
                    "updated_at": "2026-12-14T10:00:00Z",
                },
                "quests": [
                    {
                        "id": "q-101",
                        "title": "Run pytest suite",
                        "status": "in_progress",
                        "level": "info",
                        "updated_at": "2026-12-14T10:01:00Z",
                    }
                ],
            },
        )

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with TestClient(create_app(settings, http_client=async_client)) as client:
        # 1. Context sync
        ctx_res = client.post(
            "/v1/sync/helloman/run",
            headers={"Authorization": "Bearer token-helloman"},
        )
        assert ctx_res.status_code == 200
        assert ctx_res.json()["created"] == 2

        events = client.get(
            "/v1/events?source=helloman",
            headers={"Authorization": "Bearer token-helloman"},
        ).json()
        event_types = {e["event_type"] for e in events["items"]}
        assert event_types == {"helloman.stage_plan", "helloman.quest"}

        # 2. Android Room task sync batch (done / undone / cancelled)
        task_done_payload = {
            "task_id": "room-task-1",
            "state": "done",
            "title": "Morning review",
            "source_event_id": "room-evt-1001",
            "updated_at": "2026-12-14T10:15:00Z",
            "room_id": 10,
            "offline_replay": True,
        }
        batch_payload = [
            task_done_payload,
            {
                "task_id": "room-task-2",
                "state": "undone",
                "title": "Reopen ticket",
                "source_event_id": "room-evt-1002",
                "updated_at": "2026-12-14T10:16:00Z",
            },
            {
                "task_id": "room-task-3",
                "state": "cancelled",
                "title": "Old reminder",
                "source_event_id": "room-evt-1003",
                "updated_at": "2026-12-14T10:17:00Z",
            },
        ]
        t_res = client.post(
            "/v1/sync/helloman/tasks",
            headers={"Authorization": "Bearer token-helloman"},
            json=batch_payload,
        )
        assert t_res.status_code == 201
        t_body = t_res.json()
        assert t_body["processed"] == 3
        assert t_body["created"] == 3
        assert t_body["deduplicated"] == 0
        states = [item["event"]["detail"]["state"] for item in t_body["items"]]
        assert states == ["done", "undone", "cancelled"]


        # 3. Offline replay idempotency with original source_event_id
        replay_res = client.post(
            "/v1/sync/helloman/tasks",
            headers={"Authorization": "Bearer token-helloman"},
            json=task_done_payload,
        )
        assert replay_res.status_code == 200
        replay_body = replay_res.json()
        assert replay_body["created"] == 0
        assert replay_body["deduplicated"] == 1
        assert replay_body["deliveries_created"] == 0

        # 4. Conflicting payload with same source_event_id -> 409
        conflict_payload = {**task_done_payload, "state": "undone"}
        conflict_res = client.post(
            "/v1/sync/helloman/tasks",
            headers={"Authorization": "Bearer token-helloman"},
            json=conflict_payload,
        )
        assert conflict_res.status_code == 409


def test_helloman_quest_state_updates_are_distinct_versioned_events(tmp_path: Path) -> None:
    settings = _make_stage2_settings(tmp_path / "hub.db")
    snapshots = [
        {"id": "q-42", "title": "Review", "status": "in_progress", "updated_at": "2026-12-15T08:00:00Z"},
        {"id": "q-42", "title": "Review", "status": "in_progress", "updated_at": "2026-12-15T08:00:00Z"},
        {"id": "q-42", "title": "Review", "status": "done", "updated_at": "2026-12-15T09:00:00Z"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/context"
        return httpx.Response(200, json={"quests": [snapshots.pop(0)]})

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with TestClient(create_app(settings, http_client=async_client)) as client:
        headers = {"Authorization": "Bearer token-helloman"}
        first = client.post("/v1/sync/helloman/run", headers=headers)
        replay = client.post("/v1/sync/helloman/run", headers=headers)
        changed = client.post("/v1/sync/helloman/run", headers=headers)
        assert first.status_code == replay.status_code == changed.status_code == 200
        assert first.json()["created"] == 1
        assert replay.json()["created"] == 0
        assert changed.json()["created"] == 1
        events = client.get("/v1/events?source=helloman", headers=headers).json()["items"]
        quest_events = [event for event in events if event["event_type"] == "helloman.quest"]
        assert len(quest_events) == 2
        assert {event["detail"]["status"] for event in quest_events} == {"in_progress", "done"}


def test_multi_bot_telegram_and_https_webhook_delivery(tmp_path: Path) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_stage2_settings(
        db_file,
        forward_rules=[
            ForwardRule(
                name="rule-ops-tg",
                sources=["test-source"],
                levels=["error"],
                target_type="telegram",
                target_name="ops-bot",
            ),
            ForwardRule(
                name="rule-topic-tg",
                sources=["test-source"],
                levels=["error"],
                target_type="telegram",
                target_name="topic-bot",
            ),
            ForwardRule(
                name="rule-https-hook",
                sources=["test-source"],
                levels=["error"],
                target_type="webhook",
                target_name="primary-hook",
            ),
        ],
    )

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "json": body,
            }
        )
        if request.url.host == "api.telegram.org":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        return httpx.Response(200, json={"received": True})

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with TestClient(create_app(settings, http_client=async_client)) as client:
        ev_res = client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-admin"},
            json={
                "source": "test-source",
                "source_event_id": "multi-1",
                "event_type": "system.alert",
                "occurred_at": "2026-12-14T12:00:00+08:00",
                "summary": "Database latency spike",
                "level": "error",
                "detail": {"url": "https://dash.example.invalid/db"},
            },
        )
        assert ev_res.status_code == 201
        assert ev_res.json()["deliveries_created"] == 3

        proc_res = client.post(
            "/v1/deliveries/process",
            headers={"Authorization": "Bearer token-admin"},
        )
        assert proc_res.status_code == 200
        proc_body = proc_res.json()
        assert proc_body["processed"] == 3
        assert proc_body["sent"] == 3
        assert proc_body["failed"] == 0

        by_url = {item["url"]: item for item in captured}
        ops_req = by_url["https://api.telegram.org/bottg-token-ops/sendMessage"]
        assert ops_req["json"]["chat_id"] == "-100111"
        assert "message_thread_id" not in ops_req["json"]
        assert "[ERROR] test-source · system.alert" in ops_req["json"]["text"]

        topic_req = by_url["https://api.telegram.org/bottg-token-topic/sendMessage"]
        assert topic_req["json"]["chat_id"] == "-100222"
        assert topic_req["json"]["message_thread_id"] == 42

        hook_req = by_url["https://hook.example.invalid/events"]
        assert hook_req["headers"]["x-hook-secret"] == "s3cr3t"
        delivery_header = hook_req["headers"]["x-zzhuan-delivery-id"]
        assert delivery_header == hook_req["json"]["delivery_key"]
        assert hook_req["json"]["event"]["source_event_id"] == "multi-1"

        sent_res = client.get(
            "/v1/deliveries?status=sent",
            headers={"Authorization": "Bearer token-admin"},
        ).json()
        assert sent_res["total"] == 3


def test_rate_limit_backoff_schedule_and_manual_retry(tmp_path: Path) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_stage2_settings(
        db_file,
        forward_rules=[
            ForwardRule(
                name="retry-hook",
                sources=["test-source"],
                levels=["error"],
                target_type="webhook",
                target_name="primary-hook",
            )
        ],
        retry_policy=RetryPolicy(
            max_attempts=3,
            base_delay_seconds=1.0,
            max_delay_seconds=10.0,
            backoff_factor=2.0,
        ),
    )

    attempt_counter = {"count": 0}
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        attempt_counter["count"] += 1
        n = attempt_counter["count"]
        if n == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, text="rate limited")
        if n in (2, 3):
            return httpx.Response(503, text="upstream unavailable")
        return httpx.Response(200, json={"ok": True})

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with TestClient(
        create_app(settings, http_client=async_client, sleep_fn=fake_sleep)
    ) as client:
        ev_res = client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-admin"},
            json={
                "source": "test-source",
                "source_event_id": "retry-1",
                "event_type": "system.alert",
                "occurred_at": "2026-12-14T13:00:00+08:00",
                "summary": "Transient failure test",
                "level": "error",
            },
        )
        assert ev_res.status_code == 201

        pending = client.get(
            "/v1/deliveries?status=pending",
            headers={"Authorization": "Bearer token-admin"},
        ).json()
        delivery_id = pending["items"][0]["id"]

        # Verify DB schedule_delivery_retry sets pending + next_retry_at and filters due deliveries
        db: Database = client.app.state.db
        scheduled = db.schedule_delivery_retry(
            delivery_id,
            attempts=1,
            next_retry_at="2099-01-01T00:00:00+00:00",
            last_error="HTTP 429",
        )
        assert scheduled is not None
        assert scheduled.status == "pending"
        assert scheduled.next_retry_at == "2099-01-01T00:00:00+00:00"
        assert db.list_due_deliveries(now_iso="2026-12-14T16:00:00+00:00") == []
        assert len(db.list_due_deliveries(now_iso="2099-01-01T00:00:01+00:00")) == 1

        # Reset next_retry_at to past so /v1/deliveries/process picks it up
        db.schedule_delivery_retry(
            delivery_id,
            attempts=0,
            next_retry_at="2020-01-01T00:00:00+00:00",
            last_error=None,
        )

        # 409 when retrying a pending delivery
        conflict_pending = client.post(
            f"/v1/deliveries/{delivery_id}/retry",
            headers={"Authorization": "Bearer token-admin"},
        )
        assert conflict_pending.status_code == 409

        # Each request is deferred to the next worker pass so a throttled target
        # does not hold the coroutine while waiting for Retry-After.
        proc1 = client.post(
            "/v1/deliveries/process",
            headers={"Authorization": "Bearer token-admin"},
        )
        assert proc1.status_code == 200
        assert proc1.json()["failed"] == 0
        assert proc1.json()["results"][0]["status"] == "pending"
        assert sleep_calls == []

        db.schedule_delivery_retry(
            delivery_id, attempts=1, next_retry_at="2020-01-01T00:00:00+00:00", last_error="HTTP 429"
        )
        proc2 = client.post("/v1/deliveries/process", headers={"Authorization": "Bearer token-admin"})
        assert proc2.json()["results"][0]["status"] == "pending"
        db.schedule_delivery_retry(
            delivery_id, attempts=2, next_retry_at="2020-01-01T00:00:00+00:00", last_error="HTTP 503"
        )
        proc3 = client.post("/v1/deliveries/process", headers={"Authorization": "Bearer token-admin"})
        assert proc3.json()["failed"] == 1

        failed_list = client.get(
            "/v1/deliveries?status=failed",
            headers={"Authorization": "Bearer token-admin"},
        ).json()
        assert failed_list["total"] == 1
        assert failed_list["items"][0]["attempts"] == 3

        # 404 for unknown delivery id
        not_found = client.post(
            "/v1/deliveries/999999/retry",
            headers={"Authorization": "Bearer token-admin"},
        )
        assert not_found.status_code == 404

        # Manual retry resets failed -> pending
        manual_retry = client.post(
            f"/v1/deliveries/{delivery_id}/retry",
            headers={"Authorization": "Bearer token-admin"},
        )
        assert manual_retry.status_code == 200
        assert manual_retry.json()["delivery"]["status"] == "pending"
        assert manual_retry.json()["delivery"]["next_retry_at"] is None

        # Manual retry succeeds -> sent
        proc2 = client.post(
            "/v1/deliveries/process",
            headers={"Authorization": "Bearer token-admin"},
        )
        assert proc2.status_code == 200
        assert proc2.json()["sent"] == 1

        sent_list = client.get(
            "/v1/deliveries?status=sent",
            headers={"Authorization": "Bearer token-admin"},
        ).json()
        assert sent_list["total"] == 1
        assert sent_list["items"][0]["attempts"] == 4

        # 409 when retrying an already sent delivery
        conflict_sent = client.post(
            f"/v1/deliveries/{delivery_id}/retry",
            headers={"Authorization": "Bearer token-admin"},
        )
        assert conflict_sent.status_code == 409
