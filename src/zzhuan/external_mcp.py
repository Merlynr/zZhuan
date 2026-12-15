from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

import httpx

from zzhuan.auth import Principal
from zzhuan.config import ExternalMcpServer


class ExternalMcpError(Exception):
    pass


def _decode_json_rpc_response(response: httpx.Response, request_id: str) -> dict[str, Any]:
    """Decode either a JSON or Server-Sent Events Streamable HTTP response."""
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" not in content_type:
        value = response.json()
        if not isinstance(value, dict):
            raise ExternalMcpError("external MCP returned an invalid JSON-RPC response")
        return value

    candidates: list[dict[str, Any]] = []
    for block in response.text.replace("\r\n", "\n").split("\n\n"):
        data_lines = [line[5:].lstrip() for line in block.splitlines() if line.startswith("data:")]
        if not data_lines:
            continue
        try:
            value = json.loads("\n".join(data_lines))
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            candidates.append(value)
    for candidate in candidates:
        if candidate.get("id") == request_id and ("result" in candidate or "error" in candidate):
            return candidate
    # Some servers omit the id in a single-response event stream. Accept only
    # an unambiguous response object, never a notification or progress event.
    matches = [item for item in candidates if "result" in item or "error" in item]
    if len(matches) == 1 and matches[0].get("id") is None:
        return matches[0]
    raise ExternalMcpError("external MCP event stream contained no matching JSON-RPC response")


class ExternalMcpProxy:
    """Allowlisted JSON-RPC tools/call proxy with scope checks and audit hooks."""

    def __init__(self, servers: list[ExternalMcpServer], *, client: httpx.AsyncClient | None = None,
                 audit: Callable[..., Any] | None = None, timeout: float = 20.0) -> None:
        self.servers = {server.name: server for server in servers}
        self.client = client
        self.audit = audit
        self.timeout = timeout

    async def call(self, *, server_name: str, tool_name: str, arguments: dict[str, Any],
                   principal: Principal, confirmed: bool = False,
                   operation_id: str | None = None) -> dict[str, Any]:
        server = self.servers.get(server_name)
        if server is None:
            raise ExternalMcpError("external MCP server is not registered")
        if tool_name not in server.allowed_tools:
            raise ExternalMcpError("external MCP tool is not allowlisted")
        write = tool_name in server.write_tools
        if write:
            if not principal.has_scope("mcp:write"):
                raise ExternalMcpError("caller lacks mcp:write scope")
            if confirmed is not True or not operation_id:
                raise ExternalMcpError("write tools require confirmed=true and operation_id")
        else:
            if tool_name not in (server.read_tools or []) or not principal.has_scope("mcp:read"):
                raise ExternalMcpError("caller lacks registration or mcp:read scope")

        request_hash = hashlib.sha256(json.dumps(arguments,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        self._audit(principal, server_name, tool_name, operation_id, "started", request_hash, None)
        payload = {"jsonrpc":"2.0","id":operation_id or "read-call","method":"tools/call",
                  "params":{"name":tool_name,"arguments":arguments}}
        headers = {"Accept":"application/json, text/event-stream"}
        token = server.resolved_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            if self.client is not None:
                response = await self.client.post(server.url, json=payload, headers=headers, timeout=self.timeout)
            else:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(server.url, json=payload, headers=headers)
            response.raise_for_status()
            result = _decode_json_rpc_response(response, operation_id or "read-call")
            if isinstance(result, dict) and result.get("error"):
                raise ExternalMcpError(str(result["error"].get("message", "external MCP call failed")))
            content = result.get("result", result) if isinstance(result, dict) else {"result":result}
            self._audit(principal, server_name, tool_name, operation_id, "completed", request_hash, None)
            return {"server":server_name,"tool":tool_name,"operation_id":operation_id,"result":content}
        except Exception as exc:
            self._audit(principal, server_name, tool_name, operation_id, "failed", request_hash, str(exc)[:500])
            raise ExternalMcpError(f"external MCP call failed: {exc}") from exc

    def _audit(self, principal: Principal, server: str, tool: str, operation_id: str | None,
               status: str, request_hash: str, error: str | None) -> None:
        if self.audit:
            self.audit(actor=principal.name, server_name=server, tool_name=tool,
                       operation_id=operation_id, status=status, request_hash=request_hash,
                       error_message=error)
