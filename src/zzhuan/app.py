from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Response, status

from zzhuan.auth import Principal, require_scope
from zzhuan.config import Settings, load_settings
from zzhuan.db import Database, EventConflictError, EventIn


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(resolved_settings.db_path)
        db.init_schema()
        app.state.settings = resolved_settings
        app.state.db = db
        try:
            yield
        finally:
            db.close()

    app = FastAPI(
        title="zZhuan Personal Information Hub",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings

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

    return app


app = create_app()
