from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import Settings, SourceCredential
from zzhuan.db import Database


def test_pending_operation_resolution_records_audited_retry_handoff(tmp_path: Path) -> None:
    path = tmp_path / "ops.db"
    settings = Settings(
        db_path=str(path),
        credentials=[SourceCredential(name="admin", token="admin-token", scopes=["*"])],
    )
    db = Database(path)
    db.init_schema()
    db._save_idempotent_op_if_absent(
        operation_id="op-ambiguous", action_type="dispatch_quest", actor="tester",
        payload_hash="hash", status="pending_verification",
        result_json=json.dumps({"status": "pending_verification", "operation_id": "op-ambiguous"}),
        external_id=None, error_message="timeout", now_iso="2026-12-15T00:00:00+00:00",
    )
    db.close()

    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/v1/admin/operations/op-ambiguous/resolve",
            headers={"Authorization": "Bearer admin-token"},
            json={"decision": "confirmed_not_executed", "evidence": "Verified upstream task list"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "failed"
        assert payload["retry_operation_id"]
        assert payload["retry_operation_id"] != "op-ambiguous"
        assert client.get("/v1/operations/op-ambiguous", headers={"Authorization": "Bearer admin-token"}).json()["status"] == "failed"
        second = client.post(
            "/v1/admin/operations/op-ambiguous/resolve",
            headers={"Authorization": "Bearer admin-token"},
            json={"decision": "confirmed_succeeded", "evidence": "duplicate"},
        )
        assert second.status_code == 409
        assert client.app.state.db._conn.execute("SELECT COUNT(*) FROM operation_resolutions").fetchone()[0] == 1
