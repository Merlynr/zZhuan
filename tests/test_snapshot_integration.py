from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import Settings, SourceCredential
from zzhuan.db import Database, EventIn
from zzhuan.mcp import MCP_PROTOCOL_VERSION, MCP_SESSION_HEADER


def _rpc(method: str, params=None, req_id=1):
    result = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        result["id"] = req_id
    if params is not None:
        result["params"] = params
    return result


def test_quest_snapshot_upsert_generates_event_only_for_changes(tmp_path: Path) -> None:
    db = Database(tmp_path / "snapshots.db")
    db.init_schema()
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    def event(state: str, version: str = "2026-12-15T10:00:00Z") -> EventIn:
        return EventIn(source="helloman", source_event_id=f"quest:q1:{version}:{state}",
                       event_type="helloman.quest", occurred_at=now, summary=f"Quest ({state})",
                       detail={"id": "q1", "status": state, "updated_at": version})
    try:
        first = db.ingest_batch_with_cursor("helloman", [event("open")], None)
        replay = db.ingest_batch_with_cursor("helloman", [event("open")], None)
        changed_with_stale_time = db.ingest_batch_with_cursor("helloman", [event("done")], None)
        stale = db.ingest_batch_with_cursor("helloman", [event("old", "2026-12-15T09:00:00Z")], None)
        assert (first["created"], replay["created"], changed_with_stale_time["created"], stale["created"]) == (1, 0, 1, 0)
        snap = db.query_snapshots(allowed_sources=frozenset({"helloman"}),
                                  allowed_privacy_levels=frozenset({"personal"}), source="helloman",
                                  entity_type="quest")
        assert snap["total"] == 1
        assert snap["items"][0].payload["status"] == "done"
        assert snap["items"][0].revision == 2
    finally:
        db.close()


def test_stock_daily_brief_snapshot_records_correction(tmp_path: Path) -> None:
    db = Database(tmp_path / "briefs.db")
    db.init_schema()
    at = datetime(2026, 12, 15, tzinfo=timezone.utc)
    def brief(text: str) -> EventIn:
        return EventIn(source="stock-web", source_event_id=f"brief:{text}", event_type="stock.daily_brief",
                       occurred_at=at, summary=text,
                       detail={"trading_date": "2026-12-15", "brief_type": "close", "summary": text,
                               "updated_at": "2026-12-15T16:00:00Z"})
    try:
        db.ingest_batch_with_cursor("stock-web", [brief("draft")], "c1")
        db.ingest_batch_with_cursor("stock-web", [brief("corrected")], "c2")
        snapshot = db.query_snapshots(allowed_sources=frozenset({"stock-web"}),
                                      allowed_privacy_levels=frozenset({"personal"}))
        assert snapshot["total"] == 1
        assert snapshot["items"][0].payload["summary"] == "corrected"
        assert snapshot["items"][0].revision == 2
    finally:
        db.close()


def test_rest_snapshot_reads_share_event_source_and_privacy_grants(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "api.db"), credentials=[
        SourceCredential(name="reader", token="reader-token", allowed_write_sources=[],
                         allowed_read_sources=["helloman"], scopes=["events:read"],
                         allowed_privacy_levels=["personal"], allowed_event_fields=["*"]),
    ])
    with TestClient(create_app(settings)) as client:
        db = client.app.state.db
        ev = EventIn(source="helloman", source_event_id="quest:q:1", event_type="helloman.quest",
                     occurred_at=datetime.now(timezone.utc), summary="Quest",
                     detail={"id": "q", "status": "done"})
        db.ingest_batch_with_cursor("helloman", [ev], None)
        allowed = client.get("/v1/snapshots?source=helloman", headers={"Authorization": "Bearer reader-token"})
        denied = client.get("/v1/snapshots?source=stock-web", headers={"Authorization": "Bearer reader-token"})
        assert allowed.status_code == denied.status_code == 200
        assert allowed.json()["total"] == 1
        assert denied.json()["items"] == []


def test_mcp_snapshot_tool_applies_caller_source_scope(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "mcp.db"), credentials=[
        SourceCredential(name="reader", token="reader-token", allowed_write_sources=[],
                         allowed_read_sources=["helloman"], scopes=["events:read"],
                         allowed_privacy_levels=["personal"]),
    ])
    with TestClient(create_app(settings)) as client:
        db = client.app.state.db
        db.ingest_batch_with_cursor("helloman", [EventIn(
            source="helloman", source_event_id="q1", event_type="helloman.quest",
            occurred_at=datetime.now(timezone.utc), summary="Quest", detail={"id": "q", "status": "done"},
        )], None)
        auth = {"Authorization": "Bearer reader-token"}
        initialized = client.post("/mcp", json=_rpc("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION, "clientInfo": {"name": "snapshot-test", "version": "1"},
        }), headers=auth)
        sid = initialized.headers[MCP_SESSION_HEADER]
        client.post("/mcp", json=_rpc("notifications/initialized", {}, None),
                    headers={**auth, MCP_SESSION_HEADER: sid})
        response = client.post("/mcp", json=_rpc("tools/call", {
            "name": "query_snapshots", "arguments": {"source": "stock-web"},
        }), headers={**auth, MCP_SESSION_HEADER: sid})
        structured = response.json()["result"]["structuredContent"]
        assert structured["items"] == []
        assert structured["total"] == 0


def test_related_event_query_filters_entity_and_honors_rest_and_mcp_permissions(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "related.db"), credentials=[
        SourceCredential(name="reader", token="reader-token", allowed_write_sources=[],
                         allowed_read_sources=["helloman"], scopes=["events:read"],
                         allowed_privacy_levels=["personal"]),
    ])
    at = datetime(2026, 12, 15, tzinfo=timezone.utc)
    with TestClient(create_app(settings)) as client:
        db = client.app.state.db
        db.ingest_batch_with_cursor("helloman", [
            EventIn(source="helloman", source_event_id="q1:created", event_type="helloman.quest",
                    occurred_at=at, summary="Created", detail={"id": "q1", "status": "open"},
                    correlation_id="life:42", cause_event_id="input-7"),
            EventIn(source="helloman", source_event_id="q1:done", event_type="helloman.quest",
                    occurred_at=at, summary="Done", detail={"id": "q1", "status": "done"},
                    correlation_id="life:42", cause_event_id="q1:created"),
        ], None)
        auth = {"Authorization": "Bearer reader-token"}
        rest = client.get("/v1/events/related?entity_type=helloman.quest&entity_id=q1&correlation_id=life%3A42",
                          headers=auth)
        assert rest.status_code == 200
        assert rest.json()["total"] == 2
        assert client.get("/v1/events/related?source=stock-web", headers=auth).status_code == 422

        initialized = client.post("/mcp", json=_rpc("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION, "clientInfo": {"name": "related-test", "version": "1"},
        }), headers=auth)
        sid = initialized.headers[MCP_SESSION_HEADER]
        client.post("/mcp", json=_rpc("notifications/initialized", {}, None),
                    headers={**auth, MCP_SESSION_HEADER: sid})
        mcp = client.post("/mcp", json=_rpc("tools/call", {
            "name": "query_related_events", "arguments": {"cause_event_id": "input-7"},
        }), headers={**auth, MCP_SESSION_HEADER: sid})
        assert mcp.json()["result"]["structuredContent"]["total"] == 1


def test_event_volume_uses_authorized_local_hour_and_day_buckets(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "volume.db"), timezone="Asia/Shanghai", credentials=[
        SourceCredential(name="reader", token="reader-token", allowed_write_sources=[],
                         allowed_read_sources=["helloman"], scopes=["events:read"],
                         allowed_privacy_levels=["personal"]),
    ])
    with TestClient(create_app(settings)) as client:
        db = client.app.state.db
        db.ingest_batch_with_cursor("helloman", [
            EventIn(source="helloman", source_event_id="a", event_type="task", occurred_at=datetime(2026, 12, 15, 1, tzinfo=timezone.utc), summary="a"),
            EventIn(source="helloman", source_event_id="b", event_type="task", occurred_at=datetime(2026, 12, 15, 2, tzinfo=timezone.utc), summary="b"),
        ], None)
        headers = {"Authorization": "Bearer reader-token"}
        daily = client.get("/v1/analytics/event-volume?grain=day", headers=headers).json()
        hourly = client.get("/v1/analytics/event-volume?grain=hour", headers=headers).json()
        assert daily["total"] == 2
        assert len(daily["buckets"]) == 1
        assert daily["buckets"][0]["bucket"].startswith("2026-12-15")
        assert len(hourly["buckets"]) == 2

        initialized = client.post("/mcp", json=_rpc("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION, "clientInfo": {"name": "volume-test", "version": "1"},
        }), headers=headers)
        sid = initialized.headers[MCP_SESSION_HEADER]
        client.post("/mcp", json=_rpc("notifications/initialized", {}, None),
                    headers={**headers, MCP_SESSION_HEADER: sid})
        mcp = client.post("/mcp", json=_rpc("tools/call", {
            "name": "event_volume", "arguments": {"grain": "day"},
        }), headers={**headers, MCP_SESSION_HEADER: sid})
        assert mcp.json()["result"]["structuredContent"] == daily
