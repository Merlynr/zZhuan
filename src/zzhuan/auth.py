from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status

from zzhuan.admin_session import HEADER, session_credential
from zzhuan.config import Settings, SourceCredential


@dataclass(frozen=True)
class Principal:
    """Authenticated caller identity and its authorized source boundaries."""

    name: str
    allowed_write_sources: frozenset[str]
    allowed_read_sources: frozenset[str]
    scopes: frozenset[str]
    allowed_privacy_levels: frozenset[str]
    minimum_write_privacy_level: str = "personal"
    allowed_event_fields: frozenset[str] = frozenset({
        "id", "source", "source_event_id", "event_type", "occurred_at", "summary", "level",
    })

    def can_write_source(self, source: str) -> bool:
        return "*" in self.allowed_write_sources or source in self.allowed_write_sources

    def can_read_source(self, source: str) -> bool:
        return "*" in self.allowed_read_sources or source in self.allowed_read_sources

    def has_scope(self, scope: str) -> bool:
        return "*" in self.scopes or scope in self.scopes


def _authenticate_token(token: str, credentials: list[SourceCredential]) -> Principal | None:
    matched: SourceCredential | None = None
    for cred in credentials:
        expected = cred.resolved_token()
        if expected and hmac.compare_digest(token, expected):
            matched = cred
    if matched is None:
        return None
    return _principal_from_credential(matched)


def _principal_from_credential(credential: SourceCredential) -> Principal:
    return Principal(
        name=credential.name,
        allowed_write_sources=frozenset(credential.allowed_write_sources),
        allowed_read_sources=frozenset(credential.allowed_read_sources),
        scopes=frozenset(credential.scopes),
        allowed_privacy_levels=frozenset(credential.allowed_privacy_levels),
        minimum_write_privacy_level=credential.minimum_write_privacy_level,
        allowed_event_fields=frozenset(credential.allowed_event_fields),
    )


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def authenticate_token_value(
    token: str,
    settings: Settings,
    database: object | None = None,
) -> Principal | None:
    """Resolve a raw token string against static credentials or bootstrap tokens."""
    principal = _authenticate_token(token, settings.credentials)
    if principal is None and database is not None:
        generated_credential = database.authenticate_bootstrap_token(token)
        if generated_credential is not None:
            principal = _principal_from_credential(
                SourceCredential.model_validate(generated_credential)
            )
    return principal


def get_current_principal(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> Principal:
    auth_header = request.headers.get("Authorization", "")
    if ("authorization" not in request.headers and HEADER in request.headers
            and request.url.path.startswith("/v1/")):
        return _principal_from_credential(session_credential(request))
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Bearer token",
        )
    token = auth_header[7:].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Empty Bearer token",
        )
    database = getattr(request.app.state, "db", None)
    principal = authenticate_token_value(token, settings, database)
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )
    return principal


def require_scope(scope: str):
    def _dep(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not principal.has_scope(scope):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required scope: {scope}",
            )
        return principal

    return _dep
