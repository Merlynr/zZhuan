import httpx
import pytest

from zzhuan.ai import AiGateway, AiPermissionError, AiRateLimitError
from zzhuan.ai import ModelAliasConfig
from zzhuan.auth import Principal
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


def test_cloud_and_local_privacy_level_defaults() -> None:
    cloud = ModelAliasConfig(alias="cloud", base_url="https://example.invalid/v1", model="remote")
    local = ModelAliasConfig(alias="local", base_url="http://localhost/v1", model="local", locality="local")
    assert cloud.allowed_privacy_levels == ["public", "internal"]
    assert local.allowed_privacy_levels == ["public", "internal", "personal", "sensitive"]


def _principal() -> Principal:
    return Principal("app-a", frozenset(), frozenset({"*"}), frozenset({"ai:use"}),
                     frozenset({"public", "internal", "personal"}))


@pytest.mark.anyio
async def test_cloud_alias_rejects_sensitive_payload_before_network_call() -> None:
    calls = []
    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"choices": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gateway = AiGateway([ModelAliasConfig(alias="cloud", base_url="https://model.invalid/v1",
                                          model="cloud-model", locality="cloud")], client=client)
    with pytest.raises(AiPermissionError):
        await gateway.chat_completions(_principal(), {
            "model": "cloud", "zzhuan_privacy_level": "sensitive", "messages": [],
        })
    assert calls == []
    await client.aclose()


@pytest.mark.anyio
async def test_local_alias_accepts_restricted_payload_and_strips_policy_metadata() -> None:
    requests = []
    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"model": "local-model", "choices": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gateway = AiGateway([ModelAliasConfig(alias="local", base_url="http://localhost/v1",
                                          model="local-model", locality="local", allowed_apps=["app-a"],
                                          allowed_privacy_levels=["public", "internal", "personal", "sensitive", "secret"])], client=client)
    await gateway.chat_completions(_principal(), {
        "model": "local", "zzhuan_privacy_level": "secret", "zzhuan_task_id": "daily",
        "messages": [],
    })
    sent = requests[0].read().decode()
    assert "zzhuan_privacy_level" not in sent
    assert "zzhuan_task_id" not in sent
    await client.aclose()


@pytest.mark.anyio
async def test_model_alias_enforces_per_app_and_per_task_budgets() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    gateway = AiGateway([ModelAliasConfig(
        alias="limited", base_url="https://model.invalid/v1", model="model",
        allowed_apps=["app-a"],
        request_budget_per_app={"app-a": 2}, max_requests_per_task=1,
    )], client=client)
    await gateway.chat_completions(_principal(), {"model": "limited", "zzhuan_privacy_level": "public", "zzhuan_task_id": "one", "messages": []})
    with pytest.raises(AiRateLimitError):
        await gateway.chat_completions(_principal(), {"model": "limited", "zzhuan_privacy_level": "public", "zzhuan_task_id": "one", "messages": []})
    await gateway.chat_completions(_principal(), {"model": "limited", "zzhuan_privacy_level": "public", "zzhuan_task_id": "two", "messages": []})
    with pytest.raises(AiRateLimitError):
        await gateway.chat_completions(_principal(), {"model": "limited", "zzhuan_privacy_level": "public", "zzhuan_task_id": "three", "messages": []})
    await client.aclose()
