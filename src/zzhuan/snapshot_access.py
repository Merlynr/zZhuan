"""Shared authorization boundary for REST and MCP snapshot read handlers."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any, Protocol

from zzhuan.auth import Principal
from zzhuan.governance import sanitize_event_fields


class SnapshotQueryStore(Protocol):
    def list(self, *, allowed_sources: frozenset[str], allowed_privacy_levels: frozenset[str],
             allowed_event_fields: frozenset[str],
             source: str | None = None, entity_type: str | None = None, limit: int = 50,
             offset: int = 0) -> dict[str, Any]: ...


def query_authorized_snapshots(
    store: SnapshotQueryStore,
    principal: Principal,
    *,
    source: str | None = None,
    entity_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Query snapshots using the same source and privacy grants as event reads."""
    if source is not None and not principal.can_read_source(source):
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    result = store.list(
        allowed_sources=principal.allowed_read_sources,
        allowed_privacy_levels=principal.allowed_privacy_levels,
        allowed_event_fields=principal.allowed_event_fields,
        source=source,
        entity_type=entity_type,
        limit=limit,
        offset=offset,
    )
    items = []
    for item in result.get("items", []):
        value = asdict(item) if hasattr(item, "__dataclass_fields__") else dict(item)
        filtered = sanitize_event_fields({"detail": value.get("payload", {})}, principal.allowed_event_fields)
        value["payload"] = filtered.get("detail", {})
        items.append(value)
    return {**result, "items": items}
