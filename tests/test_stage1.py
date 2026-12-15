from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import ForwardRule, Settings, SourceCredential, load_settings


def _make_settings(db_path: Path) -> Settings:
    return Settings(
        timezone="Asia/Shanghai",
        db_path=str(db_path),
        credentials=[
            SourceCredential(
                name="app-a",
                token="token-a",
                allowed_write_sources=["app-a"],
                allowed_read_sources=["app-a"],
                scopes=["events:write", "events:read"],
            ),
            SourceCredential(
                name="app-b",
                token="token-b",
                allowed_write_sources=["app-b"],
                allowed_read_sources=["app-b"],
                scopes=["events:write", "events:read"],
            ),
            SourceCredential(
                name="admin-reader",
                token="token-admin",
                allowed_write_sources=[],
                allowed_read_sources=["*"],
                scopes=["events:read", "deliveries:read", "admin:manage"],
            ),
        ],
        forward_rules=[
            ForwardRule(
                name="urgent-webhook",
                sources=["*"],
                levels=["warn", "error", "critical"],
                target_type="webhook",
                target_name="https://example.invalid/hook",
            ),
            ForwardRule(
                name="app-a-bot",
                sources=["app-a"],
                levels=["error"],
                target_type="telegram",
                target_name="ops-bot",
            ),
        ],
    )


def test_load_settings_from_toml_and_env(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
timezone = "Asia/Shanghai"
db_path = "./data/test.db"

[[credentials]]
name = "sim-app"
token_env = "SIM_TOKEN"
allowed_write_sources = ["sim-app"]
allowed_read_sources = ["sim-app"]
scopes = ["events:write", "events:read"]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("SIM_TOKEN", "secret-from-env")
    settings = load_settings(cfg)
    assert settings.timezone == "Asia/Shanghai"
    assert settings.credentials[0].resolved_token() == "secret-from-env"


def test_auth_and_source_isolation(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "hub.db")
    with TestClient(create_app(settings)) as client:
        # Missing token -> 401
        resp = client.post(
            "/v1/events",
            json={
                "source": "app-a",
                "source_event_id": "e1",
                "event_type": "alert",
                "occurred_at": "2026-12-14T10:00:00+08:00",
                "summary": "cpu high",
            },
        )
        assert resp.status_code == 401

        # Cross-source write -> 403
        resp = client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-a"},
            json={
                "source": "app-b",
                "source_event_id": "e1",
                "event_type": "alert",
                "occurred_at": "2026-12-14T10:00:00+08:00",
                "summary": "spoofed",
            },
        )
        assert resp.status_code == 403

        # Valid writes from two sources
        r1 = client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-a"},
            json={
                "source": "app-a",
                "source_event_id": "a-1",
                "event_type": "alert",
                "occurred_at": "2026-12-14T10:00:00+08:00",
                "summary": "disk warn",
                "level": "warn",
            },
        )
        assert r1.status_code == 201

        r2 = client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-b"},
            json={
                "source": "app-b",
                "source_event_id": "b-1",
                "event_type": "task",
                "occurred_at": "2026-12-14T11:00:00+08:00",
                "summary": "task done",
                "level": "info",
            },
        )
        assert r2.status_code == 201

        # app-a only sees app-a events
        q_a = client.get("/v1/events", headers={"Authorization": "Bearer token-a"})
        assert q_a.status_code == 200
        assert q_a.json()["total"] == 1
        assert q_a.json()["items"][0]["source"] == "app-a"

        # admin-reader sees both
        q_admin = client.get("/v1/events", headers={"Authorization": "Bearer token-admin"})
        assert q_admin.status_code == 200
        assert q_admin.json()["total"] == 2


def test_dedup_and_conflict(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "hub.db")
    payload = {
        "source": "app-a",
        "source_event_id": "dup-1",
        "event_type": "alert",
        "occurred_at": "2026-12-14T12:00:00+08:00",
        "summary": "service down",
        "level": "error",
        "detail": {"code": 500},
    }
    with TestClient(create_app(settings)) as client:
        first = client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-a"},
            json=payload,
        )
        assert first.status_code == 201
        assert first.json()["created"] is True
        assert first.json()["deliveries_created"] == 2

        # Exact duplicate -> 200 idempotent, no extra delivery
        second = client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-a"},
            json=payload,
        )
        assert second.status_code == 200
        assert second.json()["deduplicated"] is True
        assert second.json()["deliveries_created"] == 0

        # Same ID, modified summary -> 409 Conflict
        conflict_payload = {**payload, "summary": "different summary"}
        conflict = client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-a"},
            json=conflict_payload,
        )
        assert conflict.status_code == 409

        deliveries = client.get(
            "/v1/deliveries",
            headers={"Authorization": "Bearer token-admin"},
        )
        assert deliveries.status_code == 200
        assert deliveries.json()["total"] == 2


def test_pagination_summary_and_restart_recovery(tmp_path: Path) -> None:
    db_file = tmp_path / "hub.db"
    settings = _make_settings(db_file)

    with TestClient(create_app(settings)) as client:
        events = [
            ("a-1", "2026-12-13T23:30:00+08:00", "info", "heartbeat"),
            ("a-2", "2026-12-13T16:30:00+00:00", "warn", "beijing 2026-12-14 00:30"),
            ("a-3", "2026-12-14T09:00:00+08:00", "error", "oom"),
        ]
        for eid, ts, lvl, msg in events:
            r = client.post(
                "/v1/events",
                headers={"Authorization": "Bearer token-a"},
                json={
                    "source": "app-a",
                    "source_event_id": eid,
                    "event_type": "alert",
                    "occurred_at": ts,
                    "summary": msg,
                    "level": lvl,
                },
            )
            assert r.status_code == 201

        # Pagination: limit=2
        p1 = client.get(
            "/v1/events?limit=2&offset=0",
            headers={"Authorization": "Bearer token-a"},
        ).json()
        assert p1["total"] == 3
        assert len(p1["items"]) == 2
        assert p1["has_more"] is True
        assert p1["next_offset"] == 2

        p2 = client.get(
            "/v1/events?limit=2&offset=2",
            headers={"Authorization": "Bearer token-a"},
        ).json()
        assert len(p2["items"]) == 1
        assert p2["has_more"] is False
        assert p2["next_offset"] is None

        # Summary by source and Asia/Shanghai date
        summary = client.get(
            "/v1/summary",
            headers={"Authorization": "Bearer token-a"},
        ).json()
        assert summary["timezone"] == "Asia/Shanghai"
        assert summary["total"] == 3
        assert summary["by_source"] == {"app-a": 3}
        assert summary["by_level"] == {"info": 1, "warn": 1, "error": 1}
        assert summary["by_date"] == {"2026-12-13": 1, "2026-12-14": 2}

    # Simulate service restart using a brand new app instance on the same SQLite DB
    with TestClient(create_app(settings)) as restarted_client:
        assert restarted_client.get("/health").json() == {"ok": True}
        health = restarted_client.get(
            "/v1/admin/health", headers={"Authorization": "Bearer token-admin"}
        ).json()
        assert health["status"] == "ok"
        assert health["events_total"] == 3
        # a-2 (warn -> 1 rule) + a-3 (error -> 2 rules) = 3 pending deliveries
        assert health["pending_deliveries"] == 3

        pending = restarted_client.get(
            "/v1/deliveries?status=pending",
            headers={"Authorization": "Bearer token-admin"},
        ).json()
        assert pending["total"] == 3

        # Idempotent replay after restart still deduplicates
        replay = restarted_client.post(
            "/v1/events",
            headers={"Authorization": "Bearer token-a"},
            json={
                "source": "app-a",
                "source_event_id": "a-3",
                "event_type": "alert",
                "occurred_at": "2026-12-14T09:00:00+08:00",
                "summary": "oom",
                "level": "error",
            },
        )
        assert replay.status_code == 200
        assert replay.json()["deduplicated"] is True
