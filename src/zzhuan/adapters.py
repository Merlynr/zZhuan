from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, AsyncIterator

import httpx
from pydantic import BaseModel, Field

from zzhuan.db import EventIn
from zzhuan.nowledge import NowledgeMemClient

_VALID_LEVELS = frozenset({"debug", "info", "warn", "error", "critical"})
_LEVEL_ALIASES = {
    "warning": "warn",
    "fatal": "critical",
    "crit": "critical",
    "err": "error",
}
_VALID_TASK_STATES = frozenset({"done", "undone", "cancelled"})

# Extensible mapping from stock-web alert `kind` to (event_type, level, privacy_level).
STOCK_KIND_META: dict[str, tuple[str, str, str]] = {
    "pos_sl": ("stock.pos_sl", "error", "sensitive"),
    "pos_time": ("stock.pos_time", "error", "sensitive"),
    "pos_tp1": ("stock.pos_tp1", "warn", "sensitive"),
    "pos_tp2": ("stock.pos_tp2", "warn", "sensitive"),
    "pos_trailing": ("stock.pos_trailing", "warn", "sensitive"),
    "pos_change": ("stock.pos_change", "info", "sensitive"),
    "pos_new_high": ("stock.pos_new_high", "info", "sensitive"),
    "price_buy": ("stock.price_buy", "warn", "personal"),
    "price_tp": ("stock.price_tp", "warn", "personal"),
    "price_sl": ("stock.price_sl", "error", "personal"),
    "dataset_admitted": ("stock.dataset_admitted", "info", "personal"),
}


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


class NowledgeSyncResult(BaseModel):
    """Result of polling Nowledge Mem memories, threads, and working memory."""

    events: list[EventIn] = Field(default_factory=list)
    cursor: str | None = None
    is_backfill: bool = False
    memories_fetched: int = 0
    threads_fetched: int = 0
    working_memory_fetched: bool = False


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

                raw_reports = data.get("reports") if isinstance(data.get("reports"), list) else []
                for report in raw_reports:
                    if isinstance(report, dict):
                        events.append(self._normalize_report(report, is_backfill=is_backfill))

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

    async def poll_positions(self) -> list[EventIn]:
        """Poll `GET /api/positions` and normalize current holdings into snapshot events."""
        url = f"{self.base_url}/api/positions"
        async with _use_client(self.client, timeout=self.timeout) as client:
            resp = await client.get(url, headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
        raw_list = data.get("list") if isinstance(data, dict) else None
        if not isinstance(raw_list, list):
            return []
        events: list[EventIn] = []
        for item in raw_list:
            if not isinstance(item, dict) or not item.get("code"):
                continue
            code = str(item["code"]).strip()
            name = str(item.get("name") or code).strip()
            shares = item.get("shares", item.get("qty", ""))
            detail = dict(item)
            detail["code"] = code
            rev = hashlib.sha256(json.dumps(detail, sort_keys=True, default=str).encode()).hexdigest()[:12]
            detail["revision"] = rev
            events.append(
                EventIn(
                    source=self.source,
                    source_event_id=f"position:{code}:{rev}"[:256],
                    event_type="stock.position",
                    occurred_at=_parse_datetime(item.get("updated_at") or item.get("buy_date")),
                    summary=f"持仓 {name}({code}) 股数:{shares}"[:2000],
                    level="info",
                    visibility="shared",
                    privacy_level="sensitive",
                    detail=detail,
                )
            )
        return events

    def _normalize_report(self, report: dict[str, Any], *, is_backfill: bool) -> EventIn:
        day = str(report.get("day") or report.get("report_day") or report.get("trading_date") or "").strip()
        if not day:
            day = datetime.now(timezone.utc).date().isoformat()
        brief_type = str(report.get("kind") or report.get("brief_type") or "daily").strip()
        summary = str(report.get("title") or report.get("summary") or f"行情简报 {day} ({brief_type})")
        detail = dict(report)
        detail["trading_date"] = day
        detail["brief_type"] = brief_type
        detail["is_backfill"] = is_backfill
        rev = hashlib.sha256(json.dumps(report, sort_keys=True, default=str).encode()).hexdigest()[:12]
        detail["revision"] = rev
        return EventIn(
            source=self.source,
            source_event_id=f"brief:{day}:{brief_type}:{rev}"[:256],
            event_type="stock.brief",
            occurred_at=_parse_datetime(report.get("event_ts") or report.get("updated_at") or report.get("created_at")),
            summary=summary[:2000],
            level="info",
            visibility="shared",
            privacy_level="personal",
            detail=detail,
        )

    def _normalize_alert(
        self,
        uid: str,
        alert: dict[str, Any],
        *,
        page_gap: bool,
        is_backfill: bool,
    ) -> EventIn:
        kind = str(alert.get("kind") or "").strip()
        kind_type, kind_level, kind_privacy = STOCK_KIND_META.get(
            kind,
            (f"stock.{kind}" if kind else "stock.alert", "info", "personal"),
        )
        summary_raw = (
            alert.get("summary")
            or alert.get("message")
            or alert.get("msg")
            or (f"{alert.get('name', '')} {alert.get('signal', '')}".strip() or None)
            or alert.get("title")
            or f"Stock alert {uid}"
        )
        occurred_raw = alert.get("occurred_at") or alert.get("event_ts") or alert.get("timestamp") or alert.get("time")
        event_type = str(alert.get("event_type") or alert.get("type") or kind_type)[:128]
        raw_level = alert.get("level") or alert.get("severity")
        level = _normalize_level(raw_level) if raw_level is not None else kind_level
        visibility = str(alert.get("visibility") or "shared")[:64]
        privacy_level = str(alert.get("privacy_level") or kind_privacy)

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
            level=level,
            visibility=visibility,
            privacy_level=privacy_level,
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


class NowledgeMemAdapter:
    """Async adapter polling Nowledge Mem memories, threads, and working memory."""

    source = "nowledge-mem"

    def __init__(
        self,
        client: NowledgeMemClient,
        *,
        sync_memories: bool = True,
        sync_threads: bool = True,
        sync_working_memory: bool = True,
        default_space: str | None = None,
        min_importance: float = 0.0,
        push_min_importance: float = 0.7,
        sync_unit_types: list[str] | None = None,
        max_pages: int = 5,
    ) -> None:
        self.client = client
        self.sync_memories = sync_memories
        self.sync_threads = sync_threads
        self.sync_working_memory = sync_working_memory
        self.default_space = default_space
        self.min_importance = float(min_importance)
        self.push_min_importance = float(push_min_importance)
        self.sync_unit_types = {t.strip().lower() for t in (sync_unit_types or []) if t.strip()}
        self.max_pages = max(1, int(max_pages))

    async def _collect_paginated(
        self,
        fetch_page: Any,
        normalize_fn: Any,
        prev_ts: str,
        page_size: int,
    ) -> tuple[list[EventIn], str, int]:
        collected: list[EventIn] = []
        max_ts = prev_ts
        total_fetched = 0
        for page in range(self.max_pages):
            items = await fetch_page(page * page_size, page_size)
            if not items:
                break
            total_fetched += len(items)
            saw_old = False
            for item in items:
                ev, ts_key = normalize_fn(item)
                if ev is None:
                    continue
                if ts_key > max_ts:
                    max_ts = ts_key
                if not prev_ts or ts_key > prev_ts:
                    collected.append(ev)
                else:
                    saw_old = True
            if saw_old or len(items) < page_size:
                break
        return collected, max_ts, total_fetched

    async def poll(self, cursor: str | None = None) -> NowledgeSyncResult:
        state: dict[str, Any] = {}
        if cursor:
            try:
                parsed = json.loads(cursor)
                if isinstance(parsed, dict):
                    state = parsed
            except json.JSONDecodeError:
                state = {}

        is_backfill = not bool(state)
        prev_memory_ts = str(state.get("memory_ts") or "")
        prev_thread_ts = str(state.get("thread_ts") or "")
        prev_wm_hash = str(state.get("wm_hash") or "")

        events: list[EventIn] = []
        max_memory_ts = prev_memory_ts
        max_thread_ts = prev_thread_ts
        new_wm_hash = prev_wm_hash
        memories_fetched = 0
        threads_fetched = 0
        wm_fetched = False

        if self.sync_memories:
            imp_min = self.min_importance if self.min_importance > 0 else None
            mem_events, max_memory_ts, memories_fetched = await self._collect_paginated(
                lambda offset, limit: self.client.list_memories(
                    space=self.default_space,
                    limit=limit,
                    offset=offset,
                    importance_min=imp_min,
                ),
                self._normalize_memory,
                prev_memory_ts,
                50,
            )
            events.extend(mem_events)

        if self.sync_threads:
            thr_events, max_thread_ts, threads_fetched = await self._collect_paginated(
                lambda offset, limit: self.client.list_threads(
                    space=self.default_space,
                    limit=limit,
                    offset=offset,
                ),
                self._normalize_thread,
                prev_thread_ts,
                30,
            )
            events.extend(thr_events)

        if self.sync_working_memory:
            wm = await self.client.get_working_memory(space=self.default_space)
            if wm is not None:
                wm_fetched = True
                wm_hash = hashlib.sha256(wm["content"].encode("utf-8")).hexdigest()
                new_wm_hash = wm_hash
                if wm_hash != prev_wm_hash:
                    events.append(self._normalize_working_memory(wm, wm_hash))

        next_cursor = json.dumps(
            {
                "memory_ts": max_memory_ts,
                "thread_ts": max_thread_ts,
                "wm_hash": new_wm_hash,
            },
            sort_keys=True,
        )
        return NowledgeSyncResult(
            events=events,
            cursor=next_cursor,
            is_backfill=is_backfill,
            memories_fetched=memories_fetched,
            threads_fetched=threads_fetched,
            working_memory_fetched=wm_fetched,
        )

    def _normalize_memory(self, item: dict[str, Any]) -> tuple[EventIn | None, str]:
        mem_id = str(item.get("memory_id") or hashlib.sha256(
            json.dumps(item, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16])
        occurred_at = _parse_datetime(item.get("updated_at"))
        ts_key = occurred_at.isoformat()
        unit_type = str(item.get("unit_type") or "note").strip().lower()
        if self.sync_unit_types and unit_type not in self.sync_unit_types:
            return None, ts_key

        raw_imp = item.get("importance")
        try:
            imp = float(raw_imp) if raw_imp is not None else 0.5
        except (TypeError, ValueError):
            imp = 0.5
        if self.min_importance > 0 and imp < self.min_importance:
            return None, ts_key

        is_push_worthy = imp >= self.push_min_importance or unit_type in {"decision", "plan"}
        level = "info" if is_push_worthy else "debug"

        title = item.get("title") or ""
        content = str(item.get("content") or "").strip()
        summary = f"{title}: {content}" if title and content else (title or content or f"Memory {mem_id}")
        event = EventIn(
            source=self.source,
            source_event_id=f"memory:{mem_id}:{ts_key}"[:256],
            event_type=f"memory.{unit_type}"[:128],
            occurred_at=occurred_at,
            summary=summary[:2000],
            level=level,
            visibility="private",
            privacy_level="personal",
            entity_type="memory",
            entity_id=mem_id[:128],
            entity_version=ts_key,
            detail={
                "memory_id": mem_id,
                "unit_type": unit_type,
                "labels": list(item.get("labels") or []),
                "importance": imp,
                "retain_only": not is_push_worthy,
                "space": item.get("space"),
            },
        )
        return event, ts_key

    def _normalize_thread(self, item: dict[str, Any]) -> tuple[EventIn, str]:
        tid = str(item.get("thread_id") or hashlib.sha256(
            json.dumps(item, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16])
        occurred_at = _parse_datetime(item.get("updated_at"))
        ts_key = occurred_at.isoformat()
        client_app = str(item.get("source") or "ai")
        title = str(item.get("title") or "Untitled thread")
        summary = f"[{client_app}] {title}"
        if item.get("summary"):
            summary = f"{summary} — {item['summary']}"
        event = EventIn(
            source=self.source,
            source_event_id=f"thread:{tid}:{ts_key}"[:256],
            event_type="thread.activity",
            occurred_at=occurred_at,
            summary=summary[:2000],
            level="info",
            visibility="private",
            privacy_level="personal",
            entity_type="thread",
            entity_id=tid[:128],
            entity_version=ts_key,
            detail={
                "thread_id": tid,
                "client": client_app,
                "title": title,
                "message_count": item.get("message_count"),
                "space": item.get("space"),
            },
        )
        return event, ts_key

    def _normalize_working_memory(self, wm: dict[str, Any], wm_hash: str) -> EventIn:
        occurred_at = _parse_datetime(wm.get("updated_at"))
        space = str(wm.get("space") or "default")
        content = str(wm.get("content") or "").strip()
        first_line = next((line.strip("# ").strip() for line in content.splitlines() if line.strip()), "")
        summary = first_line or f"Working memory briefing ({space})"
        return EventIn(
            source=self.source,
            source_event_id=f"working-memory:{space}:{wm_hash[:16]}"[:256],
            event_type="working_memory.briefing",
            occurred_at=occurred_at,
            summary=summary[:2000],
            level="info",
            visibility="private",
            privacy_level="personal",
            entity_type="working_memory",
            entity_id=space[:128],
            entity_version=wm_hash[:16],
            detail={
                "space": space,
                "content_preview": content[:800],
                "wm_hash": wm_hash[:16],
            },
        )
