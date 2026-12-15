from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import DataRule, Settings, SourceCredential
from zzhuan.db import Database, EventIn
from zzhuan.governance import govern_event
from zzhuan.scheduler import ScheduleIn, next_run


def test_event_governance_redacts_and_assigns_expiry() -> None:
    event = EventIn(
        source="private-app",
        source_event_id="evt-1",
        event_type="note",
        occurred_at=datetime(2026, 12, 15, tzinfo=timezone.utc),
        summary="Contact a@example.com or 13800138000; token=secret-value",
        detail={"password": "super-secret", "memo": "ID 11010519491231002X"},
    )
    governed = govern_event(event)
    assert "a@example.com" not in governed.summary
    assert "13800138000" not in governed.summary
    assert "secret-value" not in governed.summary
    assert governed.detail["password"] == "[REDACTED]"
    assert "11010519491231002X" not in governed.detail["memo"]
    assert governed.privacy_level == "personal"
    assert governed.expires_at is not None


def test_storage_privacy_filter_and_expired_event_pruning(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    db.init_schema()
    try:
        now = datetime.now(timezone.utc)
        for event_id, privacy in (("visible", "personal"), ("restricted", "secret")):
            db.ingest_event(EventIn(
                source="app", source_event_id=event_id, event_type="note", occurred_at=now,
                summary=event_id, privacy_level=privacy, retention_class="ephemeral",
            ), [])
        result = db.query_events(
            allowed_sources=frozenset({"*"}), zone=ZoneInfo("UTC"),
            allowed_privacy_levels=frozenset({"public", "internal", "personal"}),
        )
        assert result["total"] == 1
        removed = db.prune_expired_events((now.replace(year=now.year + 1)).isoformat())
        assert removed == 2
    finally:
        db.close()


def test_schedule_api_persists_interval_jobs_and_applies_data_rules(tmp_path: Path) -> None:
    settings = Settings(
        db_path=str(tmp_path / "hub.db"),
        credentials=[
            SourceCredential(name="writer", token="writer-token", allowed_write_sources=["app"],
                             allowed_read_sources=["*"], scopes=["events:write", "events:read"],
                             allowed_event_fields=["*"]),
            SourceCredential(name="admin", token="admin-token", allowed_write_sources=["*"],
                             allowed_read_sources=["*"], scopes=["admin:manage", "events:read"],
                             allowed_event_fields=["*"]),
        ],
        data_rules=[DataRule(name="drop-health", event_types=["health.ping"], action="drop")],
        enable_background_workers=False,
    )
    with TestClient(create_app(settings)) as client:
        dropped = client.post("/v1/events", headers={"Authorization": "Bearer writer-token"}, json={
            "source": "app", "source_event_id": "health-1", "event_type": "health.ping",
            "occurred_at": "2026-12-15T10:00:00Z", "summary": "heartbeat",
        })
        assert dropped.status_code == 201
        assert dropped.json()["dropped"] is True

        event = client.post("/v1/events", headers={"Authorization": "Bearer writer-token"}, json={
            "source": "app", "source_event_id": "note-1", "event_type": "note",
            "occurred_at": "2026-12-15T10:00:00Z", "summary": "api_key=private-value",
            "privacy_level": "public",
        })
        assert event.status_code == 201
        assert "private-value" not in event.json()["event"]["summary"]
        assert event.json()["event"]["privacy_level"] == "personal"

        response = client.put("/v1/admin/schedules/sync", headers={"Authorization": "Bearer admin-token"}, json={
            "name": "sync", "kind": "interval", "action": "process_deliveries",
            "interval_seconds": 60, "enabled": True,
        })
        assert response.status_code == 200, response.text
        assert response.json()["name"] == "sync"
        schedules = client.get("/v1/admin/schedules", headers={"Authorization": "Bearer admin-token"})
        assert [item["name"] for item in schedules.json()["items"]] == ["sync"]


def test_schedule_interval_calculates_utc_next_run() -> None:
    current = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)
    scheduled = ScheduleIn(name="poll", kind="interval", action="poll_stock", interval_seconds=60)
    assert next_run(scheduled, current) == "2026-12-15T02:01:00+00:00"


def test_rule_cooldown_suppresses_repeated_fingerprints(tmp_path: Path) -> None:
    db = Database(tmp_path / "cooldown.db")
    db.init_schema()
    try:
        assert db.rule_recently_fired("repeat", "same-event", 60) is False
        assert db.rule_recently_fired("repeat", "same-event", 60) is True
    finally:
        db.close()


def test_cooldown_check_does_not_consume_before_successful_write(tmp_path: Path) -> None:
    db = Database(tmp_path / "cooldown-read.db")
    db.init_schema()
    try:
        assert not db.rule_is_cooling("retry", "fingerprint", 60)
        assert not db.rule_is_cooling("retry", "fingerprint", 60)
        db.mark_rule_fired("retry", "fingerprint")
        assert db.rule_is_cooling("retry", "fingerprint", 60)
    finally:
        db.close()
