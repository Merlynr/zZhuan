from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import Settings, SourceCredential
from zzhuan.db import Database
from zzhuan.pet_access import MANAGED, legacy_pet

ACCESS = "/v1/admin/pet-access"
OVERVIEW = "/v1/admin/overview"
STOCK = "/v1/integrations/stock-web"
SYNC = STOCK + "/pet-sync"


def headers(token="operator"):
    return {"Authorization": "Bearer " + token}


def reader(name="desktop-pet", **kwargs):
    values = dict(name=name, token=name + "-key", allowed_read_sources=["stock-web"],
                  scopes=["events:read"])
    return SourceCredential(**{**values, **kwargs})


def settings(path: Path, *accounts):
    return Settings(db_path=str(path), credentials=[
        SourceCredential(name="operator", token="operator", scopes=["admin:manage"]),
        SourceCredential(name="shared", token="shared", scopes=["events:read", "events:write"],
                         allowed_read_sources=["*"], allowed_write_sources=["*"]),
        *accounts,
    ])


def overview(client):
    return client.get(OVERVIEW, headers=headers()).json()["pet_access"]


def change(client, entry, action, token="operator"):
    return client.post(ACCESS, headers=headers(token),
                       json={"name": entry["name"], "action": action, "revision": entry["revision"]})


def simulate_upgrade(path):
    db = Database(path)
    db.init_schema()
    db._conn.execute("DROP TABLE pet_access")
    db._conn.execute("DELETE FROM schema_migrations WHERE version=17")
    db.close()


def test_upgrade_grant_once_revoke_survives_restart_and_preserves_other_permissions(tmp_path):
    path = tmp_path / "hub.db"
    simulate_upgrade(path)
    auth = headers("desktop-pet-key")
    with TestClient(create_app(settings(path, reader()))) as client:
        state, = overview(client)["existing"]
        assert state["enabled"] and state["origin"] == "upgrade"
        assert client.post(SYNC, headers=auth, json={}).status_code == 200
        assert change(client, state, "disable").status_code == 200
        assert change(client, state, "enable").status_code == 409
        assert client.post(SYNC, headers=auth, json={}).status_code == 403
        assert client.get(STOCK + "/pet-state", headers=auth).status_code == 200
    with TestClient(create_app(settings(path, reader()))) as client:
        assert client.post(SYNC, headers=auth, json={}).status_code == 403
        state, = overview(client)["existing"]
        assert not state["enabled"] and state["actor"] == "operator"
        assert change(client, state, "enable").status_code == 200
        assert client.post(SYNC, headers=auth, json={}).status_code == 200


@pytest.mark.parametrize("accounts", [
    [reader(), reader("xiaoman")], [reader(), reader(token="duplicate")],
    [reader(allowed_read_sources=["*"])], [reader(allowed_privacy_levels=["public"])],
    [reader(scopes=["events:read", "admin:manage"])], [reader("stock-source")],
    [reader(allowed_write_sources=["helloman"])], [reader(scopes=["events:write"])],
])
def test_upgrade_never_selects_ambiguous_or_ineligible_accounts(tmp_path, accounts):
    assert legacy_pet(settings(tmp_path / "hub.db", *accounts)) is None


def test_new_deployment_manual_approval_and_shared_credential_guard(tmp_path):
    with TestClient(create_app(settings(tmp_path / "hub.db", reader()))) as client:
        state, = overview(client)["existing"]
        assert not state["enabled"]
        assert change(client, state, "enable", "desktop-pet-key").status_code == 403
        assert change(client, {"name": "shared", "revision": None}, "enable").status_code == 400
        assert change(client, state, "enable").status_code == 200
        assert client.post(SYNC, headers=headers("shared"), json={}).status_code == 403
        assert client.post(SYNC, headers=headers("desktop-pet-key"), json={}).status_code == 200


def test_managed_token_is_one_time_scoped_rotatable_and_revocable(tmp_path):
    path = tmp_path / "hub.db"
    with TestClient(create_app(settings(path))) as client:
        empty = overview(client)["managed"]
        assert change(client, empty, "issue", "shared").status_code == 403
        result = change(client, empty, "issue")
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        token = result.json()["token"]
        assert token not in client.get(OVERVIEW, headers=headers()).text
        db = client.app.state.db
        assert token not in str(db.pet_access(MANAGED))
        assert db.pet_access(MANAGED)["token_hash"] not in client.get(OVERVIEW, headers=headers()).text
        assert change(client, empty, "issue").status_code == 409
        assert client.get(STOCK + "/pet-state", headers=headers(token)).status_code == 200
        assert client.get(OVERVIEW, headers=headers(token)).status_code == 401
        assert client.get("/v1/events", headers=headers(token)).status_code == 401
        assert client.post(STOCK + "/positions", headers=headers(token), json={
            "operation_id": "test", "action": "remove", "payload": {"code": "000001"}}).status_code == 401
        assert client.post(SYNC, headers=headers(token), json={"receipts": {}}).status_code == 200
    with TestClient(create_app(settings(path))) as client:
        assert client.post(SYNC, headers=headers(token), json={}).status_code == 200
        old = overview(client)["managed"]
        replacement = change(client, old, "rotate").json()["token"]
        assert change(client, old, "revoke").status_code == 409
        assert client.post(SYNC, headers=headers(token), json={}).status_code == 401
        assert client.post(SYNC, headers=headers(replacement), json={}).status_code == 200
        assert change(client, overview(client)["managed"], "revoke").status_code == 200
        assert client.post(SYNC, headers=headers(replacement), json={}).status_code == 401
        assert not overview(client)["managed"]["enabled"]


def test_bootstrap_token_and_admin_browser_session(tmp_path):
    with TestClient(create_app(settings(tmp_path / "hub.db", reader(token=None))),
                    base_url="https://testserver") as client:
        session = client.post("/v1/admin/session", headers={**headers(), "X-ZZhuan-Session": "console"})
        tag = session.json()["tag"]
        assert client.post(ACCESS, headers={"X-ZZhuan-Session": tag}, json={
            "name": "desktop-pet", "action": "enable", "revision": None}).status_code == 200
        assert client.post(ACCESS, headers={"X-ZZhuan-Session": tag, "Origin": "https://wrong.invalid"},
                           json={"name": MANAGED, "action": "issue", "revision": None}).status_code == 403
        assert client.app.state.db.bootstrap_hash("desktop-pet")
