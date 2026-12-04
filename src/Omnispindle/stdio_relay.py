"""
Stdio relay to the hosted Omnispindle (OMNISPINDLE_MODE=api, the default).

The plugin and the PyPI package run on the user's machine, but their todos live on
madnessinteractive.cc. The relay forwards tools/list and tools/call to the hosted MCP endpoint
(the same one remote HTTP clients use) with the user's credential, and passes results and
errors back unchanged.

The relay holds no tool policy of its own: no tool list, no loadout. Which tools a user sees
is decided server-side, so when that moves into the workshop (per-user loadouts, per-key
grants) every installed copy follows without a release.

Credential, first match wins:
- AUTH0_TOKEN or MCP_API_KEY (an omni_ key from madnessinteractive.cc) from the env
- the device-flow login cached in ~/.omnispindle (see device_auth)

Before the first sign-in the only tool is `sign_in`, which hands out the device-login link.
Once a call succeeds the relay sends tools/list_changed and the client fetches the real list.
"""

import asyncio
import logging
import os
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Dict, List, Optional

import httpx
import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

from . import device_auth

logger = logging.getLogger(__name__)

REMOTE_URL = os.getenv("OMNISPINDLE_REMOTE_URL", "https://mcp.madnessinteractive.cc/api/mcp/")
# Generous: find_relevant and get_context_bundle do embedding work server-side
TIMEOUT = float(os.getenv("OMNISPINDLE_API_TIMEOUT", "60"))

SIGN_IN_TOOL = types.Tool(
    name="sign_in",
    description=(
        "Omnispindle is not signed in on this machine yet, so its tools are hidden. "
        "Call this to get a sign-in link for the user; once they approve it, call this again "
        "and the full tool list loads."
    ),
    inputSchema={"type": "object", "properties": {}},
)

SIGNED_OUT_INSTRUCTIONS = (
    "Omnispindle is not signed in on this machine. Call the sign_in tool and give the user the "
    "link it returns (or have them run `uvx omnispindle login` in a terminal). After they approve "
    "it, call sign_in again and the full tool list loads."
)


def _version() -> str:
    try:
        return version("omnispindle")
    except PackageNotFoundError:
        return "dev"


def _env_credential() -> Optional[str]:
    return os.getenv("AUTH0_TOKEN") or os.getenv("MCP_API_KEY")


def _text_result(text: str, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=is_error)


class AuthRejected(Exception):
    """The hosted server answered 401/403 for this credential."""


class Relay:
    def __init__(self, url: str = REMOTE_URL, client: Optional[httpx.AsyncClient] = None):
        self.url = url
        self.client = client or httpx.AsyncClient(timeout=TIMEOUT)
        self._next_id = 0
        # True while the client holds the signed-out list; the first signed-in call replaces it
        self.showing_sign_in = False
        # Whether the last tool call had a credential (as opposed to handing out a sign-in link)
        self.had_credential = False

    async def rpc(self, method: str, params: Dict[str, Any], credential: str) -> Dict[str, Any]:
        """One JSON-RPC call to the hosted server. Returns `result`; raises McpError or AuthRejected."""
        self._next_id += 1
        body = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        headers = {
            "Authorization": f"Bearer {credential}",
            "User-Agent": f"omnispindle-stdio/{_version()}",
        }
        try:
            resp = await self.client.post(self.url, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise McpError(types.ErrorData(
                code=types.INTERNAL_ERROR,
                message=f"Can't reach Omnispindle at {self.url} ({e.__class__.__name__}: {e})",
            )) from e

        if resp.status_code in (401, 403):
            raise AuthRejected(f"HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise McpError(types.ErrorData(
                code=types.INTERNAL_ERROR,
                message=f"Omnispindle returned HTTP {resp.status_code} without a JSON-RPC reply",
            ))
        if payload.get("error"):
            err = payload["error"]
            raise McpError(types.ErrorData(
                code=err.get("code", types.INTERNAL_ERROR),
                message=err.get("message", "Unknown error"),
                data=err.get("data"),
            ))
        return payload.get("result") or {}

    @staticmethod
    def _env_rejected() -> McpError:
        return McpError(types.ErrorData(
            code=types.INVALID_REQUEST,
            message="Omnispindle rejected the credential in AUTH0_TOKEN / MCP_API_KEY.",
        ))

    async def signed_in(self) -> bool:
        return bool(_env_credential() or await asyncio.to_thread(device_auth.existing_token))

    async def list_tools(self) -> List[types.Tool]:
        env = _env_credential()
        credential = env or await asyncio.to_thread(device_auth.existing_token)
        if credential:
            try:
                result = await self.rpc("tools/list", {}, credential)
                self.showing_sign_in = False
                return [types.Tool.model_validate(t) for t in result.get("tools", [])]
            except AuthRejected:
                if env:
                    raise self._env_rejected()
                # Revoked or otherwise dead: forget it, sign_in starts over
                await asyncio.to_thread(device_auth.clear_token)
        self.showing_sign_in = True
        return [SIGN_IN_TOOL]

    async def _prompt_for_login(self, prefix: str = "") -> str:
        """The sign-in message for a fresh or still-open device login."""
        try:
            await asyncio.to_thread(device_auth.get_token_or_prompt)
        except device_auth.LoginRequired as e:
            return f"{prefix}{e}"
        return ""  # approved in the meantime

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> types.CallToolResult:
        self.had_credential = False
        env = _env_credential()
        if env:
            credential = env
        else:
            try:
                credential = await asyncio.to_thread(device_auth.get_token_or_prompt)
            except device_auth.LoginRequired as e:
                # Asking for the link is sign_in's job, not a failure; any other tool failed
                return _text_result(str(e), is_error=(name != SIGN_IN_TOOL.name))

        self.had_credential = True
        if name == SIGN_IN_TOOL.name:
            return _text_result("Signed in to Omnispindle. The full tool list is loading now.")

        try:
            result = await self.rpc("tools/call", {"name": name, "arguments": arguments}, credential)
        except AuthRejected:
            self.had_credential = False
            if env:
                raise self._env_rejected()
            await asyncio.to_thread(device_auth.clear_token)
            message = await self._prompt_for_login("Your Omnispindle sign-in was rejected. ")
            return _text_result(message or "Signed in again; run the tool once more.", is_error=True)
        return types.CallToolResult.model_validate(result)


def build_server(relay: Optional[Relay] = None, instructions: Optional[str] = None) -> Server:
    relay = relay or Relay()
    server = Server("omnispindle", version=_version(), instructions=instructions)

    async def handle_list_tools(req: types.ListToolsRequest) -> types.ServerResult:
        return types.ServerResult(types.ListToolsResult(tools=await relay.list_tools()))

    async def handle_call_tool(req: types.CallToolRequest) -> types.ServerResult:
        result = await relay.call_tool(req.params.name, req.params.arguments or {})
        if relay.showing_sign_in and relay.had_credential:
            # Signed in mid-session: have the client swap sign_in for the real tools
            relay.showing_sign_in = False
            try:
                await server.request_context.session.send_tool_list_changed()
            except Exception as e:
                logger.warning(f"tools/list_changed not sent: {e}")
        return types.ServerResult(result)

    server.request_handlers[types.ListToolsRequest] = handle_list_tools
    server.request_handlers[types.CallToolRequest] = handle_call_tool
    return server


async def serve() -> None:
    relay = Relay()
    instructions = None if await relay.signed_in() else SIGNED_OUT_INSTRUCTIONS
    server = build_server(relay, instructions)
    logger.info(f"Omnispindle stdio relay -> {relay.url}")
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(NotificationOptions(tools_changed=True)),
        )
