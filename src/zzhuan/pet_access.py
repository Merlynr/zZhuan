"""Desktop-pet access controls, independent of the mounted read-only TOML file."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from collections import Counter
from dataclasses import replace
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from zzhuan.auth import Principal, get_current_principal, require_scope
from zzhuan.config import Settings, SourceCredential
from zzhuan.db import Database

router = APIRouter(prefix="/v1/admin/pet-access", tags=["admin"])
MANAGED = "xiaoman-console"


def candidates(settings: Settings) -> dict[str, SourceCredential]:
    """Never add stock or personal access or grant sync to generic writers/admins."""
    names = Counter(c.name for c in settings.credentials)
    return {
        c.name: c for c in settings.credentials
        if c.name.strip() and c.name != MANAGED and names[c.name] == 1
        and "events:read" in c.scopes and not {"admin:manage", "*"}.intersection(c.scopes)
        and set(c.allowed_read_sources) == {"stock-web"}
        and set(c.allowed_write_sources) <= {"stock-web"}
        and "personal" in c.allowed_privacy_levels
    }


def legacy_pet(settings: Settings) -> str | None:
    matches = [c for c in candidates(settings).values()
               if c.name in {"desktop-pet", "xiaoman"}]
    if len(matches) == 1 and set(matches[0].scopes) <= {"events:read", "events:write", "mcp:write"}:
        return matches[0].name
    return None


def _state(db: Database, name: str, default: bool = False) -> dict:
    row = db.pet_access(name)
    if not row:
        return {"name": name, "enabled": default, "origin": "config", "revision": None}
    return {"name": name, "enabled": bool(row["enabled"]), "origin": row["origin"],
            "revision": row["updated_at"], "actor": row["actor"]}


def access_overview(settings: Settings, db: Database) -> dict:
    managed = None if any(c.name == MANAGED for c in settings.credentials) else _state(db, MANAGED)
    return {
        "existing": [_state(db, name, "pet:sync" in c.scopes) for name, c in candidates(settings).items()],
        "managed": managed,
    }


def require_pet_scope(scope: str):
    """Only the three desktop read/sync endpoints accept a console-issued token."""
    def check(request: Request) -> Principal:
        db = request.app.state.db
        settings = request.app.state.settings
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer xm_") and not any(c.name == MANAGED for c in settings.credentials):
            row = db.pet_access(MANAGED)
            digest = hashlib.sha256(header[7:].strip().encode()).hexdigest()
            if (row and row["origin"] == "managed" and row["enabled"]
                    and hmac.compare_digest(row["token_hash"], digest)):
                return Principal(
                    name=MANAGED, scopes=frozenset({"events:read", "pet:sync"}),
                    allowed_write_sources=frozenset(), allowed_read_sources=frozenset({"stock-web"}),
                    allowed_privacy_levels=frozenset({"public", "internal", "personal", "sensitive"}),
                    allowed_event_fields=frozenset({"*"}),
                )
        principal = get_current_principal(request, settings)
        if scope == "pet:sync" and principal.name in candidates(settings):
            grant = db.pet_access(principal.name)
            if grant:
                if not grant["enabled"]:
                    raise HTTPException(403, "Pet sync disabled")
                principal = replace(principal, scopes=principal.scopes | {"pet:sync"})
        if not principal.has_scope(scope):
            raise HTTPException(403, f"Missing required scope: {scope}")
        return principal
    return check


class AccessChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["enable", "disable", "issue", "rotate", "revoke"]
    name: str = Field(min_length=1)
    revision: str | None


@router.post("")
def change_access(request: Request, response: Response, body: AccessChange,
                  admin: Principal = Depends(require_scope("admin:manage"))) -> dict:
    settings, db = request.app.state.settings, request.app.state.db
    response.headers["Cache-Control"] = "no-store"
    managed = body.action in {"issue", "rotate", "revoke"}
    token = None
    if managed:
        if body.name != MANAGED or any(c.name == MANAGED for c in settings.credentials):
            raise HTTPException(409, "Managed credential name unavailable")
        current = _state(db, MANAGED)
        if current["enabled"] != (body.action != "issue"):
            raise HTTPException(409, "Refresh credential status")
        if body.action != "revoke":
            token = "xm_" + secrets.token_urlsafe(32)
    elif body.name not in candidates(settings):
        raise HTTPException(400, "Not a dedicated stock reader")
    saved = db.set_pet_access(
        body.name, body.action in {"enable", "issue", "rotate"}, admin.name,
        managed=managed, expected=body.revision,
        token_hash=hashlib.sha256(token.encode()).hexdigest() if token else None,
    )
    if not saved:
        raise HTTPException(409, "Refresh credential status")
    return {"token": token} if token else {"ok": True}
