from __future__ import annotations

import sqlite3

from zzhuan.state_store import EntitySnapshotStore


def test_snapshot_store_creates_changes_and_deduplicates(tmp_path):
    connection = sqlite3.connect(tmp_path / "snapshots.db")
    connection.row_factory = sqlite3.Row
    store = EntitySnapshotStore(connection)

    created = store.upsert("helloman", "quest", "42", {"status": "open"}, source_version="1")
    replay = store.upsert("helloman", "quest", "42", {"status": "open"}, source_version="1")
    changed = store.upsert("helloman", "quest", "42", {"status": "done"}, source_version="2")

    assert (created.status, created.revision) == ("created", 1)
    assert (replay.status, replay.revision) == ("unchanged", 1)
    assert (changed.status, changed.revision, changed.previous_revision) == ("changed", 2, 1)
    assert store.get("helloman", "quest", "42").payload == {"status": "done"}
    connection.close()


def test_snapshot_store_rejects_older_source_version_and_detects_same_version_change():
    connection = sqlite3.connect(":memory:")
    store = EntitySnapshotStore(connection)
    store.upsert("stock-web", "brief", "2026-12-15", {"summary": "a"}, source_version="2026-12-15T10:00:00Z")

    stale = store.upsert("stock-web", "brief", "2026-12-15", {"summary": "old"}, source_version="2026-12-15T09:00:00Z")
    changed = store.upsert("stock-web", "brief", "2026-12-15", {"summary": "corrected"}, source_version="2026-12-15T10:00:00Z")

    assert stale.status == "stale"
    assert stale.payload == {"summary": "a"}
    assert changed.status == "changed"
    assert changed.revision == 2
    connection.close()


def test_snapshot_query_filters_by_source_and_privacy_without_downgrading():
    connection = sqlite3.connect(":memory:")
    store = EntitySnapshotStore(connection)
    store.upsert("helloman", "quest", "q-1", {"state": "done"}, privacy_level="sensitive")
    store.upsert("stock-web", "brief", "d-1", {"summary": "ok"}, privacy_level="public")
    store.upsert("helloman", "quest", "q-1", {"state": "done"}, privacy_level="public")

    result = store.list(allowed_sources=frozenset({"helloman"}),
                        allowed_privacy_levels=frozenset({"sensitive"}))

    assert result["total"] == 1
    assert result["items"][0].privacy_level == "sensitive"
    assert result["items"][0].payload == {"state": "done"}
    connection.close()
