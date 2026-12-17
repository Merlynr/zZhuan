from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from zzhuan.db import Database, EventIn


def _create_stage5_database(path: Path) -> tuple[datetime, str]:
    created = datetime.now(timezone.utc)
    occurred = datetime(2026, 1, 1, tzinfo=timezone.utc)
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL, source_event_id TEXT NOT NULL, event_type TEXT NOT NULL,
        occurred_at TEXT NOT NULL, occurred_ts INTEGER NOT NULL, summary TEXT NOT NULL,
        level TEXT NOT NULL, visibility TEXT NOT NULL, detail_json TEXT NOT NULL,
        schema_version TEXT NOT NULL, payload_hash TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE(source, source_event_id)
    )""")
    conn.execute(
        """INSERT INTO events(source,source_event_id,event_type,occurred_at,occurred_ts,
           summary,level,visibility,detail_json,schema_version,payload_hash,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("legacy", "legacy-1", "note", occurred.isoformat(), int(occurred.timestamp()),
         "email me at old@example.com", "info", "shared", json.dumps({"token": "old-secret"}),
         "1.0", "legacy-hash", created.isoformat()),
    )
    conn.commit()
    conn.close()
    return occurred, created.isoformat()


def test_stage5_database_migrates_once_and_survives_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "stage5.db"
    occurred, created_at = _create_stage5_database(db_path)

    db = Database(db_path)
    db.init_schema()
    event = db.query_events(
        allowed_sources=frozenset({"legacy"}), zone=ZoneInfo("UTC")
    )["items"][0]
    assert event is not None
    assert event.privacy_level == "personal"
    assert "old@example.com" not in event.summary
    assert event.detail["token"] == "[REDACTED]"
    assert event.expires_at is not None
    assert datetime.fromisoformat(event.expires_at) > datetime.fromisoformat(created_at)
    versions = db._conn.execute("SELECT version,name FROM schema_migrations ORDER BY version").fetchall()
    assert [(row["version"], row["name"]) for row in versions] == [
        (1, "core_schema"), (2, "event_governance_fields"), (3, "persistent_scheduling"),
        (4, "delivery_leases"), (5, "entity_snapshots"),
        (6, "inbound_webhook_replay_guard"), (7, "persistent_digest_buffer"),
        (8, "operation_verification_resolution"), (9, "persistent_ai_request_budgets"),
        (10, "admin_runtime_config_history"), (11, "external_mcp_audit"),
        (12, "event_summary_fts5_trigram"),
        (13, "one_time_bootstrap_credentials"), (14, "admin_secrets"), (15, "admin_sessions"),
        (16, "pet_sync"), (17, "pet_access"),
    ]

    # Replaying a migrated legacy event remains idempotent despite the server-owned expiry.
    replay, created, _ = db.ingest_event(EventIn(
        source="legacy", source_event_id="legacy-1", event_type="note",
        occurred_at=occurred, summary="email me at old@example.com", level="info",
        visibility="shared", detail={"token": "old-secret"},
    ), [])
    assert replay.id == event.id
    assert created is False
    db.close()

    reopened = Database(db_path)
    reopened.init_schema()
    versions_after_restart = reopened._conn.execute(
        "SELECT version,name FROM schema_migrations ORDER BY version"
    ).fetchall()
    assert [(row["version"], row["name"]) for row in versions_after_restart] == [
        (1, "core_schema"), (2, "event_governance_fields"), (3, "persistent_scheduling"),
        (4, "delivery_leases"), (5, "entity_snapshots"),
        (6, "inbound_webhook_replay_guard"), (7, "persistent_digest_buffer"),
        (8, "operation_verification_resolution"), (9, "persistent_ai_request_budgets"),
        (10, "admin_runtime_config_history"), (11, "external_mcp_audit"),
        (12, "event_summary_fts5_trigram"),
        (13, "one_time_bootstrap_credentials"), (14, "admin_secrets"), (15, "admin_sessions"),
        (16, "pet_sync"), (17, "pet_access"),
    ]
    reopened_event = reopened.query_events(
        allowed_sources=frozenset({"legacy"}), zone=ZoneInfo("UTC")
    )["items"][0]
    assert reopened_event.id == event.id
    reopened.close()


def test_fresh_schema_records_all_migrations_once(tmp_path: Path) -> None:
    db = Database(tmp_path / "fresh.db")
    db.init_schema()
    db.init_schema()
    assert db._conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 17
    assert {row["name"] for row in db._conn.execute("PRAGMA table_info(events)")} >= {
        "privacy_level", "retention_class", "expires_at", "tags_json", "hop_count"
    }
    db.close()


def test_stage9_schema_without_ledger_rehashes_existing_events(tmp_path: Path) -> None:
    db_path = tmp_path / "stage9.db"
    db = Database(db_path)
    db.init_schema()
    event = EventIn(
        source="stage9", source_event_id="event-1", event_type="note",
        occurred_at=datetime.now(timezone.utc), summary="existing event",
    )
    saved, _, _ = db.ingest_event(event, [])
    db._conn.execute("DELETE FROM schema_migrations")
    db._conn.execute("UPDATE events SET payload_hash='legacy-stage9-hash' WHERE id=?", (saved.id,))
    db.close()

    upgraded = Database(db_path)
    upgraded.init_schema()
    _, created, _ = upgraded.ingest_event(event, [])
    assert created is False
    assert upgraded.get_event_by_id(saved.id) is not None
    upgraded.close()
