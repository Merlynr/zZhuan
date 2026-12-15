from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class ScheduleIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["interval", "once"]
    action: Literal[
        "poll_stock",
        "poll_helloman",
        "poll_nowledge",
        "process_deliveries",
        "process_digests",
        "emit_event",
        "ai_review",
    ]
    interval_seconds: int | None = Field(default=None, ge=15, le=31_536_000)
    run_at: datetime | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True

    @field_validator("run_at")
    @classmethod
    def aware_datetime(cls, value):
        if value is not None and value.tzinfo is None:
            raise ValueError("run_at must include a timezone")
        return value


def next_run(schedule: ScheduleIn, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    if schedule.kind == "interval":
        if schedule.interval_seconds is None:
            raise ValueError("interval_seconds is required")
        return (now.astimezone(timezone.utc) + timedelta(seconds=schedule.interval_seconds)).isoformat()
    if schedule.run_at is None:
        raise ValueError("run_at is required for one-time schedules")
    return schedule.run_at.astimezone(timezone.utc).isoformat()
