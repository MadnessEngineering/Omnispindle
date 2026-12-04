"""Stdio relay to the hosted server: the remote is faked with httpx.MockTransport, Auth0 at device_auth."""

import asyncio
import json

import httpx
import mcp.types as types
import pytest
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session

from src.Omnispindle import device_auth, stdio_relay, stdio_server
from src.Omnispindle.stdio_relay import Relay, build_server

REMOTE_TOOLS = [
    {"name": "add_todo", "description": "Create task", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_todo", "description": "Get todo", "inputSchema": {"type": "object", "properties": {}}},
]


class FakeRemote:
    """Scripted hosted /api/mcp: records every request, answers by method."""

    def __init__(self, status=200, error=None):
        self.requests = []
        self.status = status
        self.error = error

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request, body))
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "nope"})
        if self.error:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": self.error})
        if body["method"] == "tools/list":
            result = {"tools": REMOTE_TOOLS}
        else:
            result = {"content": [{"type": "text", "text": json.dumps({"echo": body["params"]})}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})


class FakeLogin:
    """device_auth stand-in: no token until approve(), counts clears."""

    def __init__(self, token=None):
        self.token = token
        self.cleared = 0

    def existing_token(self):
        return self.token

    def get_token_or_prompt(self):
        if self.token:
            return self.token
        raise device_auth.LoginRequired("Open https://auth.example/activate?user_code=ABCD (code ABCD)")

    def clear_token(self):
        self.cleared += 1
        self.token = None


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in ("AUTH0_TOKEN", "MCP_API_KEY", "OMNISPINDLE_TOOL_LOADOUT", "OMNISPINDLE_DOC_LEVEL", "OMNISPINDLE_MODE"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def login(monkeypatch):
    fake = FakeLogin()
    monkeypatch.setattr(device_auth, "existing_token", fake.existing_token)
    monkeypatch.setattr(device_auth, "get_token_or_prompt", fake.get_token_or_prompt)
    monkeypatch.setattr(device_auth, "clear_token", fake.clear_token)
    return fake


def make_relay(remote: FakeRemote) -> Relay:
    return Relay(url="https://mcp.test/api/mcp/", client=httpx.AsyncClient(transport=httpx.MockTransport(remote)))


def run(coro):
    return asyncio.run(coro)


def test_signed_out_lists_only_sign_in_and_calls_nothing(login):
    remote = FakeRemote()
    relay = make_relay(remote)
    tools = run(relay.list_tools())
    assert [t.name for t in tools] == ["sign_in"]
    assert relay.showing_sign_in
    assert remote.requests == []


def test_sign_in_hands_out_the_link_without_erroring(login):
    relay = make_relay(FakeRemote())
    result = run(relay.call_tool("sign_in", {}))
    assert not result.isError
    assert "user_code=ABCD" in result.content[0].text
    assert not relay.had_credential


def test_other_tool_while_signed_out_is_an_error_carrying_the_link(login):
    remote = FakeRemote()
    result = run(make_relay(remote).call_tool("add_todo", {"description": "x"}))
    assert result.isError
    assert "user_code=ABCD" in result.content[0].text
    assert remote.requests == []


def test_signed_in_list_comes_from_the_server_with_no_tool_policy(login):
    login.token = "jwt-abc"
    remote = FakeRemote()
    relay = make_relay(remote)
    tools = run(relay.list_tools())
    assert [t.name for t in tools] == ["add_todo", "get_todo"]
    assert not relay.showing_sign_in
    request, body = remote.requests[0]
    assert body["method"] == "tools/list"
    assert request.headers["authorization"] == "Bearer jwt-abc"
    # The relay carries no loadout: the server decides per account
    assert "x-omnispindle-loadout" not in request.headers
    assert "x-omnispindle-doc-level" not in request.headers


def test_loadout_env_is_not_forwarded(login, monkeypatch):
    login.token = "jwt-abc"
    monkeypatch.setenv("OMNISPINDLE_TOOL_LOADOUT", "full")
    remote = FakeRemote()
    run(make_relay(remote).list_tools())
    assert "x-omnispindle-loadout" not in remote.requests[0][0].headers


def test_call_forwards_arguments_and_returns_the_result_unchanged(login):
    login.token = "jwt-abc"
    remote = FakeRemote()
    result = run(make_relay(remote).call_tool("get_todo", {"todo_id": "t1"}))
    assert not result.isError
    assert json.loads(result.content[0].text) == {"echo": {"name": "get_todo", "arguments": {"todo_id": "t1"}}}


def test_remote_jsonrpc_error_passes_through(login):
    login.token = "jwt-abc"
    error = {"code": -32602, "message": "Invalid params — missing todo_id", "data": {"tool": "get_todo"}}
    with pytest.raises(McpError) as exc:
        run(make_relay(FakeRemote(error=error)).call_tool("get_todo", {}))
    assert exc.value.error.code == -32602
    assert exc.value.error.message == error["message"]
    assert exc.value.error.data == {"tool": "get_todo"}


def test_non_json_reply_is_an_internal_error(login):
    login.token = "jwt-abc"

    def bad_gateway(request):
        return httpx.Response(502, text="<html>Bad Gateway</html>")

    relay = Relay(url="https://mcp.test/api/mcp/", client=httpx.AsyncClient(transport=httpx.MockTransport(bad_gateway)))
    with pytest.raises(McpError) as exc:
        run(relay.call_tool("get_todo", {}))
    assert "HTTP 502" in exc.value.error.message


def test_rejected_device_token_on_list_is_dropped_and_sign_in_returns(login):
    login.token = "stale"
    relay = make_relay(FakeRemote(status=401))
    tools = run(relay.list_tools())
    assert [t.name for t in tools] == ["sign_in"]
    assert login.cleared == 1


def test_rejected_device_token_on_call_hands_out_a_new_link(login):
    login.token = "stale"
    result = run(make_relay(FakeRemote(status=401)).call_tool("get_todo", {}))
    assert result.isError
    assert "rejected" in result.content[0].text
    assert "user_code=ABCD" in result.content[0].text
    assert login.cleared == 1


def test_api_key_from_env_is_the_bearer_and_never_touches_device_login(login, monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "omni_test")
    login.token = "jwt-should-not-be-used"
    remote = FakeRemote()
    run(make_relay(remote).call_tool("get_todo", {"todo_id": "t1"}))
    assert remote.requests[0][0].headers["authorization"] == "Bearer omni_test"


def test_rejected_env_credential_is_an_error_not_a_login(login, monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "omni_dead")
    with pytest.raises(McpError):
        run(make_relay(FakeRemote(status=401)).call_tool("get_todo", {}))
    assert login.cleared == 0


def test_signing_in_mid_session_sends_list_changed(login):
    """Over a real MCP session: sign_in list, approve, sign_in again -> tools/list_changed -> real list."""
    remote = FakeRemote()
    relay = make_relay(remote)
    notifications = []

    async def on_message(message):
        if isinstance(message, types.ServerNotification):
            notifications.append(message.root)

    async def scenario():
        async with create_connected_server_and_client_session(build_server(relay), message_handler=on_message) as client:
            first = await client.list_tools()
            assert [t.name for t in first.tools] == ["sign_in"]

            pending = await client.call_tool("sign_in", {})
            assert "user_code=ABCD" in pending.content[0].text
            assert notifications == []  # not approved yet: nothing changed

            login.token = "jwt-approved"
            done = await client.call_tool("sign_in", {})
            assert not done.isError
            await asyncio.sleep(0.05)  # let the notification land
            assert any(isinstance(n, types.ToolListChangedNotification) for n in notifications)

            second = await client.list_tools()
            assert [t.name for t in second.tools] == ["add_todo", "get_todo"]

    run(scenario())


@pytest.mark.parametrize("mode,expect", [(None, "relay"), ("api", "relay"), ("local", "local"), ("hybrid", "local"), ("auto", "local")])
def test_mode_switch(monkeypatch, mode, expect):
    ran = []

    async def fake_serve():
        ran.append("relay")

    async def fake_main():
        ran.append("local")

    monkeypatch.setattr(stdio_relay, "serve", fake_serve)
    monkeypatch.setattr(stdio_server, "main", fake_main)
    if mode:
        monkeypatch.setenv("OMNISPINDLE_MODE", mode)
    stdio_server.run()
    assert ran == [expect]
