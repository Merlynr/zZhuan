"""Bidirectional stock-web integration client and REST router."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from zzhuan.auth import Principal, require_scope
from zzhuan.db import Database, EventIn
from zzhuan.governance import govern_event, sanitize_event_fields
from zzhuan.mcp import IdempotencyConflictError
from zzhuan.pet_access import require_pet_scope
from zzhuan.nowledge import UpstreamTimeoutError
from zzhuan.snapshot_access import query_authorized_snapshots


class StockPositionRequest(BaseModel):
    """Idempotent buy/sell/upsert/remove position request routed through the hub."""

    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(min_length=1, max_length=128)
    action: Literal["upsert", "remove"]
    payload: dict[str, Any] = Field(default_factory=dict)


class StockWebPositionClient:
    """Async client for stock-web market pass-through and position writes."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        access_client_id: str | None = None,
        access_client_secret: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.access_client_id = access_client_id
        self.access_client_secret = access_client_secret
        self.client = client
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.access_client_id and self.access_client_secret:
            headers["CF-Access-Client-Id"] = self.access_client_id
            headers["CF-Access-Client-Secret"] = self.access_client_secret
        return headers

    async def _request(self, method: str, path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.base_url:
            raise ValueError("stock_web.base_url is not configured")
        url = f"{self.base_url}{path}"
        try:
            if self.client is not None:
                resp = await self.client.request(method, url, headers=self._headers(), json=json_body)
            else:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    resp = await client.request(method, url, headers=self._headers(), json=json_body)
            resp.raise_for_status()
            return resp.json()
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(f"stock-web request timed out: {path}") from exc

    async def fetch_market(self) -> dict[str, Any]:
        return await self._request("GET", "/api/market/overview")

    async def fetch_monitor_state(self) -> dict[str, Any]:
        return await self._request("GET", "/api/monitor/state?pet=1")

    async def fetch_positions(self) -> dict[str, Any]:
        return await self._request("GET", "/api/positions")

    async def upsert_position(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/api/positions/upsert", json_body=payload)

    async def remove_position(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/api/positions/remove", json_body=payload)


async def execute_stock_position_op(
    *,
    db: Database,
    settings: Any,
    client: StockWebPositionClient,
    operation_id: str,
    action: Literal["upsert", "remove"],
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Execute an idempotent stock-web position write and sync the hub snapshot."""
    payload_hash = hashlib.sha256(
        json.dumps({"action": action, "payload": payload}, sort_keys=True, default=str).encode()
    ).hexdigest()

    async def _runner() -> dict[str, Any]:
        try:
            res = (
                await client.upsert_position(payload)
                if action == "upsert"
                else await client.remove_position(payload)
            )
            code = str(payload.get("code") or "").strip()
            if code:
                event_type = "position.upserted" if action == "upsert" else "position.removed"
                detail = dict(payload)
                detail["code"] = code
                detail["action"] = action
                detail["revision"] = hashlib.sha256(
                    json.dumps(detail, sort_keys=True, default=str).encode()
                ).hexdigest()[:12]
                ev = govern_event(
                    EventIn(
                        source="stock-web",
                        source_event_id=f"position:{operation_id}"[:256],
                        event_type=event_type,
                        occurred_at=datetime.now(timezone.utc),
                        summary=f"持仓{('更新' if action == 'upsert' else '平仓')}: {code}",
                        level="info",
                        visibility="shared",
                        privacy_level="sensitive",
                        detail=detail,
                    )
                )
                db.ingest_event(ev, settings.match_forward_rules(ev.source, ev.event_type, ev.level))
            return {"status": "completed", "operation_id": operation_id, "action": action, "result": res}
        except UpstreamTimeoutError as exc:
            return {
                "status": "pending_verification",
                "operation_id": operation_id,
                "action": action,
                "error": str(exc),
            }

    return await db.execute_idempotent_op(
        operation_id=operation_id,
        op_type="stock_position",
        payload_hash=payload_hash,
        runner=_runner,
    )


def _record_client_activity(
    app_state: Any,
    principal_name: str,
    *,
    kind: Literal["read", "trade"],
    action: str,
    code: str | None = None,
) -> None:
    activity = getattr(app_state, "client_activity", None)
    if not isinstance(activity, dict):
        activity = {}
        app_state.client_activity = activity
    entry = activity.setdefault(
        principal_name,
        {"last_seen_at": None, "reads": 0, "trades": 0, "last_action": None, "last_code": None},
    )
    entry["last_seen_at"] = datetime.now(timezone.utc).isoformat()
    if kind == "read":
        entry["reads"] += 1
    else:
        entry["trades"] += 1
    entry["last_action"] = action
    if code:
        entry["last_code"] = code


def create_stock_web_router() -> APIRouter:
    router = APIRouter(prefix="/v1/integrations/stock-web", tags=["stock-web"])

    @router.get("/pet-state")
    async def get_pet_state(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        principal: Principal = Depends(require_pet_scope("events:read")),
    ) -> dict[str, Any]:
        if not principal.can_read_source("stock-web"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Caller is not allowed to read source 'stock-web'",
            )
        db: Database = request.app.state.db
        settings = request.app.state.settings
        events = db.query_events(
            allowed_sources=frozenset({"stock-web"}),
            allowed_privacy_levels=principal.allowed_privacy_levels,
            zone=settings.zone,
            source="stock-web",
            limit=limit,
            offset=0,
        )
        alerts = [sanitize_event_fields(item, principal.allowed_event_fields) for item in events["items"]]
        briefs = query_authorized_snapshots(
            db.snapshot_store,
            principal=principal,
            source="stock-web",
            entity_type="stock_brief",
            limit=5,
            offset=0,
        )
        positions_list: list[dict[str, Any]] | None = None
        reviews_list: list[dict[str, Any]] = []
        trades_list: list[dict[str, Any]] = []
        live_meta: dict[str, Any] = {}
        try:
            client: StockWebPositionClient = request.app.state.stock_position_client_factory()
            if client.base_url:
                live_state = await client.fetch_monitor_state()
                for key in ("enabled", "trading_session", "holiday_closed", "market_status", "last_scan", "pet_scan", "watchlist"):
                    if key in live_state:
                        live_meta[key] = live_state[key]
                if "sensitive" in principal.allowed_privacy_levels:
                    live_pos = await client.fetch_positions()
                    positions_list = [
                        {"entity_id": p.get("code"), "detail": p, "payload": p}
                        for p in (live_pos.get("list") or [])
                        if isinstance(p, dict) and p.get("code")
                    ]
                    reviews_list = [r for r in (live_pos.get("reviews") or []) if isinstance(r, dict)]
                    trades_list = [t for t in (live_pos.get("trades") or []) if isinstance(t, dict)]
        except Exception:
            pass

        if positions_list is None:
            positions = query_authorized_snapshots(
                db.snapshot_store,
                principal=principal,
                source="stock-web",
                entity_type="stock_position",
                limit=100,
                offset=0,
            )
            positions_list = [{**p, "detail": p.get("payload", {})} for p in positions["items"]]

        _record_client_activity(request.app.state, principal.name, kind="read", action="pet-state")
        return {
            **live_meta,
            "alerts": alerts,
            "reports": [{**r, "detail": r.get("payload", {})} for r in briefs["items"]],
            "positions": positions_list,
            "reviews": reviews_list,
            "trades": trades_list,
        }

    @router.get("/market")
    async def get_market_overview(
        request: Request,
        principal: Principal = Depends(require_pet_scope("events:read")),
    ) -> dict[str, Any]:
        if not principal.can_read_source("stock-web"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Caller is not allowed to read source 'stock-web'",
            )
        client: StockWebPositionClient = request.app.state.stock_position_client_factory()
        try:
            res = await client.fetch_market()
            _record_client_activity(request.app.state, principal.name, kind="read", action="market")
            return res
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except UpstreamTimeoutError as exc:
            raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    @router.post("/positions")
    async def write_stock_position(
        request: Request,
        body: StockPositionRequest,
        principal: Principal = Depends(require_scope("events:write")),
    ) -> dict[str, Any]:
        if not principal.can_write_source("stock-web"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Caller is not allowed to write source 'stock-web'",
            )
        db: Database = request.app.state.db
        settings = request.app.state.settings
        client: StockWebPositionClient = request.app.state.stock_position_client_factory()
        try:
            res = await execute_stock_position_op(
                db=db,
                settings=settings,
                client=client,
                operation_id=body.operation_id,
                action=body.action,
                payload=body.payload,
            )
            _record_client_activity(
                request.app.state,
                principal.name,
                kind="trade",
                action=f"position.{body.action}",
                code=str(body.payload.get("code") or "") or None,
            )
            return res
        except (IdempotencyConflictError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=exc.response.status_code if exc.response.status_code < 500 else 502,
                detail=exc.response.text[:500],
            ) from exc

    return router
