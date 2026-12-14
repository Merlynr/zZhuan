from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from zzhuan.config import ForwardRule


class EventConflictError(Exception):
    """Raised when the same (source, source_event_id) is submitted with different content."""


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
                """
            )

    def ingest_event(
        self,
        event: EventIn,
        matched_rules: list[ForwardRule],
    ) -> tuple[EventOut, bool, int]:
        """Insert event and matching delivery tasks atomically.

        Returns (event_out, created, deliveries_created).
        """
        occurred_iso, occurred_ts = _normalize_occurred_at(event.occurred_at)
        payload_hash = _compute_payload_hash(event, occurred_iso)
        detail_json = json.dumps(event.detail, ensure_ascii=False, separators=(",", ":"))
        now_iso = _utc_now_iso()

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM events WHERE source = ? AND source_event_id = ?",
                    (event.source, event.source_event_id),
                ).fetchone()

                if existing is not None:
                    if existing["payload_hash"] != payload_hash:
                        raise EventConflictError(
                            f"Event conflict for ({event.source}, {event.source_event_id})"
                        )
                    self._conn.execute("COMMIT")
                    return _row_to_event(existing), False, 0

                cur = self._conn.execute(
                    """
                    INSERT INTO events (
                        source, source_event_id, event_type, occurred_at, occurred_ts,
                        summary, level, visibility, detail_json, schema_version,
                        payload_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                self._conn.execute("COMMIT")
                return _row_to_event(row), True, deliveries_created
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
    ) -> tuple[str, list[Any], bool]:
        clauses: list[str] = []
        params: list[Any] = []

        if "*" not in allowed_sources:
            if not allowed_sources:
                return "1 = 0", [], True
            placeholders = ",".join("?" for _ in allowed_sources)
            clauses.append(f"source IN ({placeholders})")
            params.extend(sorted(allowed_sources))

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
    ) -> dict[str, Any]:
        where_sql, params, empty = self._build_where(
            allowed_sources, source, event_type, level, date_from, date_to, zone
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
    ) -> dict[str, Any]:
        where_sql, params, empty = self._build_where(
            allowed_sources, source, None, None, date_from, date_to, zone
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
