from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from zzhuan.governance import govern_event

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
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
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
                    privacy_level TEXT NOT NULL DEFAULT 'personal',
                    retention_class TEXT NOT NULL DEFAULT 'standard',
                    expires_at TEXT,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    correlation_id TEXT,
                    cause_event_id TEXT,
                    hop_count INTEGER NOT NULL DEFAULT 0,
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
            if upgraded_events:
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
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS scheduled_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL, action TEXT NOT NULL, interval_seconds INTEGER,
                    run_at TEXT, payload_json TEXT NOT NULL DEFAULT '{}',
                    enabled INTEGER NOT NULL DEFAULT 1, next_run_at TEXT NOT NULL,
                    last_run_at TEXT, last_error TEXT, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_due ON scheduled_jobs(enabled, next_run_at);
                CREATE TABLE IF NOT EXISTS rule_state (
                    rule_name TEXT NOT NULL, fingerprint TEXT NOT NULL, last_fired_at TEXT NOT NULL,
                    PRIMARY KEY(rule_name, fingerprint)
                );
            """)

    def _insert_event_in_tx(
        self,
        event: EventIn,
        matched_rules: list[ForwardRule],
        now_iso: str,
    ) -> tuple[EventOut, bool, int]:
        event = govern_event(event, now=datetime.fromisoformat(now_iso))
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
        last_success_at = now_iso if status == "ok" else None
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

    def rule_recently_fired(self, name: str, fingerprint: str, cooldown_seconds: int, now: datetime | None=None) -> bool:
        now=now or datetime.now(timezone.utc)
        threshold=(now-timedelta(seconds=cooldown_seconds)).isoformat()
        with self._lock:
            row=self._conn.execute("SELECT last_fired_at FROM rule_state WHERE rule_name=? AND fingerprint=?",(name,fingerprint)).fetchone()
            if row and row["last_fired_at"] >= threshold: return True
            self._conn.execute("INSERT INTO rule_state VALUES(?,?,?) ON CONFLICT(rule_name,fingerprint) DO UPDATE SET last_fired_at=excluded.last_fired_at",(name,fingerprint,now.isoformat()))
            return False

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
