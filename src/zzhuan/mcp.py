from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from zzhuan.auth import Principal, get_current_principal
from zzhuan.governance import sanitize_event_fields
from zzhuan.config import Settings
from zzhuan.nowledge import UpstreamHTTPError, UpstreamTimeoutError
from zzhuan.snapshot_access import query_authorized_snapshots
from zzhuan.external_mcp import ExternalMcpError, ExternalMcpProxy

MCP_PROTOCOL_VERSION = "2025-11-25"
MCP_SESSION_HEADER = "Mcp-Session-Id"


class IdempotencyConflictError(Exception):
    """Raised when an operation_id is reused with different arguments."""


class McpToolParamError(Exception):
    """Raised when tool arguments fail validation."""


class McpUpstreamUnavailableError(Exception):
    """Raised when a required upstream client is not configured or fails."""


@runtime_checkable
class DatabaseProtocol(Protocol):
    """Minimal hub DB interface required by MCP read tools."""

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
    def search_events(self, query: str, **kwargs: Any) -> dict[str, Any]: ...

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

    def query_related_events(self, **kwargs: Any) -> dict[str, Any]: ...

    def aggregate_event_volume(self, **kwargs: Any) -> dict[str, Any]: ...

    @property
    def snapshot_store(self) -> Any: ...


@runtime_checkable
class NowledgeMemClientProtocol(Protocol):
    """Protocol for Nowledge Mem search and creation."""

    async def search_memories(
        self,
        query: str,
        space: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]: ...

    async def create_memory(
        self,
        content: str,
        title: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        space: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class HellomanQuestClientProtocol(Protocol):
    """Protocol for dispatching quests to Helloman."""

    async def dispatch_quest(
        self,
        title: str,
        description: str = "",
        priority: str = "normal",
        operation_id: str | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class IdempotencyStoreProtocol(Protocol):
    """Protocol for idempotent write execution."""

    async def execute_idempotent_op(
        self,
        *,
        operation_id: str,
        op_type: str,
        payload_hash: str,
        runner: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]: ...


@dataclass
class _IdempotencyRecord:
    op_type: str
    payload_hash: str
    result: dict[str, Any]


class InMemoryIdempotencyStore:
    """Default in-memory idempotency store implementing execute_idempotent_op."""

    def __init__(self) -> None:
        self._records: dict[str, _IdempotencyRecord] = {}
        self._lock = asyncio.Lock()

    async def execute_idempotent_op(
        self,
        *,
        operation_id: str,
        op_type: str,
        payload_hash: str,
        runner: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        async with self._lock:
            existing = self._records.get(operation_id)
            if existing is not None:
                if existing.op_type != op_type or existing.payload_hash != payload_hash:
                    raise IdempotencyConflictError(
                        f"operation_id '{operation_id}' was already used with different arguments"
                    )
                return {**existing.result, "deduplicated": True}

            result = await runner()
            self._records[operation_id] = _IdempotencyRecord(
                op_type=op_type,
                payload_hash=payload_hash,
                result=dict(result),
            )
            return {**result, "deduplicated": False}


@dataclass
class McpSession:
    """State for a Streamable HTTP MCP session."""

    session_id: str
    principal_name: str
    protocol_version: str = MCP_PROTOCOL_VERSION
    initialized: bool = False
    created_at: str = field(default_factory=lambda: _utc_now_iso())


@dataclass
class McpContext:
    """Decoupled dependency container for the MCP handler."""

    db: DatabaseProtocol
    settings: Settings
    nowledge_client: NowledgeMemClientProtocol | None = None
    quest_client: HellomanQuestClientProtocol | None = None
    stock_position_client_factory: Callable[[], Any] | None = None
    idempotency_store: IdempotencyStoreProtocol | None = None
    external_mcp_proxy: ExternalMcpProxy | None = None
    sessions: dict[str, McpSession] = field(default_factory=dict)
    _fallback_store: InMemoryIdempotencyStore = field(
        default_factory=InMemoryIdempotencyStore,
        repr=False,
    )

    def resolve_idempotency_store(self) -> IdempotencyStoreProtocol:
        if self.idempotency_store is not None:
            return self.idempotency_store
        if isinstance(self.db, IdempotencyStoreProtocol):
            return self.db
        return self._fallback_store


ToolHandler = Callable[[McpContext, Principal, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ToolDefinition:
    """Registered MCP tool with explicit authorization scope."""

    name: str
    description: str
    required_scope: str
    input_schema: dict[str, Any]
    handler: ToolHandler

    def to_mcp_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {"requiredScope": self.required_scope},
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _compute_payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_optional_date(value: Any, field_name: str) -> date | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise McpToolParamError(f"'{field_name}' must be an ISO date string (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise McpToolParamError(f"'{field_name}' must be a valid YYYY-MM-DD date") from exc


def _parse_int(value: Any, field_name: str, *, default: int, minimum: int, maximum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise McpToolParamError(f"'{field_name}' must be an integer")
    return max(minimum, min(maximum, value))


def _require_non_empty_str(args: dict[str, Any], field_name: str) -> str:
    value = args.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise McpToolParamError(f"'{field_name}' must be a non-empty string")
    return value.strip()


def _require_write_confirmation(args: dict[str, Any]) -> str:
    operation_id = _require_non_empty_str(args, "operation_id")
    if args.get("confirmed") is not True:
        raise McpToolParamError("Write tools require 'confirmed: true'")
    return operation_id


def _serialize_event(item: Any, allowed_fields: Any = ("*",)) -> dict[str, Any]:
    if hasattr(item, "model_dump"):
        return sanitize_event_fields(item, allowed_fields)
    if isinstance(item, dict):
        return sanitize_event_fields(item, allowed_fields)
    return dict(vars(item))


async def _tool_query_events(
    ctx: McpContext,
    principal: Principal,
    args: dict[str, Any],
) -> dict[str, Any]:
    date_from = _parse_optional_date(args.get("date_from"), "date_from")
    date_to = _parse_optional_date(args.get("date_to"), "date_to")
    limit = _parse_int(args.get("limit"), "limit", default=50, minimum=1, maximum=200)
    offset = _parse_int(args.get("offset"), "offset", default=0, minimum=0, maximum=100_000)

    source = args.get("source")
    event_type = args.get("event_type")
    level = args.get("level")

    result = ctx.db.query_events(
        allowed_sources=principal.allowed_read_sources,
        zone=ctx.settings.zone,
        source=str(source) if source is not None else None,
        event_type=str(event_type) if event_type is not None else None,
        level=str(level) if level is not None else None,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
        allowed_privacy_levels=principal.allowed_privacy_levels,
    )
    return {
        "items": [_serialize_event(ev, principal.allowed_event_fields) for ev in result.get("items", [])],
        "total": result.get("total", 0),
        "limit": result.get("limit", limit),
        "offset": result.get("offset", offset),
        "has_more": result.get("has_more", False),
        "next_offset": result.get("next_offset"),
        "fetched_at": _utc_now_iso(),
    }


async def _tool_query_snapshots(ctx: McpContext, principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
    limit = _parse_int(args.get("limit"), "limit", default=50, minimum=1, maximum=200)
    offset = _parse_int(args.get("offset"), "offset", default=0, minimum=0, maximum=100_000)
    source = args.get("source")
    entity_type = args.get("entity_type")
    return query_authorized_snapshots(
        ctx.db.snapshot_store, principal,
        source=str(source) if source is not None else None,
        entity_type=str(entity_type) if entity_type is not None else None,
        limit=limit, offset=offset,
    )


async def _tool_query_related_events(ctx: McpContext, principal: Principal,
                                    args: dict[str, Any]) -> dict[str, Any]:
    correlation_id = args.get("correlation_id")
    cause_event_id = args.get("cause_event_id")
    entity_type = args.get("entity_type")
    entity_id = args.get("entity_id")
    if not any((correlation_id, cause_event_id, entity_type, entity_id)):
        raise McpToolParamError("At least one relation or entity filter is required")
    result = ctx.db.query_related_events(
        allowed_sources=principal.allowed_read_sources,
        allowed_privacy_levels=principal.allowed_privacy_levels,
        zone=ctx.settings.zone,
        correlation_id=str(correlation_id) if correlation_id is not None else None,
        cause_event_id=str(cause_event_id) if cause_event_id is not None else None,
        entity_type=str(entity_type) if entity_type is not None else None,
        entity_id=str(entity_id) if entity_id is not None else None,
        date_from=_parse_optional_date(args.get("date_from"), "date_from"),
        date_to=_parse_optional_date(args.get("date_to"), "date_to"),
        limit=_parse_int(args.get("limit"), "limit", default=50, minimum=1, maximum=200),
        offset=_parse_int(args.get("offset"), "offset", default=0, minimum=0, maximum=100_000),
    )
    result["items"] = [_serialize_event(item) for item in result["items"]]
    return result


async def _tool_search_events(ctx: McpContext, principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
    if "*" not in principal.allowed_event_fields and "summary" not in principal.allowed_event_fields:
        return {"items": [], "total": 0, "limit": 50, "offset": 0,
                "has_more": False, "next_offset": None}
    date_from = _parse_optional_date(args.get("date_from"), "date_from")
    date_to = _parse_optional_date(args.get("date_to"), "date_to")
    limit = _parse_int(args.get("limit"), "limit", default=50, minimum=1, maximum=200)
    offset = _parse_int(args.get("offset"), "offset", default=0, minimum=0, maximum=100_000)
    result = ctx.db.search_events(
        _require_non_empty_str(args, "query"),
        allowed_sources=principal.allowed_read_sources,
        allowed_privacy_levels=principal.allowed_privacy_levels,
        zone=ctx.settings.zone,
        source=str(args["source"]) if args.get("source") is not None else None,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )
    result["items"] = [_serialize_event(item, principal.allowed_event_fields)
                        for item in result.get("items", [])]
    return result


async def _tool_event_volume(ctx: McpContext, principal: Principal,
                             args: dict[str, Any]) -> dict[str, Any]:
    grain = args.get("grain", "day")
    if grain not in {"hour", "day"}:
        raise McpToolParamError("grain must be 'hour' or 'day'")
    source = args.get("source")
    if source is not None and not principal.can_read_source(str(source)):
        return {"timezone": ctx.settings.zone.key, "grain": grain, "total": 0, "buckets": []}
    return ctx.db.aggregate_event_volume(
        allowed_sources=principal.allowed_read_sources,
        allowed_privacy_levels=principal.allowed_privacy_levels,
        zone=ctx.settings.zone, grain=grain,
        source=str(source) if source is not None else None,
        date_from=_parse_optional_date(args.get("date_from"), "date_from"),
        date_to=_parse_optional_date(args.get("date_to"), "date_to"),
    )


async def _tool_list_helloman_tasks(
    ctx: McpContext,
    principal: Principal,
    args: dict[str, Any],
) -> dict[str, Any]:
    date_from = _parse_optional_date(args.get("date_from"), "date_from")
    date_to = _parse_optional_date(args.get("date_to"), "date_to")
    limit = _parse_int(args.get("limit"), "limit", default=50, minimum=1, maximum=200)
    offset = _parse_int(args.get("offset"), "offset", default=0, minimum=0, maximum=100_000)
    event_type = args.get("event_type")

    result = ctx.db.query_events(
        allowed_sources=principal.allowed_read_sources,
        zone=ctx.settings.zone,
        source="helloman",
        event_type=str(event_type) if event_type is not None else None,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
        allowed_privacy_levels=principal.allowed_privacy_levels,
    )
    items = [_serialize_event(ev, principal.allowed_event_fields) for ev in result.get("items", [])]
    return {
        "source": "helloman",
        "items": items,
        "total": result.get("total", len(items)),
        "limit": result.get("limit", limit),
        "offset": result.get("offset", offset),
        "has_more": result.get("has_more", False),
        "next_offset": result.get("next_offset"),
        "fetched_at": _utc_now_iso(),
    }


async def _tool_search_memories(
    ctx: McpContext,
    principal: Principal,
    args: dict[str, Any],
) -> dict[str, Any]:
    del principal
    if ctx.nowledge_client is None:
        raise McpUpstreamUnavailableError("NowledgeMemClient is not configured")

    query = _require_non_empty_str(args, "query")
    space = args.get("space")
    limit = _parse_int(args.get("limit"), "limit", default=10, minimum=1, maximum=50)

    items = await ctx.nowledge_client.search_memories(
        query=query,
        space=str(space) if space is not None else None,
        limit=limit,
    )
    return {
        "query": query,
        "space": space,
        "items": items,
        "count": len(items),
        "fetched_at": _utc_now_iso(),
    }


async def _tool_get_review_context(
    ctx: McpContext,
    principal: Principal,
    args: dict[str, Any],
) -> dict[str, Any]:
    date_from = _parse_optional_date(args.get("date_from"), "date_from")
    date_to = _parse_optional_date(args.get("date_to"), "date_to")
    source = args.get("source")
    space = args.get("space")
    query_arg = args.get("query")
    task_limit = _parse_int(args.get("task_limit"), "task_limit", default=20, minimum=1, maximum=100)
    memory_limit = _parse_int(args.get("memory_limit"), "memory_limit", default=10, minimum=1, maximum=50)

    events_summary = ctx.db.summarize_events(
        allowed_sources=principal.allowed_read_sources,
        zone=ctx.settings.zone,
        source=str(source) if source is not None else None,
        date_from=date_from,
        date_to=date_to,
        allowed_privacy_levels=principal.allowed_privacy_levels,
    )

    helloman_res = ctx.db.query_events(
        allowed_sources=principal.allowed_read_sources,
        zone=ctx.settings.zone,
        source="helloman",
        date_from=date_from,
        date_to=date_to,
        limit=task_limit,
        offset=0,
        allowed_privacy_levels=principal.allowed_privacy_levels,
    )
    helloman_tasks = [_serialize_event(ev, principal.allowed_event_fields) for ev in helloman_res.get("items", [])]

    memories: list[dict[str, Any]] = []
    memories_status = "not_configured"
    effective_query = (
        str(query_arg).strip()
        if isinstance(query_arg, str) and query_arg.strip()
        else "review"
    )
    if ctx.nowledge_client is not None:
        try:
            memories = await ctx.nowledge_client.search_memories(
                query=effective_query,
                space=str(space) if space is not None else None,
                limit=memory_limit,
            )
            memories_status = "ok"
        except (UpstreamTimeoutError, UpstreamHTTPError) as exc:
            memories_status = f"error: {exc}"

    generated_at = _utc_now_iso()
    return {
        "generated_at": generated_at,
        "events_summary": events_summary,
        "helloman_tasks": helloman_tasks,
        "memories": memories,
        "memories_status": memories_status,
        "citations": {
            "generated_at": generated_at,
            "event_sources": sorted(events_summary.get("by_source", {}).keys()),
            "helloman_event_ids": [
                {
                    "id": item.get("id"),
                    "source_event_id": item.get("source_event_id"),
                    "occurred_at": item.get("occurred_at"),
                }
                for item in helloman_tasks
            ],
            "memory_ids": [
                {
                    "memory_id": item.get("memory_id"),
                    "updated_at": item.get("updated_at"),
                }
                for item in memories
            ],
        },
    }


async def _tool_dispatch_quest(
    ctx: McpContext,
    principal: Principal,
    args: dict[str, Any],
) -> dict[str, Any]:
    del principal
    if ctx.quest_client is None:
        raise McpUpstreamUnavailableError("HellomanQuestClient is not configured")

    operation_id = _require_write_confirmation(args)
    title = _require_non_empty_str(args, "title")
    description = str(args.get("description") or "")
    priority = str(args.get("priority") or "normal")

    payload_hash = _compute_payload_hash(
        {
            "title": title,
            "description": description,
            "priority": priority,
        }
    )
    store = ctx.resolve_idempotency_store()

    async def _runner() -> dict[str, Any]:
        try:
            res = await ctx.quest_client.dispatch_quest(
                title=title,
                description=description,
                priority=priority,
                operation_id=operation_id,
            )
            return {
                "status": "completed",
                "operation_id": operation_id,
                "quest_id": res.get("quest_id"),
                "raw": res.get("raw"),
            }
        except UpstreamTimeoutError as exc:
            return {
                "status": "pending_verification",
                "operation_id": operation_id,
                "quest_id": None,
                "error": str(exc),
            }

    return await store.execute_idempotent_op(
        operation_id=operation_id,
        op_type="dispatch_quest",
        payload_hash=payload_hash,
        runner=_runner,
    )


async def _tool_sync_stock_position(
    ctx: McpContext,
    principal: Principal,
    args: dict[str, Any],
) -> dict[str, Any]:
    if not principal.can_write_source("stock-web"):
        raise McpToolParamError("Caller is not allowed to write source 'stock-web'")
    operation_id = _require_write_confirmation(args)
    action = str(args.get("action") or "").strip()
    if action not in {"upsert", "remove"}:
        raise McpToolParamError("action must be 'upsert' or 'remove'")
    payload = args.get("payload")
    if not isinstance(payload, dict) or not payload.get("code"):
        raise McpToolParamError("payload must be an object with 'code'")
    from zzhuan.stock_web_integration import StockWebPositionClient, execute_stock_position_op

    client = (
        ctx.stock_position_client_factory()
        if ctx.stock_position_client_factory is not None
        else StockWebPositionClient(
            ctx.settings.stock_web.base_url,
            token=ctx.settings.stock_web.resolved_token(),
            access_client_id=ctx.settings.stock_web.resolved_access_client_id(),
            access_client_secret=ctx.settings.stock_web.resolved_access_client_secret(),
        )
    )
    if not client.base_url:
        raise McpUpstreamUnavailableError("stock_web.base_url is not configured")
    return await execute_stock_position_op(
        db=ctx.db,
        settings=ctx.settings,
        client=client,
        operation_id=operation_id,
        action=action,  # type: ignore[arg-type]
        payload=payload,
    )


async def _tool_save_memory(
    ctx: McpContext,
    principal: Principal,
    args: dict[str, Any],
) -> dict[str, Any]:
    del principal
    if ctx.nowledge_client is None:
        raise McpUpstreamUnavailableError("NowledgeMemClient is not configured")

    operation_id = _require_write_confirmation(args)
    content = _require_non_empty_str(args, "content")
    title = str(args["title"]) if args.get("title") is not None else None
    category = str(args["category"]) if args.get("category") is not None else None
    space = str(args["space"]) if args.get("space") is not None else None

    raw_tags = args.get("tags")
    tags: list[str] | None = None
    if raw_tags is not None:
        if not isinstance(raw_tags, list):
            raise McpToolParamError("'tags' must be a list of strings")
        tags = [str(t) for t in raw_tags]

    payload_hash = _compute_payload_hash(
        {
            "content": content,
            "title": title,
            "category": category,
            "tags": tags,
            "space": space,
        }
    )
    store = ctx.resolve_idempotency_store()

    async def _runner() -> dict[str, Any]:
        try:
            res = await ctx.nowledge_client.create_memory(
                content=content,
                title=title,
                category=category,
                tags=tags,
                space=space,
                operation_id=operation_id,
            )
            return {
                "status": "completed",
                "operation_id": operation_id,
                "memory_id": res.get("memory_id"),
                "raw": res.get("raw"),
            }
        except UpstreamTimeoutError as exc:
            return {
                "status": "pending_verification",
                "operation_id": operation_id,
                "memory_id": None,
                "error": str(exc),
            }

    return await store.execute_idempotent_op(
        operation_id=operation_id,
        op_type="save_memory",
        payload_hash=payload_hash,
        runner=_runner,
    )


async def _tool_call_external_mcp(ctx: McpContext, principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
    if ctx.external_mcp_proxy is None:
        raise McpUpstreamUnavailableError("No external MCP servers are configured")
    server = _require_non_empty_str(args, "server")
    tool = _require_non_empty_str(args, "tool")
    arguments = args.get("arguments", {})
    if not isinstance(arguments, dict):
        raise McpToolParamError("arguments must be an object")
    configured = next((item for item in ctx.settings.external_mcp_servers if item.name == server), None)
    if configured is None:
        raise McpToolParamError("external MCP server is not registered")
    is_write = tool in configured.write_tools
    if is_write:
        operation_id = _require_write_confirmation(args)
        store = ctx.resolve_idempotency_store()
        payload_hash = _compute_payload_hash({"server":server,"tool":tool,"arguments":arguments})
        async def run_write() -> dict[str, Any]:
            try:
                return await ctx.external_mcp_proxy.call(server_name=server, tool_name=tool,
                    arguments=arguments, principal=principal, confirmed=True, operation_id=operation_id)
            except ExternalMcpError as exc:
                raise McpUpstreamUnavailableError(str(exc)) from exc
        return await store.execute_idempotent_op(operation_id=operation_id,
            op_type=f"external_mcp:{server}:{tool}", payload_hash=payload_hash, runner=run_write)
    try:
        return await ctx.external_mcp_proxy.call(server_name=server, tool_name=tool,
            arguments=arguments, principal=principal)
    except ExternalMcpError as exc:
        raise McpUpstreamUnavailableError(str(exc)) from exc


TOOL_REGISTRY: dict[str, ToolDefinition] = {
    "search_events": ToolDefinition(
        name="search_events",
        description="Search event summaries with Chinese substring support and caller source/privacy filters.",
        required_scope="events:read",
        input_schema={"type":"object","required":["query"],"properties":{
            "query":{"type":"string","minLength":1,"maxLength":200},
            "source":{"type":"string"},"date_from":{"type":"string"},"date_to":{"type":"string"},
            "limit":{"type":"integer","minimum":1,"maximum":200,"default":50},
            "offset":{"type":"integer","minimum":0,"default":0},
        }},
        handler=_tool_search_events,
    ),
    "call_external_tool": ToolDefinition(
        name="call_external_tool",
        description="Call a tool registered on an external MCP server with per-tool access checks.",
        required_scope="events:read",
        input_schema={"type":"object","required":["server","tool"],"properties":{
            "server":{"type":"string"},"tool":{"type":"string"},"arguments":{"type":"object"},
            "confirmed":{"type":"boolean"},"operation_id":{"type":"string"},
        }},
        handler=_tool_call_external_mcp,
    ),
    "query_snapshots": ToolDefinition(
        name="query_snapshots",
        description="Query latest entity snapshots within the caller's authorized source and privacy grants.",
        required_scope="events:read",
        input_schema={"type": "object", "properties": {
            "source": {"type": "string"}, "entity_type": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        }},
        handler=_tool_query_snapshots,
    ),
    "query_related_events": ToolDefinition(
        name="query_related_events",
        description="Query related events by correlation, cause, entity, or date within authorized source and privacy grants.",
        required_scope="events:read",
        input_schema={"type": "object", "properties": {
            "correlation_id": {"type": "string"}, "cause_event_id": {"type": "string"},
            "entity_type": {"type": "string"}, "entity_id": {"type": "string"},
            "date_from": {"type": "string", "description": "YYYY-MM-DD"},
            "date_to": {"type": "string", "description": "YYYY-MM-DD"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        }},
        handler=_tool_query_related_events,
    ),
    "event_volume": ToolDefinition(
        name="event_volume",
        description="Count authorized events in local-time hourly or daily buckets.",
        required_scope="events:read",
        input_schema={"type": "object", "properties": {
            "grain": {"type": "string", "enum": ["hour", "day"], "default": "day"},
            "source": {"type": "string"}, "date_from": {"type": "string"},
            "date_to": {"type": "string"},
        }},
        handler=_tool_event_volume,
    ),
    "query_events": ToolDefinition(
        name="query_events",
        description="Query hub events within the caller's authorized read sources.",
        required_scope="events:read",
        input_schema={
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "event_type": {"type": "string"},
                "level": {"type": "string"},
                "date_from": {"type": "string", "description": "YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "YYYY-MM-DD"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
        handler=_tool_query_events,
    ),
    "get_review_context": ToolDefinition(
        name="get_review_context",
        description="Combine hub events summary, helloman tasks/quests, and Nowledge Mem search results.",
        required_scope="events:read",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "source": {"type": "string"},
                "space": {"type": "string"},
                "date_from": {"type": "string", "description": "YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "YYYY-MM-DD"},
                "task_limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "memory_limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
        },
        handler=_tool_get_review_context,
    ),
    "list_helloman_tasks": ToolDefinition(
        name="list_helloman_tasks",
        description="List helloman tasks and quests from the hub DB within authorized read sources.",
        required_scope="events:read",
        input_schema={
            "type": "object",
            "properties": {
                "event_type": {"type": "string"},
                "date_from": {"type": "string", "description": "YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "YYYY-MM-DD"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
        handler=_tool_list_helloman_tasks,
    ),
    "search_memories": ToolDefinition(
        name="search_memories",
        description="Search Nowledge Mem memories.",
        required_scope="events:read",
        input_schema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "space": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
        },
        handler=_tool_search_memories,
    ),
    "dispatch_quest": ToolDefinition(
        name="dispatch_quest",
        description="Idempotently dispatch a confirmed Quest to Helloman.",
        required_scope="mcp:write",
        input_schema={
            "type": "object",
            "required": ["operation_id", "title", "confirmed"],
            "properties": {
                "operation_id": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string", "default": ""},
                "priority": {"type": "string", "default": "normal"},
                "confirmed": {"type": "boolean"},
            },
        },
        handler=_tool_dispatch_quest,
    ),
    "save_memory": ToolDefinition(
        name="save_memory",
        description="Idempotently save a confirmed review conclusion to Nowledge Mem.",
        required_scope="mcp:write",
        input_schema={
            "type": "object",
            "required": ["operation_id", "content", "confirmed"],
            "properties": {
                "operation_id": {"type": "string"},
                "content": {"type": "string"},
                "title": {"type": "string"},
                "category": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "space": {"type": "string"},
                "confirmed": {"type": "boolean"},
            },
        },
        handler=_tool_save_memory,
    ),
    "sync_stock_position": ToolDefinition(
        name="sync_stock_position",
        description="Idempotently upsert or remove a stock-web position through the hub.",
        required_scope="mcp:write",
        input_schema={
            "type": "object",
            "required": ["operation_id", "action", "payload", "confirmed"],
            "properties": {
                "operation_id": {"type": "string"},
                "action": {"type": "string", "enum": ["upsert", "remove"]},
                "payload": {"type": "object"},
                "confirmed": {"type": "boolean"},
            },
        },
        handler=_tool_sync_stock_position,
    ),
}


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _format_mcp_response(
    payload: dict[str, Any],
    *,
    accept_sse: bool,
    status_code: int = 200,
    session_id: str | None = None,
) -> Response:
    headers: dict[str, str] = {}
    if session_id:
        headers[MCP_SESSION_HEADER] = session_id

    if accept_sse and status_code == 200:
        async def _event_stream():
            body = json.dumps(payload, ensure_ascii=False)
            yield f"event: message\ndata: {body}\n\n"

        headers["Cache-Control"] = "no-cache"
        return StreamingResponse(
            _event_stream(),
            status_code=200,
            media_type="text/event-stream",
            headers=headers,
        )

    return JSONResponse(
        content=payload,
        status_code=status_code,
        media_type="application/json",
        headers=headers,
    )


def _default_get_context(request: Request) -> McpContext:
    existing = getattr(request.app.state, "mcp_context", None)
    if existing is not None:
        return existing
    ctx = McpContext(
        db=request.app.state.db,
        settings=request.app.state.settings,
        nowledge_client=getattr(request.app.state, "nowledge_client", None),
        quest_client=getattr(request.app.state, "quest_client", None),
        stock_position_client_factory=getattr(request.app.state, "stock_position_client_factory", None),
        idempotency_store=getattr(request.app.state, "idempotency_store", None),
        external_mcp_proxy=ExternalMcpProxy(
            request.app.state.settings.external_mcp_servers,
            client=getattr(request.app.state, "http_client", None),
            audit=getattr(request.app.state.db, "record_external_mcp_audit", None),
        ) if request.app.state.settings.external_mcp_servers else None,
    )
    request.app.state.mcp_context = ctx
    return ctx


def create_mcp_router(
    get_context: Callable[[Request], McpContext] | None = None,
) -> APIRouter:
    """Create a FastAPI router exposing the Streamable HTTP /mcp endpoint."""

    router = APIRouter()
    resolve_context = get_context or _default_get_context

    @router.post("/mcp")
    async def mcp_endpoint(
        request: Request,
        principal: Principal = Depends(get_current_principal),
    ) -> Response:
        ctx = resolve_context(request)
        accept_header = request.headers.get("accept", "").lower()
        accept_sse = "text/event-stream" in accept_header
        session_id = request.headers.get(MCP_SESSION_HEADER)

        try:
            raw_body = await request.json()
        except Exception:
            return _format_mcp_response(
                _jsonrpc_error(None, -32700, "Parse error: invalid JSON"),
                accept_sse=False,
                status_code=400,
            )

        if not isinstance(raw_body, dict) or raw_body.get("jsonrpc") != "2.0":
            return _format_mcp_response(
                _jsonrpc_error(None, -32600, "Invalid Request: expected JSON-RPC 2.0 object"),
                accept_sse=False,
                status_code=400,
            )

        req_id = raw_body.get("id")
        method = raw_body.get("method")
        params = raw_body.get("params")
        if not isinstance(method, str) or not method:
            return _format_mcp_response(
                _jsonrpc_error(req_id, -32600, "Invalid Request: missing method"),
                accept_sse=False,
                status_code=400,
            )
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _format_mcp_response(
                _jsonrpc_error(req_id, -32602, "Invalid params: expected object"),
                accept_sse=accept_sse,
                status_code=400,
            )

        if method == "initialize":
            new_session_id = uuid.uuid4().hex
            requested_version = params.get("protocolVersion")
            protocol_version = (
                str(requested_version)
                if isinstance(requested_version, str) and requested_version
                else MCP_PROTOCOL_VERSION
            )
            ctx.sessions[new_session_id] = McpSession(
                session_id=new_session_id,
                principal_name=principal.name,
                protocol_version=protocol_version,
            )
            return _format_mcp_response(
                _jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": protocol_version,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "zzhuan-mcp", "version": "0.2.1"},
                    },
                ),
                accept_sse=accept_sse,
                session_id=new_session_id,
            )

        if session_id is not None:
            session = ctx.sessions.get(session_id)
            if session is None or session.principal_name != principal.name:
                return _format_mcp_response(
                    _jsonrpc_error(req_id, -32001, "Invalid or expired Mcp-Session-Id"),
                    accept_sse=False,
                    status_code=404,
                )
        else:
            session = None

        if method == "notifications/initialized":
            if session is not None:
                session.initialized = True
            headers = {MCP_SESSION_HEADER: session_id} if session_id else {}
            return Response(status_code=202, headers=headers)

        if req_id is None:
            headers = {MCP_SESSION_HEADER: session_id} if session_id else {}
            return Response(status_code=202, headers=headers)

        if method == "tools/list":
            tools = [tool.to_mcp_dict() for tool in TOOL_REGISTRY.values()]
            return _format_mcp_response(
                _jsonrpc_result(req_id, {"tools": tools}),
                accept_sse=accept_sse,
                session_id=session_id,
            )

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or tool_name not in TOOL_REGISTRY:
                return _format_mcp_response(
                    _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}"),
                    accept_sse=accept_sse,
                    session_id=session_id,
                )

            tool = TOOL_REGISTRY[tool_name]
            if not principal.has_scope(tool.required_scope):
                return _format_mcp_response(
                    _jsonrpc_error(
                        req_id,
                        -32003,
                        f"Missing required scope: {tool.required_scope}",
                    ),
                    accept_sse=False,
                    status_code=403,
                    session_id=session_id,
                )

            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return _format_mcp_response(
                    _jsonrpc_error(req_id, -32602, "Tool 'arguments' must be an object"),
                    accept_sse=accept_sse,
                    session_id=session_id,
                )

            try:
                tool_result = await tool.handler(ctx, principal, arguments)
            except McpToolParamError as exc:
                return _format_mcp_response(
                    _jsonrpc_error(req_id, -32602, str(exc)),
                    accept_sse=accept_sse,
                    session_id=session_id,
                )
            except IdempotencyConflictError as exc:
                return _format_mcp_response(
                    _jsonrpc_error(req_id, -32009, str(exc)),
                    accept_sse=accept_sse,
                    session_id=session_id,
                )
            except (McpUpstreamUnavailableError, UpstreamHTTPError) as exc:
                return _format_mcp_response(
                    _jsonrpc_error(req_id, -32000, str(exc)),
                    accept_sse=accept_sse,
                    session_id=session_id,
                )

            return _format_mcp_response(
                _jsonrpc_result(
                    req_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(tool_result, ensure_ascii=False),
                            }
                        ],
                        "structuredContent": tool_result,
                        "isError": False,
                    },
                ),
                accept_sse=accept_sse,
                session_id=session_id,
            )

        return _format_mcp_response(
            _jsonrpc_error(req_id, -32601, f"Method not found: {method}"),
            accept_sse=accept_sse,
            session_id=session_id,
        )

    @router.delete("/mcp")
    async def mcp_delete_session(
        request: Request,
        principal: Principal = Depends(get_current_principal),
    ) -> Response:
        ctx = resolve_context(request)
        session_id = request.headers.get(MCP_SESSION_HEADER)
        if not session_id:
            return Response(status_code=400)
        session = ctx.sessions.get(session_id)
        if session is None or session.principal_name != principal.name:
            return Response(status_code=404)
        del ctx.sessions[session_id]
        return Response(status_code=204)

    return router


router = create_mcp_router()

