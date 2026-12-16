"""Loopback MCP HTTP bridge exposing Home Assistant LLM APIs to ACP sessions."""

from __future__ import annotations

import hmac
import json
import logging
from pathlib import Path
import secrets
import sys
from typing import Any
from urllib.parse import quote

from aiohttp import web
import probatio

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm

_LOGGER = logging.getLogger(__name__)


def _format_mcp_tool(tool: llm.Tool, llm_api: llm.APIInstance) -> dict[str, Any]:
    """Convert a Home Assistant llm.Tool into an MCP Tool definition."""
    input_schema = probatio.to_openapi(
        tool.parameters,
        custom_serializer=llm_api.custom_serializer,
        openapi_version="3.1.0",
    )
    mcp_schema: dict[str, Any] = {
        "type": "object",
        "properties": input_schema.get("properties", {}),
    }
    if required := input_schema.get("required"):
        mcp_schema["required"] = required

    return {
        "name": tool.name,
        "description": tool.description or "",
        "inputSchema": mcp_schema,
        "annotations": {
            "readOnlyHint": tool.annotations.read_only,
            "destructiveHint": tool.annotations.destructive,
            "idempotentHint": tool.annotations.idempotent,
            "openWorldHint": tool.annotations.open_world,
        },
    }


def _jsonrpc_result(req_id: Any, result: Any) -> web.Response:
    """Build a JSON-RPC 2.0 success response."""
    return web.json_response(
        {"jsonrpc": "2.0", "id": req_id, "result": result},
        dumps=lambda obj: json.dumps(obj, ensure_ascii=False, default=str),
    )


def _jsonrpc_error(
    req_id: Any, code: int, message: str, *, status: int = 200
) -> web.Response:
    """Build a JSON-RPC 2.0 error response."""
    return web.json_response(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        status=status,
    )


class AntigravityLLMMCPBridge:
    """Authenticated loopback HTTP server bridging HA llm.APIInstance as an MCP server."""

    def __init__(self) -> None:
        """Initialize the MCP bridge."""
        self._token = secrets.token_urlsafe(32)
        self._bindings: dict[str, llm.APIInstance] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._port: int | None = None
        self._proxy_script = str(Path(__file__).with_name("_mcp_stdio_proxy.py"))

    @property
    def port(self) -> int:
        """Return the bound localhost TCP port."""
        if self._port is None:
            raise RuntimeError("MCP bridge has not been started")
        return self._port

    async def async_start(self) -> None:
        """Start the loopback HTTP server on 127.0.0.1 with an ephemeral port."""
        if self._runner is not None:
            return

        app = web.Application()
        app.router.add_post("/mcp/{bridge_key}", self._handle_post)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()

        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) if server else None
        if not sockets:
            await runner.cleanup()
            raise RuntimeError("Failed to determine bound port for LLM MCP bridge")

        self._runner = runner
        self._site = site
        self._port = int(sockets[0].getsockname()[1])
        _LOGGER.debug("Started Antigravity LLM MCP bridge on 127.0.0.1:%s", self._port)

    async def async_stop(self) -> None:
        """Stop the loopback HTTP server and clear active bindings."""
        self._bindings.clear()
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None
        self._port = None

    def bind(self, bridge_key: str, llm_api: llm.APIInstance) -> None:
        """Bind or refresh an llm.APIInstance for a conversation or task key."""
        self._bindings[bridge_key] = llm_api

    def unbind(self, bridge_key: str) -> None:
        """Remove an active llm.APIInstance binding."""
        self._bindings.pop(bridge_key, None)

    def get_mcp_server_config(self, bridge_key: str) -> dict[str, Any]:
        """Return an ACP v1 McpServerStdio descriptor pointing to this bridge."""
        encoded_key = quote(bridge_key, safe="")
        return {
            "name": "home_assistant_assist",
            "command": sys.executable,
            "args": [
                self._proxy_script,
                "--url",
                f"http://127.0.0.1:{self.port}/mcp/{encoded_key}",
            ],
            "env": [{"name": "AGY_HA_MCP_TOKEN", "value": self._token}],
        }

    async def _handle_post(self, request: web.Request) -> web.Response:
        """Handle incoming MCP JSON-RPC 2.0 POST requests from the stdio shim."""
        auth_header = request.headers.get("Authorization", "")
        expected = f"Bearer {self._token}"
        if not hmac.compare_digest(auth_header, expected):
            return web.Response(status=401, text="Unauthorized")

        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return _jsonrpc_error(None, -32700, "Parse error", status=400)

        if not isinstance(payload, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request", status=400)

        req_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params") or {}

        if req_id is None:
            return web.Response(status=202)

        bridge_key = request.match_info["bridge_key"]
        llm_api = self._bindings.get(bridge_key)
        if llm_api is None:
            return _jsonrpc_error(
                req_id,
                -32001,
                "No active Home Assistant LLM API binding for this session",
            )

        if method == "initialize":
            protocol_version = (
                params.get("protocolVersion") if isinstance(params, dict) else None
            ) or "2024-11-05"
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "home-assistant-assist-bridge",
                        "version": "1.0.0",
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            tools = [_format_mcp_tool(tool, llm_api) for tool in llm_api.tools]
            return _jsonrpc_result(req_id, {"tools": tools})

        if method == "tools/call":
            if not isinstance(params, dict) or not params.get("name"):
                return _jsonrpc_error(req_id, -32602, "Missing tool name")

            tool_name = str(params["name"])
            raw_args = params.get("arguments")
            tool_args = dict(raw_args) if isinstance(raw_args, dict) else {}
            tool_input = llm.ToolInput(tool_name=tool_name, tool_args=tool_args)

            try:
                tool_response = await llm_api.async_call_tool(tool_input)
            except (HomeAssistantError, probatio.Invalid, Exception) as err:  # noqa: BLE001
                return _jsonrpc_result(
                    req_id,
                    {
                        "content": [
                            {"type": "text", "text": f"Error calling tool: {err}"}
                        ],
                        "isError": True,
                    },
                )

            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                tool_response.data, ensure_ascii=False, default=str
                            ),
                        }
                    ],
                    "isError": bool(tool_response.error),
                },
            )

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
