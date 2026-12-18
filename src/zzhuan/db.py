from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from zzhuan.governance import govern_event
from zzhuan.state_store import EntitySnapshotStore, SnapshotResult

if TYPE_CHECKING:
    from zzhuan.config import ForwardRule


class EventConflictError(Exception):
    """Raised when the same (source, source_event_id) is submitted with different content."""


class DeliveryNotFoundError(Exception):
    """Raised when a delivery record does not exist."""


class DeliveryConflictError(Exception):
    """Raised when a delivery state transition is invalid for its current status."""


class EventIn(BaseModel):
    """Unified event ingestion payload."""

    source: str = Field(min_length=1, max_length=128)
    source_event_id: str = Field(min_length=1, max_length=256)
    event_type: str = Field(min_length=1, max_length=128)
    occurred_at: datetime
    summary: str = Field(min_length=1, max_length=2000)
    level: str = Field(default="info", pattern="^(debug|info|warn|error|critical)$")
    visibility: str = Field(default="shared", max_length=64)
    detail: dict[str, Any] = Field(default_factory=dict)
    privacy_level: str = Field(default="personal", pattern="^(public|internal|personal|sensitive|secret)$")
    retention_class: str = Field(default="standard", pattern="^(ephemeral|short|standard|important|archive)$")
    expires_at: datetime | None = None
    tags: list[str] = Field(default_factory=list, max_length=32)
    correlation_id: str | None = Field(default=None, max_length=128)
    cause_event_id: str | None = Field(default=None, max_length=256)
    hop_count: int = Field(default=0, ge=0, le=8)
    schema_version: str = Field(default="1.0", max_length=32)


class EventOut(BaseModel):
    id: int
    source: str
    source_event_id: str
    event_type: str
    occurred_at: str
    occurred_ts: int
    summary: str
    level: str
    visibility: str
    detail: dict[str, Any]
    privacy_level: str = "personal"
    retention_class: str = "standard"
    expires_at: str | None = None
    tags: list[str] = Field(default_factory=list)
    correlation_id: str | None = None
    cause_event_id: str | None = None
    hop_count: int = 0
    schema_version: str
    created_at: str


class DeliveryOut(BaseModel):
    id: int
    delivery_key: str
    event_id: int
    target_type: str
    target_name: str
    status: str
    attempts: int
    next_retry_at: str | None
    last_error: str | None
    created_at: str
    updated_at: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_occurred_at(dt: datetime) -> tuple[str, int]:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.isoformat(), int(utc_dt.timestamp())


def _compute_payload_hash(event: EventIn, occurred_iso: str) -> str:
    canonical = {
        "source": event.source,
        "source_event_id": event.source_event_id,
        "event_type": event.event_type,
        "occurred_at": occurred_iso,
        "summary": event.summary,
        "level": event.level,
        "visibility": event.visibility,
        "detail": event.detail,
        "privacy_level": event.privacy_level,
        "retention_class": event.retention_class,
        "tags": event.tags,
        "correlation_id": event.correlation_id,
        "cause_event_id": event.cause_event_id,
        "hop_count": event.hop_count,
        "schema_version": event.schema_version,
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _row_to_event(row: sqlite3.Row) -> EventOut:
    return EventOut(
        id=row["id"],
        source=row["source"],
        source_event_id=row["source_event_id"],
        event_type=row["event_type"],
        occurred_at=row["occurred_at"],
        occurred_ts=row["occurred_ts"],
        summary=row["summary"],
        level=row["level"],
        visibility=row["visibility"],
        detail=json.loads(row["detail_json"]),
        privacy_level=row["privacy_level"],
        retention_class=row["retention_class"],
        expires_at=row["expires_at"],
        tags=json.loads(row["tags_json"]),
        correlation_id=row["correlation_id"],
        cause_event_id=row["cause_event_id"],
        hop_count=row["hop_count"],
        schema_version=row["schema_version"],
        created_at=row["created_at"],
    )


def _row_to_delivery(row: sqlite3.Row) -> DeliveryOut:
    return DeliveryOut(
        id=row["id"],
        delivery_key=row["delivery_key"],
        event_id=row["event_id"],
        target_type=row["target_type"],
        target_name=row["target_name"],
        status=row["status"],
        attempts=row["attempts"],
        next_retry_at=row["next_retry_at"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _date_bounds_to_ts(date_from: date | None, date_to: date | None, zone: ZoneInfo) -> tuple[int | None, int | None]:
    start_ts = None
    end_ts = None
    if date_from is not None:
        start_dt = datetime.combine(date_from, time.min, tzinfo=zone)
        start_ts = int(start_dt.timestamp())
    if date_to is not None:
        end_dt = datetime.combine(date_to, time.max, tzinfo=zone)
        end_ts = int(end_dt.timestamp())
    return start_ts, end_ts


def _parse_iso_date(value: Any) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _non_neg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _merge_int_dict(a: Any, b: Any) -> dict[str, int] | None:
    if not isinstance(a, dict) and not isinstance(b, dict):
        return None
    merged: dict[str, int] = {}
    for source in (a, b):
        if isinstance(source, dict):
            for k, v in source.items():
                val = _non_neg_int(v)
                if isinstance(k, str) and val is not None:
                    merged[k] = max(merged.get(k, 0), val)
    return merged


def _merge_exploration(existing: Any, incoming: Any) -> dict[str, Any] | None:
    """Merge exploration dicts monotonically across devices/versions."""
    if not isinstance(existing, dict) and not isinstance(incoming, dict):
        return None
    a = existing if isinstance(existing, dict) else {}
    b = incoming if isinstance(incoming, dict) else {}

    merged: dict[str, Any] = {}
    day_a = _parse_iso_date(a.get("last_day"))
    day_b = _parse_iso_date(b.get("last_day"))
    att_a = _non_neg_int(a.get("attempts"))
    att_b = _non_neg_int(b.get("attempts"))

    if day_a is not None and day_b is not None:
        if day_a > day_b:
            merged["last_day"] = day_a.isoformat()
            if att_a is not None:
                merged["attempts"] = att_a
        elif day_b > day_a:
            merged["last_day"] = day_b.isoformat()
            if att_b is not None:
                merged["attempts"] = att_b
        else:
            merged["last_day"] = day_a.isoformat()
            atts = [x for x in (att_a, att_b) if x is not None]
            if atts:
                merged["attempts"] = max(atts)
    elif day_a is not None or day_b is not None:
        chosen_day = day_a if day_a is not None else day_b
        assert chosen_day is not None
        merged["last_day"] = chosen_day.isoformat()
        chosen_att = att_a if day_a is not None else att_b
        if chosen_att is not None:
            merged["attempts"] = chosen_att
    else:
        atts = [x for x in (att_a, att_b) if x is not None]
        if atts:
            merged["attempts"] = max(atts)

    for int_key in ("total_attempts", "stardust"):
        vals = [v for v in (_non_neg_int(a.get(int_key)), _non_neg_int(b.get(int_key))) if v is not None]
        if vals:
            merged[int_key] = max(vals)

    for dict_key in ("pity", "collection"):
        dict_val = _merge_int_dict(a.get(dict_key), b.get(dict_key))
        if dict_val is not None:
            merged[dict_key] = dict_val

    if isinstance(b.get("equipped"), dict):
        merged["equipped"] = dict(b["equipped"])
    elif isinstance(a.get("equipped"), dict):
        merged["equipped"] = dict(a["equipped"])

    return merged


def _merge_diary_optional_fields(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Preserve earliest valid first_met, max explore_xp, and merged exploration."""
    merged = dict(incoming)

    dates = [d for d in (_parse_iso_date(existing.get("first_met")), _parse_iso_date(incoming.get("first_met"))) if d is not None]
    if dates:
        merged["first_met"] = min(dates).isoformat()
    else:
        merged.pop("first_met", None)

    xps = [x for x in (_non_neg_int(existing.get("explore_xp")), _non_neg_int(incoming.get("explore_xp"))) if x is not None]
    if xps:
        merged["explore_xp"] = max(xps)
    else:
        merged.pop("explore_xp", None)

    exploration = _merge_exploration(existing.get("exploration"), incoming.get("exploration"))
    if exploration is not None:
        merged["exploration"] = exploration
    else:
        merged.pop("exploration", None)

    return merged


class Database:
    """SQLite storage managing events, sync cursors, and delivery tasks in one store."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._snapshot_store: EntitySnapshotStore | None = None
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")

    @property
    def snapshot_store(self) -> EntitySnapshotStore:
        if self._snapshot_store is None:
            self._snapshot_store = EntitySnapshotStore(self._conn, self._lock)
        return self._snapshot_store

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def init_schema(self, *, legacy_pet: str | None = None) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    source_event_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    occurred_ts INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    level TEXT NOT NULL,
                    visibility TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(source, source_event_id)
                );

                CREATE INDEX IF NOT EXISTS idx_events_source_ts
                    ON events(source, occurred_ts DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_events_ts
                    ON events(occurred_ts DESC, id DESC);

                CREATE TABLE IF NOT EXISTS sync_cursors (
                    source TEXT PRIMARY KEY,
                    cursor TEXT,
                    last_success_at TEXT,
                    status TEXT NOT NULL,
                    error_message TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    delivery_key TEXT NOT NULL UNIQUE,
                    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                    target_type TEXT NOT NULL,
                    target_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_deliveries_status
                    ON deliveries(status, id ASC);

                CREATE TABLE IF NOT EXISTS idempotent_operations (
                    operation_id TEXT PRIMARY KEY,
                    action_type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    external_id TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_idempotent_operations_status
                    ON idempotent_operations(status, updated_at DESC);

                CREATE TABLE IF NOT EXISTS ai_usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    app_name TEXT NOT NULL,
                    alias TEXT NOT NULL,
                    actual_model TEXT NOT NULL,
                    stream INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    latency_ms REAL NOT NULL,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    total_tokens INTEGER,
                    error_message TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_ai_usage_logs_app_alias_id
                    ON ai_usage_logs(app_name, alias, id DESC);
                """
            )
            self._record_schema_migration(1, "core_schema")

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(2):
                    event_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(events)")}
                    migrations = {
                        "privacy_level": "TEXT NOT NULL DEFAULT 'personal'",
                        "retention_class": "TEXT NOT NULL DEFAULT 'standard'",
                        "expires_at": "TEXT",
                        "tags_json": "TEXT NOT NULL DEFAULT '[]'",
                        "correlation_id": "TEXT",
                        "cause_event_id": "TEXT",
                        "hop_count": "INTEGER NOT NULL DEFAULT 0",
                    }
                    upgraded_events = False
                    for column, declaration in migrations.items():
                        if column not in event_columns:
                            self._conn.execute(f"ALTER TABLE events ADD COLUMN {column} {declaration}")
                            upgraded_events = True
                    has_existing_events = self._conn.execute(
                        "SELECT 1 FROM events LIMIT 1"
                    ).fetchone() is not None
                    if upgraded_events or has_existing_events:
                        legacy_rows = self._conn.execute("SELECT * FROM events").fetchall()
                        for row in legacy_rows:
                            raw = dict(row)
                            raw["detail"] = json.loads(raw.pop("detail_json"))
                            raw["tags"] = json.loads(raw.pop("tags_json") or "[]")
                            raw.pop("id", None)
                            raw.pop("occurred_ts", None)
                            raw.pop("payload_hash", None)
                            raw.pop("created_at", None)
                            event = EventIn.model_validate(raw)
                            created_at = datetime.fromisoformat(row["created_at"])
                            event = govern_event(event, now=created_at)
                            occurred_iso, occurred_ts = _normalize_occurred_at(event.occurred_at)
                            self._conn.execute(
                                """UPDATE events SET occurred_at=?,occurred_ts=?,summary=?,detail_json=?,
                                   privacy_level=?,retention_class=?,expires_at=?,tags_json=?,correlation_id=?,
                                   cause_event_id=?,hop_count=?,payload_hash=? WHERE id=?""",
                                (occurred_iso, occurred_ts, event.summary,
                                 json.dumps(event.detail, ensure_ascii=False, separators=(",", ":")),
                                 event.privacy_level, event.retention_class,
                                 event.expires_at.isoformat() if event.expires_at else None,
                                 json.dumps(event.tags, ensure_ascii=False), event.correlation_id,
                                 event.cause_event_id, event.hop_count, _compute_payload_hash(event, occurred_iso), row["id"]),
                            )
                    self._insert_schema_migration(2, "event_governance_fields")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(13):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS bootstrap_credentials (
                        name TEXT PRIMARY KEY,
                        token_hash TEXT NOT NULL UNIQUE,
                        credential_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )""")
                    self._insert_schema_migration(13, "one_time_bootstrap_credentials")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(12):
                    self._conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS events_fts
                        USING fts5(summary, content='events', content_rowid='id', tokenize='trigram')""")
                    self._conn.execute("""CREATE TRIGGER IF NOT EXISTS events_fts_ai AFTER INSERT ON events BEGIN
                        INSERT INTO events_fts(rowid,summary) VALUES(new.id,new.summary); END""")
                    self._conn.execute("""CREATE TRIGGER IF NOT EXISTS events_fts_ad AFTER DELETE ON events BEGIN
                        INSERT INTO events_fts(events_fts,rowid,summary) VALUES('delete',old.id,old.summary); END""")
                    self._conn.execute("""CREATE TRIGGER IF NOT EXISTS events_fts_au AFTER UPDATE OF summary ON events BEGIN
                        INSERT INTO events_fts(events_fts,rowid,summary) VALUES('delete',old.id,old.summary);
                        INSERT INTO events_fts(rowid,summary) VALUES(new.id,new.summary); END""")
                    self._conn.execute("INSERT INTO events_fts(events_fts) VALUES('rebuild')")
                    self._insert_schema_migration(12, "event_summary_fts5_trigram")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(11):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS external_mcp_audit (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL, server_name TEXT NOT NULL,
                        tool_name TEXT NOT NULL, operation_id TEXT, status TEXT NOT NULL,
                        request_hash TEXT NOT NULL, error_message TEXT, created_at TEXT NOT NULL
                    )""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_external_mcp_audit_recent ON external_mcp_audit(created_at DESC,id DESC)")
                    self._insert_schema_migration(11, "external_mcp_audit")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(4):
                    delivery_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(deliveries)")}
                    if "lease_until" not in delivery_columns:
                        self._conn.execute("ALTER TABLE deliveries ADD COLUMN lease_until TEXT")
                    if "lease_token" not in delivery_columns:
                        self._conn.execute("ALTER TABLE deliveries ADD COLUMN lease_token TEXT")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_deliveries_lease ON deliveries(status, lease_until)")
                    self._insert_schema_migration(4, "delivery_leases")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(7):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS digest_batches (
                        digest_key TEXT PRIMARY KEY, target_type TEXT NOT NULL, target_name TEXT NOT NULL,
                        window_seconds INTEGER NOT NULL, window_start TEXT NOT NULL, window_end TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                        next_retry_at TEXT, lease_until TEXT, lease_token TEXT, last_error TEXT,
                        created_at TEXT NOT NULL,
                        UNIQUE(target_type,target_name,window_seconds,window_start)
                    )""")
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS digest_items (
                        digest_key TEXT NOT NULL REFERENCES digest_batches(digest_key) ON DELETE CASCADE,
                        event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                        PRIMARY KEY(digest_key,event_id)
                    )""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_digest_batches_due ON digest_batches(status,window_end,next_retry_at)")
                    self._insert_schema_migration(7, "persistent_digest_buffer")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(8):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS operation_resolutions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        operation_id TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        evidence TEXT NOT NULL,
                        retry_operation_id TEXT,
                        created_at TEXT NOT NULL
                    )""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_operation_resolutions_id ON operation_resolutions(operation_id,id DESC)")
                    self._insert_schema_migration(8, "operation_verification_resolution")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(9):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS ai_request_budgets (
                        alias TEXT NOT NULL, app_name TEXT NOT NULL, task_id TEXT NOT NULL DEFAULT '',
                        window_start TEXT NOT NULL, request_count INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY(alias, app_name, task_id, window_start)
                    )""")
                    self._insert_schema_migration(9, "persistent_ai_request_budgets")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(3):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS scheduled_jobs (
                            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
                            kind TEXT NOT NULL, action TEXT NOT NULL, interval_seconds INTEGER,
                            run_at TEXT, payload_json TEXT NOT NULL DEFAULT '{}',
                            enabled INTEGER NOT NULL DEFAULT 1, next_run_at TEXT NOT NULL,
                            last_run_at TEXT, last_error TEXT, created_at TEXT NOT NULL
                        )""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_due ON scheduled_jobs(enabled, next_run_at)")
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS rule_state (
                            rule_name TEXT NOT NULL, fingerprint TEXT NOT NULL, last_fired_at TEXT NOT NULL,
                            PRIMARY KEY(rule_name, fingerprint)
                        )""")
                    self._insert_schema_migration(3, "persistent_scheduling")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(5):
                    self.snapshot_store
                    self._insert_schema_migration(5, "entity_snapshots")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(6):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS inbound_webhook_replays (
                        replay_key TEXT PRIMARY KEY,
                        expires_at REAL NOT NULL,
                        created_at TEXT NOT NULL
                    )""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_webhook_replays_expiry ON inbound_webhook_replays(expires_at)")
                    self._insert_schema_migration(6, "inbound_webhook_replay_guard")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._schema_migration_applied(10):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS admin_config_revisions (
                        revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        config_json TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        action TEXT NOT NULL,
                        based_on_revision INTEGER,
                        created_at TEXT NOT NULL
                    )""")
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS admin_active_config (
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        revision_id INTEGER NOT NULL REFERENCES admin_config_revisions(revision_id)
                    )""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_admin_config_revisions_created ON admin_config_revisions(created_at DESC,revision_id DESC)")
                    self._insert_schema_migration(10, "admin_runtime_config_history")
                if not self._schema_migration_applied(14):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS admin_secrets (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )""")
                    self._insert_schema_migration(14, "admin_secrets")
                if not self._schema_migration_applied(15):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS admin_sessions (
                        session_hash TEXT PRIMARY KEY,
                        principal TEXT NOT NULL,
                        binding TEXT NOT NULL,
                        expires_at INTEGER NOT NULL
                    )""")
                    self._insert_schema_migration(15, "admin_sessions")
                upgrading_pet = self._schema_migration_applied(16)
                if not upgrading_pet:
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS pet_receipts (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL,
                        message TEXT NOT NULL, received INTEGER NOT NULL,
                        UNIQUE(owner, message)
                    )""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS pet_receipts_cursor ON pet_receipts(owner, seq)")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS pet_receipts_expiry ON pet_receipts(received)")
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS pet_diaries (
                        owner TEXT PRIMARY KEY, version TEXT NOT NULL, content TEXT NOT NULL
                    )""")
                    self._insert_schema_migration(16, "pet_sync")
                if not self._schema_migration_applied(17):
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS pet_access (
                        name TEXT PRIMARY KEY, enabled INTEGER NOT NULL, token_hash TEXT,
                        actor TEXT NOT NULL, updated_at TEXT NOT NULL, origin TEXT NOT NULL
                    )""")
                    if upgrading_pet and legacy_pet:
                        self._conn.execute("""INSERT OR IGNORE INTO pet_access
                            (name,enabled,actor,updated_at,origin) VALUES(?,1,'migration',?,'upgrade')""",
                            (legacy_pet, _utc_now_iso()))
                    self._insert_schema_migration(17, "pet_access")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def pet_access(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM pet_access WHERE name=?", (name,)).fetchone()
            return dict(row) if row else None

    def set_pet_access(self, name: str, enabled: bool, actor: str, *,
                       token_hash: str | None = None, managed: bool = False,
                       expected: str | None = None) -> bool:
        with self._lock:
            # Compare revisions so a stale tab cannot overwrite a newly issued token.
            if expected is None:
                result = self._conn.execute("""INSERT OR IGNORE INTO pet_access
                    (name,enabled,token_hash,actor,updated_at,origin) VALUES(?,?,?,?,?,?)""",
                    (name, enabled, token_hash, actor, _utc_now_iso(), "managed" if managed else "admin"))
            else:
                result = self._conn.execute("""UPDATE pet_access SET
                    enabled=?,token_hash=?,actor=?,updated_at=?,origin=? WHERE name=? AND updated_at=?""",
                    (enabled, token_hash, actor, _utc_now_iso(), "managed" if managed else "admin", name, expected))
            return result.rowcount == 1

    def sync_pet(self, owner: str, *, receipts: dict[str, int] | None, cursor: int,
                 diary_version: str | None, diary: str | None, now: int) -> dict[str, Any]:
        """A stale diary writer gets the current document to merge locally. Reads only grow."""
        result: dict[str, Any] = {}
        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                if receipts is not None:
                    cutoff = now - 30 * 86400
                    conn.execute("DELETE FROM pet_receipts WHERE received <= ?", (cutoff,))
                    conn.executemany(
                        "INSERT OR IGNORE INTO pet_receipts(owner,message,received) VALUES(?,?,?)",
                        [(owner, key, ts) for key, ts in receipts.items() if cutoff < ts <= now + 300],
                    )
                    rows = conn.execute(
                        "SELECT seq,message,received FROM pet_receipts WHERE owner=? AND seq>? ORDER BY seq LIMIT 1001",
                        (owner, cursor),
                    ).fetchall()
                    page = rows[:1000]
                    result.update(receipts={r["message"]: r["received"] for r in page},
                                  cursor=page[-1]["seq"] if page else cursor, more=len(rows) > 1000)
                if diary_version is not None:
                    row = conn.execute("SELECT version,content FROM pet_diaries WHERE owner=?", (owner,)).fetchone()
                    version = row["version"] if row else ""
                    if version != diary_version:
                        if row:
                            result["diary"] = json.loads(row["content"])
                    elif diary is not None:
                        if row:
                            merged = _merge_diary_optional_fields(json.loads(row["content"]), json.loads(diary))
                            diary = json.dumps(merged, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                        version = hashlib.sha256(diary.encode()).hexdigest()
                        conn.execute("""INSERT INTO pet_diaries(owner,version,content) VALUES(?,?,?)
                            ON CONFLICT(owner) DO UPDATE SET version=excluded.version,content=excluded.content""",
                            (owner, version, diary))
                    result["diary_version"] = version
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return result

    def _schema_migration_applied(self, version: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version=?", (version,)
        ).fetchone() is not None

    def _insert_schema_migration(self, version: int, name: str) -> None:
        self._conn.execute(
            "INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
            (version, name, _utc_now_iso()),
        )

    def _record_schema_migration(self, version: int, name: str) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if not self._schema_migration_applied(version):
                self._insert_schema_migration(version, name)
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def ensure_bootstrap_credentials(
        self,
        credentials: list[dict[str, Any]],
        *,
        active_names: set[str],
    ) -> list[dict[str, str]]:
        """Create persistent hash-only tokens for credentials missing configured secrets.

        Raw tokens are returned only in the creation result so the caller can show them
        once. Existing rows update their permission snapshot but never reveal the token.
        """
        by_name = {str(item["name"]): item for item in credentials}
        now = _utc_now_iso()
        generated: list[dict[str, str]] = []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                missing_names = set(by_name)
                for row in self._conn.execute("SELECT name FROM bootstrap_credentials").fetchall():
                    if row["name"] not in active_names or row["name"] not in missing_names:
                        self._conn.execute("DELETE FROM bootstrap_credentials WHERE name=?", (row["name"],))
                for name, payload in by_name.items():
                    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    row = self._conn.execute(
                        "SELECT 1 FROM bootstrap_credentials WHERE name=?", (name,)
                    ).fetchone()
                    if row is not None:
                        self._conn.execute(
                            "UPDATE bootstrap_credentials SET credential_json=? WHERE name=?",
                            (encoded, name),
                        )
                        continue
                    token = secrets.token_urlsafe(32)
                    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
                    self._conn.execute(
                        "INSERT INTO bootstrap_credentials(name,token_hash,credential_json,created_at) VALUES(?,?,?,?)",
                        (name, token_hash, encoded, now),
                    )
                    generated.append({"name": name, "token": token})
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return generated

    def authenticate_bootstrap_token(self, token: str) -> dict[str, Any] | None:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock:
            rows = self._conn.execute(
                "SELECT token_hash,credential_json FROM bootstrap_credentials"
            ).fetchall()
        for row in rows:
            if hmac.compare_digest(token_hash, row["token_hash"]):
                return json.loads(row["credential_json"])
        return None

    def bootstrap_hash(self, name: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT token_hash FROM bootstrap_credentials WHERE name=?", (name,)
            ).fetchone()
        return row["token_hash"] if row else None

    def save_admin_session(
        self, session_hash: str, principal: str, binding: str, expires_at: int, now: int,
    ) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM admin_sessions WHERE expires_at<=?", (now,))
            self._conn.execute(
                "INSERT INTO admin_sessions(session_hash,principal,binding,expires_at) VALUES(?,?,?,?)",
                (session_hash, principal, binding, expires_at),
            )

    def admin_session(self, session_hash: str, now: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT principal,binding,expires_at FROM admin_sessions WHERE session_hash=? AND expires_at>?",
                (session_hash, now),
            ).fetchone()
        return dict(row) if row else None

    def revoke_admin_session(self, session_hash: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM admin_sessions WHERE session_hash=?", (session_hash,))

    def get_active_admin_config(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("""SELECT r.revision_id,r.config_json,r.actor,r.action,
                r.based_on_revision,r.created_at FROM admin_active_config a
                JOIN admin_config_revisions r ON r.revision_id=a.revision_id
                WHERE a.singleton=1""").fetchone()
        if row is None:
            return None
        result = dict(row)
        result["settings"] = json.loads(result.pop("config_json"))
        return result

    def list_admin_config_revisions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("""SELECT revision_id,actor,action,based_on_revision,created_at
                FROM admin_config_revisions ORDER BY revision_id DESC LIMIT ?""", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def get_admin_config_revision(self, revision_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT config_json FROM admin_config_revisions WHERE revision_id=?", (revision_id,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def get_admin_config_revision_record(self, revision_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("""SELECT revision_id,config_json,actor,action,
                based_on_revision,created_at FROM admin_config_revisions WHERE revision_id=?""",
                (revision_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["settings"] = json.loads(result.pop("config_json"))
        return result

    def save_admin_config_revision(
        self, config: dict[str, Any], *, actor: str, action: str = "update",
        based_on_revision: int | None = None,
    ) -> dict[str, Any]:
        """Persist an allowlisted, non-secret runtime config revision and audit it."""
        now = _utc_now_iso()
        raw = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._conn.execute("""INSERT INTO admin_config_revisions
                    (config_json,actor,action,based_on_revision,created_at) VALUES(?,?,?,?,?)""",
                    (raw, actor, action, based_on_revision, now))
                revision_id = cursor.lastrowid
                self._conn.execute("""INSERT INTO admin_active_config(singleton,revision_id) VALUES(1,?)
                    ON CONFLICT(singleton) DO UPDATE SET revision_id=excluded.revision_id""", (revision_id,))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {"revision_id": revision_id, "settings": config, "actor": actor,
                "action": action, "based_on_revision": based_on_revision, "created_at": now}

    def set_admin_secret(self, key: str, value: str) -> None:
        """Persist a write-only admin secret (never included in config revisions)."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """INSERT INTO admin_secrets(key, value, updated_at) VALUES(?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, value, now),
            )
            self._conn.commit()

    def get_admin_secret(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM admin_secrets WHERE key=?", (key,)
            ).fetchone()
        return str(row["value"]) if row is not None else None

    def delete_admin_secret(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM admin_secrets WHERE key=?", (key,))
            self._conn.commit()

    def _insert_event_in_tx(
        self,
        event: EventIn,
        matched_rules: list[ForwardRule],
        now_iso: str,
    ) -> tuple[EventOut, bool, int]:
        event = govern_event(event, now=datetime.fromisoformat(now_iso))
        descriptor = self._snapshot_descriptor(event)
        if descriptor is not None:
            entity_type, entity_id, version, payload = descriptor
            snapshot = self.snapshot_store.upsert(
                event.source, entity_type, entity_id, payload,
                source_version=version, updated_at=now_iso,
                privacy_level=event.privacy_level,
            )
            if snapshot.status in {"stale", "unchanged"}:
                existing = self._existing_snapshot_event(event, snapshot)
                if existing is not None:
                    return existing, False, 0
                occurred_iso, occurred_ts = _normalize_occurred_at(event.occurred_at)
                return EventOut(
                    id=0, source=event.source,
                    source_event_id=f"snapshot:{entity_type}:{entity_id}:{snapshot.revision}"[:256],
                    event_type=event.event_type, occurred_at=occurred_iso, occurred_ts=occurred_ts,
                    summary=event.summary, level=event.level, visibility=event.visibility,
                    detail=event.detail, privacy_level=event.privacy_level,
                    retention_class=event.retention_class,
                    expires_at=event.expires_at.isoformat() if event.expires_at else None,
                    tags=event.tags, correlation_id=event.correlation_id,
                    cause_event_id=event.cause_event_id, hop_count=event.hop_count,
                    schema_version=event.schema_version, created_at=now_iso,
                ), False, 0
            event = event.model_copy(update={
                "source_event_id": f"snapshot:{entity_type}:{entity_id}:{snapshot.revision}"[:256],
                "detail": payload,
            })
        occurred_iso, occurred_ts = _normalize_occurred_at(event.occurred_at)
        payload_hash = _compute_payload_hash(event, occurred_iso)
        detail_json = json.dumps(event.detail, ensure_ascii=False, separators=(",", ":"))

        existing = self._conn.execute(
            "SELECT * FROM events WHERE source = ? AND source_event_id = ?",
            (event.source, event.source_event_id),
        ).fetchone()

        if existing is not None:
            if existing["payload_hash"] != payload_hash:
                raise EventConflictError(
                    f"Event conflict for ({event.source}, {event.source_event_id})"
                )
            return _row_to_event(existing), False, 0

        cur = self._conn.execute(
            """
            INSERT INTO events (
                source, source_event_id, event_type, occurred_at, occurred_ts,
                summary, level, visibility, detail_json, privacy_level, retention_class,
                expires_at, tags_json, correlation_id, cause_event_id, hop_count, schema_version,
                payload_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.source,
                event.source_event_id,
                event.event_type,
                occurred_iso,
                occurred_ts,
                event.summary,
                event.level,
                event.visibility,
                detail_json,
                event.privacy_level,
                event.retention_class,
                event.expires_at.isoformat() if event.expires_at else None,
                json.dumps(event.tags, ensure_ascii=False),
                event.correlation_id,
                event.cause_event_id,
                event.hop_count,
                event.schema_version,
                payload_hash,
                now_iso,
            ),
        )
        event_id = cur.lastrowid

        deliveries_created = 0
        for rule in matched_rules:
            if getattr(rule, "mode", "instant") == "digest":
                window_seconds = rule.digest_window_seconds
                now_dt = datetime.fromisoformat(now_iso).astimezone(timezone.utc)
                bucket = int(now_dt.timestamp()) // window_seconds * window_seconds
                window_start = datetime.fromtimestamp(bucket, timezone.utc).isoformat()
                window_end = datetime.fromtimestamp(bucket + window_seconds, timezone.utc).isoformat()
                digest_key = hashlib.sha256(
                    f"{rule.target_type}|{rule.target_name}|{window_seconds}|{window_start}".encode()
                ).hexdigest()
                self._conn.execute("""INSERT INTO digest_batches(
                    digest_key,target_type,target_name,window_seconds,window_start,window_end,created_at)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(target_type,target_name,window_seconds,window_start) DO NOTHING""",
                    (digest_key,rule.target_type,rule.target_name,window_seconds,window_start,window_end,now_iso))
                self._conn.execute("""INSERT OR IGNORE INTO digest_items(digest_key,event_id) VALUES(?,?)""",
                                   (digest_key,event_id))
                continue
            delivery_key = f"{event_id}:{rule.name}"
            self._conn.execute(
                """
                INSERT INTO deliveries (
                    delivery_key, event_id, target_type, target_name,
                    status, attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?)
                """,
                (
                    delivery_key,
                    event_id,
                    rule.target_type,
                    rule.target_name,
                    now_iso,
                    now_iso,
                ),
            )
            deliveries_created += 1

        row = self._conn.execute(
            "SELECT * FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
        return _row_to_event(row), True, deliveries_created

    def claim_due_digest_batches(self, now_iso: str | None = None, limit: int = 20,
                                 lease_seconds: int = 60) -> list[dict[str, Any]]:
        now = datetime.fromisoformat(now_iso) if now_iso else datetime.now(timezone.utc)
        cutoff = now.isoformat()
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        claimed: list[dict[str, Any]] = []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute("""SELECT * FROM digest_batches WHERE
                    (status='pending' AND window_end<=? AND (next_retry_at IS NULL OR next_retry_at<=?))
                    OR (status='sending' AND lease_until<=?) ORDER BY window_end LIMIT ?""",
                    (cutoff,cutoff,cutoff,limit)).fetchall()
                for row in rows:
                    token = uuid.uuid4().hex
                    self._conn.execute("UPDATE digest_batches SET status='sending',lease_until=?,lease_token=? WHERE digest_key=?",
                                       (lease_until,token,row["digest_key"]))
                    events = self._conn.execute("""SELECT e.* FROM events e JOIN digest_items i ON i.event_id=e.id
                        WHERE i.digest_key=? ORDER BY e.occurred_ts,e.id""", (row["digest_key"],)).fetchall()
                    claimed.append({**dict(row),"lease_token":token,"events":[_row_to_event(item) for item in events]})
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return claimed

    def finish_digest_batch(self, digest_key: str, lease_token: str, *, status: str,
                            attempts: int, next_retry_at: str | None = None,
                            last_error: str | None = None) -> bool:
        if status not in {"sent", "pending", "failed"}:
            raise ValueError("invalid digest batch status")
        with self._lock:
            cur = self._conn.execute("""UPDATE digest_batches SET status=?,attempts=?,next_retry_at=?,
                last_error=?,lease_until=NULL,lease_token=NULL WHERE digest_key=? AND status='sending' AND lease_token=?""",
                (status,attempts,next_retry_at,last_error,digest_key,lease_token))
            return cur.rowcount == 1

    @staticmethod
    def _snapshot_descriptor(event: EventIn) -> tuple[str, str, str | None, dict[str, Any]] | None:
        detail = event.detail
        if event.source == "helloman" and event.event_type == "helloman.quest":
            entity_id = detail.get("id") or detail.get("quest_id")
            if entity_id is not None:
                return "quest", str(entity_id), str(detail.get("updated_at") or detail.get("created_at") or "") or None, detail
        if event.source == "stock-web" and event.event_type in {"stock.brief", "stock.daily_brief"}:
            day = detail.get("trading_date") or detail.get("date") or event.occurred_at.date().isoformat()
            brief_type = detail.get("brief_type") or detail.get("type") or "daily"
            entity_id = f"{day}:{brief_type}"
            return "stock_brief", entity_id, str(detail.get("updated_at") or detail.get("revision") or "") or None, detail
        if event.source == "stock-web" and event.event_type in {"stock.position", "position.upserted", "position.removed"}:
            code = detail.get("code")
            if code is not None and str(code).strip():
                return "stock_position", str(code).strip(), str(detail.get("updated_at") or detail.get("revision") or "") or None, detail
        return None

    def _existing_snapshot_event(self, event: EventIn, snapshot: SnapshotResult) -> EventOut | None:
        row = self._conn.execute(
            "SELECT * FROM events WHERE source=? AND source_event_id=?",
            (event.source, f"snapshot:{snapshot.entity_type}:{snapshot.entity_id}:{snapshot.revision}"[:256]),
        ).fetchone()
        return _row_to_event(row) if row is not None else None

    def query_snapshots(self, **kwargs: Any) -> dict[str, Any]:
        return self.snapshot_store.list(**kwargs)

    def query_related_events(
        self, *, allowed_sources: frozenset[str], allowed_privacy_levels: frozenset[str],
        zone: ZoneInfo, correlation_id: str | None = None, cause_event_id: str | None = None,
        entity_type: str | None = None, entity_id: str | None = None,
        date_from: date | None = None, date_to: date | None = None,
        limit: int = 50, offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["(expires_at IS NULL OR expires_at > ?)"]
        params: list[Any] = [_utc_now_iso()]
        if "*" not in allowed_sources:
            if not allowed_sources:
                return {"items": [], "total": 0, "limit": limit, "offset": offset,
                        "has_more": False, "next_offset": None}
            clauses.append(f"source IN ({','.join('?' for _ in allowed_sources)})")
            params.extend(sorted(allowed_sources))
        if not allowed_privacy_levels:
            return {"items": [], "total": 0, "limit": limit, "offset": offset,
                    "has_more": False, "next_offset": None}
        clauses.append(f"privacy_level IN ({','.join('?' for _ in allowed_privacy_levels)})")
        params.extend(sorted(allowed_privacy_levels))
        correlation_filters = []
        if correlation_id is not None:
            correlation_filters.append("correlation_id=?")
            params.append(correlation_id)
        if cause_event_id is not None:
            correlation_filters.append("cause_event_id=?")
            params.append(cause_event_id)
        if correlation_filters:
            clauses.append("(" + " OR ".join(correlation_filters) + ")")
        if entity_type is not None:
            clauses.append("(event_type=? OR json_extract(detail_json,'$.entity_type')=?)")
            params.extend((entity_type, entity_type))
        if entity_id is not None:
            clauses.append("(json_extract(detail_json,'$.id')=? OR json_extract(detail_json,'$.entity_id')=? OR json_extract(detail_json,'$.quest_id')=? OR json_extract(detail_json,'$.uid')=? OR json_extract(detail_json,'$.ticker')=? OR json_extract(detail_json,'$.symbol')=?)")
            params.extend([entity_id] * 6)
        start_ts, end_ts = _date_bounds_to_ts(date_from, date_to, zone)
        if start_ts is not None:
            clauses.append("occurred_ts>=?")
            params.append(start_ts)
        if end_ts is not None:
            clauses.append("occurred_ts<=?")
            params.append(end_ts)
        where = " AND ".join(clauses)
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) FROM events WHERE {where}", params).fetchone()[0]
            rows = self._conn.execute(f"SELECT * FROM events WHERE {where} ORDER BY occurred_ts DESC,id DESC LIMIT ? OFFSET ?",
                                      (*params, limit, offset)).fetchall()
        items = [_row_to_event(row) for row in rows]
        has_more = offset + len(items) < total
        return {"items": items, "total": total, "limit": limit, "offset": offset,
                "has_more": has_more, "next_offset": offset + len(items) if has_more else None}

    def aggregate_event_volume(
        self, *, allowed_sources: frozenset[str], allowed_privacy_levels: frozenset[str],
        zone: ZoneInfo, grain: str = "day", source: str | None = None,
        date_from: date | None = None, date_to: date | None = None,
    ) -> dict[str, Any]:
        """Count events in explicit local-time hour/day buckets, without inferring JSON metrics."""
        if grain not in {"hour", "day"}:
            raise ValueError("grain must be 'hour' or 'day'")
        where, params, empty = self._build_where(
            allowed_sources, source, None, None, date_from, date_to, zone, allowed_privacy_levels,
        )
        if empty:
            return {"timezone": zone.key, "grain": grain, "total": 0, "buckets": []}
        with self._lock:
            rows = self._conn.execute(f"SELECT occurred_ts,source FROM events WHERE {where}", params).fetchall()
        counts: dict[tuple[str, str], int] = {}
        for row in rows:
            moment = datetime.fromtimestamp(row["occurred_ts"], tz=zone)
            bucket = moment.replace(minute=0, second=0, microsecond=0) if grain == "hour" else moment.replace(hour=0, minute=0, second=0, microsecond=0)
            key = (bucket.isoformat(), row["source"])
            counts[key] = counts.get(key, 0) + 1
        buckets = [{"bucket": key[0], "source": key[1], "count": count}
                   for key, count in sorted(counts.items())]
        return {"timezone": zone.key, "grain": grain, "total": len(rows), "buckets": buckets}

    def ingest_event(
        self,
        event: EventIn,
        matched_rules: list[ForwardRule],
    ) -> tuple[EventOut, bool, int]:
        """Insert event and matching delivery tasks atomically.

        Returns (event_out, created, deliveries_created).
        """
        now_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = self._insert_event_in_tx(event, matched_rules, now_iso)
                self._conn.execute("COMMIT")
                return result
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_event_by_id(self, event_id: int) -> EventOut | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE id = ?",
                (event_id,),
            ).fetchone()
        return _row_to_event(row) if row is not None else None

    def get_delivery(self, delivery_id: int) -> DeliveryOut | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
        return _row_to_delivery(row) if row is not None else None

    def get_sync_cursor(self, source: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT source, cursor, last_success_at, status, error_message, updated_at
                FROM sync_cursors
                WHERE source = ?
                """,
                (source,),
            ).fetchone()
        return dict(row) if row is not None else None

    def ingest_batch_with_cursor(
        self,
        source: str,
        events: list[EventIn],
        cursor: str | None,
        matched_rules_fn: Callable[[EventIn], list[ForwardRule]] | None = None,
        *,
        create_deliveries: bool = True,
        status: str = "ok",
        error_message: str | None = None,
    ) -> dict[str, Any]:
        """Atomically save a batch of events and update sync_cursors in one transaction."""
        now_iso = _utc_now_iso()
        last_success_at = now_iso if status in {"ok", "gap"} else None
        created_count = 0
        dedup_count = 0
        deliveries_created = 0

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for event in events:
                    rules = (
                        matched_rules_fn(event)
                        if create_deliveries and matched_rules_fn is not None
                        else []
                    )
                    _, created, dlv_count = self._insert_event_in_tx(event, rules, now_iso)
                    if created:
                        created_count += 1
                    else:
                        dedup_count += 1
                    deliveries_created += dlv_count

                self._conn.execute(
                    """
                    INSERT INTO sync_cursors (
                        source, cursor, last_success_at, status, error_message, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source) DO UPDATE SET
                        cursor = COALESCE(excluded.cursor, sync_cursors.cursor),
                        last_success_at = COALESCE(excluded.last_success_at, sync_cursors.last_success_at),
                        status = excluded.status,
                        error_message = excluded.error_message,
                        updated_at = excluded.updated_at
                    """,
                    (source, cursor, last_success_at, status, error_message, now_iso),
                )
                cursor_row = self._conn.execute(
                    """
                    SELECT source, cursor, last_success_at, status, error_message, updated_at
                    FROM sync_cursors
                    WHERE source = ?
                    """,
                    (source,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        return {
            "source": source,
            "cursor": cursor_row["cursor"] if cursor_row is not None else cursor,
            "created": created_count,
            "deduplicated": dedup_count,
            "deliveries_created": deliveries_created,
            "status": status,
            "error_message": error_message,
        }

    def list_due_deliveries(
        self,
        now_iso: str | None = None,
        limit: int = 50,
    ) -> list[DeliveryOut]:
        cutoff = now_iso or _utc_now_iso()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM deliveries
                WHERE status = 'pending'
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY id ASC
                LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()
        return [_row_to_delivery(r) for r in rows]

    def claim_due_deliveries(self, now_iso: str | None = None, limit: int = 50,
                             lease_seconds: int = 60) -> list[tuple[DeliveryOut, str]]:
        """Atomically claim ready deliveries. Expired claims are recoverable after a crash."""
        now = datetime.fromisoformat(now_iso) if now_iso else datetime.now(timezone.utc)
        cutoff = now.isoformat()
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        claimed: list[tuple[DeliveryOut, str]] = []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute("""
                    SELECT id FROM deliveries
                    WHERE (status='pending' AND (next_retry_at IS NULL OR next_retry_at<=?))
                       OR (status='delivering' AND lease_until<=?)
                    ORDER BY id LIMIT ?
                """, (cutoff, cutoff, limit)).fetchall()
                for item in rows:
                    token = uuid.uuid4().hex
                    self._conn.execute("""UPDATE deliveries SET status='delivering', lease_until=?,
                        lease_token=?, updated_at=? WHERE id=?""", (lease_until, token, cutoff, item["id"]))
                    row = self._conn.execute("SELECT * FROM deliveries WHERE id=?", (item["id"],)).fetchone()
                    claimed.append((_row_to_delivery(row), token))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return claimed

    def finish_claimed_delivery(self, delivery_id: int, lease_token: str, *, attempts: int,
                                status: str, next_retry_at: str | None = None,
                                last_error: str | None = None) -> DeliveryOut | None:
        if status not in {"sent", "pending", "failed"}:
            raise ValueError("invalid delivery completion status")
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                changed = self._conn.execute("""UPDATE deliveries SET status=?, attempts=?,
                    next_retry_at=?, last_error=?, lease_until=NULL, lease_token=NULL, updated_at=?
                    WHERE id=? AND status='delivering' AND lease_token=?""",
                    (status, attempts, next_retry_at, last_error, now, delivery_id, lease_token)).rowcount
                row = self._conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
                self._conn.execute("COMMIT")
                return _row_to_delivery(row) if changed and row is not None else None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_delivery_sent(self, delivery_id: int, attempts: int) -> DeliveryOut | None:
        now_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'sent',
                        attempts = ?,
                        next_retry_at = NULL,
                        last_error = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (attempts, now_iso, delivery_id),
                )
                row = self._conn.execute(
                    "SELECT * FROM deliveries WHERE id = ?",
                    (delivery_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return _row_to_delivery(row) if row is not None else None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def schedule_delivery_retry(
        self,
        delivery_id: int,
        attempts: int,
        next_retry_at: str,
        last_error: str | None,
    ) -> DeliveryOut | None:
        now_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'pending',
                        attempts = ?,
                        next_retry_at = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (attempts, next_retry_at, last_error, now_iso, delivery_id),
                )
                row = self._conn.execute(
                    "SELECT * FROM deliveries WHERE id = ?",
                    (delivery_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return _row_to_delivery(row) if row is not None else None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_delivery_failed(
        self,
        delivery_id: int,
        attempts: int,
        last_error: str | None,
    ) -> DeliveryOut | None:
        now_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'failed',
                        attempts = ?,
                        next_retry_at = NULL,
                        last_error = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (attempts, last_error, now_iso, delivery_id),
                )
                row = self._conn.execute(
                    "SELECT * FROM deliveries WHERE id = ?",
                    (delivery_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return _row_to_delivery(row) if row is not None else None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def retry_delivery_manually(self, delivery_id: int) -> DeliveryOut:
        now_iso = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM deliveries WHERE id = ?",
                    (delivery_id,),
                ).fetchone()
                if row is None:
                    raise DeliveryNotFoundError(f"Delivery {delivery_id} not found")
                if row["status"] != "failed":
                    raise DeliveryConflictError(
                        f"Delivery {delivery_id} has status '{row['status']}', expected 'failed'"
                    )
                self._conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'pending',
                        next_retry_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, delivery_id),
                )
                updated = self._conn.execute(
                    "SELECT * FROM deliveries WHERE id = ?",
                    (delivery_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return _row_to_delivery(updated)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _build_where(
        self,
        allowed_sources: frozenset[str],
        source: str | None,
        event_type: str | None,
        level: str | None,
        date_from: date | None,
        date_to: date | None,
        zone: ZoneInfo,
        allowed_privacy_levels: frozenset[str] | None = None,
    ) -> tuple[str, list[Any], bool]:
        clauses: list[str] = ["(expires_at IS NULL OR expires_at > ?)"]
        params: list[Any] = [_utc_now_iso()]

        if "*" not in allowed_sources:
            if not allowed_sources:
                return "1 = 0", [], True
            placeholders = ",".join("?" for _ in allowed_sources)
            clauses.append(f"source IN ({placeholders})")
            params.extend(sorted(allowed_sources))

        if allowed_privacy_levels is not None:
            if not allowed_privacy_levels:
                return "1 = 0", [], True
            placeholders = ",".join("?" for _ in allowed_privacy_levels)
            clauses.append(f"privacy_level IN ({placeholders})")
            params.extend(sorted(allowed_privacy_levels))

        if source is not None:
            if "*" not in allowed_sources and source not in allowed_sources:
                return "1 = 0", [], True
            clauses.append("source = ?")
            params.append(source)

        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)

        if level is not None:
            clauses.append("level = ?")
            params.append(level)

        start_ts, end_ts = _date_bounds_to_ts(date_from, date_to, zone)
        if start_ts is not None:
            clauses.append("occurred_ts >= ?")
            params.append(start_ts)
        if end_ts is not None:
            clauses.append("occurred_ts <= ?")
            params.append(end_ts)

        where_sql = " AND ".join(clauses) if clauses else "1 = 1"
        return where_sql, params, False

    def query_events(
        self,
        *,
        allowed_sources: frozenset[str],
        zone: ZoneInfo,
        source: str | None = None,
        event_type: str | None = None,
        level: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = 50,
        offset: int = 0,
        allowed_privacy_levels: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        where_sql, params, empty = self._build_where(
            allowed_sources, source, event_type, level, date_from, date_to, zone,
            allowed_privacy_levels,
        )
        if empty:
            return {
                "items": [],
                "total": 0,
                "limit": limit,
                "offset": offset,
                "has_more": False,
                "next_offset": None,
            }

        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM events WHERE {where_sql}",
                params,
            ).fetchone()["cnt"]
            rows = self._conn.execute(
                f"""
                SELECT * FROM events
                WHERE {where_sql}
                ORDER BY occurred_ts DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

        items = [_row_to_event(r) for r in rows]
        has_more = offset + len(items) < total
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": offset + len(items) if has_more else None,
        }

    def search_events(
        self,
        query: str,
        *,
        allowed_sources: frozenset[str],
        zone: ZoneInfo,
        source: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = 50,
        offset: int = 0,
        allowed_privacy_levels: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """Search event summaries with FTS5 trigram matching and normal read filters."""
        needle = query.strip()
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("limit must be 1..200 and offset must be non-negative")
        if len(needle) < 3:
            return {"items": [], "total": 0, "limit": limit, "offset": offset,
                    "has_more": False, "next_offset": None, "minimum_query_length": 3}
        where_sql, params, empty = self._build_where(
            allowed_sources, source, None, None, date_from, date_to, zone,
            allowed_privacy_levels,
        )
        if empty:
            return {"items": [], "total": 0, "limit": limit, "offset": offset,
                    "has_more": False, "next_offset": None}
        match_query = '"' + needle.replace('"', '""') + '"'
        matching_ids = "id IN (SELECT rowid FROM events_fts WHERE summary MATCH ?)"
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) FROM events WHERE {where_sql} AND {matching_ids}",
                [*params, match_query],
            ).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT * FROM events WHERE {where_sql} AND {matching_ids} "
                "ORDER BY occurred_ts DESC,id DESC LIMIT ? OFFSET ?",
                [*params, match_query, limit, offset],
            ).fetchall()
        items = [_row_to_event(row) for row in rows]
        has_more = offset + len(items) < total
        return {"items": items, "total": total, "limit": limit, "offset": offset,
                "has_more": has_more, "next_offset": offset + len(items) if has_more else None}

    def summarize_events(
        self,
        *,
        allowed_sources: frozenset[str],
        zone: ZoneInfo,
        source: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        allowed_privacy_levels: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        where_sql, params, empty = self._build_where(
            allowed_sources, source, None, None, date_from, date_to, zone,
            allowed_privacy_levels,
        )
        if empty:
            return {
                "timezone": zone.key,
                "total": 0,
                "by_source": {},
                "by_event_type": {},
                "by_level": {},
                "by_date": {},
                "sync_cursors": [],
            }

        with self._lock:
            rows = self._conn.execute(
                f"SELECT source, event_type, level, occurred_ts FROM events WHERE {where_sql}",
                params,
            ).fetchall()
            cursor_rows = self._conn.execute(
                "SELECT source, cursor, last_success_at, status, error_message FROM sync_cursors ORDER BY source"
            ).fetchall()

        by_source: dict[str, int] = {}
        by_event_type: dict[str, int] = {}
        by_level: dict[str, int] = {}
        by_date: dict[str, int] = {}

        for r in rows:
            src = r["source"]
            et = r["event_type"]
            lvl = r["level"]
            day = datetime.fromtimestamp(r["occurred_ts"], tz=zone).strftime("%Y-%m-%d")
            by_source[src] = by_source.get(src, 0) + 1
            by_event_type[et] = by_event_type.get(et, 0) + 1
            by_level[lvl] = by_level.get(lvl, 0) + 1
            by_date[day] = by_date.get(day, 0) + 1

        cursors = [
            dict(c)
            for c in cursor_rows
            if "*" in allowed_sources or c["source"] in allowed_sources
        ]
        return {
            "timezone": zone.key,
            "total": len(rows),
            "by_source": by_source,
            "by_event_type": by_event_type,
            "by_level": by_level,
            "by_date": dict(sorted(by_date.items())),
            "sync_cursors": cursors,
        }

    def list_deliveries(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        where_sql = "status = ?" if status is not None else "1 = 1"
        params = [status] if status is not None else []
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM deliveries WHERE {where_sql}",
                params,
            ).fetchone()["cnt"]
            rows = self._conn.execute(
                f"""
                SELECT * FROM deliveries
                WHERE {where_sql}
                ORDER BY id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        items = [_row_to_delivery(r) for r in rows]
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
        }


    def upsert_schedule(self, schedule: dict[str, Any], next_run_at: str) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("""
                INSERT INTO scheduled_jobs(name,kind,action,interval_seconds,run_at,payload_json,
                    enabled,next_run_at,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(name) DO UPDATE SET kind=excluded.kind,action=excluded.action,
                    interval_seconds=excluded.interval_seconds,run_at=excluded.run_at,
                    payload_json=excluded.payload_json,enabled=excluded.enabled,
                    next_run_at=excluded.next_run_at,last_error=NULL
            """, (schedule["name"],schedule["kind"],schedule["action"],schedule.get("interval_seconds"),
                  schedule.get("run_at"),json.dumps(schedule.get("payload",{})),int(schedule.get("enabled",True)),
                  next_run_at,now))
        return self.get_schedule(schedule["name"])

    def get_schedule(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM scheduled_jobs WHERE name=?", (name,)).fetchone()
        if row is None: return None
        result=dict(row); result["payload"]=json.loads(result.pop("payload_json")); result["enabled"]=bool(result["enabled"])
        return result

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            rows=self._conn.execute("SELECT * FROM scheduled_jobs ORDER BY name").fetchall()
        result=[]
        for row in rows:
            item=dict(row); item["payload"]=json.loads(item.pop("payload_json")); item["enabled"]=bool(item["enabled"])
            result.append(item)
        return result

    def due_schedules(self, now_iso: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows=self._conn.execute("SELECT * FROM scheduled_jobs WHERE enabled=1 AND next_run_at<=? ORDER BY next_run_at LIMIT ?",(now_iso,limit)).fetchall()
        result=[]
        for row in rows:
            item=dict(row); item["payload"]=json.loads(item.pop("payload_json")); item["enabled"]=bool(item["enabled"])
            result.append(item)
        return result

    def complete_schedule(self, name: str, next_run_at: str | None, error: str | None = None) -> None:
        now=_utc_now_iso()
        with self._lock:
            self._conn.execute("""
                UPDATE scheduled_jobs SET last_run_at=?,last_error=?,enabled=CASE WHEN ? IS NULL THEN 0 ELSE enabled END,
                    next_run_at=COALESCE(?,next_run_at) WHERE name=?
            """,(now,error,next_run_at,next_run_at,name))

    def delete_schedule(self, name: str) -> bool:
        with self._lock:
            return self._conn.execute("DELETE FROM scheduled_jobs WHERE name=?",(name,)).rowcount == 1

    def reserve_ai_request_budget(
        self, app_name: str, alias: str, task_id: str | None,
        app_limit: int | None, task_limit: int | None, now: datetime | None = None,
    ) -> bool:
        """Atomically reserve a per-UTC-day app and optional task request budget."""
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        window_start = current.astimezone(timezone.utc).date().isoformat()
        now_iso = current.astimezone(timezone.utc).isoformat()
        task_key = str(task_id or "")[:256]
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT task_id,request_count FROM ai_request_budgets WHERE alias=? AND app_name=? AND task_id IN (?, '') AND window_start=?",
                    (alias, app_name, task_key, window_start),
                ).fetchall()
                counts = {row["task_id"]: row["request_count"] for row in rows}
                if app_limit is not None and counts.get("", 0) >= app_limit:
                    self._conn.execute("ROLLBACK")
                    return False
                if task_key and task_limit is not None and counts.get(task_key, 0) >= task_limit:
                    self._conn.execute("ROLLBACK")
                    return False
                for key in ("", task_key) if task_key else ("",):
                    self._conn.execute(
                        """INSERT INTO ai_request_budgets(alias,app_name,task_id,window_start,request_count,updated_at)
                           VALUES(?,?,?,?,1,?) ON CONFLICT(alias,app_name,task_id,window_start)
                           DO UPDATE SET request_count=request_count+1,updated_at=excluded.updated_at""",
                        (alias, app_name, key, window_start, now_iso),
                    )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def accept_once(self, replay_key: str, expires_at: float, now: float) -> bool:
        """Atomically claim a webhook replay key until its verification window ends."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM inbound_webhook_replays WHERE expires_at<=?", (now,))
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO inbound_webhook_replays(replay_key,expires_at,created_at) VALUES(?,?,?)",
                    (replay_key, expires_at, _utc_now_iso()),
                )
                accepted = cursor.rowcount == 1
                self._conn.execute("COMMIT")
                return accepted
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def rule_recently_fired(self, name: str, fingerprint: str, cooldown_seconds: int, now: datetime | None=None) -> bool:
        now=now or datetime.now(timezone.utc)
        threshold=(now-timedelta(seconds=cooldown_seconds)).isoformat()
        with self._lock:
            row=self._conn.execute("SELECT last_fired_at FROM rule_state WHERE rule_name=? AND fingerprint=?",(name,fingerprint)).fetchone()
            if row and row["last_fired_at"] >= threshold: return True
            self._conn.execute("INSERT INTO rule_state VALUES(?,?,?) ON CONFLICT(rule_name,fingerprint) DO UPDATE SET last_fired_at=excluded.last_fired_at",(name,fingerprint,now.isoformat()))
            return False

    def rule_is_cooling(self, name: str, fingerprint: str, cooldown_seconds: int,
                        now: datetime | None = None) -> bool:
        """Read cooldown state without consuming it before event persistence."""
        now = now or datetime.now(timezone.utc)
        threshold = (now - timedelta(seconds=cooldown_seconds)).isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT last_fired_at FROM rule_state WHERE rule_name=? AND fingerprint=?",
                (name, fingerprint),
            ).fetchone()
        return bool(row and row["last_fired_at"] >= threshold)

    def mark_rule_fired(self, name: str, fingerprint: str, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        with self._lock:
            self._conn.execute(
                """INSERT INTO rule_state(rule_name,fingerprint,last_fired_at) VALUES(?,?,?)
                   ON CONFLICT(rule_name,fingerprint) DO UPDATE SET last_fired_at=excluded.last_fired_at""",
                (name, fingerprint, now.isoformat()),
            )

    def prune_expired_events(self, now_iso: str | None=None, limit: int=1000) -> int:
        now_iso=now_iso or _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur=self._conn.execute("DELETE FROM events WHERE id IN (SELECT id FROM events WHERE expires_at IS NOT NULL AND expires_at<=? ORDER BY id LIMIT ?)",(now_iso,limit))
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def health_stats(self) -> dict[str, Any]:
        with self._lock:
            events_total = self._conn.execute("SELECT COUNT(*) AS cnt FROM events").fetchone()["cnt"]
            delivery_rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM deliveries GROUP BY status"
            ).fetchall()
            cursor_rows = self._conn.execute(
                "SELECT source, last_success_at, status, error_message FROM sync_cursors ORDER BY source"
            ).fetchall()

        deliveries_by_status = {r["status"]: r["cnt"] for r in delivery_rows}
        return {
            "status": "ok",
            "events_total": events_total,
            "deliveries": deliveries_by_status,
            "pending_deliveries": deliveries_by_status.get("pending", 0),
            "failed_deliveries": deliveries_by_status.get("failed", 0),
            "sources": [dict(r) for r in cursor_rows],
        }

    @staticmethod
    def _row_to_operation(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "operation_id": row["operation_id"],
            "action_type": row["action_type"],
            "actor": row["actor"],
            "payload_hash": row["payload_hash"],
            "status": row["status"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "external_id": row["external_id"],
            "error_message": row["error_message"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _get_idempotent_op_row(self, operation_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM idempotent_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()

    def _save_idempotent_op_if_absent(
        self,
        *,
        operation_id: str,
        action_type: str,
        actor: str,
        payload_hash: str,
        status: str,
        result_json: str | None,
        external_id: str | None,
        error_message: str | None,
        now_iso: str,
    ) -> sqlite3.Row | None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM idempotent_operations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return existing
                self._conn.execute(
                    """
                    INSERT INTO idempotent_operations (
                        operation_id, action_type, actor, payload_hash,
                        status, result_json, external_id, error_message,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        operation_id,
                        action_type,
                        actor,
                        payload_hash,
                        status,
                        result_json,
                        external_id,
                        error_message,
                        now_iso,
                        now_iso,
                    ),
                )
                self._conn.execute("COMMIT")
                return None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _cached_op_result(row: sqlite3.Row) -> dict[str, Any]:
        if row["result_json"]:
            cached = json.loads(row["result_json"])
            if isinstance(cached, dict):
                return {**cached, "deduplicated": True}
        return {
            "status": row["status"],
            "operation_id": row["operation_id"],
            "external_id": row["external_id"],
            "error": row["error_message"],
            "deduplicated": True,
        }

    async def execute_idempotent_op(
        self,
        *,
        operation_id: str,
        op_type: str,
        payload_hash: str,
        runner: Callable[[], Awaitable[dict[str, Any]]],
        actor: str = "mcp",
    ) -> dict[str, Any]:
        existing = self._get_idempotent_op_row(operation_id)
        if existing is not None:
            if existing["action_type"] != op_type or existing["payload_hash"] != payload_hash:
                from zzhuan.mcp import IdempotencyConflictError

                raise IdempotencyConflictError(
                    f"operation_id '{operation_id}' was already used with different arguments"
                )
            return self._cached_op_result(existing)

        try:
            result = await runner()
        except Exception as exc:
            now_iso = _utc_now_iso()
            failed_payload = {
                "status": "failed",
                "operation_id": operation_id,
                "error": str(exc),
            }
            self._save_idempotent_op_if_absent(
                operation_id=operation_id,
                action_type=op_type,
                actor=actor,
                payload_hash=payload_hash,
                status="failed",
                result_json=json.dumps(failed_payload, ensure_ascii=False, separators=(",", ":")),
                external_id=None,
                error_message=str(exc),
                now_iso=now_iso,
            )
            raise

        raw_status = str(result.get("status") or "succeeded")
        if raw_status == "pending_verification":
            db_status = "pending_verification"
        elif raw_status == "failed":
            db_status = "failed"
        else:
            db_status = "succeeded"

        external_id_val = (
            result.get("quest_id")
            or result.get("memory_id")
            or result.get("external_id")
        )
        external_id = str(external_id_val) if external_id_val is not None else None
        error_message = str(result["error"]) if result.get("error") is not None else None
        result_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        now_iso = _utc_now_iso()

        raced = self._save_idempotent_op_if_absent(
            operation_id=operation_id,
            action_type=op_type,
            actor=actor,
            payload_hash=payload_hash,
            status=db_status,
            result_json=result_json,
            external_id=external_id,
            error_message=error_message,
            now_iso=now_iso,
        )
        if raced is not None:
            if raced["action_type"] != op_type or raced["payload_hash"] != payload_hash:
                from zzhuan.mcp import IdempotencyConflictError

                raise IdempotencyConflictError(
                    f"operation_id '{operation_id}' was already used with different arguments"
                )
            return self._cached_op_result(raced)

        return {**result, "deduplicated": False}

    def get_idempotent_operation(self, operation_id: str) -> dict[str, Any] | None:
        row = self._get_idempotent_op_row(operation_id)
        if row is None:
            return None
        return self._row_to_operation(row)

    def resolve_pending_operation(self, operation_id: str, *, decision: str, actor: str,
                                  evidence: str) -> dict[str, Any] | None:
        """Close an ambiguous external write and audit any safe retry handoff."""
        if decision not in {"confirmed_succeeded", "confirmed_not_executed"}:
            raise ValueError("unsupported verification decision")
        now = _utc_now_iso()
        retry_operation_id = uuid.uuid4().hex if decision == "confirmed_not_executed" else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM idempotent_operations WHERE operation_id=?", (operation_id,)
                ).fetchone()
                if row is None or row["status"] != "pending_verification":
                    self._conn.execute("ROLLBACK")
                    return None
                result = json.loads(row["result_json"] or "{}")
                result["status"] = "succeeded" if decision == "confirmed_succeeded" else "confirmed_not_executed"
                result["verification"] = {"decision": decision, "evidence": evidence}
                if retry_operation_id:
                    result["retry_operation_id"] = retry_operation_id
                new_status = "succeeded" if decision == "confirmed_succeeded" else "failed"
                self._conn.execute("""UPDATE idempotent_operations SET status=?,result_json=?,error_message=?,updated_at=?
                    WHERE operation_id=? AND status='pending_verification'""",
                    (new_status, json.dumps(result, ensure_ascii=False), evidence, now, operation_id))
                self._conn.execute("""INSERT INTO operation_resolutions
                    (operation_id,actor,decision,evidence,retry_operation_id,created_at) VALUES(?,?,?,?,?,?)""",
                    (operation_id, actor, decision, evidence, retry_operation_id, now))
                self._conn.execute("COMMIT")
                return {"operation_id": operation_id, "status": new_status,
                        "retry_operation_id": retry_operation_id, "verification": result["verification"]}
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_idempotent_operations(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        where_sql = "status = ?" if status is not None else "1 = 1"
        params = [status] if status is not None else []
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM idempotent_operations WHERE {where_sql}",
                params,
            ).fetchone()["cnt"]
            rows = self._conn.execute(
                f"""
                SELECT * FROM idempotent_operations
                WHERE {where_sql}
                ORDER BY updated_at DESC, operation_id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        items = [self._row_to_operation(r) for r in rows]
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
        }

    @staticmethod
    def _row_to_ai_usage(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "app_name": row["app_name"],
            "alias": row["alias"],
            "actual_model": row["actual_model"],
            "stream": bool(row["stream"]),
            "status": row["status"],
            "latency_ms": float(row["latency_ms"]),
            "prompt_tokens": row["prompt_tokens"],
            "completion_tokens": row["completion_tokens"],
            "total_tokens": row["total_tokens"],
            "error_message": row["error_message"],
            "created_at": row["created_at"],
        }

    def record_external_mcp_audit(self, *, actor: str, server_name: str, tool_name: str,
                                  operation_id: str | None, status: str,
                                  request_hash: str, error_message: str | None = None) -> None:
        with self._lock:
            self._conn.execute("""INSERT INTO external_mcp_audit(
                actor,server_name,tool_name,operation_id,status,request_hash,error_message,created_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (actor,server_name,tool_name,operation_id,status,request_hash,error_message,_utc_now_iso()))

    def list_external_mcp_audit(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("limit must be 1..200 and offset must be non-negative")
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM external_mcp_audit").fetchone()[0]
            rows = self._conn.execute("""SELECT id,actor,server_name,tool_name,operation_id,status,
                request_hash,error_message,created_at FROM external_mcp_audit
                ORDER BY id DESC LIMIT ? OFFSET ?""", (limit, offset)).fetchall()
        return {"items": [dict(row) for row in rows], "total": total, "limit": limit, "offset": offset}

    def record_ai_usage(self, record: Any) -> dict[str, Any]:
        """Persist a single AI gateway usage/error log entry."""
        if hasattr(record, "model_dump"):
            data: Mapping[str, Any] = record.model_dump()
        elif isinstance(record, Mapping):
            data = record
        else:
            data = {
                "app_name": getattr(record, "app_name"),
                "alias": getattr(record, "alias"),
                "actual_model": getattr(record, "actual_model"),
                "stream": getattr(record, "stream", False),
                "status": getattr(record, "status"),
                "latency_ms": getattr(record, "latency_ms"),
                "prompt_tokens": getattr(record, "prompt_tokens", None),
                "completion_tokens": getattr(record, "completion_tokens", None),
                "total_tokens": getattr(record, "total_tokens", None),
                "error_message": getattr(record, "error_message", None),
                "created_at": getattr(record, "created_at", None),
            }

        now_iso = str(data.get("created_at") or _utc_now_iso())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO ai_usage_logs (
                        app_name, alias, actual_model, stream, status, latency_ms,
                        prompt_tokens, completion_tokens, total_tokens, error_message, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(data["app_name"]),
                        str(data["alias"]),
                        str(data["actual_model"]),
                        1 if bool(data.get("stream", False)) else 0,
                        str(data["status"]),
                        float(data["latency_ms"]),
                        data.get("prompt_tokens"),
                        data.get("completion_tokens"),
                        data.get("total_tokens"),
                        data.get("error_message"),
                        now_iso,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM ai_usage_logs WHERE id = ?",
                    (cur.lastrowid,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_ai_usage(row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_ai_usage(
        self,
        app_name: str | None = None,
        alias: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return paginated AI usage logs and aggregated totals."""
        clauses: list[str] = []
        params: list[Any] = []
        if app_name is not None:
            clauses.append("app_name = ?")
            params.append(app_name)
        if alias is not None:
            clauses.append("alias = ?")
            params.append(alias)
        where_sql = " AND ".join(clauses) if clauses else "1 = 1"

        with self._lock:
            agg_row = self._conn.execute(
                f"""
                SELECT
                    COUNT(*) AS requests,
                    COALESCE(SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END), 0) AS ok_count,
                    COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) AS error_count,
                    COALESCE(SUM(CASE WHEN status = 'rate_limited' THEN 1 ELSE 0 END), 0) AS rate_limited_count,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms
                FROM ai_usage_logs
                WHERE {where_sql}
                """,
                params,
            ).fetchone()

            by_alias_rows = self._conn.execute(
                f"""
                SELECT
                    alias,
                    COUNT(*) AS requests,
                    COALESCE(SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END), 0) AS ok_count,
                    COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) AS error_count,
                    COALESCE(SUM(CASE WHEN status = 'rate_limited' THEN 1 ELSE 0 END), 0) AS rate_limited_count,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM ai_usage_logs
                WHERE {where_sql}
                GROUP BY alias
                ORDER BY alias ASC
                """,
                params,
            ).fetchall()

            by_app_rows = self._conn.execute(
                f"""
                SELECT
                    app_name,
                    COUNT(*) AS requests,
                    COALESCE(SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END), 0) AS ok_count,
                    COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) AS error_count,
                    COALESCE(SUM(CASE WHEN status = 'rate_limited' THEN 1 ELSE 0 END), 0) AS rate_limited_count,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM ai_usage_logs
                WHERE {where_sql}
                GROUP BY app_name
                ORDER BY app_name ASC
                """,
                params,
            ).fetchall()

            rows = self._conn.execute(
                f"""
                SELECT * FROM ai_usage_logs
                WHERE {where_sql}
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

        total = int(agg_row["requests"])
        items = [self._row_to_ai_usage(r) for r in rows]
        aggregates = {
            "requests": total,
            "ok_count": int(agg_row["ok_count"]),
            "error_count": int(agg_row["error_count"]),
            "rate_limited_count": int(agg_row["rate_limited_count"]),
            "prompt_tokens": int(agg_row["prompt_tokens"]),
            "completion_tokens": int(agg_row["completion_tokens"]),
            "total_tokens": int(agg_row["total_tokens"]),
            "avg_latency_ms": round(float(agg_row["avg_latency_ms"]), 2),
            "by_alias": {
                r["alias"]: {
                    "requests": int(r["requests"]),
                    "ok_count": int(r["ok_count"]),
                    "error_count": int(r["error_count"]),
                    "rate_limited_count": int(r["rate_limited_count"]),
                    "prompt_tokens": int(r["prompt_tokens"]),
                    "completion_tokens": int(r["completion_tokens"]),
                    "total_tokens": int(r["total_tokens"]),
                }
                for r in by_alias_rows
            },
            "by_app": {
                r["app_name"]: {
                    "requests": int(r["requests"]),
                    "ok_count": int(r["ok_count"]),
                    "error_count": int(r["error_count"]),
                    "rate_limited_count": int(r["rate_limited_count"]),
                    "prompt_tokens": int(r["prompt_tokens"]),
                    "completion_tokens": int(r["completion_tokens"]),
                    "total_tokens": int(r["total_tokens"]),
                }
                for r in by_app_rows
            },
        }
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
            "aggregates": aggregates,
        }
