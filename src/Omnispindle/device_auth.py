"""
Auth0 device-flow login for the stdio server.

A stdio MCP server can't host a browser redirect, and a tool call can't block for minutes
while someone logs in. So login is two tool calls: the first one that finds no token starts a
device flow and fails with a sign-in link and code; once the user approves, the next call
picks the token up. `omnispindle login` does the same thing in a terminal, blocking.

Tokens live in ~/.omnispindle/token.json (0600) and are refreshed with the refresh token,
so the sign-in happens once per machine, not once per session.
"""

import json
import logging
import os
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

AUTH0_DOMAIN = os.getenv("AUTH0_DOMAIN", "dev-eoi0koiaujjbib20.us.auth0.com")
# The Auth0 Native app with the device_code grant enabled. The Inventorium SPA client
# (U43k..., auth_utils' default) does not allow device_code, so it can't be used here.
DEVICE_CLIENT_ID = os.getenv("OMNISPINDLE_DEVICE_CLIENT_ID", "h1P85iu75KBmyjDcOtuoYXsQLgFtn6Tl")
AUDIENCE = os.getenv("AUTH0_AUDIENCE", "https://madnessinteractive.cc/api")
SCOPE = "openid profile email offline_access"

# Refresh this many seconds before expiry, so a token never dies mid-call
EXPIRY_MARGIN = 60


class LoginRequired(Exception):
    """No usable token; the message tells the user where to sign in."""


class AuthNetworkError(RuntimeError):
    """Auth0 couldn't be reached. Not a reason to drop a cached token or a pending login."""


def _home() -> Path:
    return Path(os.getenv("OMNISPINDLE_HOME", str(Path.home() / ".omnispindle")))


def token_file() -> Path:
    return _home() / "token.json"


def _pending_file() -> Path:
    return _home() / "device_pending.json"


def _read(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _write_private(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)


def _post(path: str, data: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    try:
        resp = httpx.post(f"https://{AUTH0_DOMAIN}{path}", data=data, timeout=15.0)
    except httpx.HTTPError as e:
        raise AuthNetworkError(f"Can't reach Auth0 ({e}). Check your connection and try again.") from e
    try:
        body = resp.json()
    except ValueError:
        body = {"error": f"http_{resp.status_code}"}
    return resp.status_code, body


def _save_token(resp: Dict[str, Any], previous: Optional[Dict[str, Any]] = None) -> str:
    token = {
        "access_token": resp["access_token"],
        "expires_at": time.time() + int(resp.get("expires_in", 3600)),
        # Auth0 only returns a new refresh token when rotation is on; keep the old one otherwise
        "refresh_token": resp.get("refresh_token") or (previous or {}).get("refresh_token"),
    }
    _write_private(token_file(), token)
    return token["access_token"]


def clear_token() -> None:
    for path in (token_file(), _pending_file()):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def cached_access_token() -> Optional[str]:
    """A non-expired access token from the cache, refreshing it if needed."""
    token = _read(token_file())
    if not token or not token.get("access_token"):
        return None
    if token.get("expires_at", 0) - EXPIRY_MARGIN > time.time():
        return token["access_token"]
    if not token.get("refresh_token"):
        return None

    status, body = _post("/oauth/token", {
        "grant_type": "refresh_token",
        "client_id": DEVICE_CLIENT_ID,
        "refresh_token": token["refresh_token"],
    })
    if status == 200 and body.get("access_token"):
        logger.info("🔄 Refreshed Omnispindle access token")
        return _save_token(body, previous=token)
    logger.warning(f"Token refresh failed ({body.get('error')}); a new sign-in is needed")
    clear_token()
    return None


def _poll_pending() -> Optional[str]:
    """Check once whether a started device login has been approved."""
    pending = _read(_pending_file())
    if not pending:
        return None
    if pending.get("expires_at", 0) <= time.time():
        _pending_file().unlink(missing_ok=True)
        return None

    try:
        status, body = _post("/oauth/token", {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": pending["device_code"],
            "client_id": DEVICE_CLIENT_ID,
        })
    except AuthNetworkError as e:
        logger.warning(f"Couldn't check the sign-in, will retry: {e}")
        return None  # still pending as far as we know
    if status == 200 and body.get("access_token"):
        _pending_file().unlink(missing_ok=True)
        logger.info("✅ Omnispindle sign-in approved")
        return _save_token(body)
    error = body.get("error")
    if error in ("authorization_pending", "slow_down"):
        return None
    # expired_token, access_denied, invalid_grant: this code is spent, start over next time
    logger.warning(f"Device login ended: {error}")
    _pending_file().unlink(missing_ok=True)
    return None


def start_device_login(open_browser: bool = True) -> Dict[str, Any]:
    """Ask Auth0 for a device code and remember it for the next poll."""
    status, body = _post("/oauth/device/code", {
        "client_id": DEVICE_CLIENT_ID,
        "scope": SCOPE,
        "audience": AUDIENCE,
    })
    if status != 200 or "device_code" not in body:
        raise RuntimeError(
            f"Auth0 refused to start a device login: {body.get('error_description') or body.get('error')}"
        )
    body["expires_at"] = time.time() + int(body.get("expires_in", 900))
    _write_private(_pending_file(), body)
    if open_browser and not os.getenv("OMNISPINDLE_NO_BROWSER"):
        try:
            webbrowser.open(body["verification_uri_complete"])
        except Exception:
            pass  # the link is in the message either way
    return body


def _sign_in_message(pending: Dict[str, Any]) -> str:
    minutes = max(1, int((pending["expires_at"] - time.time()) // 60))
    return (
        "Omnispindle needs a one-time sign-in. "
        f"Open {pending['verification_uri_complete']} (code {pending['user_code']}), "
        "approve it, then run this tool again. "
        f"The code expires in {minutes} min. "
        "Or run `uvx omnispindle login` in a terminal."
    )


def existing_token() -> Optional[str]:
    """A usable token if there is one (cached, refreshed or just approved). Never starts a login."""
    try:
        return cached_access_token() or _poll_pending()
    except AuthNetworkError as e:
        logger.warning(str(e))
        return None


def get_token_or_prompt() -> str:
    """
    A usable access token, or LoginRequired carrying a sign-in link.

    Order: cached/refreshed token, then an approved pending login, then the still-open
    pending login (same code again), then a fresh device login.
    """
    token = cached_access_token() or _poll_pending()
    if token:
        return token

    pending = _read(_pending_file())
    if pending and pending.get("expires_at", 0) > time.time():
        raise LoginRequired(_sign_in_message(pending))

    raise LoginRequired(_sign_in_message(start_device_login()))


def login_blocking() -> str:
    """`omnispindle login`: run the device flow in a terminal until approved."""
    token = cached_access_token()
    if token:
        print(f"✅ Already signed in (token cached in {token_file()})")
        return token

    pending = start_device_login()
    print("🔐 Sign in to Omnispindle")
    print(f"   Open:  {pending['verification_uri_complete']}")
    print(f"   Code:  {pending['user_code']}")
    print("⏳ Waiting for approval...")
    interval = int(pending.get("interval", 5))
    while pending["expires_at"] > time.time():
        time.sleep(interval)
        token = _poll_pending()
        if token:
            print(f"✅ Signed in. Token cached in {token_file()}")
            return token
        if not _pending_file().exists():
            break  # denied or expired; _poll_pending already logged why
    raise RuntimeError("Sign-in did not complete. Run `omnispindle login` to try again.")
