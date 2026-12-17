from __future__ import annotations

import copy
import inspect
import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timezone
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from zzhuan.auth import Principal
from zzhuan.governance import sanitize_event_fields

logger = logging.getLogger(__name__)

DEFAULT_ALLOWED_FIELDS: tuple[str, ...] = (
    "id",
    "source",
    "source_event_id",
    "event_type",
    "occurred_at",
    "summary",
    "level",
)


class ReviewDatabaseProtocol(Protocol):
    """Minimal database interface required by review generation."""

    def query_events(
        self,
        *,
        allowed_sources: frozenset[str],
        zone: ZoneInfo,
        source: str | None = None,
        event_type: str | None = None,
        level: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = 50,
        offset: int = 0,
        allowed_privacy_levels: frozenset[str] | None = None,
    ) -> dict[str, Any]: ...

    def summarize_events(
        self,
        *,
        allowed_sources: frozenset[str],
        zone: ZoneInfo,
        source: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        allowed_privacy_levels: frozenset[str] | None = None,
    ) -> dict[str, Any]: ...


class NowledgeSearchProtocol(Protocol):
    """Minimal Nowledge Mem search interface required by review generation."""

    async def search_memories(
        self,
        query: str,
        space: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]: ...


class AiGatewayProtocol(Protocol):
    """Minimal AI gateway interface decoupled from concrete ai.py imports."""

    async def chat_completions(
        self,
        principal: Principal,
        payload: dict[str, Any],
        stream: bool = False,
    ) -> dict[str, Any]: ...


def _to_zone(zone: ZoneInfo | str) -> ZoneInfo:
    if zone is timezone.utc:
        return ZoneInfo("UTC")
    return zone if isinstance(zone, ZoneInfo) else ZoneInfo(zone)


def _utc_iso(dt: datetime | None = None) -> str:
    current = dt if dt is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc).isoformat()


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _serialize_event(event: Any) -> dict[str, Any]:
    if hasattr(event, "model_dump"):
        return event.model_dump(mode="json")
    if isinstance(event, Mapping):
        return dict(event)
    return dict(vars(event))


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _extract_detail_path(raw_detail: Mapping[str, Any], spec: str, target: dict[str, Any]) -> None:
    if spec in raw_detail:
        target[spec] = copy.deepcopy(raw_detail[spec])
        return

    parts = [part for part in spec.split(".") if part]
    if not parts:
        return

    cursor: Any = raw_detail
    for part in parts:
        if not isinstance(cursor, Mapping) or part not in cursor:
            return
        cursor = cursor[part]

    out_cursor = target
    for part in parts[:-1]:
        existing = out_cursor.get(part)
        if not isinstance(existing, dict):
            existing = {}
            out_cursor[part] = existing
        out_cursor = existing
    out_cursor[parts[-1]] = copy.deepcopy(cursor)


def _filter_detail(raw_detail: Any, detail_specs: Sequence[str], *, allow_all_detail: bool) -> dict[str, Any] | None:
    if not isinstance(raw_detail, Mapping):
        return None
    if allow_all_detail:
        return copy.deepcopy(dict(raw_detail))
    if not detail_specs:
        return None

    filtered: dict[str, Any] = {}
    for spec in detail_specs:
        _extract_detail_path(raw_detail, spec, filtered)
    return filtered if filtered else None


def sanitize_events_for_model(
    events: Iterable[Any],
    allowed_sources: Iterable[str],
    allowed_fields: Iterable[str],
) -> list[dict[str, Any]]:
    """Filter events by allowed_sources and strip fields/detail keys outside allowed_fields.

    Supports top-level field names (e.g. ``source``, ``summary``, ``occurred_at``) and
    explicit ``detail.<key>`` allowlisting. Unlisted sensitive detail keys (such as
    ``detail.amount``, ``detail.diary_text``, ``detail.stock_code``) are dropped.
    """
    source_set = {str(s) for s in allowed_sources if str(s)}
    if not source_set:
        return []
    allow_all_sources = "*" in source_set

    top_level_fields: list[str] = []
    detail_specs: list[str] = []
    allow_all_detail = False

    seen_top: set[str] = set()
    seen_detail: set[str] = set()
    for raw_field in allowed_fields:
        field = str(raw_field).strip()
        if not field:
            continue
        if field == "detail" or field == "detail.*":
            allow_all_detail = True
            continue
        if field.startswith("detail."):
            spec = field[len("detail."):]
            if spec and spec not in seen_detail:
                seen_detail.add(spec)
                detail_specs.append(spec)
            continue
        if field not in seen_top:
            seen_top.add(field)
            top_level_fields.append(field)

    sanitized: list[dict[str, Any]] = []
    for raw_event in events:
        event_dict = _serialize_event(raw_event)
        source = str(event_dict.get("source") or "")
        if not allow_all_sources and source not in source_set:
            continue

        out: dict[str, Any] = {}
        for field in top_level_fields:
            if field in event_dict:
                out[field] = copy.deepcopy(event_dict[field])

        if allow_all_detail or detail_specs:
            filtered_detail = _filter_detail(
                event_dict.get("detail"),
                detail_specs,
                allow_all_detail=allow_all_detail,
            )
            if filtered_detail is not None:
                out["detail"] = filtered_detail
            elif allow_all_detail and isinstance(event_dict.get("detail"), Mapping):
                out["detail"] = {}

        sanitized.append(out)

    return sanitized


def _split_highlights(events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    stock_alerts: list[dict[str, Any]] = []
    helloman_tasks: list[dict[str, Any]] = []
    helloman_context: list[dict[str, Any]] = []
    other_events: list[dict[str, Any]] = []
    task_state_counts: dict[str, int] = {}

    for ev in events:
        source = str(ev.get("source") or "")
        event_type = str(ev.get("event_type") or "")
        detail = ev.get("detail") if isinstance(ev.get("detail"), Mapping) else {}

        if source == "stock-web" or event_type.startswith("stock."):
            stock_alerts.append(ev)
        elif source == "helloman" or event_type.startswith("helloman."):
            if event_type == "helloman.task_status":
                helloman_tasks.append(ev)
                state = str(detail.get("state") or "unknown")
                task_state_counts[state] = task_state_counts.get(state, 0) + 1
            else:
                helloman_context.append(ev)
        else:
            other_events.append(ev)

    return {
        "stock_alerts": stock_alerts,
        "helloman_tasks": helloman_tasks,
        "helloman_task_counts": task_state_counts,
        "helloman_context": helloman_context,
        "other_events": other_events,
    }


def _build_sync_status(
    summary: Mapping[str, Any],
    events: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    gap_ids_by_source: dict[str, list[Any]] = {}
    for ev in events:
        detail = ev.get("detail")
        if isinstance(detail, Mapping) and detail.get("gap"):
            src = str(ev.get("source") or "")
            gap_ids_by_source.setdefault(src, []).append(ev.get("id") or ev.get("source_event_id"))

    cursor_items: list[dict[str, Any]] = []
    for raw_cursor in summary.get("sync_cursors", []) or []:
        src = str(raw_cursor.get("source") or "")
        status = str(raw_cursor.get("status") or "unknown")
        err = raw_cursor.get("error_message")
        gap_ids = gap_ids_by_source.get(src, [])
        has_gap = status != "ok" or bool(err) or bool(gap_ids)
        cursor_items.append(
            {
                "source": src,
                "cursor": raw_cursor.get("cursor"),
                "last_success_at": raw_cursor.get("last_success_at"),
                "status": status,
                "error_message": err,
                "has_gap": has_gap,
                "gap_event_ids": gap_ids,
            }
        )

    gap_sources = sorted(
        {item["source"] for item in cursor_items if item["has_gap"]}
        | {src for src, ids in gap_ids_by_source.items() if ids}
    )
    healthy = all(not item["has_gap"] and item["status"] == "ok" for item in cursor_items) and not gap_sources
    return {
        "healthy": healthy,
        "has_gaps": bool(gap_sources),
        "gap_sources": gap_sources,
        "cursors": cursor_items,
    }


def _compute_data_as_of(
    events: Sequence[dict[str, Any]],
    cursors: Sequence[dict[str, Any]],
    fallback_iso: str,
) -> str:
    candidates: list[tuple[datetime, str]] = []
    for ev in events:
        raw_ts = ev.get("occurred_at") or ev.get("created_at")
        parsed = _parse_iso_dt(raw_ts)
        if parsed is not None:
            candidates.append((parsed, parsed.astimezone(timezone.utc).isoformat()))
    for cursor in cursors:
        raw_ts = cursor.get("last_success_at")
        parsed = _parse_iso_dt(raw_ts)
        if parsed is not None:
            candidates.append((parsed, parsed.astimezone(timezone.utc).isoformat()))
    if not candidates:
        return fallback_iso
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]


def _format_event_citation(ev: Mapping[str, Any]) -> str:
    ev_id = ev.get("id")
    src_ev_id = ev.get("source_event_id")
    if ev_id is not None and src_ev_id:
        return f"[event:{ev_id} ({src_ev_id})]"
    if ev_id is not None:
        return f"[event:{ev_id}]"
    if src_ev_id:
        return f"[event:{src_ev_id}]"
    return "[event:unknown]"


def _render_deterministic_draft(
    *,
    date_from: date | None,
    date_to: date | None,
    timezone_name: str,
    data_as_of: str,
    sources: Sequence[str],
    summary: Mapping[str, Any],
    highlights: Mapping[str, Any],
    sync_status: Mapping[str, Any],
    memories: Sequence[Mapping[str, Any]],
    memories_status: str,
    memory_error: str | None,
) -> str:
    period_label = f"{date_from.isoformat() if date_from else '*'} .. {date_to.isoformat() if date_to else '*'}"
    lines: list[str] = [
        f"# 周期复盘草案 ({period_label})",
        "",
        f"- 时区: `{timezone_name}`",
        f"- 数据截至 (data_as_of): `{data_as_of}`",
        f"- 覆盖来源: {', '.join(sources) if sources else '无'}",
        f"- 事件总数: {summary.get('total', 0)}",
        "",
        "## 事件统计",
    ]

    by_source = summary.get("by_source") or {}
    if by_source:
        lines.append("- 按来源: " + ", ".join(f"`{k}`={v}" for k, v in sorted(by_source.items())))
    else:
        lines.append("- 按来源: 暂无事件")

    by_level = summary.get("by_level") or {}
    if by_level:
        lines.append("- 按级别: " + ", ".join(f"`{k}`={v}" for k, v in sorted(by_level.items())))

    lines.extend(["", "## stock-web 告警摘要"])
    stock_alerts = highlights.get("stock_alerts") or []
    if stock_alerts:
        for ev in stock_alerts[:15]:
            lines.append(
                f"- [{ev.get('level', 'info')}] {ev.get('occurred_at', '')} {ev.get('summary', '')} {_format_event_citation(ev)}"
            )
    else:
        lines.append("- 本周期暂无 stock-web 告警。")

    lines.extend(["", "## 人生 Online (helloman) 任务与上下文"])
    task_counts = highlights.get("helloman_task_counts") or {}
    if task_counts:
        lines.append(
            "- 任务状态计数: " + ", ".join(f"`{k}`={v}" for k, v in sorted(task_counts.items()))
        )
    helloman_items = [*(highlights.get("helloman_tasks") or []), *(highlights.get("helloman_context") or [])]
    if helloman_items:
        for ev in helloman_items[:15]:
            lines.append(
                f"- ({ev.get('event_type', '')}) {ev.get('occurred_at', '')} {ev.get('summary', '')} {_format_event_citation(ev)}"
            )
    else:
        lines.append("- 本周期暂无 helloman 任务或上下文事件。")

    other_events = highlights.get("other_events") or []
    if other_events:
        lines.extend(["", "## 其他来源动态"])
        for ev in other_events[:15]:
            lines.append(
                f"- [{ev.get('source', '')}/{ev.get('event_type', '')}] {ev.get('occurred_at', '')} {ev.get('summary', '')} {_format_event_citation(ev)}"
            )

    lines.extend(["", "## 长期原则与记忆 (Nowledge Mem)"])
    if memories_status == "ok" and memories:
        for mem in memories:
            mid = mem.get("memory_id") or "unknown"
            title = mem.get("title")
            content = str(mem.get("content") or "").strip()
            label = f"{title}: {content}" if title else content
            lines.append(f"- {label} [memory:{mid}]")
    elif memories_status == "error":
        lines.append(f"- 记忆检索不可用（已降级跳过）: `{memory_error}`")
    elif memories_status == "not_configured":
        lines.append("- 未配置 Nowledge Mem。")
    else:
        lines.append("- 未检索到匹配规则或记忆。")

    lines.extend(["", "## 同步状态与缺口"])
    cursors = sync_status.get("cursors") or []
    if cursors:
        for c in cursors:
            gap_note = " [存在缺口/异常]" if c.get("has_gap") else ""
            err_note = f" error=`{c['error_message']}`" if c.get("error_message") else ""
            lines.append(
                f"- `{c.get('source')}`: status=`{c.get('status')}`, last_success_at=`{c.get('last_success_at')}`{gap_note}{err_note}"
            )
    else:
        lines.append("- 暂无同步游标记录。")

    return "\n".join(lines)


async def build_structured_review(
    db: ReviewDatabaseProtocol,
    principal: Principal,
    zone: ZoneInfo | str,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    source: str | None = None,
    nowledge_client: NowledgeSearchProtocol | None = None,
    memory_query: str = "原则 规则 目标",
    memory_space: str | None = None,
    memory_limit: int = 10,
    max_events: int = 50,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Assemble deterministic structured review statistics, highlights, sync status, citations, and Markdown draft."""
    if max_events < 0:
        raise ValueError("max_events must be non-negative")

    tz = _to_zone(zone)
    generated_at = _utc_iso(now)

    summary = db.summarize_events(
        allowed_sources=principal.allowed_read_sources,
        zone=tz,
        source=source,
        date_from=date_from,
        date_to=date_to,
        allowed_privacy_levels=principal.allowed_privacy_levels,
    )

    if max_events == 0:
        serialized_events: list[dict[str, Any]] = []
        event_privacy_levels: list[str] = []
    else:
        events_page = db.query_events(
            allowed_sources=principal.allowed_read_sources,
            zone=tz,
            source=source,
            date_from=date_from,
            date_to=date_to,
            limit=max_events,
            offset=0,
            allowed_privacy_levels=principal.allowed_privacy_levels,
        )
        raw_events = events_page.get("items", [])
        event_privacy_levels = [ev.privacy_level for ev in raw_events]
        serialized_events = [sanitize_event_fields(ev, principal.allowed_event_fields)
                             for ev in raw_events]

    highlights = _split_highlights(serialized_events)
    sync_status = _build_sync_status(summary, serialized_events)

    memories: list[dict[str, Any]] = []
    memories_status = "not_configured"
    memory_error: str | None = None
    working_memory: dict[str, Any] | None = None
    recent_threads: list[dict[str, Any]] = []
    if nowledge_client is not None:
        try:
            raw_memories = await _maybe_await(
                nowledge_client.search_memories(
                    query=memory_query,
                    space=memory_space,
                    limit=memory_limit,
                )
            )
            memories = [dict(m) for m in (raw_memories or [])]
            memories_status = "ok"
        except Exception as exc:
            logger.warning("Nowledge Mem search failed during review build: %s", exc)
            memories = []
            memories_status = "error"
            memory_error = f"{type(exc).__name__}: {exc}"
        if hasattr(nowledge_client, "get_working_memory"):
            try:
                working_memory = await _maybe_await(
                    nowledge_client.get_working_memory(space=memory_space)
                )
            except Exception as exc:
                logger.warning("Nowledge Mem working memory fetch failed: %s", exc)
        if hasattr(nowledge_client, "list_threads"):
            try:
                raw_threads = await _maybe_await(
                    nowledge_client.list_threads(space=memory_space, limit=5)
                )
                recent_threads = [dict(t) for t in (raw_threads or [])]
            except Exception as exc:
                logger.warning("Nowledge Mem thread list failed: %s", exc)

    sources = sorted((summary.get("by_source") or {}).keys())
    data_as_of = _compute_data_as_of(
        serialized_events,
        sync_status.get("cursors", []),
        generated_at,
    )

    citations = {
        "data_as_of": data_as_of,
        "sources": sources,
        "events": [
            {
                "id": ev.get("id"),
                "source": ev.get("source"),
                "source_event_id": ev.get("source_event_id"),
                "event_type": ev.get("event_type"),
                "occurred_at": ev.get("occurred_at"),
            }
            for ev in serialized_events
        ],
        "event_ids": [ev.get("id") for ev in serialized_events if ev.get("id") is not None],
        "memories": [
            {
                "memory_id": mem.get("memory_id"),
                "title": mem.get("title"),
                "space": mem.get("space"),
                "updated_at": mem.get("updated_at"),
            }
            for mem in memories
        ],
        "memory_ids": [mem.get("memory_id") for mem in memories if mem.get("memory_id") is not None],
    }

    draft = _render_deterministic_draft(
        date_from=date_from,
        date_to=date_to,
        timezone_name=tz.key,
        data_as_of=data_as_of,
        sources=sources,
        summary=summary,
        highlights=highlights,
        sync_status=sync_status,
        memories=memories,
        memories_status=memories_status,
        memory_error=memory_error,
    )

    return {
        "timezone": tz.key,
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
        "generated_at": generated_at,
        "data_as_of": data_as_of,
        "sources": sources,
        "summary": summary,
        "highlights": highlights,
        "events": serialized_events,
        "_event_privacy_levels": event_privacy_levels,
        "sync_status": sync_status,
        "memories": memories,
        "memories_status": memories_status,
        "memory_error": memory_error,
        "working_memory": working_memory,
        "recent_threads": recent_threads,
        "citations": citations,
        "draft": draft,
    }


def _read_attr_or_key(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _resolve_alias_policy(
    ai_gateway: Any,
    principal: Principal,
    model_alias: str,
    override_sources: Sequence[str] | None,
    override_fields: Sequence[str] | None,
) -> tuple[list[str], list[str]]:
    alias_cfg: Any = None
    get_auth_alias = getattr(ai_gateway, "get_authorized_alias", None)
    if callable(get_auth_alias):
        alias_cfg = get_auth_alias(principal, model_alias)

    if alias_cfg is None:
        for method_name in ("get_alias_config", "get_alias"):
            getter = getattr(ai_gateway, method_name, None)
            if callable(getter):
                alias_cfg = getter(model_alias)
                break

    if alias_cfg is None:
        aliases_map = getattr(ai_gateway, "aliases", None) or getattr(ai_gateway, "_aliases", None)
        if isinstance(aliases_map, Mapping):
            alias_cfg = aliases_map.get(model_alias)

    if alias_cfg is None:
        list_models = getattr(ai_gateway, "list_models", None)
        if callable(list_models):
            models_resp = list_models(principal)
            if isinstance(models_resp, Mapping):
                for item in models_resp.get("data", []) or []:
                    if isinstance(item, Mapping) and item.get("id") == model_alias:
                        alias_cfg = item
                        break

    raw_sources = override_sources
    if raw_sources is None and alias_cfg is not None:
        raw_sources = _read_attr_or_key(alias_cfg, "allowed_sources")
    if raw_sources is None:
        raw_sources = sorted(principal.allowed_read_sources)

    raw_fields = override_fields
    if raw_fields is None and alias_cfg is not None:
        raw_fields = _read_attr_or_key(alias_cfg, "allowed_fields")
    if raw_fields is None:
        raw_fields = list(DEFAULT_ALLOWED_FIELDS)

    alias_sources = [str(s) for s in raw_sources if str(s)]
    if "*" in principal.allowed_read_sources:
        effective_sources = alias_sources
    elif "*" in alias_sources:
        effective_sources = sorted(principal.allowed_read_sources)
    else:
        effective_sources = [s for s in alias_sources if s in principal.allowed_read_sources]

    effective_fields = [str(f) for f in raw_fields if str(f)]
    return effective_sources, effective_fields


def _intersect_event_fields(alias_fields: Sequence[str], caller_fields: Sequence[str]) -> list[str]:
    """Intersect model and caller field grants, expanding broad detail grants safely."""
    caller = set(map(str, caller_fields))
    if "*" in caller:
        return list(dict.fromkeys(alias_fields))
    result = []
    for field in alias_fields:
        if not field.startswith("detail"):
            if field in caller:
                result.append(field)
        elif field == "detail":
            if "detail" in caller:
                result.append(field)
            elif "detail.*" not in caller:
                result.extend(f for f in caller if f.startswith("detail."))
            continue
        if field == "detail.*":
            if "detail" in caller or "detail.*" in caller:
                result.append(field)
            else:
                result.extend(f for f in caller_fields if f.startswith("detail.") and f != "detail.*")
            continue
        if field in caller or "detail" in caller or "detail.*" in caller:
            result.append(field)
        else:
            for grant in caller:
                if not grant.startswith("detail."):
                    continue
                if field.startswith(grant + "."):
                    result.append(field)
                elif grant.startswith(field + "."):
                    result.append(grant)
    return list(dict.fromkeys(result))


def _build_outbound_context(
    structured: Mapping[str, Any],
    sanitized_events: Sequence[dict[str, Any]],
    effective_sources: Sequence[str],
    allowed_memory_fields: Sequence[str] = ("memory_id", "title", "labels", "updated_at"),
) -> dict[str, Any]:
    allow_all = "*" in effective_sources
    allowed_set = set(effective_sources)

    raw_by_source = (structured.get("summary") or {}).get("by_source") or {}
    filtered_by_source = {
        src: cnt
        for src, cnt in raw_by_source.items()
        if allow_all or src in allowed_set
    }

    raw_cursors = (structured.get("sync_status") or {}).get("cursors") or []
    filtered_cursors = [
        c for c in raw_cursors if allow_all or c.get("source") in allowed_set
    ]

    memory_fields = set(allowed_memory_fields)
    sanitized_memories = [
        {key: value for key, value in mem.items() if key in memory_fields}
        for mem in structured.get("memories", [])
    ]
    ctx_payload: dict[str, Any] = {
        "timezone": structured.get("timezone"),
        "date_from": structured.get("date_from"),
        "date_to": structured.get("date_to"),
        "data_as_of": structured.get("data_as_of"),
        "sources": sorted(filtered_by_source.keys()),
        "event_counts_by_source": filtered_by_source,
        "sync_cursors": filtered_cursors,
        "events": list(sanitized_events),
        "memories": sanitized_memories,
    }
    if structured.get("recent_threads"):
        ctx_payload["recent_threads"] = [
            {
                "thread_id": t.get("thread_id"),
                "title": t.get("title"),
                "source": t.get("source"),
                "updated_at": t.get("updated_at"),
            }
            for t in structured["recent_threads"]
        ]
    wm = structured.get("working_memory")
    if isinstance(wm, dict) and "content" in memory_fields and wm.get("content"):
        ctx_payload["working_memory"] = {
            "space": wm.get("space"),
            "updated_at": wm.get("updated_at"),
            "content": str(wm["content"])[:2000],
        }
    return ctx_payload


def _extract_ai_text(response: Any) -> str:
    if isinstance(response, str) and response.strip():
        return response.strip()
    if not isinstance(response, Mapping):
        raise ValueError("AI gateway returned non-mapping response")

    choices = response.get("choices")
    if isinstance(choices, Sequence) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            message = first.get("message")
            if isinstance(message, Mapping):
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
            text = first.get("text")
            if isinstance(text, str) and text.strip():
                return text.strip()

    direct_content = response.get("content")
    if isinstance(direct_content, str) and direct_content.strip():
        return direct_content.strip()

    raise ValueError("AI gateway response contained no completion text")


def _extract_tool_calls(response: Any) -> list[dict[str, Any]]:
    if not isinstance(response, Mapping):
        return []
    choices = response.get("choices")
    if not isinstance(choices, Sequence) or not choices:
        return []
    first = choices[0]
    if not isinstance(first, Mapping):
        return []
    message = first.get("message")
    if not isinstance(message, Mapping):
        return []
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    return [dict(c) for c in raw_calls if isinstance(c, Mapping)]


async def generate_review_report(
    db: ReviewDatabaseProtocol,
    principal: Principal,
    zone: ZoneInfo | str,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    source: str | None = None,
    nowledge_client: NowledgeSearchProtocol | None = None,
    memory_query: str = "原则 规则 目标",
    memory_space: str | None = None,
    memory_limit: int = 10,
    max_events: int = 50,
    use_ai: bool = False,
    ai_gateway: AiGatewayProtocol | None = None,
    model_alias: str = "brief-default",
    allowed_sources: Sequence[str] | None = None,
    allowed_fields: Sequence[str] | None = None,
    now: datetime | None = None,
    external_mcp_proxy: Any = None,
    max_tool_rounds: int = 4,
    max_tool_calls: int = 10,
) -> dict[str, Any]:
    """Generate a structured review report, optionally enriched via AI with safe degradation."""
    structured = await build_structured_review(
        db,
        principal,
        zone,
        date_from=date_from,
        date_to=date_to,
        source=source,
        nowledge_client=nowledge_client,
        memory_query=memory_query,
        memory_space=memory_space,
        memory_limit=memory_limit,
        max_events=max_events,
        now=now,
    )
    event_privacy_levels = structured.pop("_event_privacy_levels", {})

    if not use_ai:
        return {
            **structured,
            "ai_used": False,
            "degraded": False,
            "degrade_reason": None,
            "model_alias": None,
            "outbound_policy": None,
        }

    if ai_gateway is None:
        return {
            **structured,
            "fallback_draft": structured["draft"],
            "ai_used": False,
            "degraded": True,
            "degrade_reason": "AI gateway is not configured",
            "model_alias": model_alias,
            "outbound_policy": None,
        }

    outbound_policy: dict[str, Any] | None = None
    try:
        effective_sources, effective_fields = _resolve_alias_policy(
            ai_gateway,
            principal,
            model_alias,
            allowed_sources,
            allowed_fields,
        )
        effective_fields = _intersect_event_fields(effective_fields, principal.allowed_event_fields)
        raw_events = structured["events"]
        sanitized_events = sanitize_events_for_model(
            raw_events,
            effective_sources,
            effective_fields,
        )
        outbound_policy = {
            "model_alias": model_alias,
            "allowed_sources": effective_sources,
            "allowed_fields": effective_fields,
            "total_events_considered": len(raw_events),
            "sent_event_count": len(sanitized_events),
            "filtered_out_event_count": len(raw_events) - len(sanitized_events),
        }

        alias_configs = getattr(ai_gateway, "_aliases", {})
        alias_config = alias_configs.get(model_alias) if isinstance(alias_configs, Mapping) else None
        locality = getattr(alias_config, "locality", "cloud")
        restricted_levels = {"sensitive", "secret"}
        allowed_source_set = set(effective_sources)
        restricted_events = [
            (ev, event_privacy_levels[index]) for index, ev in enumerate(structured["events"])
            if index < len(event_privacy_levels) and event_privacy_levels[index] in restricted_levels
            and ("*" in allowed_source_set or ev.get("source") in allowed_source_set)
        ]
        if restricted_events and locality != "local":
            raise PermissionError("Restricted events require an explicitly local AI model alias")
        allowed_memory_fields = getattr(alias_config, "allowed_memory_fields", ["memory_id", "title", "labels", "updated_at"])
        outbound_policy["allowed_memory_fields"] = list(allowed_memory_fields)
        outbound_policy["locality"] = locality

        outbound_context = _build_outbound_context(
            structured,
            sanitized_events,
            effective_sources,
            allowed_memory_fields,
        )
        privacy_rank = {"public": 0, "internal": 1, "personal": 2, "sensitive": 3, "secret": 4}
        selected_privacy = [
            event_privacy_levels[index] if index < len(event_privacy_levels) else "personal"
            for index, ev in enumerate(structured["events"])
            if "*" in allowed_source_set or ev.get("source") in allowed_source_set
        ]
        outbound_privacy_level = max(selected_privacy, key=lambda level: privacy_rank.get(level, 2), default="public")
        openai_tools: list[dict[str, Any]] = []
        if external_mcp_proxy is not None and principal.has_scope("mcp:read"):
            for srv_name in list(getattr(external_mcp_proxy, "servers", {}).keys()):
                try:
                    await _maybe_await(external_mcp_proxy.list_tools(srv_name))
                except Exception as exc:
                    logger.warning("External MCP tools/list skipped for %s: %s", srv_name, exc)
            openai_tools = external_mcp_proxy.get_openai_tools()

        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "You are a personal review assistant. Generate a concise Markdown review draft "
                    "strictly grounded in the provided JSON context. Cite exact event identifiers "
                    "(id/source_event_id) and memory_id values, highlight stock-web alerts, helloman "
                    "task status, long-term rules, and any sync gaps."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(outbound_context, ensure_ascii=False),
            },
        ]
        tool_trace: list[dict[str, Any]] = []
        response: Any = None
        if openai_tools:
            calls_used = 0
            for _ in range(max(1, max_tool_rounds)):
                payload = {
                    "model": model_alias,
                    "zzhuan_privacy_level": outbound_privacy_level,
                    "messages": messages,
                    "tools": openai_tools,
                    "tool_choice": "auto",
                }
                response = await _maybe_await(
                    ai_gateway.chat_completions(principal, payload, stream=False)
                )
                tool_calls = _extract_tool_calls(response)
                if not tool_calls or calls_used >= max_tool_calls:
                    break
                assistant_msg = dict(((response.get("choices") or [{}])[0]).get("message") or {})
                messages.append(assistant_msg)
                for tc in tool_calls:
                    if calls_used >= max_tool_calls:
                        break
                    fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
                    fn_name = str(fn.get("name") or "")
                    parsed = external_mcp_proxy.parse_openai_tool_name(fn_name)
                    if parsed is None:
                        continue
                    srv_name, tool_name = parsed
                    try:
                        raw_args = fn.get("arguments") or "{}"
                        args_dict = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except Exception:
                        args_dict = {}
                    try:
                        tool_res = await _maybe_await(
                            external_mcp_proxy.call(
                                server_name=srv_name,
                                tool_name=tool_name,
                                arguments=args_dict,
                                principal=principal,
                            )
                        )
                        tool_trace.append({"server": srv_name, "tool": tool_name, "ok": True})
                    except Exception as exc:
                        tool_res = {"error": str(exc)}
                        tool_trace.append({"server": srv_name, "tool": tool_name, "ok": False, "error": str(exc)})
                    calls_used += 1
                    messages.append({
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or f"call_{calls_used}"),
                        "content": json.dumps(tool_res, ensure_ascii=False, default=str)[:4000],
                    })
            if _extract_tool_calls(response):
                response = await _maybe_await(
                    ai_gateway.chat_completions(
                        principal,
                        {
                            "model": model_alias,
                            "zzhuan_privacy_level": outbound_privacy_level,
                            "messages": messages,
                        },
                        stream=False,
                    )
                )
        else:
            payload = {
                "model": model_alias,
                "zzhuan_privacy_level": outbound_privacy_level,
                "messages": messages,
            }
            response = await _maybe_await(
                ai_gateway.chat_completions(principal, payload, stream=False)
            )
        ai_draft = _extract_ai_text(response)
        return {
            **structured,
            "draft": ai_draft,
            "fallback_draft": structured["draft"],
            "ai_used": True,
            "degraded": False,
            "degrade_reason": None,
            "model_alias": model_alias,
            "outbound_policy": outbound_policy,
            "mcp_tool_calls": tool_trace,
            "ai_model": response.get("model") if isinstance(response, dict) else None,
            "ai_usage": response.get("usage") if isinstance(response, dict) else None,
        }
    except Exception as exc:
        logger.warning(
            "AI review generation failed for alias %s; degrading to structured draft: %s",
            model_alias,
            exc,
        )
        return {
            **structured,
            "fallback_draft": structured["draft"],
            "ai_used": False,
            "degraded": True,
            "degrade_reason": f"{type(exc).__name__}: {exc}",
            "model_alias": model_alias,
            "outbound_policy": outbound_policy,
        }


async def distill_review_to_nowledge(
    nowledge_client: Any,
    report: dict[str, Any],
    *,
    space: str | None = None,
    operation_id: str | None = None,
) -> dict[str, Any] | None:
    """Persist a generated review summary back to Nowledge Mem with idempotency."""
    if nowledge_client is None or not hasattr(nowledge_client, "create_memory"):
        return None
    draft = str(report.get("draft") or "").strip()
    if not draft:
        return None
    date_from = report.get("date_from") or ""
    date_to = report.get("date_to") or ""
    title = f"zZhuan Review ({date_from}..{date_to})" if date_from or date_to else "zZhuan Review"
    if hasattr(nowledge_client, "search_memories"):
        try:
            existing = await _maybe_await(
                nowledge_client.search_memories(query=title, space=space, limit=3)
            )
            for item in existing or []:
                if isinstance(item, Mapping) and str(item.get("title") or "") == title:
                    return {
                        "skipped": True,
                        "reason": "duplicate_title",
                        "memory_id": item.get("memory_id"),
                    }
        except Exception as exc:
            logger.warning("Pre-distill duplicate check failed: %s", exc)
    try:
        return await _maybe_await(
            nowledge_client.create_memory(
                content=draft[:30000],
                title=title,
                unit_type="learning",
                labels=["zzhuan-review", "auto-distill"],
                importance=0.7,
                space=space,
                operation_id=operation_id,
            )
        )
    except Exception as exc:
        logger.warning("Failed to distill review to Nowledge Mem: %s", exc)
        return None
