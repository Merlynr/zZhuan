from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, AsyncIterator

import httpx
from pydantic import BaseModel, Field

from zzhuan.db import EventIn

_VALID_LEVELS = frozenset({"debug", "info", "warn", "error", "critical"})
_LEVEL_ALIASES = {
    "warning": "warn",
    "fatal": "critical",
    "crit": "critical",
    "err": "error",
}
_VALID_TASK_STATES = frozenset({"done", "undone", "cancelled"})


def _normalize_level(raw_level: Any) -> str:
    if raw_level is None:
        return "info"
    level = str(raw_level).strip().lower()
    level = _LEVEL_ALIASES.get(level, level)
    return level if level in _VALID_LEVELS else "info"


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


@asynccontextmanager
async def _use_client(
    client: httpx.AsyncClient | None,
    *,
    timeout: float = 15.0,
) -> AsyncIterator[httpx.AsyncClient]:
    if client is not None:
        yield client
        return
    async with httpx.AsyncClient(timeout=timeout) as owned:
        yield owned


class StockSyncResult(BaseModel):
    """Result of a single StockWebAdapter poll cycle."""

    events: list[EventIn] = Field(default_factory=list)
    cursor: str | None = None
    is_backfill: bool = False
    has_gap: bool = False
    pages_fetched: int = 0


class HellomanContextResult(BaseModel):
    """Result of polling Helloman /api/context."""

    events: list[EventIn] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class StockWebAdapter:
    """Async adapter polling stock-web `/api/monitor/state?pet=1&cursor=...`."""

    def __init__(
        self,
        base_url: str,
        *,
        source: str = "stock-web",
        token: str | None = None,
        access_client_id: str | None = None,
        access_client_secret: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
        max_pages: int = 50,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.source = source
        self.token = token
        self.access_client_id = access_client_id
        self.access_client_secret = access_client_secret
        self.client = client
        self.timeout = timeout
        self.max_pages = max_pages

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.access_client_id and self.access_client_secret:
            headers["CF-Access-Client-Id"] = self.access_client_id
            headers["CF-Access-Client-Secret"] = self.access_client_secret
        return headers

    async def poll(self, cursor: str | None = None) -> StockSyncResult:
        """Poll monitor state pages, deduplicate by uid, and track history gaps.

        When `cursor` is None (initial sync), `is_backfill` is True so callers
        can store events without forwarding alerts downstream.
        """
        is_backfill = cursor is None
        current_cursor = cursor
        has_gap = False
        pages_fetched = 0
        seen_uids: set[str] = set()
        events: list[EventIn] = []

        url = f"{self.base_url}/api/monitor/state"
        async with _use_client(self.client, timeout=self.timeout) as client:
            for _ in range(self.max_pages):
                params: dict[str, str] = {"pet": "1"}
                # stock-web only includes its paginated feed when cursor is
                # present; "initial" requests the first retained page.
                params["cursor"] = current_cursor if current_cursor is not None else "initial"

                resp = await client.get(url, params=params, headers=self._headers())
                resp.raise_for_status()
                data = resp.json()
                if data.get("feed_error"):
                    raise ValueError("stock-web monitor feed retrieval failed")
                pages_fetched += 1

                feed = data.get("feed")
                page = feed if isinstance(feed, dict) else data
                page_gap = bool(page.get("gap", False))
                has_gap = has_gap or page_gap

                raw_alerts = page.get("items")
                if raw_alerts is None:
                    raw_alerts = data.get("items")
                if raw_alerts is None:
                    raw_alerts = data.get("alerts") or []

                for alert in raw_alerts:
                    if not isinstance(alert, dict):
                        continue
                    uid = alert.get("uid")
                    if uid is None or str(uid).strip() == "":
                        continue
                    uid_str = str(uid).strip()
                    if uid_str in seen_uids:
                        continue
                    seen_uids.add(uid_str)
                    events.append(
                        self._normalize_alert(
                            uid_str,
                            alert,
                            page_gap=page_gap,
                            is_backfill=is_backfill,
                        )
                    )

                next_cursor_raw = page.get("next_cursor")
                if next_cursor_raw is None:
                    next_cursor_raw = page.get("cursor")
                next_cursor = str(next_cursor_raw) if next_cursor_raw is not None else None

                more = bool(page.get("more", False))
                if not more:
                    if next_cursor is not None:
                        current_cursor = next_cursor
                    break

                if next_cursor is None or next_cursor == current_cursor:
                    break
                current_cursor = next_cursor

        return StockSyncResult(
            events=events,
            cursor=current_cursor,
            is_backfill=is_backfill,
            has_gap=has_gap,
            pages_fetched=pages_fetched,
        )

    def _normalize_alert(
        self,
        uid: str,
        alert: dict[str, Any],
        *,
        page_gap: bool,
        is_backfill: bool,
    ) -> EventIn:
        summary_raw = alert.get("summary") or alert.get("message") or alert.get("title") or f"Stock alert {uid}"
        occurred_raw = alert.get("occurred_at") or alert.get("timestamp") or alert.get("time")
        event_type = str(alert.get("event_type") or alert.get("type") or "stock.alert")[:128]
        visibility = str(alert.get("visibility") or "shared")[:64]

        detail = dict(alert)
        detail["uid"] = uid
        detail["gap"] = page_gap
        detail["is_backfill"] = is_backfill

        return EventIn(
            source=self.source,
            source_event_id=uid[:256],
            event_type=event_type,
            occurred_at=_parse_datetime(occurred_raw),
            summary=str(summary_raw)[:2000],
            level=_normalize_level(alert.get("level") or alert.get("severity")),
            visibility=visibility,
            detail=detail,
        )


class HellomanAdapter:
    """Async adapter for Helloman `/api/context` and Android Room task sync events."""

    def __init__(
        self,
        base_url: str,
        *,
        source: str = "helloman",
        token: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.source = source
        self.token = token
        self.client = client
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return {}

    async def poll_context(self) -> HellomanContextResult:
        """Poll `GET /api/context` for stage plan summaries and server Quests."""
        url = f"{self.base_url}/api/context"
        async with _use_client(self.client, timeout=self.timeout) as client:
            resp = await client.get(url, headers=self._headers())
            resp.raise_for_status()
            data = resp.json()

        events: list[EventIn] = []
        seen_ids: set[str] = set()

        plan = data.get("stage_plan") or data.get("plan")
        if isinstance(plan, dict) and plan:
            plan_id = str(plan.get("id") or plan.get("stage") or plan.get("updated_at") or "current")
            event_id = f"stage_plan:{plan_id}"
            seen_ids.add(event_id)
            summary = str(plan.get("summary") or plan.get("title") or f"Stage plan {plan_id}")[:2000]
            events.append(
                EventIn(
                    source=self.source,
                    source_event_id=event_id[:256],
                    event_type="helloman.stage_plan",
                    occurred_at=_parse_datetime(plan.get("updated_at") or data.get("updated_at")),
                    summary=summary,
                    level="info",
                    visibility=str(plan.get("visibility") or "shared")[:64],
                    detail=dict(plan),
                )
            )
        elif isinstance(plan, str) and plan.strip():
            event_id = f"stage_plan:{data.get('updated_at') or 'current'}"
            seen_ids.add(event_id)
            events.append(
                EventIn(
                    source=self.source,
                    source_event_id=event_id[:256],
                    event_type="helloman.stage_plan",
                    occurred_at=_parse_datetime(data.get("updated_at")),
                    summary=plan.strip()[:2000],
                    level="info",
                    visibility="shared",
                    detail={"summary": plan.strip()},
                )
            )

        quests = data.get("quests") or []
        if isinstance(quests, list):
            for quest in quests:
                if not isinstance(quest, dict):
                    continue
                qid = quest.get("id") or quest.get("quest_id")
                if qid is None or str(qid).strip() == "":
                    continue
                version = quest.get("updated_at") or quest.get("created_at") or "unversioned"
                canonical = json.dumps(quest, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
                event_id = f"quest:{str(qid).strip()}:{str(version).strip()}:{fingerprint}"
                if event_id in seen_ids:
                    continue
                seen_ids.add(event_id)
                title = quest.get("title") or quest.get("summary") or f"Quest {qid}"
                status = quest.get("status") or quest.get("state")
                summary = f"{title} ({status})" if status else str(title)
                events.append(
                    EventIn(
                        source=self.source,
                        source_event_id=event_id[:256],
                        event_type="helloman.quest",
                        occurred_at=_parse_datetime(
                            quest.get("updated_at") or quest.get("created_at") or data.get("updated_at")
                        ),
                        summary=summary[:2000],
                        level=_normalize_level(quest.get("level")),
                        visibility=str(quest.get("visibility") or "shared")[:64],
                        detail=dict(quest),
                    )
                )

        return HellomanContextResult(events=events, raw=data if isinstance(data, dict) else {})

    def normalize_task_event(self, payload: dict[str, Any]) -> EventIn:
        """Normalize an Android Room task status sync event into `EventIn`.

        Supports states `done`, `undone`, `cancelled`, requires a stable task id,
        and preserves `source_event_id` when replaying offline-queued events.
        """
        raw_task_id = payload.get("task_id") or payload.get("stable_id") or payload.get("id")
        if raw_task_id is None or str(raw_task_id).strip() == "":
            raise ValueError("Task sync payload requires a non-empty stable task_id")
        task_id = str(raw_task_id).strip()

        raw_state = payload.get("state") if payload.get("state") is not None else payload.get("status")
        if raw_state is None:
            raise ValueError("Task sync payload requires state (done/undone/cancelled)")
        state_norm = str(raw_state).strip().lower()
        if state_norm == "canceled":
            state_norm = "cancelled"
        if state_norm not in _VALID_TASK_STATES:
            raise ValueError(f"Unsupported task state: {raw_state!r}")

        occurred_at = _parse_datetime(
            payload.get("updated_at") or payload.get("occurred_at") or payload.get("timestamp")
        )

        # Preserve original source_event_id for offline replay idempotency.
        raw_event_id = payload.get("source_event_id") or payload.get("event_id")
        if raw_event_id is not None and str(raw_event_id).strip():
            source_event_id = str(raw_event_id).strip()
        else:
            source_event_id = f"task:{task_id}:{state_norm}:{occurred_at.isoformat()}"

        title = payload.get("title") or payload.get("name")
        default_summary = f"Task {title or task_id} marked {state_norm}"
        summary = str(payload.get("summary") or default_summary)[:2000]

        detail: dict[str, Any] = {
            "task_id": task_id,
            "state": state_norm,
            "updated_at": occurred_at.isoformat(),
            "offline_replay": bool(payload.get("offline_replay", False)),
        }
        if title is not None:
            detail["title"] = str(title)
        if "room_id" in payload:
            detail["room_id"] = payload["room_id"]

        return EventIn(
            source=self.source,
            source_event_id=source_event_id[:256],
            event_type="helloman.task_status",
            occurred_at=occurred_at,
            summary=summary,
            level="info",
            visibility=str(payload.get("visibility") or "shared")[:64],
            detail=detail,
        )
