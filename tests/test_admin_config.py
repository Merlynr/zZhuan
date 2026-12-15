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


def test_admin_overview_schedules_and_batch_retry(tmp_path: Path) -> None:
    settings = Settings(
        db_path=str(tmp_path / "hub.db"),
        credentials=[SourceCredential(
            name="operator",
            token="super-secret-admin-token",
            allowed_write_sources=["*"],
            allowed_read_sources=["*"],
            scopes=["admin:manage", "events:read", "events:write", "deliveries:write"],
        )],
    )
    headers = {"Authorization": "Bearer super-secret-admin-token"}
    with TestClient(create_app(settings)) as client:
        overview = client.get("/v1/admin/overview", headers=headers)
        assert overview.status_code == 200
        body = overview.json()
        assert body["principal"]["name"] == "operator"
        assert "admin:manage" in body["principal"]["scopes"]
        assert "super-secret-admin-token" not in overview.text

        # Create, toggle via PATCH, and trigger via POST .../run
        created = client.put(
            "/v1/admin/schedules/manual-dlv",
            headers=headers,
            json={
                "name": "manual-dlv",
                "kind": "interval",
                "action": "process_deliveries",
                "interval_seconds": 3600,
                "enabled": True,
            },
        )
        assert created.status_code == 200

        toggled = client.patch(
            "/v1/admin/schedules/manual-dlv",
            headers=headers,
            json={"enabled": False, "interval_seconds": 1800},
        )
        assert toggled.status_code == 200
        assert toggled.json()["enabled"] == 0
        assert toggled.json()["interval_seconds"] == 1800

        triggered = client.post("/v1/admin/schedules/manual-dlv/run", headers=headers)
        assert triggered.status_code == 200
        assert triggered.json()["action"] == "process_deliveries"

        # Batch retry endpoint handles empty or missing IDs cleanly
        retried = client.post("/v1/admin/deliveries/retry-failed", headers=headers, json={})
        assert retried.status_code == 200
        assert retried.json()["count"] == 0

        console = client.get("/admin")
        assert console.status_code == 200
        assert "LIVE DATAFLOW TOPOLOGY" in console.text
        assert "规则预览" in console.text


def test_admin_service_connections_hot_reload_and_preserve_env_secrets(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_STOCK_TOKEN", "stock-secret-123")
    monkeypatch.setenv("TEST_HM_TOKEN", "hm-secret-456")
    db_path = tmp_path / "hub.db"

    def make_settings() -> Settings:
        return Settings(
            db_path=str(db_path),
            stock_web={"enabled": False, "base_url": "", "token_env": "TEST_STOCK_TOKEN", "interval_seconds": 60.0},
            helloman={"enabled": False, "base_url": "", "token_env": "TEST_HM_TOKEN", "interval_seconds": 60.0},
            credentials=[SourceCredential(
                name="operator", token="admin-token", allowed_write_sources=["*"],
                allowed_read_sources=["*"], scopes=["admin:manage", "events:read", "events:write"],
            )],
        )

    headers = {"Authorization": "Bearer admin-token"}
    settings = make_settings()
    with TestClient(create_app(settings)) as client:
        current = client.get("/v1/admin/config", headers=headers).json()["settings"]
        assert "stock-secret-123" not in str(current)
        assert "hm-secret-456" not in str(current)
        assert current["stock_web"]["token_env"] == "TEST_STOCK_TOKEN"

        updated_payload = {
            **current,
            "stock_web": {"enabled": True, "base_url": "http://127.0.0.1:8081", "token_env": "TEST_STOCK_TOKEN", "interval_seconds": 30.0, "quest_path": "/api/quests"},
            "helloman": {"enabled": True, "base_url": "https://hm.example.invalid", "token_env": "TEST_HM_TOKEN", "interval_seconds": 45.0, "quest_path": "/api/v2/quests"},
            "nowledge_mem": {"base_url": "http://nowledge-mem:8000", "default_space": "ops", "timeout_seconds": 15.0},
            "webhook_targets": [{"name": "local-hook", "url": "http://host.docker.internal:9000/hook", "trusted_hosts": ["host.docker.internal"], "max_privacy_level": "internal"}],
        }
        saved = client.put("/v1/admin/config", headers=headers, json=updated_payload)
        assert saved.status_code == 200, saved.text
        assert settings.stock_web.enabled is True
        assert settings.stock_web.base_url == "http://127.0.0.1:8081"
        assert settings.stock_web.interval_seconds == 30.0
        # Secrets from env remain intact and are never exposed in config responses.
        assert settings.stock_web.resolved_token() == "stock-secret-123"
        assert settings.helloman.resolved_token() == "hm-secret-456"
        assert client.app.state.nowledge_client is not None
        assert client.app.state.quest_client is not None

    with TestClient(create_app(make_settings())) as restarted:
        res = restarted.get("/v1/admin/overview", headers=headers)
        assert res.status_code == 200
        upstreams = res.json()["upstreams"]
        assert upstreams["stock_web"]["enabled"] is True
        assert upstreams["stock_web"]["base_url"] == "http://127.0.0.1:8081"
        assert upstreams["helloman"]["interval_seconds"] == 45.0
        assert upstreams["nowledge_mem"]["base_url"] == "http://nowledge-mem:8000"


def test_admin_bots_models_mcp_retry_and_timezone_preserve_env_secrets(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BOT_TOKEN_ENV", "tg-secret-999")
    monkeypatch.setenv("LLM_KEY_ENV", "llm-secret-888")
    monkeypatch.setenv("INBOUND_SEC_ENV", "wh-secret-777")
    settings = Settings(
        db_path=str(tmp_path / "hub.db"),
        telegram_bots=[{"alias": "ops-bot", "token_env": "BOT_TOKEN_ENV", "chat_id": "-1001"}],
        ai_models=[{"alias": "local-llm", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b", "locality": "local", "api_key_env": "LLM_KEY_ENV"}],
        inbound_webhooks=[{"name": "mon", "source": "uptime", "secret_env": "INBOUND_SEC_ENV"}],
        credentials=[SourceCredential(
            name="operator", token="admin-token", allowed_write_sources=["*"],
            allowed_read_sources=["*"], scopes=["admin:manage", "ai:use"],
        )],
    )
    headers = {"Authorization": "Bearer admin-token"}
    with TestClient(create_app(settings)) as client:
        current = client.get("/v1/admin/config", headers=headers).json()["settings"]
        assert "tg-secret-999" not in str(current)
        assert "llm-secret-888" not in str(current)
        assert "wh-secret-777" not in str(current)

        updated = {
            **current,
            "timezone": "UTC",
            "retry_policy": {"max_attempts": 5, "base_delay_seconds": 2.0, "max_delay_seconds": 30.0, "backoff_factor": 2.0},
            "telegram_bots": [{"alias": "ops-bot", "token_env": "BOT_TOKEN_ENV", "chat_id": "-100999", "topic_id": 42, "max_privacy_level": "internal"}],
            "ai_models": [{"alias": "local-llm", "base_url": "http://host.docker.internal:11434/v1", "model": "qwen2.5:14b", "api_key_env": "LLM_KEY_ENV", "locality": "local", "allowed_apps": ["*"], "allowed_sources": ["*"], "max_concurrency": 3}],
            "external_mcp_servers": [{"name": "mem-mcp", "url": "http://nowledge-mem:8000/mcp", "token_env": "EXT_MCP_ENV", "allowed_tools": ["search"], "write_tools": []}],
            "inbound_webhooks": [{"name": "mon", "source": "uptime-v2", "secret_env": "INBOUND_SEC_ENV", "field_paths": {}, "defaults": {}, "max_skew_seconds": 120}],
        }
        res = client.put("/v1/admin/config", headers=headers, json=updated)
        assert res.status_code == 200, res.text
        assert settings.timezone == "UTC"
        assert settings.retry_policy.max_attempts == 5
        assert settings.telegram_bots[0].chat_id == "-100999"
        assert settings.telegram_bots[0].resolved_token() == "tg-secret-999"
        assert settings.ai_models[0].model == "qwen2.5:14b"
        assert settings.ai_models[0].resolved_api_key() == "llm-secret-888"
        assert settings.inbound_webhooks[0].resolved_secret() == "wh-secret-777"
        assert "local-llm" in client.app.state.ai_gateway._aliases
        assert client.app.state.ai_gateway._aliases["local-llm"].model == "qwen2.5:14b"

