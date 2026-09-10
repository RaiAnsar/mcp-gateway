#!/usr/bin/env python3
"""
MCP Gateway - Lazy-loading proxy for multiple MCP backend servers.

Exposes 3 lightweight tools to Claude. Backend servers only start
when explicitly requested, saving ~95% of context tokens.

Uses raw asyncio subprocess management to avoid anyio cancel-scope
conflicts that occur when nesting mcp.client.stdio inside FastMCP
tool handlers.

Tools:
  - gateway_list_servers: Discover available backends
  - gateway_load_server: Connect to a backend and list its tools
  - gateway_call_tool: Forward a tool call to a connected backend
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP

CONFIG_PATH = Path(__file__).parent / "config.json"

# --- Direct MCP Client (avoids anyio task group nesting) ---


class StdioMCPClient:
    """Minimal MCP client over stdio using asyncio.create_subprocess_exec."""

    def __init__(self, timeout: float = 30) -> None:
        self.process: Optional[asyncio.subprocess.Process] = None
        self._request_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None
        self._timeout = timeout

    async def connect(self, command: str, args: list[str], env: dict[str, str]) -> dict:
        full_env = {**os.environ, **env}
        self.process = await asyncio.create_subprocess_exec(
            command,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=full_env,
            limit=1024 * 1024,  # 1MB line buffer (default 64KB too small for large responses)
        )
        self._reader_task = asyncio.create_task(self._read_loop())

        # MCP initialize handshake
        result = await self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mcp-gateway", "version": "1.0.0"},
            },
        )

        # Send initialized notification
        await self._notify("notifications/initialized", {})
        return result

    async def _read_loop(self) -> None:
        try:
            while self.process and self.process.stdout:
                line = await self.process.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode().strip())
                    msg_id = msg.get("id")
                    if msg_id is not None and msg_id in self._pending:
                        self._pending[msg_id].set_result(msg)
                    # Notifications (no id) are silently ignored
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
        except asyncio.CancelledError:
            pass

    async def _request(self, method: str, params: dict) -> dict:
        self._request_id += 1
        req_id = self._request_id
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._pending[req_id] = future

        data = json.dumps(msg) + "\n"
        self.process.stdin.write(data.encode())
        await self.process.stdin.drain()

        try:
            return await asyncio.wait_for(future, timeout=self._timeout)
        finally:
            self._pending.pop(req_id, None)

    async def _notify(self, method: str, params: dict) -> None:
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        data = json.dumps(msg) + "\n"
        self.process.stdin.write(data.encode())
        await self.process.stdin.drain()

    async def list_tools(self) -> list[dict]:
        result = await self._request("tools/list", {})
        return result.get("result", {}).get("tools", [])

    async def call_tool(self, name: str, arguments: dict) -> dict:
        result = await self._request("tools/call", {"name": name, "arguments": arguments})
        return result.get("result", {})

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
        if self.process:
            try:
                self.process.terminate()
                await asyncio.wait_for(self.process.wait(), timeout=5)
            except (asyncio.TimeoutError, ProcessLookupError):
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass


class OAuthBearerProvider:
    """Bearer token provider backed by a Kimi Code-style OAuth credential set.

    Reads access tokens from a tokens.json file (access_token, refresh_token,
    expires_in, obtained_at). Refreshes via the OAuth refresh_token grant when
    the token is expired or about to expire, and writes the new tokens back to
    the same file (atomically) so the host that owns the file stays in sync.
    """

    def __init__(self, token_file: str, client_file: str, discovery_file: str) -> None:
        self._token_file = Path(token_file)
        self._client_file = Path(client_file)
        self._discovery_file = Path(discovery_file)
        self._lock = asyncio.Lock()

    def _load_json(self, path: Path) -> dict:
        with open(path) as f:
            return json.load(f)

    async def token(self) -> str:
        async with self._lock:
            data = self._load_json(self._token_file)
            expires_at = data.get("obtained_at", 0) + data.get("expires_in", 0)
            if expires_at - 60 <= time.time():
                data = await self._refresh(data)
            return data["access_token"]

    async def _refresh(self, data: dict) -> dict:
        client = self._load_json(self._client_file)
        discovery = self._load_json(self._discovery_file)
        token_endpoint = discovery["authorizationServerMetadata"]["token_endpoint"]

        async with httpx.AsyncClient(timeout=30) as client_http:
            resp = await client_http.post(
                token_endpoint,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": data["refresh_token"],
                    "client_id": client["client_id"],
                },
            )
        resp.raise_for_status()
        tok = resp.json()

        updated = {
            **data,
            "access_token": tok["access_token"],
            "token_type": tok.get("token_type", "Bearer"),
            "expires_in": tok.get("expires_in", 7200),
            "obtained_at": int(time.time()),
        }
        if tok.get("refresh_token"):
            updated["refresh_token"] = tok["refresh_token"]
        if tok.get("scope"):
            updated["scope"] = tok["scope"]

        tmp = self._token_file.with_suffix(".json.tmp")
        with open(tmp, "w") as f:
            json.dump(updated, f, indent=2)
        os.replace(tmp, self._token_file)
        return updated


class HttpMCPClient:
    """Minimal MCP client over Streamable HTTP using httpx.

    Supports both JSON and SSE (text/event-stream) responses per the
    MCP Streamable HTTP transport specification.
    """

    def __init__(self, timeout: float = 60, oauth: OAuthBearerProvider | None = None) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._request_id = 0
        self._url = ""
        self._session_id: Optional[str] = None
        self._timeout = timeout
        self._oauth = oauth

    async def connect(self, url: str, headers: dict[str, str]) -> dict:
        self._url = url
        self._client = httpx.AsyncClient(headers=headers, timeout=self._timeout)

        # MCP initialize handshake
        result = await self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mcp-gateway", "version": "1.0.0"},
            },
        )

        # Send initialized notification
        await self._notify("notifications/initialized", {})
        return result

    async def _request(self, method: str, params: dict) -> dict:
        self._request_id += 1
        req_id = self._request_id
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._oauth:
            headers["Authorization"] = f"Bearer {await self._oauth.token()}"

        resp = await self._client.post(self._url, json=msg, headers=headers)
        resp.raise_for_status()

        # Capture session ID from response
        session_id = resp.headers.get("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id

        content_type = resp.headers.get("Content-Type", "")

        if "text/event-stream" in content_type:
            return self._parse_sse(resp.text, req_id)
        else:
            return resp.json()

    def _parse_sse(self, body: str, req_id: int) -> dict:
        """Parse SSE response body and extract the JSON-RPC result for req_id."""
        result = None
        for line in body.splitlines():
            if line.startswith("data:"):
                data_str = line[5:].strip()
                if not data_str:
                    continue
                try:
                    msg = json.loads(data_str)
                    if msg.get("id") == req_id:
                        result = msg
                except json.JSONDecodeError:
                    pass
        if result:
            return result
        raise RuntimeError(f"No JSON-RPC response for id={req_id} in SSE stream")

    async def _notify(self, method: str, params: dict) -> None:
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        headers = {"Content-Type": "application/json"}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._oauth:
            headers["Authorization"] = f"Bearer {await self._oauth.token()}"
        try:
            await self._client.post(self._url, json=msg, headers=headers)
        except Exception:
            pass

    async def list_tools(self) -> list[dict]:
        result = await self._request("tools/list", {})
        return result.get("result", {}).get("tools", [])

    async def call_tool(self, name: str, arguments: dict) -> dict:
        result = await self._request("tools/call", {"name": name, "arguments": arguments})
        return result.get("result", {})

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()


# --- Global state ---

_clients: dict[str, StdioMCPClient | HttpMCPClient] = {}
_server_tools: dict[str, list[dict[str, str]]] = {}
_config: dict[str, Any] = {}


def _load_config(force: bool = False) -> dict[str, Any]:
    global _config
    if not _config or force:
        with open(CONFIG_PATH) as f:
            _config = json.load(f)
    return _config


async def _connect_server(name: str) -> StdioMCPClient | HttpMCPClient:
    """Connect to a backend MCP server. Cached after first connection."""
    if name in _clients:
        client = _clients[name]
        # Check if stdio client's subprocess is still alive
        if isinstance(client, StdioMCPClient) and client.process and client.process.returncode is not None:
            del _clients[name]
            _server_tools.pop(name, None)
        else:
            return client

    config = _load_config(force=True)
    server = config.get("servers", {}).get(name)
    if not server:
        available = ", ".join(config.get("servers", {}).keys())
        raise ValueError(f"Unknown server '{name}'. Available: {available}")

    server_type = server.get("type", "stdio")

    timeout = server.get("timeout", 30 if server_type == "stdio" else 60)

    if server_type == "stdio":
        client = StdioMCPClient(timeout=timeout)
        await client.connect(
            command=server["command"],
            args=server.get("args", []),
            env=server.get("env", {}),
        )
    elif server_type in ("http", "sse", "streamable-http"):
        oauth = None
        oauth_cfg = server.get("oauth")
        if oauth_cfg:
            oauth = OAuthBearerProvider(
                token_file=oauth_cfg["tokenFile"],
                client_file=oauth_cfg["clientFile"],
                discovery_file=oauth_cfg["discoveryFile"],
            )
        client = HttpMCPClient(timeout=timeout, oauth=oauth)
        await client.connect(
            url=server["url"],
            headers=server.get("headers", {}),
        )
    else:
        raise ValueError(f"Unsupported transport type: {server_type}")

    _clients[name] = client

    # Cache tool list
    tools = await client.list_tools()
    _server_tools[name] = [
        {"name": t["name"], "description": t.get("description", "(no description)")}
        for t in tools
    ]

    return client


# --- MCP Server ---

app = FastMCP("mcp-gateway")


@app.tool()
async def gateway_list_servers() -> str:
    """List all available MCP backend servers. Call this first to discover what servers and capabilities are available before loading any."""
    config = _load_config(force=True)
    servers = config.get("servers", {})
    if not servers:
        return "No backend servers configured in config.json"

    lines = []
    for name, info in servers.items():
        status = "LOADED" if name in _clients else "available"
        tool_count = ""
        if name in _server_tools:
            tool_count = f" [{len(_server_tools[name])} tools]"
        desc = info.get("description", "No description")
        lines.append(f"  [{status}] {name}{tool_count} - {desc}")

    return "MCP Backend Servers:\n" + "\n".join(lines)


@app.tool()
async def gateway_load_server(server_name: str) -> str:
    """Connect to a backend MCP server and discover its tools. Call this before using gateway_call_tool for a specific server.

    Args:
        server_name: Name of the server from gateway_list_servers
    """
    try:
        await _connect_server(server_name)
        tools = _server_tools.get(server_name, [])
        lines = [f"Connected to '{server_name}'. Tools ({len(tools)}):"]
        for t in tools:
            lines.append(f"  - {t['name']}: {t['description']}")
        return "\n".join(lines)
    except Exception as e:
        return f"ERROR connecting to '{server_name}': {type(e).__name__}: {e}"


@app.tool()
async def gateway_reload_server(server_name: str) -> str:
    """Disconnect and reconnect a backend MCP server to pick up code changes.

    Args:
        server_name: Name of the server to reload
    """
    try:
        if server_name in _clients:
            client = _clients.pop(server_name)
            _server_tools.pop(server_name, None)
            await client.close()
        await _connect_server(server_name)
        tools = _server_tools.get(server_name, [])
        return f"Reloaded '{server_name}' with {len(tools)} tools."
    except Exception as e:
        return f"ERROR reloading '{server_name}': {type(e).__name__}: {e}"


@app.tool()
async def gateway_call_tool(
    server_name: str,
    tool_name: str,
    arguments: str = "{}",
) -> str:
    """Call a tool on a backend MCP server. The server will be auto-connected if not already loaded.

    Args:
        server_name: Name of the backend server
        tool_name: Name of the tool to call
        arguments: JSON string of tool arguments (e.g. '{"query": "test"}')
    """
    try:
        # Parse arguments
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
        except json.JSONDecodeError as e:
            return f"ERROR: Invalid JSON arguments: {e}"

        # Auto-connect if needed
        client = await _connect_server(server_name)

        # Validate tool name before calling
        known_tools = _server_tools.get(server_name, [])
        known_names = [t["name"] for t in known_tools]
        if known_names and tool_name not in known_names:
            # Find closest matches using simple substring/prefix matching
            suggestions = []
            tl = tool_name.lower()
            for n in known_names:
                nl = n.lower()
                # Check for shared words or substrings
                tl_words = set(tl.replace("_", " ").split())
                nl_words = set(nl.replace("_", " ").split())
                if tl_words & nl_words:
                    suggestions.append(n)
            hint = ""
            if suggestions:
                hint = f"\n\nDid you mean: {', '.join(suggestions)}"
            tool_list = ", ".join(known_names)
            return f"TOOL ERROR: Unknown tool: '{tool_name}'. Available tools on '{server_name}': {tool_list}{hint}"

        # Call the tool
        result = await client.call_tool(tool_name, args)

        # Check for error
        if result.get("isError"):
            content = result.get("content", [])
            parts = [c.get("text", str(c)) for c in content]
            return f"TOOL ERROR: {' '.join(parts)}"

        # Format result content
        content = result.get("content", [])
        parts = []
        for c in content:
            ctype = c.get("type", "text")
            if ctype == "text":
                parts.append(c.get("text", ""))
            elif ctype == "image":
                mime = c.get("mimeType", "unknown")
                data_len = len(c.get("data", ""))
                parts.append(f"[Image: {mime}, {data_len} bytes base64]")
            elif ctype == "resource":
                resource = c.get("resource", {})
                parts.append(resource.get("text", f"[Resource: {resource.get('uri', '?')}]"))
            else:
                parts.append(str(c))

        return "\n".join(parts) if parts else "(empty response)"

    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"


async def cleanup() -> None:
    """Clean up all backend connections."""
    for name, client in list(_clients.items()):
        try:
            await client.close()
        except Exception:
            pass
    _clients.clear()
    _server_tools.clear()


def handle_signal(sig, frame):
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        app.run(transport="stdio")
    finally:
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(cleanup())
            else:
                loop.run_until_complete(cleanup())
        except Exception:
            pass
