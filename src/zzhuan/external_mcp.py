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
    """Allowlisted JSON-RPC tools/call and tools/list proxy with scope checks and audit hooks."""

    def __init__(self, servers: list[ExternalMcpServer], *, client: httpx.AsyncClient | None = None,
                 audit: Callable[..., Any] | None = None, timeout: float = 20.0) -> None:
        self.servers = {server.name: server for server in servers}
        self.client = client
        self.audit = audit
        self.timeout = timeout
        self._tools_cache: dict[str, list[dict[str, Any]]] = {}
        self._session_ids: dict[str, str] = {}

    def _base_headers(self, server: ExternalMcpServer) -> dict[str, str]:
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        token = server.resolved_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if sid := self._session_ids.get(server.name):
            headers["Mcp-Session-Id"] = sid
        return headers

    async def _send_rpc(self, server: ExternalMcpServer, payload: dict[str, Any]) -> httpx.Response:
        headers = self._base_headers(server)
        if self.client is not None:
            return await self.client.post(server.url, json=payload, headers=headers, timeout=self.timeout)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            return await client.post(server.url, json=payload, headers=headers)

    async def _ensure_session(self, server: ExternalMcpServer) -> None:
        if server.name in self._session_ids:
            return
        init_payload = {
            "jsonrpc": "2.0",
            "id": "init-1",
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "zzhuan", "version": "0.2.1"},
            },
        }
        try:
            resp = await self._send_rpc(server, init_payload)
        except Exception:
            return
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_ids[server.name] = sid
            try:
                await self._send_rpc(server, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            except Exception:
                pass

    async def list_tools(self, server_name: str, *, refresh: bool = False) -> list[dict[str, Any]]:
        server = self.servers.get(server_name)
        if server is None:
            raise ExternalMcpError("external MCP server is not registered")
        if not refresh and server_name in self._tools_cache:
            return list(self._tools_cache[server_name])

        await self._ensure_session(server)
        req_id = "tools-list-1"
        resp = await self._send_rpc(server, {"jsonrpc": "2.0", "id": req_id, "method": "tools/list"})
        if resp.status_code == 404 and server.name in self._session_ids:
            self._session_ids.pop(server.name, None)
            await self._ensure_session(server)
            resp = await self._send_rpc(server, {"jsonrpc": "2.0", "id": req_id, "method": "tools/list"})
        resp.raise_for_status()
        decoded = _decode_json_rpc_response(resp, req_id)
        if isinstance(decoded, dict) and decoded.get("error"):
            raise ExternalMcpError(str(decoded["error"].get("message", "external MCP tools/list failed")))
        raw_tools = (decoded.get("result") or {}).get("tools") or []
        read_set = set(server.read_tools or [])
        write_set = set(server.write_tools or [])
        allowed_set = set(server.allowed_tools or [])
        normalized: list[dict[str, Any]] = []
        for tool in raw_tools:
            if not isinstance(tool, dict) or not tool.get("name"):
                continue
            name = str(tool["name"])
            mode = "write" if name in write_set else ("read" if name in read_set else "blocked")
            normalized.append({
                "name": name,
                "description": str(tool.get("description") or ""),
                "inputSchema": tool.get("inputSchema") or {"type": "object", "properties": {}},
                "allowed": name in allowed_set,
                "mode": mode,
            })
        self._tools_cache[server_name] = normalized
        return list(normalized)

    def get_openai_tools(self, server_names: list[str] | None = None) -> list[dict[str, Any]]:
        """Return OpenAI-format tool definitions for cached read-only allowlisted tools."""
        targets = server_names if server_names is not None else list(self.servers.keys())
        tools_out: list[dict[str, Any]] = []
        for srv_name in targets:
            server = self.servers.get(srv_name)
            if server is None:
                continue
            read_set = set(server.read_tools or [])
            for tool in self._tools_cache.get(srv_name, []):
                if tool["name"] in read_set and tool.get("allowed"):
                    tools_out.append({
                        "type": "function",
                        "function": {
                            "name": f"mcp__{srv_name}__{tool['name']}",
                            "description": tool.get("description") or f"{srv_name}:{tool['name']}",
                            "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
                        },
                    })
        return tools_out

    @staticmethod
    def parse_openai_tool_name(fn_name: str) -> tuple[str, str] | None:
        if not fn_name.startswith("mcp__"):
            return None
        parts = fn_name.split("__", 2)
        if len(parts) != 3 or not parts[1] or not parts[2]:
            return None
        return parts[1], parts[2]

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
        try:
            response = await self._send_rpc(server, payload)
            if response.status_code == 404 and server.name in self._session_ids:
                self._session_ids.pop(server.name, None)
                await self._ensure_session(server)
                response = await self._send_rpc(server, payload)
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
