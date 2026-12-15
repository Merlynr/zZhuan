from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from zzhuan.app import AdminRuntimeConfig, create_app
from zzhuan.config import Settings, SourceCredential


def _settings(db_path: Path) -> Settings:
    return Settings(
        db_path=str(db_path),
        credentials=[SourceCredential(
            name="operator", token="admin-token", allowed_write_sources=["*"],
            allowed_read_sources=["*"], scopes=["admin:manage", "events:read", "events:write"],
        )],
    )


def test_admin_runtime_config_is_allowlisted_audited_and_rollbackable(tmp_path: Path) -> None:
    settings = _settings(tmp_path / "hub.db")
    headers = {"Authorization": "Bearer admin-token"}
    first = {
        "forward_rules": [{"name": "ops", "sources": ["app"], "event_types": ["alert"],
                           "levels": ["error"], "target_type": "webhook", "target_name": "alerts"}],
        "data_rules": [{"name": "drop-ping", "event_types": ["health.ping"], "action": "drop"}],
        "retention_days": 120, "max_event_hops": 3, "prune_interval_seconds": 900,
    }
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/admin/config").status_code == 401
        initial = client.get("/v1/admin/config", headers=headers)
        assert initial.status_code == 200
        assert "credentials" not in initial.text and "admin-token" not in initial.text

        saved = client.put("/v1/admin/config", headers=headers, json=first)
        assert saved.status_code == 200, saved.text
        rev1 = saved.json()["revision_id"]
        assert saved.json()["actor"] == "operator"
        assert saved.json()["settings"]["retention_days"] == 120
        assert settings.retention_days == 120
        history_detail = client.get(f"/v1/admin/config/revisions/{rev1}", headers=headers)
        assert history_detail.status_code == 200
        assert history_detail.json()["settings"] == AdminRuntimeConfig.model_validate(first).model_dump(mode="json")
        assert "token" not in history_detail.text and "secret" not in history_detail.text

        second = {**first, "retention_days": 30}
        saved2 = client.put("/v1/admin/config", headers=headers, json=second)
        rev2 = saved2.json()["revision_id"]
        assert rev2 > rev1

        rejected = client.put("/v1/admin/config", headers=headers, json={**second, "token": "should-not-store"})
        assert rejected.status_code == 422
        assert client.get("/v1/admin/config", headers=headers).json()["revision_id"] == rev2

        rolled = client.post(f"/v1/admin/config/rollback/{rev1}", headers=headers)
        assert rolled.status_code == 200, rolled.text
        assert rolled.json()["action"] == "rollback"
        assert rolled.json()["based_on_revision"] == rev1
        assert rolled.json()["settings"]["retention_days"] == 120
        assert settings.retention_days == 120
        assert [row["action"] for row in rolled.json()["history"]][:3] == ["rollback", "update", "update"]

        missing = client.post("/v1/admin/config/rollback/9999", headers=headers)
        assert missing.status_code == 404

    # Active configuration is restored from SQLite when the service restarts.
    with TestClient(create_app(_settings(tmp_path / "hub.db"))) as restarted:
        current = restarted.get("/v1/admin/config", headers=headers)
        assert current.status_code == 200
        assert current.json()["settings"]["retention_days"] == 120

