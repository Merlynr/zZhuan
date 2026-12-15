from __future__ import annotations

import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zzhuan.config import InboundWebhookConfig, Settings
from zzhuan.db import Database
from zzhuan.inbound_webhook import (
    InMemoryReplayGuard,
    WebhookFieldMapping,
    WebhookPayloadError,
    WebhookVerificationError,
    create_inbound_webhook_router,
    sign_webhook_payload,
    verify_and_map_webhook,
    verify_webhook_signature,
)


def test_signed_webhook_maps_nested_fields_and_trusts_route_source() -> None:
    now = 1_800_000_000
    timestamp, replay_id = str(now), "hook-evt-1"
    body = json.dumps({
        "event": {"id": "evt-1", "kind": "alert", "time": "2027-01-15T10:00:00Z"},
        "message": "CPU high",
        "severity": "error",
        "account": "external-tenant",
    }).encode()
    mapping = WebhookFieldMapping(field_paths={
        "source_event_id": "event.id",
        "event_type": "event.kind",
        "occurred_at": "event.time",
        "summary": "message",
        "level": "severity",
    })
    event = verify_and_map_webhook(
        body, source="trusted-source", mapping=mapping, secret="a-long-webhook-secret",
        timestamp=timestamp, replay_id=replay_id,
        signature=sign_webhook_payload("a-long-webhook-secret", timestamp, replay_id, body),
        replay_guard=InMemoryReplayGuard(), now=now,
    )
    assert event.source == "trusted-source"
    assert event.source_event_id == "evt-1"
    assert event.event_type == "alert"
    assert event.summary == "CPU high"
    assert event.detail == {}


@pytest.mark.parametrize("bad_timestamp", ["bad", "1799999000", "1800000301"])
def test_invalid_or_stale_timestamps_rejected(bad_timestamp: str) -> None:
    body = b"{}"
    replay_id = "evt"
    signature = sign_webhook_payload("secret", bad_timestamp, replay_id, body)
    with pytest.raises(WebhookVerificationError):
        verify_webhook_signature(
            secret="secret", timestamp=bad_timestamp, replay_id=replay_id,
            signature=signature, body=body, replay_guard=InMemoryReplayGuard(), now=1_800_000_000,
        )


def test_signature_binds_timestamp_replay_id_and_exact_raw_body() -> None:
    guard = InMemoryReplayGuard()
    body = b'{"x":1}'
    signature = sign_webhook_payload("secret", "1800000000", "evt-1", body)
    with pytest.raises(WebhookVerificationError, match="signature mismatch"):
        verify_webhook_signature(
            secret="secret", timestamp="1800000000", replay_id="evt-2", signature=signature,
            body=body, replay_guard=guard, now=1_800_000_000,
        )
    verify_webhook_signature(
        secret="secret", timestamp="1800000000", replay_id="evt-1", signature=signature,
        body=body, replay_guard=guard, now=1_800_000_000,
    )
    with pytest.raises(WebhookVerificationError, match="replayed"):
        verify_webhook_signature(
            secret="secret", timestamp="1800000000", replay_id="evt-1", signature=signature,
            body=body, replay_guard=guard, now=1_800_000_001,
        )


def test_mapping_rejects_missing_fields_and_reserved_source() -> None:
    mapping = WebhookFieldMapping(field_paths={
        "source_event_id": "id", "event_type": "type", "occurred_at": "at", "summary": "text",
    })
    with pytest.raises(WebhookPayloadError, match="missing"):
        from zzhuan.inbound_webhook import map_webhook_event
        map_webhook_event({"id": "x"}, source="hook", mapping=mapping)
    with pytest.raises(ValueError, match="reserved"):
        WebhookFieldMapping(field_paths={"source": "tenant", "summary": "text"})


def test_full_replay_guard_fails_closed() -> None:
    guard = InMemoryReplayGuard(max_entries=1)
    body = b"{}"
    signature1 = sign_webhook_payload("secret", "1800000000", "evt-1", body)
    verify_webhook_signature(
        secret="secret", timestamp="1800000000", replay_id="evt-1",
        signature=signature1, body=body, replay_guard=guard, now=1_800_000_000,
    )
    signature2 = sign_webhook_payload("secret", "1800000000", "evt-2", body)
    with pytest.raises(WebhookVerificationError, match="full"):
        verify_webhook_signature(
            secret="secret", timestamp="1800000000", replay_id="evt-2",
            signature=signature2, body=body, replay_guard=guard, now=1_800_000_000,
        )


def test_webhook_route_uses_configured_source_and_durable_replay_guard(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOOK_SECRET", "test-hook-secret")
    settings = Settings(
        db_path=str(tmp_path / "hook.db"),
        inbound_webhooks=[InboundWebhookConfig(
            name="alerts", source="trusted-monitor", secret_env="HOOK_SECRET",
            field_paths={
                "source_event_id": "id", "event_type": "type",
                "occurred_at": "timestamp", "summary": "message",
            },
        )],
    )
    db = Database(settings.db_path)
    db.init_schema()
    app = FastAPI()
    app.include_router(create_inbound_webhook_router(settings, lambda: db))
    body = json.dumps({
        "id": "alert-1", "type": "alert", "timestamp": "2027-01-15T10:00:00Z",
        "message": "Disk full", "source": "attacker-controlled", "token": "should-not-persist",
    }).encode()
    timestamp, replay_id = str(int(time.time())), "request-1"
    headers = {
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Id": replay_id,
        "X-Webhook-Signature": sign_webhook_payload("test-hook-secret", timestamp, replay_id, body),
    }
    with TestClient(app) as client:
        result = client.post("/v1/webhooks/alerts", content=body, headers=headers)
        assert result.status_code == 201, result.text
        event = result.json()["event"]
        assert event["source"] == "trusted-monitor"
        assert event["detail"] == {}
        assert "should-not-persist" not in result.text
        replay = client.post("/v1/webhooks/alerts", content=body, headers=headers)
        assert replay.status_code == 401
        assert db._conn.execute("SELECT COUNT(*) FROM inbound_webhook_replays").fetchone()[0] == 1
    db.close()
    reopened = Database(settings.db_path)
    reopened.init_schema()
    assert not reopened.accept_once(f"alerts:{replay_id}", time.time() + 100, time.time())
    reopened.close()


def test_webhook_route_applies_governance_and_mapping_defaults(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOOK_SECRET", "test-hook-secret")
    settings = Settings(
        db_path=str(tmp_path / "hook-drop.db"),
        inbound_webhooks=[InboundWebhookConfig(
            name="alerts", source="trusted-monitor", secret_env="HOOK_SECRET",
            field_paths={"source_event_id": "id", "event_type": "type",
                         "occurred_at": "timestamp", "summary": "message"},
            defaults={"level": "warn", "tags": ["external"]},
        )],
    )
    db = Database(settings.db_path)
    db.init_schema()
    app = FastAPI()
    app.include_router(create_inbound_webhook_router(
        settings, lambda: db, lambda event, _db: None if event.summary == "drop" else event
    ))
    body = json.dumps({"id": "x", "type": "ping", "timestamp": "2027-01-15T10:00:00Z",
                       "message": "drop", "ignored": "private"}).encode()
    timestamp, replay_id = str(int(time.time())), "request-drop"
    headers = {"X-Webhook-Timestamp": timestamp, "X-Webhook-Id": replay_id,
               "X-Webhook-Signature": sign_webhook_payload("test-hook-secret", timestamp, replay_id, body)}
    with TestClient(app) as client:
        response = client.post("/v1/webhooks/alerts", content=body, headers=headers)
        assert response.status_code == 201
        assert response.json() == {"created": False, "dropped": True, "reason": "data rule"}
        assert db._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    db.close()
