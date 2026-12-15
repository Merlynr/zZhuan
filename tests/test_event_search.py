from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from zoneinfo import ZoneInfo

from zzhuan.app import create_app
from zzhuan.config import Settings, SourceCredential
from zzhuan.db import Database, EventIn


def test_fts5_trigram_search_supports_chinese_and_rebuilds_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "search.db"
    db = Database(db_path)
    db.init_schema()
    db.ingest_event(EventIn(
        source="notes", source_event_id="n1", event_type="note",
        occurred_at=datetime.now(timezone.utc), summary="我的投资计划与目标持续推进",
    ), [])
    found = db.search_events("投资计划", allowed_sources=frozenset({"notes"}), zone=ZoneInfo("UTC"))
    assert found["total"] == 1
    assert found["items"][0].source_event_id == "n1"
    assert db.search_events("投资", allowed_sources=frozenset({"notes"}), zone=ZoneInfo("UTC"))["total"] == 0
    db.close()

    reopened = Database(db_path)
    reopened.init_schema()
    found_after_restart = reopened.search_events("计划与目标", allowed_sources=frozenset({"notes"}), zone=ZoneInfo("UTC"))
    assert found_after_restart["total"] == 1
    reopened.close()


def test_rest_search_uses_source_and_privacy_grants(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "api.db"), credentials=[
        SourceCredential(name="reader", token="reader-token", allowed_write_sources=[],
                         allowed_read_sources=["notes"], allowed_privacy_levels=["public"],
                         scopes=["events:read"]),
    ])
    with TestClient(create_app(settings)) as client:
        db = client.app.state.db
        for source, event_id, privacy in [("notes", "public-1", "public"),
                                          ("notes", "personal-1", "personal"),
                                          ("other", "other-1", "public")]:
            db.ingest_event(EventIn(
                source=source, source_event_id=event_id, event_type="note",
                occurred_at=datetime.now(timezone.utc), summary="投资计划长期复盘",
                privacy_level=privacy,
            ), [])
        response = client.get("/v1/events/search?q=投资计划", headers={
            "Authorization": "Bearer reader-token",
        })
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["items"][0]["source_event_id"] == "public-1"

