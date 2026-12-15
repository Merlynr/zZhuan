"""Browser-only, revocable admin sessions. API clients still use Bearer tokens."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request, Response

from zzhuan.config import SourceCredential

COOKIE = "__Host-zzhuan-admin"
HEADER = "X-ZZhuan-Session"
LIFETIME = 24 * 60 * 60


def _now() -> int:
    return int(time.time())


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _binding(sid: str, token_hash: str) -> str:
    # A DB dump must not contain a reusable cookie or the static admin token.
    return hmac.new(sid.encode(), token_hash.encode(), hashlib.sha256).hexdigest()


def _tag(sid: str) -> str:
    # Pin subsequent API calls to this login, even if another tab changes the cookie.
    return _digest("tab:" + sid)


def _check_browser(request: Request) -> None:
    # Tunnel TLS can terminate before reaching the ASGI server. Check the public
    # Host and browser Origin, and never downgrade the Secure cookie.
    host = request.headers["host"]
    origins = {"https://" + host}
    if request.url.hostname in {"localhost", "127.0.0.1", "::1"}:
        origins.add("http://" + host)
    origin = request.headers.get("origin")
    if (
        not request.headers.get(HEADER)
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
        or (origin is not None and origin not in origins)
    ):
        raise HTTPException(403, "Same-origin console request required")


def _session_info(sid: str, expires_at: int) -> dict:
    return {"tag": _tag(sid), "remaining_seconds": max(0, expires_at - _now())}


def start_session(request: Request, response: Response, name: str, token: str) -> dict:
    _check_browser(request)
    db = request.app.state.db
    previous = request.cookies.get(COOKIE)
    if previous:
        db.revoke_admin_session(_digest(previous))
    sid = secrets.token_urlsafe(32)
    now = _now()
    db.save_admin_session(_digest(sid), name, _binding(sid, _digest(token)), now + LIFETIME, now)
    response.set_cookie(
        COOKIE, sid, max_age=LIFETIME, path="/", secure=True, httponly=True, samesite="strict",
    )
    return _session_info(sid, now + LIFETIME)


def session_credential(request: Request, *, restore: bool = False) -> SourceCredential:
    _check_browser(request)
    sid = request.cookies.get(COOKIE, "")
    db = request.app.state.db
    row = db.admin_session(_digest(sid), _now()) if sid else None
    if not row or (not restore and request.headers[HEADER] != _tag(sid)):
        raise HTTPException(401, "Session expired or replaced")
    for credential in request.app.state.settings.credentials:
        if credential.name != row["principal"]:
            continue
        token = credential.resolved_token()
        token_hash = _digest(token) if token else db.bootstrap_hash(credential.name)
        if (token_hash and hmac.compare_digest(row["binding"], _binding(sid, token_hash))
                and {"admin:manage", "*"}.intersection(credential.scopes)):
            request.state.session_info = _session_info(sid, row["expires_at"])
            return credential
    db.revoke_admin_session(_digest(sid))
    raise HTTPException(401, "Admin credential changed")


def end_session(request: Request, response: Response) -> None:
    _check_browser(request)
    sid = request.cookies.get(COOKIE)
    if sid:
        if request.headers[HEADER] != _tag(sid):
            raise HTTPException(401, "Session replaced")
        request.app.state.db.revoke_admin_session(_digest(sid))
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
