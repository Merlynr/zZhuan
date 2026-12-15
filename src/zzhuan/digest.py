from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from zzhuan.db import EventOut


@dataclass(frozen=True)
class DigestBatch:
    target_name: str
    window_start: datetime
    window_end: datetime
    events: tuple[EventOut, ...]

    @property
    def digest_key(self) -> str:
        return f"{self.target_name}:{self.window_start.astimezone(timezone.utc).isoformat()}"

    def as_payload(self) -> dict[str, Any]:
        return {
            "digest_key": self.digest_key,
            "target_name": self.target_name,
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "count": len(self.events),
            "events": [event.model_dump(mode="json") for event in self.events],
            "summary": "\n".join(f"[{event.level}] {event.source}/{event.event_type}: {event.summary}" for event in self.events),
        }


class DigestBuffer:
    """Small in-memory window aggregator; persistence and delivery are caller-owned.

    Add events by destination, then call ``flush_due`` from a scheduler. Callers
    should persist returned batches before sending if buffers must survive restarts.
    """

    def __init__(self, window_seconds: int = 3600, max_events_per_window: int = 500) -> None:
        if window_seconds < 1 or max_events_per_window < 1:
            raise ValueError("digest window and capacity must be positive")
        self.window = timedelta(seconds=window_seconds)
        self.max_events_per_window = max_events_per_window
        self._windows: dict[str, tuple[datetime, dict[str, EventOut]]] = {}

    def add(self, target_name: str, event: EventOut, now: datetime | None = None) -> bool:
        """Add an event once per target and window. Return False for duplicates/full buffer."""
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise ValueError("now must include a timezone")
        opened, events = self._windows.get(target_name, (now, {}))
        if now >= opened + self.window:
            return False
        key = f"{event.source}:{event.source_event_id}"
        if key in events or len(events) >= self.max_events_per_window:
            return False
        events[key] = event
        self._windows[target_name] = (opened, events)
        return True

    def flush_due(self, now: datetime | None = None) -> list[DigestBatch]:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise ValueError("now must include a timezone")
        due: list[DigestBatch] = []
        for target, (opened, events) in list(self._windows.items()):
            if now >= opened + self.window:
                if events:
                    due.append(DigestBatch(target, opened, opened + self.window, tuple(events.values())))
                del self._windows[target]
        return due
