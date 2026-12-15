from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from zzhuan.app import _process_due_deliveries
from zzhuan.config import ForwardRule
from zzhuan.db import Database, EventIn
from zzhuan.delivery import RetryPolicy, TelegramSender, WebhookSender, WebhookTarget


def _database(tmp_path: Path) -> tuple[Database, int]:
    db = Database(tmp_path / "delivery.db")
    db.init_schema()
    _, _, _ = db.ingest_event(EventIn(
        source="app", source_event_id="event-1", event_type="alert",
        occurred_at=datetime.now(timezone.utc), summary="important", level="error",
    ), [ForwardRule(name="to-hook", sources=["app"], target_type="webhook", target_name="hook")])
    rows = db.list_due_deliveries()
    return db, rows[0].id


def test_delivery_claim_is_atomic_and_expired_lease_recoverable(tmp_path: Path) -> None:
    db, delivery_id = _database(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        first = db.claim_due_deliveries(now.isoformat(), limit=1, lease_seconds=10)
        assert len(first) == 1 and first[0][0].id == delivery_id
        assert db.claim_due_deliveries(now.isoformat(), limit=1) == []

        recovered = db.claim_due_deliveries((now + timedelta(seconds=11)).isoformat(), limit=1)
        assert len(recovered) == 1
        assert recovered[0][1] != first[0][1]
        # A stale worker cannot complete a delivery after its lease was reclaimed.
        assert db.finish_claimed_delivery(delivery_id, first[0][1], attempts=1, status="sent") is None
    finally:
        db.close()


def test_rate_limit_persists_next_retry_without_sleep_and_stops_at_limit(tmp_path: Path) -> None:
    db, delivery_id = _database(tmp_path)
    attempts = {"count": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(429, headers={"Retry-After": "0"}, text="slow down")

    async def no_sleep(_: float) -> None:
        raise AssertionError("deferred delivery must not sleep in the request coroutine")

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            policy = RetryPolicy(max_attempts=2, base_delay_seconds=0, max_delay_seconds=1)
            webhook = WebhookSender([WebhookTarget(
                name="hook", url="https://hook.test", max_privacy_level="personal")],
                client=client, retry_policy=policy, sleep_fn=no_sleep)
            telegram = TelegramSender([], client=client, retry_policy=policy, sleep_fn=no_sleep)

            first = await _process_due_deliveries(db, telegram, webhook)
            assert first["processed"] == 1
            assert first["failed"] == 0
            row = db.get_delivery(delivery_id)
            assert row.status == "pending"
            assert row.attempts == 1
            assert row.next_retry_at is not None

            second = await _process_due_deliveries(db, telegram, webhook)
            assert second["processed"] == 1
            assert second["failed"] == 1
            row = db.get_delivery(delivery_id)
            assert row.status == "failed"
            assert row.attempts == 2

    try:
        asyncio.run(run())
        assert attempts["count"] == 2
    finally:
        db.close()
