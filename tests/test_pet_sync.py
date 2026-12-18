import hashlib
import time
from datetime import date

from fastapi.testclient import TestClient

from zzhuan.app import create_app
from zzhuan.config import Settings, SourceCredential

PATH = "/v1/integrations/stock-web/pet-sync"


def settings(tmp_path):
    def credential(name, scopes=("pet:sync",), source="stock-web", privacy="personal"):
        return SourceCredential(name=name, token=name + "-token", scopes=list(scopes),
                                allowed_read_sources=[source], allowed_privacy_levels=[privacy])

    return Settings(db_path=str(tmp_path / "hub.db"), credentials=[
        credential("a"), credential("b"), credential("reader", ("events:read",)),
        credential("other", source="other"), credential("public", privacy="public"),
        credential("admin", ("admin:manage", "events:write")),
    ])


def auth(name="a"):
    return {"Authorization": f"Bearer {name}-token"}


def diary(name):
    today = date.today().isoformat()
    day = dict(minutes=23, pets=1, alerts=0, focus=0, code=0, study=0,
               slots="f", focus_slots="0", code_slots="0", study_slots="0",
               touches={}, notices=[], plan=False, review=True, birthday=False, plans=[name])
    return {"days": {today: day}, "past": {"陪伴力": 20}, "plans": {name: [today]}}


def test_permissions_and_allowlist(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        assert client.post(PATH, json={}).status_code == 401
        for name in ("reader", "other", "public"):
            assert client.post(PATH, json={"receipts": {}}, headers=auth(name)).status_code == 403
        for bad in ({"owner": "b"}, {"receipts": {"raw title": 1}},
                    {"diary": diary("study")}, {"diary_version": "", "diary": {**diary("a"), "auth": []}}):
            assert client.post(PATH, json=bad, headers=auth()).status_code == 422


def test_receipts_paged_idempotent_expired_and_isolated(tmp_path):
    now = int(time.time())
    receipts = {hashlib.sha256(str(i).encode()).hexdigest(): now for i in range(1000)}
    with TestClient(create_app(settings(tmp_path))) as client:
        def post(name="a", **kwargs):
            return client.post(PATH, json=kwargs, headers=auth(name)).json()
        page = post(receipts=receipts)
        assert page["receipts"] == receipts and not page["more"]
        assert post(receipts=receipts, cursor=page["cursor"])["receipts"] == {}
        assert post("b", receipts={})["receipts"] == {}
        assert "receipts" not in post(diary_version="")
        extra = {"a" * 64: now, "b" * 64: now - 31 * 86400, "c" * 64: now + 3600}
        assert post(receipts=extra)["more"]
        assert post(receipts={}, cursor=page["cursor"])["receipts"] == {"a" * 64: now}
        client.app.state.db.sync_pet("a", receipts={}, cursor=0, diary_version=None,
                                     diary=None, now=now + 31 * 86400)
        assert post(receipts={})["receipts"] == {}


def test_stale_writer_receives_current_diary_and_restart_retains_version(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        def post(**kwargs):
            return client.post(PATH, json=kwargs, headers=auth()).json()
        first = post(diary_version="", diary=diary("复盘"))
        version = first["diary_version"]
        assert len(version) == 64
        assert post(diary_version=version) == first
        assert post(receipts={}).keys() == {"receipts", "cursor", "more"}
        stale = post(diary_version="", diary=diary("study"))
        assert stale == {**first, "diary": diary("复盘")}
        second = post(diary_version=version, diary=diary("study"))
        assert second != first
        assert client.post(PATH, headers=auth("b"), json={"diary_version": ""}).json() == {"diary_version": ""}
        assert client.app.state.db._conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0
    with TestClient(create_app(settings(tmp_path))) as client:
        assert client.post(PATH, headers=auth(), json={"diary_version": version}).json() == {
            **second, "diary": diary("study")}


def test_optional_exploration_fields_and_validation(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        def post(name="a", **kwargs):
            return client.post(PATH, json=kwargs, headers=auth(name))

        for bad in (
            {**diary("a"), "first_met": "not-a-date"},
            {**diary("a"), "explore_xp": -1},
            {**diary("a"), "explore_xp": True},
            {**diary("a"), "exploration": {"unknown_field": 1}},
            {**diary("a"), "exploration": {"stardust": -5}},
        ):
            assert post(diary_version="", diary=bad).status_code == 422

        payload = {
            **diary("a"),
            "first_met": "2026-12-10",
            "explore_xp": 42,
            "exploration": {
                "last_day": "2026-12-18",
                "attempts": 2,
                "total_attempts": 5,
                "stardust": 12,
                "pity": {"rare": 2, "epic": 5},
                "collection": {"acorn": 1},
                "equipped": {"head": "acorn"},
            },
        }
        res = post(diary_version="", diary=payload)
        assert res.status_code == 200
        stale = post(diary_version="", diary=diary("b"))
        assert stale.status_code == 200
        assert stale.json()["diary"] == payload


def test_sync_pet_merges_optional_fields_and_preserves_v2217(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        def post(**kwargs):
            return client.post(PATH, json=kwargs, headers=auth()).json()

        first_payload = {
            **diary("a"),
            "first_met": "2026-12-10",
            "explore_xp": 50,
            "exploration": {
                "last_day": "2026-12-17",
                "attempts": 2,
                "total_attempts": 10,
                "stardust": 15,
                "pity": {"rare": 3},
                "collection": {"acorn": 1},
                "equipped": {"head": "acorn"},
            },
        }
        first = post(diary_version="", diary=first_payload)

        second_payload = {
            **diary("a"),
            "first_met": "2026-12-15",
            "explore_xp": 20,
            "exploration": {
                "last_day": "2026-12-18",
                "attempts": 1,
                "total_attempts": 12,
                "stardust": 10,
                "pity": {"rare": 1, "epic": 2},
                "collection": {"bell": 2},
                "equipped": {"head": "bell"},
            },
        }
        second = post(diary_version=first["diary_version"], diary=second_payload)
        merged = post(diary_version="")["diary"]
        assert merged["first_met"] == "2026-12-10"
        assert merged["explore_xp"] == 50
        assert merged["exploration"] == {
            "last_day": "2026-12-18",
            "attempts": 1,
            "total_attempts": 12,
            "stardust": 15,
            "pity": {"rare": 3, "epic": 2},
            "collection": {"acorn": 1, "bell": 2},
            "equipped": {"head": "bell"},
        }

        # v2.2.17 client without optional fields must not wipe them out
        third = post(diary_version=second["diary_version"], diary=diary("study"))
        assert third["diary_version"] != second["diary_version"]
        after_v2217 = post(diary_version="")["diary"]
        assert after_v2217["first_met"] == "2026-12-10"
        assert after_v2217["explore_xp"] == 50
        assert after_v2217["exploration"] == merged["exploration"]
