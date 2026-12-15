from zzhuan.auth import _authenticate_token
from zzhuan.config import SourceCredential
from zzhuan.db import EventOut
from zzhuan.governance import sanitize_event_fields
from zzhuan.review import _intersect_event_fields


def test_event_field_sanitizer_keeps_safe_metadata_by_default() -> None:
    event = EventOut(
        id=1, source="app", source_event_id="evt", event_type="note",
        occurred_at="2026-12-15T00:00:00+00:00", occurred_ts=1,
        summary="safe summary", level="info", visibility="shared",
        detail={"secret": "private", "state": "done"}, privacy_level="personal",
        retention_class="standard", expires_at=None, tags=["tag"],
        correlation_id=None, cause_event_id=None, hop_count=0,
        schema_version="1.0", created_at="2026-12-15T00:00:00+00:00",
    )
    fields = SourceCredential(name="reader").allowed_event_fields
    sanitized = sanitize_event_fields(event, fields)
    assert sanitized["summary"] == "safe summary"
    assert "detail" not in sanitized
    assert "privacy_level" not in sanitized


def test_event_field_sanitizer_supports_dotted_nested_fields() -> None:
    event = {
        "id": 2,
        "source": "app",
        "detail": {"state": "done", "account": {"ticker": "ABC", "amount": 500}, "secret": "hide"},
    }
    sanitized = sanitize_event_fields(event, ["id", "detail.state", "detail.account.ticker"])
    assert sanitized == {"id": 2, "detail": {"state": "done", "account": {"ticker": "ABC"}}}


def test_credential_field_allowlist_is_carried_by_principal() -> None:
    credential = SourceCredential(
        name="reader", token="secret", allowed_event_fields=["id", "detail.state"],
    )
    principal = _authenticate_token("secret", [credential])
    assert principal is not None
    assert principal.allowed_event_fields == frozenset({"id", "detail.state"})


def test_ai_field_allowlist_intersects_caller_permissions_with_wildcards() -> None:
    assert _intersect_event_fields(["id", "source", "detail.secret"], ["*"]) == [
        "id", "source", "detail.secret",
    ]
    assert _intersect_event_fields(["id", "detail"], ["id", "detail.state"]) == [
        "id", "detail.state",
    ]
    assert _intersect_event_fields(["detail.state", "detail.secret"], ["detail.state.done"]) == [
        "detail.state.done",
    ]
