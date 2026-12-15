from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from zzhuan.config import ForwardRule
from zzhuan.db import Database, EventIn


def test_digest_rule_persists_and_groups_events_across_restart(tmp_path: Path) -> None:
    path = tmp_path / "digest.db"
    rule = ForwardRule(name="hourly", sources=["app"], target_type="webhook", target_name="hook",
                       mode="digest", digest_window_seconds=60)
    db = Database(path)
    db.init_schema()
    try:
        for event_id in ("one", "two"):
            db.ingest_event(EventIn(source="app", source_event_id=event_id, event_type="note",
                                    occurred_at=datetime.now(timezone.utc), summary=event_id), [rule])
        batches = db.claim_due_digest_batches((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        assert len(batches) == 1
        assert {event.source_event_id for event in batches[0]["events"]} == {"one", "two"}
        digest_key = batches[0]["digest_key"]
        db.close()

        db = Database(path)
        db.init_schema()
        reclaimed = db.claim_due_digest_batches(
            (datetime.now(timezone.utc) + timedelta(hours=1, seconds=61)).isoformat())
        assert len(reclaimed) == 1
        assert reclaimed[0]["digest_key"] == digest_key
        assert db.finish_digest_batch(digest_key, reclaimed[0]["lease_token"], status="sent", attempts=1)
        assert db.claim_due_digest_batches((datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()) == []
    finally:
        db.close()
