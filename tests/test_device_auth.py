"""Device-flow login for the stdio server: Auth0 is faked at device_auth._post."""

import json
import os
import stat
import time

import pytest

from src.Omnispindle import device_auth
from src.Omnispindle.device_auth import AuthNetworkError, LoginRequired


class FakeAuth0:
    """Scripted responses per endpoint; records every call."""

    def __init__(self):
        self.calls = []
        self.token_replies = []  # consumed in order by /oauth/token
        self.device_codes = 0

    def __call__(self, path, data):
        self.calls.append((path, dict(data)))
        if path == "/oauth/device/code":
            self.device_codes += 1
            n = self.device_codes
            return 200, {
                "device_code": f"dev-{n}",
                "user_code": f"CODE-{n}",
                "verification_uri_complete": f"https://auth.example/activate?user_code=CODE-{n}",
                "expires_in": 900,
                "interval": 5,
            }
        if path == "/oauth/token":
            return self.token_replies.pop(0)
        raise AssertionError(f"unexpected path {path}")


@pytest.fixture
def auth0(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNISPINDLE_HOME", str(tmp_path))
    monkeypatch.setenv("OMNISPINDLE_NO_BROWSER", "1")
    fake = FakeAuth0()
    monkeypatch.setattr(device_auth, "_post", fake)
    return fake


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_first_call_starts_a_login_and_says_where(auth0):
    with pytest.raises(LoginRequired) as exc:
        device_auth.get_token_or_prompt()
    msg = str(exc.value)
    assert "https://auth.example/activate?user_code=CODE-1" in msg
    assert "CODE-1" in msg
    assert auth0.device_codes == 1
    assert _mode(device_auth._pending_file()) == 0o600
    sent = auth0.calls[0][1]
    assert "offline_access" in sent["scope"]
    assert sent["client_id"] == device_auth.DEVICE_CLIENT_ID


def test_pending_login_reuses_the_same_code(auth0):
    with pytest.raises(LoginRequired):
        device_auth.get_token_or_prompt()
    auth0.token_replies.append((403, {"error": "authorization_pending"}))
    with pytest.raises(LoginRequired) as exc:
        device_auth.get_token_or_prompt()
    assert "CODE-1" in str(exc.value)
    assert auth0.device_codes == 1


def test_approval_saves_a_private_token(auth0):
    with pytest.raises(LoginRequired):
        device_auth.get_token_or_prompt()
    auth0.token_replies.append((200, {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}))
    assert device_auth.get_token_or_prompt() == "at-1"
    assert not device_auth._pending_file().exists()
    saved = json.loads(device_auth.token_file().read_text())
    assert saved["refresh_token"] == "rt-1"
    assert _mode(device_auth.token_file()) == 0o600
    assert _mode(device_auth.token_file().parent) == 0o700


def test_cached_token_needs_no_network(auth0):
    device_auth._write_private(device_auth.token_file(),
                               {"access_token": "at-c", "expires_at": time.time() + 3600, "refresh_token": "rt"})
    assert device_auth.get_token_or_prompt() == "at-c"
    assert auth0.calls == []


def test_expired_token_refreshes_and_keeps_refresh_token(auth0):
    device_auth._write_private(device_auth.token_file(),
                               {"access_token": "old", "expires_at": time.time() - 10, "refresh_token": "rt-keep"})
    auth0.token_replies.append((200, {"access_token": "new", "expires_in": 3600}))  # no rotation
    assert device_auth.get_token_or_prompt() == "new"
    assert auth0.calls[0][1]["grant_type"] == "refresh_token"
    assert json.loads(device_auth.token_file().read_text())["refresh_token"] == "rt-keep"


def test_failed_refresh_falls_back_to_a_new_login(auth0):
    device_auth._write_private(device_auth.token_file(),
                               {"access_token": "old", "expires_at": time.time() - 10, "refresh_token": "rt-dead"})
    auth0.token_replies.append((403, {"error": "invalid_grant"}))
    with pytest.raises(LoginRequired) as exc:
        device_auth.get_token_or_prompt()
    assert "CODE-1" in str(exc.value)
    assert not device_auth.token_file().exists()


def test_expired_pending_code_is_replaced(auth0):
    with pytest.raises(LoginRequired):
        device_auth.get_token_or_prompt()
    pending = json.loads(device_auth._pending_file().read_text())
    pending["expires_at"] = time.time() - 1
    device_auth._write_private(device_auth._pending_file(), pending)
    with pytest.raises(LoginRequired) as exc:
        device_auth.get_token_or_prompt()
    assert "CODE-2" in str(exc.value)


def test_denied_login_starts_over(auth0):
    with pytest.raises(LoginRequired):
        device_auth.get_token_or_prompt()
    auth0.token_replies.append((403, {"error": "access_denied"}))
    with pytest.raises(LoginRequired) as exc:
        device_auth.get_token_or_prompt()
    assert "CODE-2" in str(exc.value)


def test_refused_device_code_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNISPINDLE_HOME", str(tmp_path))
    monkeypatch.setattr(device_auth, "_post", lambda path, data: (403, {
        "error": "unauthorized_client",
        "error_description": "Grant type 'urn:ietf:params:oauth:grant-type:device_code' not allowed for the client."}))
    with pytest.raises(RuntimeError, match="not allowed for the client"):
        device_auth.get_token_or_prompt()


def test_stdio_context_surfaces_the_sign_in_link(auth0, monkeypatch):
    from src.Omnispindle import stdio_server
    for var in ("AUTH0_TOKEN", "MCP_API_KEY", "MCP_USER_EMAIL", "MCP_USER_ID"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(LoginRequired, match="CODE-1"):
        stdio_server._create_context()


def test_stdio_context_skips_device_login_when_identity_is_configured(auth0, monkeypatch):
    from src.Omnispindle import stdio_server
    for var in ("AUTH0_TOKEN", "MCP_API_KEY", "MCP_USER_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MCP_USER_EMAIL", "someone@example.com")
    ctx = stdio_server._create_context()
    assert ctx.user["email"] == "someone@example.com"
    assert auth0.calls == []


def test_network_blip_while_polling_keeps_the_pending_login(auth0, monkeypatch):
    with pytest.raises(LoginRequired):
        device_auth.get_token_or_prompt()

    def offline(path, data):
        raise AuthNetworkError("Can't reach Auth0 (Connection reset by peer)")
    monkeypatch.setattr(device_auth, "_post", offline)
    with pytest.raises(LoginRequired) as exc:
        device_auth.get_token_or_prompt()
    assert "CODE-1" in str(exc.value)
    assert device_auth._pending_file().exists()


def test_network_blip_while_refreshing_keeps_the_cached_token(auth0, monkeypatch):
    device_auth._write_private(device_auth.token_file(),
                               {"access_token": "old", "expires_at": time.time() - 10, "refresh_token": "rt"})

    def offline(path, data):
        raise AuthNetworkError("Can't reach Auth0 (timed out)")
    monkeypatch.setattr(device_auth, "_post", offline)
    with pytest.raises(AuthNetworkError):
        device_auth.get_token_or_prompt()
    assert json.loads(device_auth.token_file().read_text())["refresh_token"] == "rt"


def test_post_turns_transport_errors_into_auth_network_error(monkeypatch):
    import httpx

    def boom(*a, **k):
        raise httpx.ConnectError("Connection reset by peer")
    monkeypatch.setattr(httpx, "post", boom)
    with pytest.raises(AuthNetworkError, match="Can't reach Auth0"):
        device_auth._post("/oauth/token", {})


def test_existing_token_never_starts_a_login(auth0):
    # The relay peeks with this at startup and on tools/list; a browser must not pop then
    assert device_auth.existing_token() is None
    assert auth0.device_codes == 0
    assert not device_auth._pending_file().exists()


def test_existing_token_picks_up_an_approved_login(auth0):
    with pytest.raises(LoginRequired):
        device_auth.get_token_or_prompt()
    auth0.token_replies.append((200, {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}))
    assert device_auth.existing_token() == "at-1"


def test_existing_token_is_none_when_auth0_is_unreachable(auth0, monkeypatch):
    device_auth._save_token({"access_token": "old", "refresh_token": "rt-1", "expires_in": 0})

    def down(path, data):
        raise AuthNetworkError("Can't reach Auth0 (timed out)")

    monkeypatch.setattr(device_auth, "_post", down)
    assert device_auth.existing_token() is None
    assert device_auth.token_file().exists()  # kept for when the network is back
