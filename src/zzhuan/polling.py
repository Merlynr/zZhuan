from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from zzhuan.config import ForwardRule
from zzhuan.db import EventIn

if TYPE_CHECKING:
    from zzhuan.db import Database


class PollBatch(BaseModel):
    events: list[EventIn] = Field(default_factory=list)
    cursor: str | None = None
    has_gap: bool = False
    status: str = "ok"
    is_backfill: bool = False


@runtime_checkable
class PollAdapter(Protocol):
    """Common contract for pull-based source adapters."""

    name: str

    async def poll(self, cursor: str | None = None) -> PollBatch: ...


class PollAdapterRegistry:
    """Small explicit registry that keeps adapter construction outside callers."""

    def __init__(self) -> None:
        self._adapters: dict[str, PollAdapter] = {}

    def register(self, adapter: PollAdapter) -> None:
        name = adapter.name.strip()
        if not name:
            raise ValueError("adapter name must not be empty")
        if name in self._adapters:
            raise ValueError(f"poll adapter '{name}' is already registered")
        self._adapters[name] = adapter

    def get(self, name: str) -> PollAdapter:
        try:
            return self._adapters[name]
        except KeyError as exc:
            raise KeyError(f"poll adapter '{name}' is not registered") from exc

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))


async def poll_and_ingest(
    adapter: PollAdapter,
    db: Database,
    *,
    source: str,
    matched_rules_fn: Callable[[EventIn], list[ForwardRule]] | None = None,
    govern_event: Callable[[EventIn], EventIn | None] | None = None,
) -> dict[str, object]:
    """Run one generic poll cycle and atomically persist its events and cursor."""
    current = db.get_sync_cursor(source)
    previous_cursor = current.get("cursor") if current else None
    try:
        batch = await adapter.poll(previous_cursor)
        if isinstance(batch, dict):
            batch = PollBatch.model_validate(batch)
        elif not isinstance(batch, PollBatch):
            batch = PollBatch.model_validate(batch.model_dump())
    except Exception as exc:
        db.ingest_batch_with_cursor(source, [], previous_cursor, create_deliveries=False,
                                    status="error", error_message=str(exc)[:500])
        raise
    if batch.status != "ok":
        db.ingest_batch_with_cursor(source, [], previous_cursor, create_deliveries=False,
                                    status="error", error_message=batch.status[:500])
        return {"source": source, "status": "error", "error_message": batch.status,
                "cursor": previous_cursor, "created": 0, "has_gap": batch.has_gap}
    if any(event.source != source for event in batch.events):
        db.ingest_batch_with_cursor(source, [], previous_cursor, create_deliveries=False,
                                    status="error", error_message="adapter returned an event for another source")
        raise ValueError("poll adapter returned an event for another source")
    events = [governed for event in batch.events
              if (governed := govern_event(event) if govern_event is not None else event) is not None]
    result = db.ingest_batch_with_cursor(
        source, events, batch.cursor,
        matched_rules_fn,
        create_deliveries=not batch.is_backfill,
        status="gap" if batch.has_gap else "ok",
    )
    return {**result, "has_gap": batch.has_gap, "is_backfill": batch.is_backfill}
