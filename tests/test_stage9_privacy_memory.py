from zzhuan.ai import ModelAliasConfig
from zzhuan.review import _build_outbound_context


def test_memory_content_is_excluded_from_ai_context_by_default() -> None:
    structured = {
        "memories": [{
            "memory_id": "mem-1", "title": "Personal rule", "content": "private body",
            "labels": ["rule"], "updated_at": "2026-01-01",
        }],
    }
    context = _build_outbound_context(structured, [], ["*"])
    assert context["memories"] == [{
        "memory_id": "mem-1", "title": "Personal rule", "labels": ["rule"],
        "updated_at": "2026-01-01",
    }]
    assert "private body" not in str(context)


def test_memory_content_requires_explicit_model_allowlist() -> None:
    alias = ModelAliasConfig(
        alias="local-private", base_url="http://localhost/v1", model="small",
        allowed_memory_fields=["memory_id", "content"],
    )
    assert "content" not in ModelAliasConfig(
        alias="cloud", base_url="https://example.invalid/v1", model="remote",
    ).allowed_memory_fields
    context = _build_outbound_context(
        {"memories": [{"memory_id": "mem-1", "content": "allowed body", "secret": "omit"}]},
        [], ["*"], alias.allowed_memory_fields,
    )
    assert context["memories"] == [{"memory_id": "mem-1", "content": "allowed body"}]
