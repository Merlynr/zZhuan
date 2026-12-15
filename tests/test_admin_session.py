import hashlib

import pytest
from fastapi.testclient import TestClient

from zzhuan import admin_session
from zzhuan.app import create_app
from zzhuan.config import Settings, SourceCredential

URL = "https://hub.test"
PATH = "/v1/admin/session"
HEALTH = "/v1/admin/health"
HEADERS = {admin_session.HEADER: "console", "Origin": URL, "Sec-Fetch-Site": "same-origin"}
LOGIN = {**HEADERS, "Authorization": "Bearer admin-only-test"}


def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "hub.db"), credentials=[
        SourceCredential(name="operator", token="admin-only-test", scopes=["admin:manage"]),
        SourceCredential(name="writer", token="app-only-test", scopes=["events:write"]),
    ])


def login(client):
    response = client.post(PATH, headers=LOGIN)
    assert response.status_code == 200, response.text
    assert "admin-only-test" not in response.text
    assert response.headers["cache-control"] == "no-store"
    cookie = response.headers["set-cookie"].lower()
    for attr in ("secure", "httponly", "samesite=strict", "max-age=86400", "path=/"):
        assert attr in cookie
    return {**HEADERS, admin_session.HEADER: response.json()["tag"]}


def test_restore_absolute_expiry_and_restart(tmp_path, monkeypatch):
    clock = 1_900_000_000
    monkeypatch.setattr(admin_session, "_now", lambda: clock)
    with TestClient(create_app(settings(tmp_path)), base_url=URL) as client:
        headers = login(client)
        sid = client.cookies[admin_session.COOKIE]
        row = client.app.state.db.admin_session(hashlib.sha256(sid.encode()).hexdigest(), clock)
        assert sid not in str(row) and "admin-only-test" not in str(row)
    clock += 86399
    with TestClient(create_app(settings(tmp_path)), base_url=URL, cookies={admin_session.COOKIE:sid}) as client:
        restored = client.get(PATH, headers=HEADERS)
        assert restored.json() == {"tag": headers[admin_session.HEADER], "remaining_seconds": 1}
        assert "set-cookie" not in restored.headers
        assert client.get(HEALTH, headers=headers).status_code == 200
        assert client.post(PATH, headers=headers).status_code == 401
        clock += 1
        assert client.get(HEALTH, headers=headers).status_code == 401
        assert client.get(PATH, headers=HEADERS).status_code == 401


def test_session_boundaries_and_logout(tmp_path):
    with TestClient(create_app(settings(tmp_path)), base_url=URL) as client:
        assert client.post(PATH, headers={"Authorization": LOGIN["Authorization"]}).status_code == 403
        assert client.post(PATH, headers={**HEADERS, "Authorization":"Bearer app-only-test"}).status_code == 403
        first = login(client)
        headers = login(client)
        assert client.get(HEALTH, headers=first).status_code == 401
        assert client.get(HEALTH).status_code == 401
        assert client.get("/v1/events", headers=headers).status_code == 403
        assert client.get(HEALTH, headers={**headers, "Authorization":"Bearer invalid"}).status_code == 401
        assert client.get(HEALTH, headers={**headers, "Origin":"https://other.test"}).status_code == 403
        assert client.delete(PATH, headers={**headers, "Sec-Fetch-Site":"same-site"}).status_code == 403
        assert client.get(HEALTH, headers=headers).status_code == 200
        sid = client.cookies[admin_session.COOKIE]
        assert client.delete(PATH, headers=headers).status_code == 204
        assert admin_session.COOKIE not in client.cookies
        client.cookies.set(admin_session.COOKIE, sid)
        assert client.get(HEALTH, headers=headers).status_code == 401
        assert client.get(HEALTH, headers={"Authorization": LOGIN["Authorization"]}).status_code == 200


@pytest.mark.parametrize("change", ["revoke", "rotate"])
def test_credential_changes_invalidate_cookie(tmp_path, change):
    cfg = settings(tmp_path)
    with TestClient(create_app(cfg), base_url=URL) as client:
        headers = login(client)
        cred = client.app.state.settings.credentials[0]
        if change == "revoke":
            cred.scopes = ["events:read"]
        else:
            cred.token = "replacement"
        assert client.get(HEALTH, headers=headers).status_code == 401


def test_bootstrap_admin_has_same_session_support(tmp_path):
    cfg = settings(tmp_path)
    cfg.credentials[0].token = None
    with TestClient(create_app(cfg), base_url=URL) as client:
        db = client.app.state.db
        db._conn.execute("UPDATE bootstrap_credentials SET token_hash=? WHERE name=?",
                         (hashlib.sha256(b"admin-only-test").hexdigest(), "operator"))
        headers = login(client)
        assert client.get(HEALTH, headers=headers).status_code == 200
        db._conn.execute("DELETE FROM bootstrap_credentials WHERE name='operator'")
        assert client.get(HEALTH, headers=headers).status_code == 401
