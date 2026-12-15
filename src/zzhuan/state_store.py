"""SQLite storage for mutable entity snapshots and version-aware change detection.

Use this alongside the immutable event log. Snapshot writes are atomic and a local
revision advances only when the canonical entity payload changes.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class SnapshotResult:
    status: str  # created, changed, unchanged, or stale
    source: str
    entity_type: str
    entity_id: str
    revision: int
    previous_revision: int | None
    source_version: str | None
    fingerprint: str
    payload: dict[str, Any]
    privacy_level: str = "personal"

    @property
    def changed(self) -> bool:
        return self.status in {"created", "changed"}


class EntitySnapshotStore:
    """Store the latest state for ``(source, entity_type, entity_id)``.

    Pass the owning database's lock when sharing its SQLite connection with other
    code. Each upsert uses a savepoint so it composes with an outer transaction.
    """

    def __init__(self, connection: sqlite3.Connection, lock: Any | None = None) -> None:
        self._connection = connection
        self._lock = lock or threading.RLock()
        with self._lock:
            self._connection.execute("""
                CREATE TABLE IF NOT EXISTS entity_snapshots (
                    source TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    source_version TEXT,
                    revision INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    privacy_level TEXT NOT NULL DEFAULT 'personal',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(source, entity_type, entity_id)
                )
            """)
            columns = {row[1] for row in self._connection.execute("PRAGMA table_info(entity_snapshots)")}
            if "privacy_level" not in columns:
                self._connection.execute("ALTER TABLE entity_snapshots ADD COLUMN privacy_level TEXT NOT NULL DEFAULT 'personal'")
            self._connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_entity_snapshots_type_updated
                ON entity_snapshots(entity_type, updated_at DESC)
            """)

    @staticmethod
    def _version_key(value: str) -> tuple[int, Any]:
        """Order integer versions and ISO timestamps; otherwise compare as strings."""
        try:
            return (2, int(value))
        except ValueError:
            pass
        try:
            return (1, datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except (ValueError, OverflowError):
            return (0, value)

    @staticmethod
    def _canonical_payload(payload: dict[str, Any]) -> tuple[str, str]:
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def upsert(
        self,
        source: str,
        entity_type: str,
        entity_id: str,
        payload: dict[str, Any],
        *,
        source_version: str | int | None = None,
        updated_at: str | None = None,
        privacy_level: str = "personal",
    ) -> SnapshotResult:
        if not all((source, entity_type, entity_id)):
            raise ValueError("source, entity_type, and entity_id must be non-empty")
        version = str(source_version) if source_version is not None else None
        encoded, fingerprint = self._canonical_payload(payload)
        now = updated_at or datetime.now().astimezone().isoformat()
        key = (source, entity_type, entity_id)
        with self._lock:
            connection = self._connection
            connection.execute("SAVEPOINT entity_snapshot_upsert")
            try:
                row = connection.execute(
                    "SELECT * FROM entity_snapshots WHERE source=? AND entity_type=? AND entity_id=?", key
                ).fetchone()
                if row is None:
                    connection.execute("""INSERT INTO entity_snapshots
                        (source,entity_type,entity_id,source_version,revision,fingerprint,payload_json,privacy_level,updated_at)
                        VALUES(?,?,?,?,1,?,?,?,?)""", (*key, version, fingerprint, encoded, privacy_level, now))
                    result = SnapshotResult("created", *key, 1, None, version, fingerprint, payload, privacy_level)
                else:
                    old_version = row["source_version"] if isinstance(row, sqlite3.Row) else row[3]
                    old_revision = row["revision"] if isinstance(row, sqlite3.Row) else row[4]
                    old_fingerprint = row["fingerprint"] if isinstance(row, sqlite3.Row) else row[5]
                    old_privacy = row["privacy_level"] if isinstance(row, sqlite3.Row) else row[7]
                    privacy_level = max((old_privacy, privacy_level), key=lambda level: ("public", "internal", "personal", "sensitive", "secret").index(level))
                    if version is not None and old_version is not None and self._version_key(version) < self._version_key(old_version):
                        result = SnapshotResult("stale", *key, old_revision, old_revision, old_version, old_fingerprint,
                                                json.loads(row["payload_json"] if isinstance(row, sqlite3.Row) else row[6]), old_privacy)
                    elif fingerprint == old_fingerprint:
                        if privacy_level != old_privacy:
                            connection.execute("UPDATE entity_snapshots SET privacy_level=? WHERE source=? AND entity_type=? AND entity_id=?", (privacy_level, *key))
                        result = SnapshotResult("unchanged", *key, old_revision, old_revision, old_version, old_fingerprint,
                                                json.loads(row["payload_json"] if isinstance(row, sqlite3.Row) else row[6]), privacy_level)
                    else:
                        revision = old_revision + 1
                        connection.execute("""UPDATE entity_snapshots SET source_version=?,revision=?,fingerprint=?,
                            payload_json=?,privacy_level=?,updated_at=? WHERE source=? AND entity_type=? AND entity_id=?""",
                            (version or old_version, revision, fingerprint, encoded, privacy_level, now, *key))
                        result = SnapshotResult("changed", *key, revision, old_revision, version or old_version,
                                                fingerprint, payload, privacy_level)
                connection.execute("RELEASE SAVEPOINT entity_snapshot_upsert")
                return result
            except Exception:
                connection.execute("ROLLBACK TO SAVEPOINT entity_snapshot_upsert")
                connection.execute("RELEASE SAVEPOINT entity_snapshot_upsert")
                raise

    def get(self, source: str, entity_type: str, entity_id: str) -> SnapshotResult | None:
        with self._lock:
            row = self._connection.execute("""SELECT * FROM entity_snapshots
                WHERE source=? AND entity_type=? AND entity_id=?""", (source, entity_type, entity_id)).fetchone()
        if row is None:
            return None
        if isinstance(row, sqlite3.Row):
            values = {name: row[name] for name in ("source", "entity_type", "entity_id", "revision", "source_version", "fingerprint", "payload_json", "privacy_level")}
        else:
            values = dict(zip(("source", "entity_type", "entity_id", "source_version", "revision", "fingerprint", "payload_json", "privacy_level", "updated_at"), row))
        return SnapshotResult("unchanged", values["source"], values["entity_type"], values["entity_id"],
                              values["revision"], values["revision"], values["source_version"], values["fingerprint"],
                              json.loads(values["payload_json"]), values["privacy_level"])

    def list(self, *, allowed_sources: frozenset[str], allowed_privacy_levels: frozenset[str],
             allowed_event_fields: frozenset[str] = frozenset({"*"}),
             source: str | None = None, entity_type: str | None = None, limit: int = 50,
             offset: int = 0) -> dict[str, Any]:
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("limit must be 1..200 and offset must be non-negative")
        clauses: list[str] = []
        values: list[Any] = []
        if "*" not in allowed_sources:
            if not allowed_sources:
                return {"items": [], "total": 0, "limit": limit, "offset": offset}
            clauses.append(f"source IN ({','.join('?' for _ in allowed_sources)})")
            values.extend(sorted(allowed_sources))
        if not allowed_privacy_levels:
            return {"items": [], "total": 0, "limit": limit, "offset": offset}
        clauses.append(f"privacy_level IN ({','.join('?' for _ in allowed_privacy_levels)})")
        values.extend(sorted(allowed_privacy_levels))
        if source is not None:
            if "*" not in allowed_sources and source not in allowed_sources:
                return {"items": [], "total": 0, "limit": limit, "offset": offset}
            clauses.append("source=?")
            values.append(source)
        if entity_type is not None:
            clauses.append("entity_type=?")
            values.append(entity_type)
        where = " AND ".join(clauses)
        with self._lock:
            total = self._connection.execute(f"SELECT COUNT(*) FROM entity_snapshots WHERE {where}", values).fetchone()[0]
            rows = self._connection.execute(f"SELECT * FROM entity_snapshots WHERE {where} ORDER BY updated_at DESC LIMIT ? OFFSET ?", (*values, limit, offset)).fetchall()
        items = [self._snapshot_from_row(row) for row in rows]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @staticmethod
    def _snapshot_from_row(row: sqlite3.Row | tuple[Any, ...]) -> SnapshotResult:
        names = ("source", "entity_type", "entity_id", "source_version", "revision", "fingerprint", "payload_json", "privacy_level", "updated_at")
        values = {name: row[name] for name in names} if isinstance(row, sqlite3.Row) else dict(zip(names, row))
        return SnapshotResult("unchanged", values["source"], values["entity_type"], values["entity_id"],
                              values["revision"], values["revision"], values["source_version"], values["fingerprint"],
                              json.loads(values["payload_json"]), values["privacy_level"])
