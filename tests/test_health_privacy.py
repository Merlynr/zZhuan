from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import Settings, SourceCredential


def test_public_health_is_minimal_and_details_require_admin(tmp_path: Path) -> None:
    settings = Settings(
        db_path=str(tmp_path / "hub.db"),
        credentials=[SourceCredential(
            name="admin", token="admin-token", allowed_write_sources=["*"],
            allowed_read_sources=["*"], scopes=["admin:manage"],
        )],
    )
    with TestClient(create_app(settings)) as client:
        public = client.get("/health")
        assert public.status_code == 200
        assert public.json() == {"ok": True}

        denied = client.get("/v1/admin/health")
        assert denied.status_code == 401

        detailed = client.get("/v1/admin/health", headers={"Authorization": "Bearer admin-token"})
        assert detailed.status_code == 200
        assert detailed.json()["timezone"] == settings.timezone
        assert "events_total" in detailed.json()

        audit_denied = client.get("/v1/admin/audit/external-mcp")
        assert audit_denied.status_code == 401
        client.app.state.db.record_external_mcp_audit(
            actor="client", server_name="mem", tool_name="search", operation_id=None,
            status="completed", request_hash="h123",
        )
        audit = client.get("/v1/admin/audit/external-mcp", headers={"Authorization": "Bearer admin-token"})
        assert audit.status_code == 200
        assert audit.json()["items"][0]["request_hash"] == "h123"

        console = client.get("/admin")
        assert console.status_code == 200
        assert "规则预览" in console.text

        preview = client.post("/v1/admin/rules/preview", headers={"Authorization": "Bearer admin-token"}, json={
            "source": "app", "source_event_id": "preview-1", "event_type": "alert",
            "occurred_at": "2027-01-01T00:00:00Z", "summary": "test", "level": "warn",
        })
        assert preview.status_code == 200
        assert preview.json()["dropped"] is False
