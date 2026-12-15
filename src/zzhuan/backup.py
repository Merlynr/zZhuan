from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class BackupError(RuntimeError):
    """Raised when SQLite backup, restore, or integrity verification fails."""


def _readonly_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _normalize_utc_datetime(value: datetime | str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return _normalize_utc_datetime(raw)
    except ValueError:
        return None


def _remove_sqlite_sidecars(db_path: Path) -> list[str]:
    removed: list[str] = []
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
            removed.append(str(sidecar))
    return removed


def _resolve_backup_target(source_path: Path, backup_path: str | Path) -> Path:
    raw = str(backup_path)
    target = Path(backup_path)
    if target.is_dir() or raw.endswith(("/", os.sep)):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        suffix = source_path.suffix or ".db"
        return target / f"{source_path.stem}-{stamp}{suffix}"
    return target


def _sqlite_online_copy(source: Path, destination: Path) -> None:
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(_readonly_uri(source), uri=True, timeout=30.0)
        src_conn.execute("PRAGMA busy_timeout = 5000")
        dst_conn = sqlite3.connect(str(destination), timeout=30.0)
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()


def _delete_by_keys(
    conn: sqlite3.Connection,
    table: str,
    key_column: str,
    keys: Sequence[Any],
    chunk_size: int = 500,
) -> int:
    deleted = 0
    for idx in range(0, len(keys), chunk_size):
        batch = keys[idx : idx + chunk_size]
        placeholders = ",".join("?" for _ in batch)
        cur = conn.execute(
            f"DELETE FROM {table} WHERE {key_column} IN ({placeholders})",
            list(batch),
        )
        deleted += cur.rowcount if cur.rowcount >= 0 else len(batch)
    return deleted


def verify_sqlite_integrity(db_path: str | Path) -> tuple[bool, str]:
    """Run PRAGMA integrity_check in read-only mode and return (ok, message)."""
    path = Path(db_path)
    if not path.is_file():
        return False, f"Database file not found: {path}"

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(_readonly_uri(path), uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        messages = [str(row[0]) for row in rows]
        if len(messages) == 1 and messages[0].lower() == "ok":
            return True, "ok"
        return False, "; ".join(messages) if messages else "integrity_check returned no rows"
    except sqlite3.Error as exc:
        return False, str(exc)
    finally:
        if conn is not None:
            conn.close()


def backup_sqlite(
    source_db_path: str | Path,
    backup_path: str | Path,
) -> dict[str, Any]:
    """Create an atomic, WAL-safe SQLite backup copy via sqlite3.backup() and verify it."""
    source = Path(source_db_path)
    if not source.is_file():
        raise FileNotFoundError(f"Source database not found: {source}")

    target = _resolve_backup_target(source, backup_path)
    if source.resolve() == target.resolve():
        raise ValueError("source_db_path and backup_path must be different")

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_target = target.with_name(
        f".{target.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    )

    try:
        _sqlite_online_copy(source, tmp_target)
        _remove_sqlite_sidecars(tmp_target)
        ok, msg = verify_sqlite_integrity(tmp_target)
        if not ok:
            raise BackupError(f"Backup integrity check failed: {msg}")
        _remove_sqlite_sidecars(target)
        os.replace(tmp_target, target)
    except Exception:
        _remove_sqlite_sidecars(tmp_target)
        if tmp_target.exists():
            tmp_target.unlink()
        raise

    return {
        "path": str(target),
        "size_bytes": target.stat().st_size,
        "integrity_ok": ok,
        "integrity_message": msg,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def restore_sqlite(
    backup_path: str | Path,
    target_db_path: str | Path,
) -> dict[str, Any]:
    """Verify backup integrity, restore cleanly via sqlite3.backup(), and re-verify target."""
    backup = Path(backup_path)
    if not backup.is_file():
        raise FileNotFoundError(f"Backup file not found: {backup}")

    target = Path(target_db_path)
    if backup.resolve() == target.resolve():
        raise ValueError("backup_path and target_db_path must be different")

    ok, msg = verify_sqlite_integrity(backup)
    if not ok:
        raise BackupError(f"Backup integrity check failed for {backup}: {msg}")

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_target = target.with_name(
        f".{target.name}.restore-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    )

    try:
        _sqlite_online_copy(backup, tmp_target)
        _remove_sqlite_sidecars(tmp_target)
        staged_ok, staged_msg = verify_sqlite_integrity(tmp_target)
        if not staged_ok:
            raise BackupError(f"Staged restore integrity check failed: {staged_msg}")
        removed_sidecars = _remove_sqlite_sidecars(target)
        os.replace(tmp_target, target)
    except Exception:
        _remove_sqlite_sidecars(tmp_target)
        if tmp_target.exists():
            tmp_target.unlink()
        raise

    restored_ok, restored_msg = verify_sqlite_integrity(target)
    if not restored_ok:
        raise BackupError(f"Restored database integrity check failed: {restored_msg}")

    return {
        "path": str(target),
        "source_backup_path": str(backup),
        "size_bytes": target.stat().st_size,
        "integrity_ok": restored_ok,
        "integrity_message": restored_msg,
        "removed_sidecars": removed_sidecars,
        "restored_at": datetime.now(timezone.utc).isoformat(),
    }


def prune_expired_data(
    db_path: str | Path,
    retention_days: int,
    *,
    dry_run: bool = False,
    now: datetime | str | None = None,
) -> dict[str, int]:
    """Delete expired events (cascading deliveries), ai_usage_logs, and terminal idempotent_operations."""
    if retention_days < 0:
        raise ValueError("retention_days must be >= 0")

    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Database file not found: {path}")

    now_dt = _normalize_utc_datetime(now)
    cutoff_dt = now_dt - timedelta(days=retention_days)
    cutoff_ts = int(cutoff_dt.timestamp())
    now_iso = now_dt.isoformat()

    conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        event_columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
        expiry_column_exists = "expires_at" in event_columns
        event_expiry_clause = "expires_at IS NOT NULL AND expires_at <= ?" if expiry_column_exists else "occurred_ts < ?"
        event_expiry_param: str | int = now_iso if expiry_column_exists else cutoff_ts
        conn.execute("BEGIN IMMEDIATE" if not dry_run else "BEGIN")
        try:
            events_count = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM events WHERE {event_expiry_clause}",
                    (event_expiry_param,),
                ).fetchone()[0]
            )
            deliveries_count = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) FROM deliveries
                    WHERE event_id IN (SELECT id FROM events WHERE {event_expiry_clause})
                    """,
                    (event_expiry_param,),
                ).fetchone()[0]
            )

            ai_rows = conn.execute(
                "SELECT id, created_at FROM ai_usage_logs"
            ).fetchall()
            expired_ai_ids = [
                row[0]
                for row in ai_rows
                if (ts := _parse_iso_utc(row[1])) is not None and ts < cutoff_dt
            ]

            op_rows = conn.execute(
                """
                SELECT operation_id, updated_at, created_at
                FROM idempotent_operations
                WHERE status IN ('succeeded', 'failed')
                """
            ).fetchall()
            expired_op_ids = [
                row[0]
                for row in op_rows
                if (ts := _parse_iso_utc(row[1]) or _parse_iso_utc(row[2])) is not None
                and ts < cutoff_dt
            ]

            if not dry_run:
                if events_count:
                    conn.execute(
                        f"DELETE FROM events WHERE {event_expiry_clause}",
                        (event_expiry_param,),
                    )
                if expired_ai_ids:
                    _delete_by_keys(conn, "ai_usage_logs", "id", expired_ai_ids)
                if expired_op_ids:
                    _delete_by_keys(
                        conn, "idempotent_operations", "operation_id", expired_op_ids
                    )
                conn.execute("COMMIT")
            else:
                conn.execute("ROLLBACK")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return {
        "events": events_count,
        "deliveries": deliveries_count,
        "ai_usage_logs": len(expired_ai_ids),
        "idempotent_operations": len(expired_op_ids),
    }


def _default_db_path() -> str:
    return os.environ.get("ZZHUAN_DB_PATH", "./data/zzhuan.db")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m zzhuan.backup",
        description="SQLite backup, restore, integrity verification, and retention pruning for zzhuan.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    verify_p = sub.add_parser("verify", help="Verify SQLite database integrity.")
    verify_p.add_argument("db_path", nargs="?", help="Path to SQLite database.")
    verify_p.add_argument("--db", dest="db_opt", help="Path to SQLite database.")

    backup_p = sub.add_parser("backup", help="Create an atomic online SQLite backup.")
    backup_p.add_argument("source_db_path", help="Source SQLite database path.")
    backup_p.add_argument(
        "backup_path",
        help="Destination backup file path or directory for timestamped backup.",
    )

    restore_p = sub.add_parser("restore", help="Restore a verified SQLite backup.")
    restore_p.add_argument("backup_path", help="Verified backup file path.")
    restore_p.add_argument("target_db_path", help="Target SQLite database path.")

    prune_p = sub.add_parser("prune", help="Prune expired rows beyond retention days.")
    prune_p.add_argument("db_path", nargs="?", help="Path to SQLite database.")
    prune_p.add_argument("--db", dest="db_opt", help="Path to SQLite database.")
    prune_p.add_argument(
        "--retention-days",
        type=int,
        default=int(os.environ.get("ZZHUAN_RETENTION_DAYS", "30")),
        help="Delete records older than this many days (default: 30 or ZZHUAN_RETENTION_DAYS).",
    )
    prune_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Count expired records without deleting them.",
    )
    prune_p.add_argument(
        "--now",
        default=None,
        help="Override current UTC timestamp (ISO-8601) for retention calculation.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "verify":
            db_path = args.db_opt or args.db_path or _default_db_path()
            ok, msg = verify_sqlite_integrity(db_path)
            print(
                json.dumps(
                    {"path": str(db_path), "integrity_ok": ok, "message": msg},
                    ensure_ascii=False,
                )
            )
            return 0 if ok else 1

        if args.command == "backup":
            meta = backup_sqlite(args.source_db_path, args.backup_path)
            print(json.dumps(meta, ensure_ascii=False))
            return 0

        if args.command == "restore":
            meta = restore_sqlite(args.backup_path, args.target_db_path)
            print(json.dumps(meta, ensure_ascii=False))
            return 0

        if args.command == "prune":
            db_path = args.db_opt or args.db_path or _default_db_path()
            counts = prune_expired_data(
                db_path,
                args.retention_days,
                dry_run=args.dry_run,
                now=args.now,
            )
            print(
                json.dumps(
                    {
                        "path": str(db_path),
                        "retention_days": args.retention_days,
                        "dry_run": args.dry_run,
                        "deleted": counts,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
    except (FileNotFoundError, ValueError, BackupError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
