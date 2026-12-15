from __future__ import annotations

from dataclasses import dataclass

from zzhuan.auth import Principal
from zzhuan.snapshot_access import query_authorized_snapshots


@dataclass
class Snapshot:
    source: str
    entity_type: str
    entity_id: str
    privacy_level: str


class FakeSnapshotStore:
    def __init__(self):
        self.args = None

    def list(self, **kwargs):
        self.args = kwargs
        return {"items": [Snapshot("helloman", "quest", "q-42", "personal")], "total": 1,
                "limit": kwargs["limit"], "offset": kwargs["offset"]}


def test_snapshot_query_passes_principal_source_and_privacy_scope():
    principal = Principal("reader", frozenset(), frozenset({"helloman"}),
                          frozenset({"events:read"}), frozenset({"public", "personal"}))
    store = FakeSnapshotStore()

    result = query_authorized_snapshots(store, principal, source="helloman", entity_type="quest")

    assert store.args["allowed_sources"] == frozenset({"helloman"})
    assert store.args["allowed_privacy_levels"] == frozenset({"public", "personal"})
    assert result["items"][0]["entity_id"] == "q-42"


def test_snapshot_query_does_not_call_store_for_unauthorized_source():
    principal = Principal("reader", frozenset(), frozenset({"helloman"}),
                          frozenset({"events:read"}), frozenset({"personal"}))
    store = FakeSnapshotStore()

    result = query_authorized_snapshots(store, principal, source="stock-web")

    assert result["items"] == []
    assert result["total"] == 0
    assert store.args is None
