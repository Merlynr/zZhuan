from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Response, status

from zzhuan.adapters import HellomanAdapter, StockWebAdapter
from zzhuan.auth import Principal, get_current_principal, require_scope
from zzhuan.config import Settings, load_settings
from zzhuan.db import (
    Database,
    DeliveryConflictError,
    DeliveryNotFoundError,
    EventConflictError,
    EventIn,
)
from zzhuan.delivery import DeliveryOutcome, SleepFn, TelegramSender, WebhookSender
from zzhuan.mcp import create_mcp_router
from zzhuan.nowledge import HellomanQuestClient, NowledgeMemClient

logger = logging.getLogger(__name__)


async def _run_stock_web_sync(
    db: Database,
    settings: Settings,
    adapter: StockWebAdapter,
) -> dict[str, Any]:
    cursor_row = db.get_sync_cursor("stock-web")
    prev_cursor = cursor_row["cursor"] if cursor_row else None
    try:
        result = await adapter.poll(cursor=prev_cursor)
    except Exception as exc:
        db.ingest_batch_with_cursor(
            "stock-web",
            [],
            prev_cursor,
            None,
            create_deliveries=False,
            status="error",
            error_message=str(exc),
        )
        raise

    batch = db.ingest_batch_with_cursor(
        "stock-web",
        result.events,
        result.cursor,
        lambda ev: settings.match_forward_rules(ev.source, ev.event_type, ev.level),
        create_deliveries=not result.is_backfill,
        status="ok",
        error_message=None,
    )
    return {
        **batch,
        "is_backfill": result.is_backfill,
        "has_gap": result.has_gap,
        "pages_fetched": result.pages_fetched,
    }


async def _run_helloman_sync(
    db: Database,
    settings: Settings,
    adapter: HellomanAdapter,
) -> dict[str, Any]:
    try:
        result = await adapter.poll_context()
    except Exception as exc:
        db.ingest_batch_with_cursor(
            "helloman",
            [],
            None,
            None,
            create_deliveries=False,
            status="error",
            error_message=str(exc),
        )
        raise

    return db.ingest_batch_with_cursor(
        "helloman",
        result.events,
        None,
        lambda ev: settings.match_forward_rules(ev.source, ev.event_type, ev.level),
        create_deliveries=True,
        status="ok",
        error_message=None,
    )


async def _process_due_deliveries(
    db: Database,
    telegram_sender: TelegramSender,
    webhook_sender: WebhookSender,
    *,
    limit: int = 50,
) -> dict[str, Any]:
    due = db.list_due_deliveries(limit=limit)
    sent_count = 0
    failed_count = 0
    results: list[dict[str, Any]] = []

    for delivery in due:
        event = db.get_event_by_id(delivery.event_id)
        if event is None:
            updated = db.mark_delivery_failed(
                delivery.id,
                delivery.attempts + 1,
                f"Event {delivery.event_id} not found",
            )
            failed_count += 1
            results.append(
                {
                    "delivery_id": delivery.id,
                    "status": updated.status if updated else "failed",
                    "attempts": delivery.attempts + 1,
                    "last_error": updated.last_error if updated else "Event not found",
                }
            )
            continue

        if delivery.target_type == "telegram":
            outcome = await telegram_sender.send(
                target_name=delivery.target_name,
                event=event,
            )
        elif delivery.target_type == "webhook":
            outcome = await webhook_sender.send(
                target_name=delivery.target_name,
                delivery_key=delivery.delivery_key,
                event=event,
            )
        else:
            outcome = DeliveryOutcome(
                status="failed",
                attempts=1,
                last_error=f"Unsupported target_type: {delivery.target_type}",
            )

        total_attempts = delivery.attempts + outcome.attempts
        if outcome.status == "delivered":
            updated = db.mark_delivery_sent(delivery.id, total_attempts)
            sent_count += 1
        else:
            updated = db.mark_delivery_failed(
                delivery.id,
                total_attempts,
                outcome.last_error,
            )
            failed_count += 1

        results.append(
            {
                "delivery_id": delivery.id,
                "status": updated.status if updated else outcome.status,
                "attempts": total_attempts,
                "last_error": outcome.last_error,
            }
        )

    return {
        "processed": len(due),
        "sent": sent_count,
        "failed": failed_count,
        "results": results,
    }


async def _background_loop(
    name: str,
    interval_seconds: float,
    fn: Callable[[], Awaitable[Any]],
) -> None:
    while True:
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background worker '%s' iteration failed", name)
        await asyncio.sleep(interval_seconds)


def create_app(
    settings: Settings | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    sleep_fn: SleepFn | None = None,
    nowledge_client: NowledgeMemClient | None = None,
    quest_client: HellomanQuestClient | None = None,
) -> FastAPI:
    resolved_settings = settings or load_settings()
    resolved_sleep: SleepFn = sleep_fn or asyncio.sleep

    def _build_stock_adapter() -> StockWebAdapter:
        override = getattr(app.state, "stock_adapter", None)
        if override is not None:
            return override
        return StockWebAdapter(
            resolved_settings.stock_web.base_url,
            token=resolved_settings.stock_web.resolved_token(),
            client=app.state.http_client,
        )

    def _build_helloman_adapter() -> HellomanAdapter:
        override = getattr(app.state, "helloman_adapter", None)
        if override is not None:
            return override
        return HellomanAdapter(
            resolved_settings.helloman.base_url,
            token=resolved_settings.helloman.resolved_token(),
            client=app.state.http_client,
        )

    def _build_telegram_sender() -> TelegramSender:
        override = getattr(app.state, "telegram_sender", None)
        if override is not None:
            return override
        return TelegramSender(
            resolved_settings.telegram_bots,
            client=app.state.http_client,
            retry_policy=resolved_settings.retry_policy,
            sleep_fn=app.state.sleep_fn,
        )

    def _build_webhook_sender() -> WebhookSender:
        override = getattr(app.state, "webhook_sender", None)
        if override is not None:
            return override
        return WebhookSender(
            resolved_settings.webhook_targets,
            client=app.state.http_client,
            retry_policy=resolved_settings.retry_policy,
            sleep_fn=app.state.sleep_fn,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(resolved_settings.db_path)
        db.init_schema()
        app.state.settings = resolved_settings
        app.state.db = db

        tasks: list[asyncio.Task[None]] = []
        if resolved_settings.enable_background_workers:
            if resolved_settings.stock_web.enabled and resolved_settings.stock_web.base_url:
                tasks.append(
                    asyncio.create_task(
                        _background_loop(
                            "stock-web-sync",
                            resolved_settings.stock_web.interval_seconds,
                            lambda: _run_stock_web_sync(db, resolved_settings, _build_stock_adapter()),
                        )
                    )
                )
            if resolved_settings.helloman.enabled and resolved_settings.helloman.base_url:
                tasks.append(
                    asyncio.create_task(
                        _background_loop(
                            "helloman-sync",
                            resolved_settings.helloman.interval_seconds,
                            lambda: _run_helloman_sync(db, resolved_settings, _build_helloman_adapter()),
                        )
                    )
                )
            tasks.append(
                asyncio.create_task(
                    _background_loop(
                        "delivery-processor",
                        5.0,
                        lambda: _process_due_deliveries(
                            db, _build_telegram_sender(), _build_webhook_sender()
                        ),
                    )
                )
            )

        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            db.close()

    app = FastAPI(
        title="zZhuan Personal Information Hub",
        version="0.1.0",
        lifespan=lifespan,
    )
    resolved_nowledge_client = nowledge_client
    if resolved_nowledge_client is None and resolved_settings.nowledge_mem.base_url:
        resolved_nowledge_client = NowledgeMemClient(
            resolved_settings.nowledge_mem.base_url,
            token=resolved_settings.nowledge_mem.resolved_token(),
            token_env=resolved_settings.nowledge_mem.token_env,
            default_space=resolved_settings.nowledge_mem.default_space,
            timeout_seconds=resolved_settings.nowledge_mem.timeout_seconds,
            client=http_client,
        )

    resolved_quest_client = quest_client
    if resolved_quest_client is None and resolved_settings.helloman.base_url:
        resolved_quest_client = HellomanQuestClient(
            resolved_settings.helloman.base_url,
            token=resolved_settings.helloman.resolved_token(),
            token_env=resolved_settings.helloman.token_env,
            dispatch_path=resolved_settings.helloman.quest_path,
            client=http_client,
        )

    app.state.settings = resolved_settings
    app.state.http_client = http_client
    app.state.sleep_fn = resolved_sleep
    app.state.nowledge_client = resolved_nowledge_client
    app.state.quest_client = resolved_quest_client

    app.include_router(create_mcp_router())

    def get_db() -> Database:
        return app.state.db

    @app.get("/health")
    def health(db: Database = Depends(get_db)) -> dict[str, Any]:
        stats = db.health_stats()
        stats["timezone"] = resolved_settings.timezone
        return stats

    @app.post("/v1/events", status_code=status.HTTP_201_CREATED)
    def ingest_event(
        payload: EventIn,
        response: Response,
        principal: Principal = Depends(require_scope("events:write")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        if not principal.can_write_source(payload.source):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Caller '{principal.name}' is not allowed to write source '{payload.source}'",
            )

        matched_rules = resolved_settings.match_forward_rules(
            payload.source, payload.event_type, payload.level
        )
        try:
            event_out, created, deliveries_created = db.ingest_event(payload, matched_rules)
        except EventConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

        if not created:
            response.status_code = status.HTTP_200_OK
        return {
            "event": event_out.model_dump(),
            "created": created,
            "deduplicated": not created,
            "deliveries_created": deliveries_created,
        }

    @app.get("/v1/events")
    def list_events(
        source: str | None = None,
        event_type: str | None = None,
        level: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(require_scope("events:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        result = db.query_events(
            allowed_sources=principal.allowed_read_sources,
            zone=resolved_settings.zone,
            source=source,
            event_type=event_type,
            level=level,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset,
        )
        result["items"] = [item.model_dump() for item in result["items"]]
        return result

    @app.get("/v1/summary")
    def summarize_events(
        source: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        principal: Principal = Depends(require_scope("events:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return db.summarize_events(
            allowed_sources=principal.allowed_read_sources,
            zone=resolved_settings.zone,
            source=source,
            date_from=date_from,
            date_to=date_to,
        )

    @app.get("/v1/deliveries")
    def list_deliveries(
        status_filter: str | None = Query(default=None, alias="status"),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(require_scope("deliveries:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        result = db.list_deliveries(status=status_filter, limit=limit, offset=offset)
        result["items"] = [item.model_dump() for item in result["items"]]
        return result

    @app.post("/v1/sync/{source}/run")
    async def run_sync(
        source: str,
        principal: Principal = Depends(require_scope("events:write")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        if source not in ("stock-web", "helloman"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unknown sync source: {source}",
            )
        if not principal.can_write_source(source):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Caller '{principal.name}' is not allowed to write source '{source}'",
            )

        if source == "stock-web":
            if not resolved_settings.stock_web.base_url:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="stock_web.base_url is not configured",
                )
            try:
                return await _run_stock_web_sync(db, resolved_settings, _build_stock_adapter())
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Upstream sync failed for stock-web: {exc}",
                ) from exc

        if not resolved_settings.helloman.base_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="helloman.base_url is not configured",
            )
        try:
            return await _run_helloman_sync(db, resolved_settings, _build_helloman_adapter())
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Upstream sync failed for helloman: {exc}",
            ) from exc

    @app.post("/v1/sync/helloman/tasks", status_code=status.HTTP_201_CREATED)
    def sync_helloman_tasks(
        response: Response,
        payload: dict[str, Any] | list[dict[str, Any]] = Body(...),
        principal: Principal = Depends(require_scope("events:write")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        if not principal.can_write_source("helloman"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Caller '{principal.name}' is not allowed to write source 'helloman'",
            )

        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, dict) and isinstance(payload.get("items"), list):
            raw_items = payload["items"]
        elif isinstance(payload, dict):
            raw_items = [payload]
        else:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Payload must be a task object, list of task objects, or {'items': [...]}",
            )

        if not raw_items:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="At least one task sync item is required",
            )

        normalizer = _build_helloman_adapter()
        normalized: list[EventIn] = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Task item at index {idx} must be an object",
                )
            try:
                normalized.append(normalizer.normalize_task_event(item))
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=str(exc),
                ) from exc

        created_count = 0
        dedup_count = 0
        deliveries_created = 0
        out_items: list[dict[str, Any]] = []

        for ev in normalized:
            matched_rules = resolved_settings.match_forward_rules(
                ev.source, ev.event_type, ev.level
            )
            try:
                event_out, created, dlv_count = db.ingest_event(ev, matched_rules)
            except EventConflictError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc
            if created:
                created_count += 1
            else:
                dedup_count += 1
            deliveries_created += dlv_count
            out_items.append(
                {
                    "event": event_out.model_dump(),
                    "created": created,
                    "deduplicated": not created,
                    "deliveries_created": dlv_count,
                }
            )

        if created_count == 0:
            response.status_code = status.HTTP_200_OK

        return {
            "source": "helloman",
            "processed": len(out_items),
            "created": created_count,
            "deduplicated": dedup_count,
            "deliveries_created": deliveries_created,
            "items": out_items,
        }

    @app.post("/v1/deliveries/process")
    async def process_deliveries(
        limit: int = Query(default=50, ge=1, le=200),
        principal: Principal = Depends(require_scope("deliveries:write")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return await _process_due_deliveries(
            db,
            _build_telegram_sender(),
            _build_webhook_sender(),
            limit=limit,
        )

    @app.post("/v1/deliveries/{delivery_id}/retry")
    def retry_delivery(
        delivery_id: int,
        principal: Principal = Depends(require_scope("deliveries:write")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        try:
            updated = db.retry_delivery_manually(delivery_id)
        except DeliveryNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except DeliveryConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        return {"delivery": updated.model_dump()}

    def _require_operations_read(
        principal: Principal = Depends(get_current_principal),
    ) -> Principal:
        if not (principal.has_scope("events:read") or principal.has_scope("deliveries:read")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing required scope: events:read or deliveries:read",
            )
        return principal

    @app.get("/v1/operations")
    def list_operations(
        status_filter: str | None = Query(default=None, alias="status"),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(_require_operations_read),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        return db.list_idempotent_operations(
            status=status_filter,
            limit=limit,
            offset=offset,
        )

    @app.get("/v1/operations/{operation_id}")
    def get_operation(
        operation_id: str,
        principal: Principal = Depends(_require_operations_read),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        op = db.get_idempotent_operation(operation_id)
        if op is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Operation '{operation_id}' not found",
            )
        return op

    return app


app = create_app()

