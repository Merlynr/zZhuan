from __future__ import annotations

import asyncio
import logging
import hashlib
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from zzhuan.adapters import HellomanAdapter, StockWebAdapter
from zzhuan.admin_ui import ADMIN_HTML
from zzhuan.ai import (
    AiGateway,
    AiNotFoundError,
    AiPermissionError,
    AiRateLimitError,
    AiUpstreamError,
    AiUsageRecord,
)
from zzhuan.auth import Principal, get_current_principal, require_scope
from zzhuan.backup import BackupError, backup_sqlite, prune_expired_data
from zzhuan.config import DataRule, ForwardRule, Settings, SourceCredential, load_settings
from zzhuan.db import (
    Database,
    DeliveryConflictError,
    DeliveryNotFoundError,
    EventConflictError,
    EventIn,
    EventOut,
)
from zzhuan.delivery import DeliveryOutcome, SleepFn, TelegramSender, WebhookSender
from zzhuan.governance import sanitize_event_fields
from zzhuan.mcp import create_mcp_router
from zzhuan.inbound_webhook import create_inbound_webhook_router
from zzhuan.nowledge import HellomanQuestClient, NowledgeMemClient
from zzhuan.review import generate_review_report
from zzhuan.scheduler import ScheduleIn, next_run
from zzhuan.snapshot_access import query_authorized_snapshots

logger = logging.getLogger(__name__)
access_logger = logging.getLogger("zzhuan.access")


class AdminBackupRequest(BaseModel):
    """Optional JSON body parameters for on-demand SQLite backup."""

    target_path: str | None = None


class AdminPruneRequest(BaseModel):
    """Optional JSON body parameters for retention pruning."""

    retention_days: int | None = Field(default=None, ge=0)
    dry_run: bool = False


class AdminRuntimeConfig(BaseModel):
    """Allowlisted runtime settings that contain no credentials or secret values."""

    model_config = ConfigDict(extra="forbid")
    forward_rules: list[ForwardRule] = Field(default_factory=list)
    data_rules: list[DataRule] = Field(default_factory=list)
    retention_days: int = Field(default=90, ge=0, le=3650)
    max_event_hops: int = Field(default=4, ge=1, le=8)
    prune_interval_seconds: int = Field(default=3600, ge=60, le=604800)


def _runtime_config_payload(settings: Settings) -> dict[str, Any]:
    return {
        "forward_rules": [rule.model_dump(mode="json") for rule in settings.forward_rules],
        "data_rules": [rule.model_dump(mode="json") for rule in settings.data_rules],
        "retention_days": settings.retention_days,
        "max_event_hops": settings.max_event_hops,
        "prune_interval_seconds": settings.prune_interval_seconds,
    }


def _bootstrap_credentials(settings: Settings, db: Database) -> None:
    """Ensure the first deployment has one app token and one admin token."""
    has_app = any(
        ("events:write" in credential.scopes or "*" in credential.scopes)
        and "admin:manage" not in credential.scopes
        for credential in settings.credentials
    )
    if not has_app:
        settings.credentials.append(SourceCredential(
            name="bootstrap-app",
            allowed_write_sources=["app"],
            allowed_read_sources=["app"],
            scopes=["events:write", "events:read"],
        ))
    has_admin = any("admin:manage" in credential.scopes or "*" in credential.scopes
                    for credential in settings.credentials)
    if not has_admin:
        settings.credentials.append(SourceCredential(
            name="bootstrap-admin",
            allowed_write_sources=[],
            allowed_read_sources=["*"],
            scopes=["admin:manage", "events:read"],
        ))

    missing = [credential for credential in settings.credentials if credential.resolved_token() is None]
    generated = db.ensure_bootstrap_credentials(
        [credential.model_dump(exclude={"token", "token_env"}) for credential in missing],
        active_names={credential.name for credential in settings.credentials},
    )
    if not generated:
        return

    generated_names = {item["name"] for item in generated}
    writers = [credential.name for credential in settings.credentials
               if credential.name in generated_names
               and "events:write" in credential.scopes and "admin:manage" not in credential.scopes]
    logger.warning("First-deployment tokens follow. Save them now; they will not be shown again.")
    for item in generated:
        credential = next(c for c in settings.credentials if c.name == item["name"])
        if "admin:manage" in credential.scopes:
            label = "ADMIN_TOKEN"
        elif "events:write" in credential.scopes and len(writers) == 1:
            label = "APP_TOKEN"
        elif "events:write" in credential.scopes:
            safe_name = credential.name.upper().replace("-", "_")
            label = f"APP_TOKEN_{safe_name}"
        else:
            label = f"TOKEN_{credential.name.upper().replace('-', '_')}"
        logger.warning("%s=%s", label, item["token"])


def _apply_runtime_config(settings: Settings, values: dict[str, Any]) -> None:
    parsed = AdminRuntimeConfig.model_validate(values)
    settings.forward_rules = parsed.forward_rules
    settings.data_rules = parsed.data_rules
    settings.retention_days = parsed.retention_days
    settings.max_event_hops = parsed.max_event_hops
    settings.prune_interval_seconds = parsed.prune_interval_seconds


class OperationResolutionRequest(BaseModel):
    decision: str = Field(pattern="^(confirmed_succeeded|confirmed_not_executed)$")
    evidence: str = Field(min_length=3, max_length=2000)


class WeeklyReportRequest(BaseModel):
    """Optional JSON body parameters for weekly review report generation."""

    date_from: date | None = None
    date_to: date | None = None
    source: str | None = None
    use_ai: bool | None = None
    model_alias: str | None = None
    memory_query: str | None = None
    memory_space: str | None = None
    memory_limit: int | None = Field(default=None, ge=1, le=50)
    max_events: int | None = Field(default=None, ge=0, le=200)


PRIVACY_RANK = {"public": 0, "internal": 1, "personal": 2, "sensitive": 3, "secret": 4}


def _govern_payload(
    event: EventIn,
    settings: Settings,
    db: Database | None = None,
    minimum_privacy_level: str = "personal",
) -> EventIn | None:
    data = event.model_dump()
    tags = list(data.get("tags", []))
    for rule in settings.data_rules:
        if not rule.matches(event):
            continue
        if rule.action == "drop":
            return None
        if rule.cooldown_seconds and db is not None:
            fingerprint = hashlib.sha256(
                f"{event.source}|{event.event_type}|{event.summary}".encode()
            ).hexdigest()
            if db.rule_is_cooling(rule.name, fingerprint, rule.cooldown_seconds):
                return None
        tags.extend(rule.tags)
        if rule.retention_class:
            data["retention_class"] = rule.retention_class
        if rule.privacy_level:
            if PRIVACY_RANK[rule.privacy_level] > PRIVACY_RANK[data["privacy_level"]]:
                data["privacy_level"] = rule.privacy_level
        if rule.cooldown_seconds:
            # Same source event remains idempotent at storage. Cooldown is available
            # to scheduled/derived triggers once a rule has an explicit fingerprint.
            data["correlation_id"] = data.get("correlation_id") or f"rule:{rule.name}"
    data["tags"] = list(dict.fromkeys(tags))[:32]
    if PRIVACY_RANK[data["privacy_level"]] < PRIVACY_RANK[minimum_privacy_level]:
        data["privacy_level"] = minimum_privacy_level
    return EventIn.model_validate(data)


def _mark_data_rule_cooldowns(event: EventIn, settings: Settings, db: Database) -> None:
    for rule in settings.data_rules:
        if rule.cooldown_seconds and rule.matches(event):
            fingerprint = hashlib.sha256(
                f"{event.source}|{event.event_type}|{event.summary}".encode()
            ).hexdigest()
            db.mark_rule_fired(rule.name, fingerprint)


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

    governed_events = [governed for event in result.events
                       if (governed := _govern_payload(event, settings, db)) is not None]
    batch = db.ingest_batch_with_cursor(
        "stock-web",
        governed_events,
        result.cursor,
        lambda ev: settings.match_forward_rules(ev.source, ev.event_type, ev.level),
        create_deliveries=not result.is_backfill,
        status="gap" if result.has_gap else "ok",
        error_message=None,
    )
    for event in governed_events:
        _mark_data_rule_cooldowns(event, settings, db)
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

    governed_events = [governed for event in result.events
                       if (governed := _govern_payload(event, settings, db)) is not None]
    batch = db.ingest_batch_with_cursor(
        "helloman",
        governed_events,
        None,
        lambda ev: settings.match_forward_rules(ev.source, ev.event_type, ev.level),
        create_deliveries=True,
        status="ok",
        error_message=None,
    )
    for event in governed_events:
        _mark_data_rule_cooldowns(event, settings, db)
    return batch


async def _process_due_deliveries(
    db: Database,
    telegram_sender: TelegramSender,
    webhook_sender: WebhookSender,
    *,
    limit: int = 50,
) -> dict[str, Any]:
    due = db.claim_due_deliveries(limit=limit)
    sent_count = 0
    failed_count = 0
    results: list[dict[str, Any]] = []

    for delivery, lease_token in due:
        event = db.get_event_by_id(delivery.event_id)
        if event is None:
            updated = db.finish_claimed_delivery(
                delivery.id,
                lease_token,
                attempts=delivery.attempts + 1,
                status="failed",
                last_error=f"Event {delivery.event_id} not found",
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
                    defer_retries=True,
            )
        elif delivery.target_type == "webhook":
            outcome = await webhook_sender.send(
                target_name=delivery.target_name,
                delivery_key=delivery.delivery_key,
                event=event,
                    defer_retries=True,
            )
        else:
            outcome = DeliveryOutcome(
                status="failed",
                attempts=1,
                last_error=f"Unsupported target_type: {delivery.target_type}",
            )

        total_attempts = delivery.attempts + outcome.attempts
        if outcome.status == "delivered":
            updated = db.finish_claimed_delivery(delivery.id, lease_token, attempts=total_attempts, status="sent")
            sent_count += 1
        else:
            retry_policy = telegram_sender.retry_policy if delivery.target_type == "telegram" else webhook_sender.retry_policy
            if outcome.retry_after_seconds is not None and total_attempts < retry_policy.max_attempts:
                retry_at = (datetime.now(timezone.utc) + timedelta(seconds=outcome.retry_after_seconds)).isoformat()
                updated = db.finish_claimed_delivery(
                    delivery.id, lease_token, attempts=total_attempts, status="pending",
                    next_retry_at=retry_at, last_error=outcome.last_error,
                )
            else:
                updated = db.finish_claimed_delivery(
                    delivery.id, lease_token, attempts=total_attempts, status="failed",
                    last_error=outcome.last_error,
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

    digests = await _process_due_digests(db, telegram_sender, webhook_sender, limit=limit)
    return {
        "processed": len(due),
        "sent": sent_count,
        "failed": failed_count,
        "results": results,
        "digests": digests,
    }


async def _process_due_digests(
    db: Database,
    telegram_sender: TelegramSender,
    webhook_sender: WebhookSender,
    *,
    limit: int = 20,
) -> dict[str, int]:
    due = db.claim_due_digest_batches(limit=limit)
    sent = failed = 0
    privacy_rank = {"public": 0, "internal": 1, "personal": 2, "sensitive": 3, "secret": 4}
    for batch in due:
        events = batch["events"]
        now = datetime.now(timezone.utc).isoformat()
        summary = "\n".join(f"[{event.level}] {event.source}/{event.event_type}: {event.summary}" for event in events)
        combined = EventOut(
            id=0, source="digest", source_event_id=batch["digest_key"],
            event_type="notification.digest", occurred_at=batch["window_end"],
            occurred_ts=int(datetime.fromisoformat(batch["window_end"]).timestamp()),
            summary=summary[:2000] or "Notification digest", level="info", visibility="shared",
            detail={"count": len(events), "items":[{"id": e.id, "source":e.source,
                "source_event_id":e.source_event_id, "summary":e.summary} for e in events]},
            privacy_level=max((e.privacy_level for e in events), key=lambda p: privacy_rank.get(p,99), default="personal"),
            retention_class="short", expires_at=None, tags=[], correlation_id=None,
            cause_event_id=None, hop_count=1, schema_version="1.0", created_at=now,
        )
        if batch["target_type"] == "telegram":
            outcome = await telegram_sender.send(target_name=batch["target_name"], event=combined, defer_retries=True)
            policy = telegram_sender.retry_policy
        else:
            outcome = await webhook_sender.send(target_name=batch["target_name"], delivery_key=batch["digest_key"],
                                                event=combined, defer_retries=True)
            policy = webhook_sender.retry_policy
        attempts = batch["attempts"] + outcome.attempts
        if outcome.status == "delivered":
            db.finish_digest_batch(batch["digest_key"], batch["lease_token"], status="sent", attempts=attempts)
            sent += 1
        elif outcome.retry_after_seconds is not None and attempts < policy.max_attempts:
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=outcome.retry_after_seconds)).isoformat()
            db.finish_digest_batch(batch["digest_key"], batch["lease_token"], status="pending", attempts=attempts,
                                   next_retry_at=retry_at, last_error=outcome.last_error)
        else:
            db.finish_digest_batch(batch["digest_key"], batch["lease_token"], status="failed", attempts=attempts,
                                   last_error=outcome.last_error)
            failed += 1
    return {"processed": len(due), "sent": sent, "failed": failed}


async def _scheduled_loop(app: FastAPI, db: Database, settings: Settings) -> None:
    next_prune = time.monotonic() + settings.prune_interval_seconds
    while True:
        now = datetime.now(timezone.utc)
        for job in db.due_schedules(now.isoformat(), limit=20):
            try:
                action = job["action"]
                if action == "poll_stock":
                    await _run_stock_web_sync(db, settings, app.state.stock_adapter_factory())
                elif action == "poll_helloman":
                    await _run_helloman_sync(db, settings, app.state.helloman_adapter_factory())
                elif action == "process_deliveries":
                    await _process_due_deliveries(db, app.state.telegram_sender_factory(),
                                                  app.state.webhook_sender_factory())
                elif action == "process_digests":
                    await _process_due_digests(db, app.state.telegram_sender_factory(),
                                               app.state.webhook_sender_factory())
                elif action == "emit_event":
                    event_data = dict(job["payload"]["event"])
                    event_data["source_event_id"] = (
                        f"{event_data['source_event_id']}:{job['next_run_at']}"
                    )[:256]
                    event = EventIn.model_validate(event_data)
                    governed = _govern_payload(event, settings, db)
                    if governed is not None:
                        rules = settings.match_forward_rules(governed.source, governed.event_type, governed.level)
                        db.ingest_event(governed, rules)
                        _mark_data_rule_cooldowns(governed, settings, db)
                elif action == "ai_review":
                    alias = job["payload"]["model_alias"]
                    ai_principal = Principal(
                        name="scheduled-ai-review",
                        allowed_write_sources=frozenset(),
                        allowed_read_sources=frozenset({"*"}),
                        scopes=frozenset({"ai:use", "events:read"}),
                        allowed_privacy_levels=frozenset({"public", "internal", "personal"}),
                    )
                    today = datetime.now(settings.zone).date()
                    days = int(job["payload"].get("lookback_days", 7))
                    report = await generate_review_report(
                        db,
                        ai_principal,
                        settings.zone,
                        date_from=today - timedelta(days=days - 1),
                        date_to=today,
                        nowledge_client=getattr(app.state, "nowledge_client", None),
                        memory_limit=10,
                        max_events=50,
                        use_ai=True,
                        ai_gateway=getattr(app.state, "ai_gateway", None),
                        model_alias=alias,
                    )
                    draft = report["draft"]
                    event = EventIn(
                        source="ai-review",
                        source_event_id=f"{job['name']}:{job['next_run_at']}",
                        event_type="review.digest",
                        occurred_at=now,
                        summary=draft[:2000] or "Scheduled AI review completed",
                        detail={"date_from": report.get("date_from"), "date_to": report.get("date_to"),
                                "ai_used": report.get("ai_used", False), "citations": report.get("citations", {}),
                                "fallback_draft": report.get("fallback_draft")},
                        privacy_level="personal",
                    )
                    governed = _govern_payload(event, settings, db)
                    if governed is not None:
                        db.ingest_event(governed, settings.match_forward_rules(
                            governed.source, governed.event_type, governed.level))
                        _mark_data_rule_cooldowns(governed, settings, db)
                following = next_run(ScheduleIn.model_validate({
                    "name": job["name"], "kind": job["kind"], "action": action,
                    "interval_seconds": job["interval_seconds"], "run_at": job["run_at"],
                    "payload": job["payload"], "enabled": job["enabled"],
                }), now) if job["kind"] == "interval" else None
                db.complete_schedule(job["name"], following)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Scheduled job '%s' failed", job["name"])
                retry_at = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
                db.complete_schedule(job["name"], retry_at, str(exc)[:500])
        if time.monotonic() >= next_prune:
            try:
                db.prune_expired_events(limit=1000)
            except Exception:
                logger.exception("Expired event cleanup failed")
            next_prune = time.monotonic() + settings.prune_interval_seconds
        await asyncio.sleep(2)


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
    ai_client: httpx.AsyncClient | None = None,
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
            access_client_id=resolved_settings.stock_web.resolved_access_client_id(),
            access_client_secret=resolved_settings.stock_web.resolved_access_client_secret(),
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
        active_admin_config = db.get_active_admin_config()
        if active_admin_config is not None:
            _apply_runtime_config(resolved_settings, active_admin_config["settings"])
        _bootstrap_credentials(resolved_settings, db)
        app.state.settings = resolved_settings
        app.state.db = db
        if getattr(app.state, "ai_gateway", None) is ai_gateway:
            ai_gateway._record_usage = db.record_ai_usage
            ai_gateway._reserve_budget = db.reserve_ai_request_budget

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
            tasks.append(asyncio.create_task(_scheduled_loop(app, db, resolved_settings)))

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
    def _record_ai_usage(record: AiUsageRecord) -> None:
        current_db = getattr(app.state, "db", None)
        if current_db is not None:
            current_db.record_ai_usage(record)

    ai_gateway = AiGateway(
        resolved_settings.ai_models,
        client=ai_client,
        record_usage=_record_ai_usage,
    )

    app.state.nowledge_client = resolved_nowledge_client
    app.state.quest_client = resolved_quest_client
    app.state.stock_adapter_factory = _build_stock_adapter
    app.state.helloman_adapter_factory = _build_helloman_adapter
    app.state.telegram_sender_factory = _build_telegram_sender
    app.state.webhook_sender_factory = _build_webhook_sender
    app.state.ai_gateway = ai_gateway

    @app.middleware("http")
    async def access_log_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        incoming_id = request.headers.get("X-Request-Id", "").strip()
        request_id = incoming_id or str(uuid.uuid4())
        request.state.request_id = request_id
        start = time.perf_counter()
        status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-Id"] = request_id
            return response
        finally:
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            access_logger.info(
                "request_id=%s method=%s path=%s status_code=%d latency_ms=%.2f",
                request_id,
                request.method,
                request.url.path,
                status_code,
                latency_ms,
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": status_code,
                    "latency_ms": latency_ms,
                },
            )

    app.include_router(create_mcp_router())

    def get_db() -> Database:
        return app.state.db

    app.include_router(create_inbound_webhook_router(
        resolved_settings,
        get_db,
        lambda event, db: _govern_payload(event, resolved_settings, db),
    ))

    def get_ai_gateway() -> AiGateway:
        return app.state.ai_gateway

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/v1/admin/health")
    def admin_health(
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        stats = db.health_stats()
        stats["timezone"] = resolved_settings.timezone
        return stats

    @app.get("/v1/admin/audit/external-mcp")
    def list_external_mcp_audit(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        return db.list_external_mcp_audit(limit=limit, offset=offset)

    @app.get("/admin", response_class=HTMLResponse)
    def admin_console() -> str:
        return ADMIN_HTML

    @app.get("/v1/admin/config")
    def get_admin_config(
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        active = db.get_active_admin_config()
        return {
            "revision_id": active["revision_id"] if active else None,
            "settings": active["settings"] if active else _runtime_config_payload(resolved_settings),
            "history": db.list_admin_config_revisions(),
        }

    @app.put("/v1/admin/config")
    def put_admin_config(
        body: AdminRuntimeConfig,
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        values = body.model_dump(mode="json")
        result = db.save_admin_config_revision(values, actor=principal.name, action="update")
        _apply_runtime_config(resolved_settings, values)
        app.state.settings = resolved_settings
        return {**result, "history": db.list_admin_config_revisions()}

    @app.get("/v1/admin/config/revisions/{revision_id}")
    def get_admin_config_revision(
        revision_id: int,
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        result = db.get_admin_config_revision_record(revision_id)
        if result is None:
            raise HTTPException(status_code=404, detail="configuration revision not found")
        return result

    @app.post("/v1/admin/config/rollback/{revision_id}")
    def rollback_admin_config(
        revision_id: int,
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        values = db.get_admin_config_revision(revision_id)
        if values is None:
            raise HTTPException(status_code=404, detail="configuration revision not found")
        try:
            validated = AdminRuntimeConfig.model_validate(values)
        except Exception as exc:
            raise HTTPException(status_code=409, detail="stored configuration revision is invalid") from exc
        restored = validated.model_dump(mode="json")
        result = db.save_admin_config_revision(
            restored, actor=principal.name, action="rollback", based_on_revision=revision_id
        )
        _apply_runtime_config(resolved_settings, restored)
        app.state.settings = resolved_settings
        return {**result, "history": db.list_admin_config_revisions()}

    @app.post("/v1/admin/rules/preview")
    def preview_rules(
        payload: EventIn,
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        governed = _govern_payload(payload, resolved_settings, db)
        if governed is None:
            return {"dropped": True, "reason": "data rule"}
        return {
            "dropped": False,
            "event": governed.model_dump(mode="json"),
            "forward_targets": [
                {"rule": rule.name, "type": rule.target_type, "target": rule.target_name,
                 "mode": rule.mode}
                for rule in resolved_settings.match_forward_rules(
                    governed.source, governed.event_type, governed.level
                )
            ],
        }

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

        if payload.hop_count >= resolved_settings.max_event_hops:
            raise HTTPException(status_code=422, detail="Event forwarding hop limit exceeded")
        governed = _govern_payload(payload, resolved_settings, db, principal.minimum_write_privacy_level)
        if governed is None:
            return {"created": False, "dropped": True, "reason": "data rule"}
        payload = governed
        matched_rules = resolved_settings.match_forward_rules(
            payload.source, payload.event_type, payload.level
        )
        try:
            event_out, created, deliveries_created = db.ingest_event(payload, matched_rules)
            _mark_data_rule_cooldowns(payload, resolved_settings, db)
        except EventConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

        if not created:
            response.status_code = status.HTTP_200_OK
        return {
            "event": sanitize_event_fields(event_out, principal.allowed_event_fields),
            "created": created,
            "deduplicated": not created,
            "deliveries_created": deliveries_created,
        }

    @app.get("/v1/snapshots")
    def list_snapshots(
        source: str | None = None,
        entity_type: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(require_scope("events:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return query_authorized_snapshots(
            db.snapshot_store, principal, source=source, entity_type=entity_type,
            limit=limit, offset=offset,
        )

    @app.get("/v1/events/related")
    def related_events(
        correlation_id: str | None = None,
        cause_event_id: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(require_scope("events:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        if not any((correlation_id, cause_event_id, entity_type, entity_id)):
            raise HTTPException(status_code=422, detail="At least one relation or entity filter is required")
        result = db.query_related_events(
            allowed_sources=principal.allowed_read_sources,
            allowed_privacy_levels=principal.allowed_privacy_levels,
            zone=resolved_settings.zone,
            correlation_id=correlation_id, cause_event_id=cause_event_id,
            entity_type=entity_type, entity_id=entity_id,
            date_from=date_from, date_to=date_to, limit=limit, offset=offset,
        )
        result["items"] = [item.model_dump(mode="json") for item in result["items"]]
        return result

    @app.get("/v1/analytics/event-volume")
    def event_volume(
        grain: str = Query(default="day", pattern="^(hour|day)$"),
        source: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        principal: Principal = Depends(require_scope("events:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return db.aggregate_event_volume(
            allowed_sources=principal.allowed_read_sources,
            allowed_privacy_levels=principal.allowed_privacy_levels,
            zone=resolved_settings.zone, grain=grain, source=source,
            date_from=date_from, date_to=date_to,
        )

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
            allowed_privacy_levels=principal.allowed_privacy_levels,
        )
        result["items"] = [sanitize_event_fields(item, principal.allowed_event_fields) for item in result["items"]]
        return result

    @app.get("/v1/events/search")
    def search_events(
        q: str = Query(min_length=1, max_length=200),
        source: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(require_scope("events:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        if "*" not in principal.allowed_event_fields and "summary" not in principal.allowed_event_fields:
            raise HTTPException(status_code=403, detail="Event summary search is not authorized")
        result = db.search_events(
            q, allowed_sources=principal.allowed_read_sources, zone=resolved_settings.zone,
            source=source, date_from=date_from, date_to=date_to, limit=limit, offset=offset,
            allowed_privacy_levels=principal.allowed_privacy_levels,
        )
        result["items"] = [sanitize_event_fields(item, principal.allowed_event_fields)
                            for item in result["items"]]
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
            allowed_privacy_levels=principal.allowed_privacy_levels,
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
            if ev.hop_count >= resolved_settings.max_event_hops:
                continue
            ev = _govern_payload(ev, resolved_settings, db, principal.minimum_write_privacy_level)
            if ev is None:
                continue
            matched_rules = resolved_settings.match_forward_rules(
                ev.source, ev.event_type, ev.level
            )
            try:
                event_out, created, dlv_count = db.ingest_event(ev, matched_rules)
                _mark_data_rule_cooldowns(ev, resolved_settings, db)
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
                    "event": sanitize_event_fields(event_out, principal.allowed_event_fields),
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

    @app.post("/v1/admin/operations/{operation_id}/resolve")
    def resolve_operation(
        operation_id: str,
        body: OperationResolutionRequest,
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        result = db.resolve_pending_operation(
            operation_id, decision=body.decision, actor=principal.name, evidence=body.evidence
        )
        if result is None:
            raise HTTPException(status_code=409, detail="Operation is missing or no longer pending verification")
        return result

    @app.get("/v1/models")
    def list_ai_models(
        principal: Principal = Depends(require_scope("ai:use")),
        gateway: AiGateway = Depends(get_ai_gateway),
    ) -> dict[str, Any]:
        return gateway.list_models(principal)

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        payload: dict[str, Any] = Body(...),
        principal: Principal = Depends(require_scope("ai:use")),
        gateway: AiGateway = Depends(get_ai_gateway),
    ) -> Any:
        stream = bool(payload.get("stream", False))
        try:
            result = await gateway.chat_completions(principal, payload, stream=stream)
        except AiNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except AiPermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except AiRateLimitError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=str(exc),
            ) from exc
        except AiUpstreamError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc

        if stream:
            return StreamingResponse(
                result,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache"},
            )
        return result

    def _require_ai_usage_read(
        principal: Principal = Depends(get_current_principal),
    ) -> Principal:
        if not (principal.has_scope("ai:use") or principal.has_scope("deliveries:read")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing required scope: ai:use or deliveries:read",
            )
        return principal

    @app.get("/v1/ai/usage")
    def list_ai_usage(
        app_name: str | None = None,
        alias: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(_require_ai_usage_read),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        is_wildcard = "*" in principal.scopes or "*" in principal.allowed_read_sources
        if not is_wildcard:
            if app_name is not None and app_name != principal.name:
                return {
                    "items": [],
                    "total": 0,
                    "limit": limit,
                    "offset": offset,
                    "has_more": False,
                    "aggregates": {
                        "requests": 0,
                        "ok_count": 0,
                        "error_count": 0,
                        "rate_limited_count": 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                        "avg_latency_ms": 0.0,
                        "by_alias": {},
                        "by_app": {},
                    },
                }
            effective_app_name: str | None = principal.name
        else:
            effective_app_name = app_name

        return db.list_ai_usage(
            app_name=effective_app_name,
            alias=alias,
            limit=limit,
            offset=offset,
        )

    async def _build_weekly_report(
        *,
        db: Database,
        principal: Principal,
        date_from: date | None,
        date_to: date | None,
        source: str | None,
        use_ai: bool,
        model_alias: str,
        memory_query: str,
        memory_space: str | None,
        memory_limit: int,
        max_events: int,
    ) -> dict[str, Any]:
        return await generate_review_report(
            db,
            principal,
            resolved_settings.zone,
            date_from=date_from,
            date_to=date_to,
            source=source,
            nowledge_client=getattr(app.state, "nowledge_client", None),
            memory_query=memory_query,
            memory_space=memory_space,
            memory_limit=memory_limit,
            max_events=max_events,
            use_ai=use_ai,
            ai_gateway=getattr(app.state, "ai_gateway", None),
            model_alias=model_alias,
        )

    @app.get("/v1/reports/weekly")
    async def get_weekly_report(
        date_from: date | None = None,
        date_to: date | None = None,
        source: str | None = None,
        use_ai: bool = False,
        model_alias: str = "brief-default",
        memory_query: str = "原则 规则 目标",
        memory_space: str | None = None,
        memory_limit: int = Query(default=10, ge=1, le=50),
        max_events: int = Query(default=50, ge=0, le=200),
        principal: Principal = Depends(require_scope("events:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        return await _build_weekly_report(
            db=db,
            principal=principal,
            date_from=date_from,
            date_to=date_to,
            source=source,
            use_ai=use_ai,
            model_alias=model_alias,
            memory_query=memory_query,
            memory_space=memory_space,
            memory_limit=memory_limit,
            max_events=max_events,
        )

    @app.post("/v1/reports/weekly")
    async def post_weekly_report(
        body: WeeklyReportRequest | None = Body(default=None),
        date_from: date | None = Query(default=None),
        date_to: date | None = Query(default=None),
        source: str | None = Query(default=None),
        use_ai: bool = Query(default=False),
        model_alias: str = Query(default="brief-default"),
        memory_query: str = Query(default="原则 规则 目标"),
        memory_space: str | None = Query(default=None),
        memory_limit: int = Query(default=10, ge=1, le=50),
        max_events: int = Query(default=50, ge=0, le=200),
        principal: Principal = Depends(require_scope("events:read")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        eff_date_from = body.date_from if body and body.date_from is not None else date_from
        eff_date_to = body.date_to if body and body.date_to is not None else date_to
        eff_source = body.source if body and body.source is not None else source
        eff_use_ai = body.use_ai if body and body.use_ai is not None else use_ai
        eff_model_alias = body.model_alias if body and body.model_alias is not None else model_alias
        eff_memory_query = body.memory_query if body and body.memory_query is not None else memory_query
        eff_memory_space = body.memory_space if body and body.memory_space is not None else memory_space
        eff_memory_limit = body.memory_limit if body and body.memory_limit is not None else memory_limit
        eff_max_events = body.max_events if body and body.max_events is not None else max_events
        return await _build_weekly_report(
            db=db,
            principal=principal,
            date_from=eff_date_from,
            date_to=eff_date_to,
            source=eff_source,
            use_ai=eff_use_ai,
            model_alias=eff_model_alias,
            memory_query=eff_memory_query,
            memory_space=eff_memory_space,
            memory_limit=eff_memory_limit,
            max_events=eff_max_events,
        )

    @app.get("/v1/admin/schedules")
    def list_schedules(
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        return {"items": db.list_schedules()}

    @app.put("/v1/admin/schedules/{name}")
    def put_schedule(
        name: str,
        body: ScheduleIn,
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        if name != body.name:
            raise HTTPException(status_code=422, detail="path name must match schedule name")
        if body.action == "poll_stock" and not resolved_settings.stock_web.enabled:
            raise HTTPException(status_code=422, detail="stock-web adapter is disabled")
        if body.action == "poll_helloman" and not resolved_settings.helloman.enabled:
            raise HTTPException(status_code=422, detail="helloman adapter is disabled")
        if body.action == "ai_review":
            aliases = {item.alias for item in resolved_settings.ai_models}
            if body.payload.get("model_alias") not in aliases:
                raise HTTPException(status_code=422, detail="ai_review requires a configured model_alias")
            if not 1 <= int(body.payload.get("lookback_days", 7)) <= 90:
                raise HTTPException(status_code=422, detail="lookback_days must be between 1 and 90")
        try:
            return db.upsert_schedule(body.model_dump(mode="json"), next_run(body).replace("+00:00", "Z"))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/v1/admin/schedules/{name}", status_code=204)
    def remove_schedule(
        name: str,
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> Response:
        del principal
        if not db.delete_schedule(name):
            raise HTTPException(status_code=404, detail="schedule not found")
        return Response(status_code=204)

    @app.post("/v1/admin/backup")
    def admin_backup(
        body: AdminBackupRequest | None = Body(default=None),
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        raw_target = body.target_path.strip() if body is not None and body.target_path else ""
        if raw_target:
            target: str | Path = raw_target
        else:
            backup_dir = Path(resolved_settings.backup_dir)
            backup_dir.mkdir(parents=True, exist_ok=True)
            target = backup_dir
        try:
            return backup_sqlite(db.db_path, target)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except (FileNotFoundError, BackupError) as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(exc),
            ) from exc

    @app.post("/v1/admin/retention/prune")
    def admin_prune_retention(
        body: AdminPruneRequest | None = Body(default=None),
        principal: Principal = Depends(require_scope("admin:manage")),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        del principal
        effective_retention_days = (
            body.retention_days
            if body is not None and body.retention_days is not None
            else resolved_settings.retention_days
        )
        effective_dry_run = body.dry_run if body is not None else False
        try:
            deleted = prune_expired_data(
                db.db_path,
                effective_retention_days,
                dry_run=effective_dry_run,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(exc),
            ) from exc
        return {
            "path": str(db.db_path),
            "retention_days": effective_retention_days,
            "dry_run": effective_dry_run,
            "deleted": deleted,
        }

    return app


app = create_app()

