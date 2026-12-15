from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from zzhuan.adapters import NowledgeMemAdapter
from zzhuan.app import _ensure_default_workers
from zzhuan.auth import Principal
from zzhuan.config import NowledgeMemConfig, Settings
from zzhuan.db import Database
from zzhuan.nowledge import NowledgeMemClient
from zzhuan.review import build_structured_review, distill_review_to_nowledge


def test_nowledge_client_and_adapter_backfill_and_incremental() -> None:
    calls: list[tuple[str, str]] = []
    wm_content = "# Daily Briefing\nFocus on zZhuan deployment."

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/memories" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "memories": [
                        {
                            "id": "mem-1",
                            "title": "FastAPI Lifespan",
                            "content": "Background workers start in lifespan.",
                            "unit_type": "learning",
                            "importance": 0.8,
                            "labels": ["python"],
                            "updated_at": "2026-12-15T01:00:00Z",
                        }
                    ]
                },
            )
        if request.url.path == "/threads" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "threads": [
                        {
                            "id": "thr-1",
                            "title": "VPS Upgrade",
                            "source": "antigravity",
                            "message_count": 12,
                            "updated_at": "2026-12-15T02:00:00Z",
                        }
                    ]
                },
            )
        if request.url.path == "/agent/working-memory" and request.method == "GET":
            return httpx.Response(
                200,
                json={"content": wm_content, "space_id": "default", "updated_at": "2026-12-15T03:00:00Z"},
            )
        if request.url.path == "/memories/search" and request.method == "POST":
            return httpx.Response(200, json={"memories": []})
        if request.url.path == "/memories" and request.method == "POST":
            return httpx.Response(201, json={"id": "mem-distilled-1"})
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(
            base_url="https://nowmem.example.invalid",
            transport=httpx.MockTransport(handler),
        ) as http:
            client = NowledgeMemClient("https://nowmem.example.invalid", token="sec", client=http)
            adapter = NowledgeMemAdapter(client, default_space="default")

            first = await adapter.poll(cursor=None)
            assert first.is_backfill is True
            assert len(first.events) == 3
            assert first.memories_fetched == 1
            assert first.threads_fetched == 1
            assert first.working_memory_fetched is True

            # Second poll with unchanged data produces 0 new events
            second = await adapter.poll(cursor=first.cursor)
            assert second.is_backfill is False
            assert len(second.events) == 0

            # Distill review back to Nowledge Mem
            res = await distill_review_to_nowledge(
                client,
                {"date_from": "2026-12-14", "date_to": "2026-12-15", "draft": "Summary text"},
                space="default",
                operation_id="op-distill-1",
            )
            assert res is not None
            assert res["memory_id"] == "mem-distilled-1"

    asyncio.run(_run())
    assert ("GET", "/memories") in calls
    assert ("GET", "/threads") in calls
    assert ("GET", "/agent/working-memory") in calls
    assert ("POST", "/memories") in calls


def test_review_includes_working_memory_and_threads(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    db.init_schema()

    class FakeNowledge:
        async def search_memories(self, query: str, space: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
            return [{"memory_id": "m1", "title": "Goal", "content": "Ship zZhuan", "space": "default", "updated_at": "2026-12-15T00:00:00Z"}]

        async def get_working_memory(self, space: str | None = None) -> dict[str, Any]:
            return {"content": "Today: verify Nowledge sync.", "space": "default", "updated_at": "2026-12-15T01:00:00Z"}

        async def list_threads(self, space: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
            return [{"thread_id": "t1", "title": "zZhuan setup", "source": "antigravity", "updated_at": "2026-12-15T02:00:00Z"}]

    principal = Principal(
        name="tester",
        allowed_write_sources=frozenset(),
        allowed_read_sources=frozenset({"*"}),
        scopes=frozenset({"events:read"}),
        allowed_privacy_levels=frozenset({"public", "internal", "personal"}),
    )
    report = asyncio.run(
        build_structured_review(
            db,
            principal,
            timezone.utc,
            nowledge_client=FakeNowledge(),
        )
    )
    assert report["working_memory"]["content"] == "Today: verify Nowledge sync."
    assert len(report["recent_threads"]) == 1
    assert report["recent_threads"][0]["thread_id"] == "t1"
    db.close()


def test_ensure_default_workers_seeds_once(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    db.init_schema()
    settings = Settings(
        db_path=str(tmp_path / "hub.db"),
        nowledge_mem=NowledgeMemConfig(base_url="https://nowmem.example.invalid"),
    )
    _ensure_default_workers(db, settings)
    digests = db.get_schedule("process-digests")
    daily = db.get_schedule("daily-nowledge-review")
    assert digests is not None and digests["enabled"] is True
    assert daily is not None and daily["action"] == "ai_review"

    # Existing schedule edits must not be overwritten
    db.upsert_schedule(
        {
            "name": "process-digests",
            "kind": "interval",
            "action": "process_digests",
            "interval_seconds": 7200,
            "run_at": None,
            "payload": {},
            "enabled": False,
        },
        datetime.now(timezone.utc).isoformat(),
    )
    _ensure_default_workers(db, settings)
    updated = db.get_schedule("process-digests")
    assert updated is not None and updated["interval_seconds"] == 7200 and updated["enabled"] is False
    db.close()
