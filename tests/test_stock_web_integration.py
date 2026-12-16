from __future__ import annotations

from pathlib import Path
import httpx
from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import Settings, SourceCredential


def test_stock_web_kind_mapping_snapshots_and_bidirectional_positions(tmp_path: Path) -> None:
    positions_store: list[dict] = [{"code": "600519", "name": "贵州茅台", "shares": 100, "buy_price": 1500.0}]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/monitor/state":
            return httpx.Response(200, json={
                "feed": {
                    "cursor": "ep1.1",
                    "more": False,
                    "gap": False,
                    "items": [
                        {
                            "uid": "ep1.1",
                            "kind": "pos_sl",
                            "name": "贵州茅台",
                            "signal": "跌破止损位",
                            "event_ts": 1700000000,
                        }
                    ],
                },
                "reports": [
                    {"day": "2026-12-16", "kind": "brief_close", "title": "收盘简报", "event_ts": 1700001000}
                ],
            })
        if request.url.path == "/api/positions":
            return httpx.Response(200, json={"list": list(positions_store)})
        if request.url.path == "/api/market/overview":
            return httpx.Response(200, json={"indices": [{"code": "000001", "name": "上证指数", "pct": 0.5}]})
        if request.url.path == "/api/positions/upsert":
            body = request.read()
            import json
            item = json.loads(body)
            positions_store.append(item)
            return httpx.Response(200, json={"list": list(positions_store)})
        if request.url.path == "/api/positions/remove":
            return httpx.Response(200, json={"list": []})
        return httpx.Response(404)

    settings = Settings(
        db_path=str(tmp_path / "hub.db"),
        stock_web={"enabled": True, "base_url": "https://stock-web.example.invalid", "interval_seconds": 60.0},
        credentials=[
            SourceCredential(
                name="pet",
                token="pet-token",
                allowed_write_sources=["stock-web"],
                allowed_read_sources=["stock-web"],
                allowed_privacy_levels=["public", "internal", "personal", "sensitive"],
                allowed_event_fields=["*"],
                scopes=["events:read", "events:write", "mcp:write"],
            ),
        ],
    )
    headers = {"Authorization": "Bearer pet-token"}
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    with TestClient(create_app(settings, http_client=async_client)) as client:
        # 1. Sync alerts, brief report, and positions from stock-web
        sync_res = client.post("/v1/sync/stock-web/run", headers=headers)
        assert sync_res.status_code == 200, sync_res.text

        # 2. Pet reads aggregated state (alerts + briefs + positions) and market pass-through
        pet_state = client.get("/v1/integrations/stock-web/pet-state", headers=headers)
        assert pet_state.status_code == 200
        body = pet_state.json()
        assert any(a["event_type"] == "stock.pos_sl" and a["level"] == "error" for a in body["alerts"])
        assert len(body["reports"]) == 1
        assert len(body["positions"]) == 1
        assert body["positions"][0]["entity_id"] == "600519"

        mkt = client.get("/v1/integrations/stock-web/market", headers=headers)
        assert mkt.status_code == 200
        assert mkt.json()["indices"][0]["code"] == "000001"

        # 3. Pet opens a new position idempotently through the hub
        op_body = {
            "operation_id": "op-buy-001",
            "action": "upsert",
            "payload": {"code": "000001", "name": "平安银行", "shares": 200, "buy_price": 11.5},
        }
        r1 = client.post("/v1/integrations/stock-web/positions", headers=headers, json=op_body)
        assert r1.status_code == 200, r1.text
        assert r1.json()["status"] == "completed"
        assert r1.json()["deduplicated"] is False

        # Replaying the same operation_id is deduplicated and does not double-upsert
        r2 = client.post("/v1/integrations/stock-web/positions", headers=headers, json=op_body)
        assert r2.status_code == 200
        assert r2.json()["deduplicated"] is True
        assert len(positions_store) == 2

        # Different payload with same operation_id returns 409 conflict
        r_conflict = client.post(
            "/v1/integrations/stock-web/positions",
            headers=headers,
            json={**op_body, "action": "remove"},
        )
        assert r_conflict.status_code == 409
