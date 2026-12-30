"""OAuth 2.0 PKCE browser login for the Yoto API, with Keychain or file token storage.

Tokens live in the macOS Keychain on macOS and in a private JSON file elsewhere
(``$XDG_CONFIG_HOME/yoto-library/tokens.json``), so the CLI works on a headless
Linux box such as a Raspberry Pi. ``YOTO_TOKEN_STORE`` (``keyring`` or ``file``)
and ``YOTO_TOKEN_FILE`` override the defaults.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import sys
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import keyring

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

logger = logging.getLogger(__name__)

AUTH_BASE = "https://login.yotoplay.com"
API_AUDIENCE = "https://api.yotoplay.com"
CLIENT_ID_ENV = "YOTO_CLIENT_ID"
DEVELOPER_DASHBOARD_URL = "https://dashboard.yoto.dev"
# Every scope is requested by name: a token for `user:content:manage` alone carried only that scope
# (not the ones the dashboard marks "included automatically"), and `GET /content/{id}` returned 403
# naming `user:content:view` and `family:library:view` as required.
SCOPES = "user:content:view user:content:manage user:icons:manage family:library:view offline_access"
REDIRECT_HOST = "127.0.0.1"
REDIRECT_PORT = 8787
REDIRECT_PATH = "/callback"
REDIRECT_URI = f"http://{REDIRECT_HOST}:{REDIRECT_PORT}{REDIRECT_PATH}"
CALLBACK_TIMEOUT_SECONDS = 300.0
KEYCHAIN_SERVICE = "yoto-library"
KEYCHAIN_ACCOUNT = "tokens"
TOKEN_STORE_ENV = "YOTO_TOKEN_STORE"  # noqa: S105 - env var name, not a secret
TOKEN_FILE_ENV = "YOTO_TOKEN_FILE"  # noqa: S105 - env var name, not a secret
TOKEN_STORES = ("keyring", "file")
REFRESH_MARGIN_SECONDS = 30


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str
    token_type: str
    expires_at: float

    @classmethod
    def from_auth_response(cls, response: dict[str, Any], previous_refresh_token: str | None = None) -> TokenSet:
        """Build from a token response. Without refresh-token rotation, a refresh response
        omits `refresh_token`, so the previous one is carried over."""
        return cls(
            access_token=response["access_token"],
            refresh_token=response.get("refresh_token") or previous_refresh_token or "",
            token_type=response["token_type"],
            expires_at=time.time() + response["expires_in"],
        )

    def is_expired(self) -> bool:
        return time.time() >= self.expires_at

    def needs_refresh(self) -> bool:
        return time.time() >= self.expires_at - REFRESH_MARGIN_SECONDS

    def to_json(self) -> str:
        return json.dumps(
            {
                "access_token": self.access_token,
                "refresh_token": self.refresh_token,
                "token_type": self.token_type,
                "expires_at": self.expires_at,
            }
        )

    @classmethod
    def from_json(cls, data: str) -> TokenSet:
        d = json.loads(data)
        return cls(**d)


class AuthError(Exception):
    pass


def token_store() -> str:
    """Return the token backend: ``keyring`` on macOS, ``file`` elsewhere, unless overridden."""
    value = os.environ.get(TOKEN_STORE_ENV, "").strip().lower()
    if value in TOKEN_STORES:
        return value
    if value:
        raise AuthError(f"{TOKEN_STORE_ENV} must be one of {', '.join(TOKEN_STORES)}, not {value!r}.")
    return "keyring" if sys.platform == "darwin" else "file"


def token_file_path() -> Path:
    """Where the file backend keeps tokens (also the folder for the refresh lock)."""
    override = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(config_home) if config_home else Path.home() / ".config"
    return base / "yoto-library" / "tokens.json"


def _write_private_file(path: Path, data: str) -> None:
    """Write ``data`` to ``path`` atomically with mode 0600.

    The temp file is fsynced, renamed over the target, and the folder fsynced, so
    a power cut leaves either the old tokens or the new ones, never a torn file.
    Refresh tokens are single-use, so losing a freshly issued one forces a new
    browser sign-in.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def save_tokens(tokens: TokenSet) -> None:
    if token_store() == "keyring":
        keyring.set_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, tokens.to_json())
        return
    _write_private_file(token_file_path(), tokens.to_json())


def load_tokens() -> TokenSet | None:
    if token_store() == "keyring":
        data = keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
    else:
        try:
            data = token_file_path().read_text(encoding="utf-8")
        except FileNotFoundError:
            data = None
    if data is None:
        return None
    return TokenSet.from_json(data)


def delete_tokens() -> None:
    if token_store() == "keyring":
        keyring.delete_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
        return
    token_file_path().unlink(missing_ok=True)


@contextlib.contextmanager
def _refresh_lock() -> Iterator[None]:
    """Hold an exclusive lock while refreshing, so two runs (a cron job and a manual
    sync, say) never both spend the same single-use refresh token."""
    try:
        import fcntl
    except ImportError:  # not POSIX: no lock, same as upstream
        yield
        return
    lock_path = token_file_path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def get_client_id() -> str:
    client_id = os.environ.get(CLIENT_ID_ENV, "").strip()
    if not client_id:
        raise AuthError(
            f"{CLIENT_ID_ENV} is not set. Register an app at {DEVELOPER_DASHBOARD_URL} "
            f"with redirect URI {REDIRECT_URI}, then set {CLIENT_ID_ENV} to its client ID (e.g. in .env)."
        )
    return client_id


def generate_pkce_pair() -> tuple[str, str]:
    """Return a `(code_verifier, code_challenge)` pair using the S256 method."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(client_id: str, code_challenge: str, state: str) -> str:
    params = {
        "audience": API_AUDIENCE,
        "scope": SCOPES,
        "response_type": "code",
        "client_id": client_id,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "redirect_uri": REDIRECT_URI,
        "state": state,
    }
    return f"{AUTH_BASE}/authorize?{urlencode(params)}"


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != REDIRECT_PATH:
            self.send_response(404)
            self.end_headers()
            return
        self.server.params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        ok = "code" in self.server.params
        body = "Signed in to Yoto. You can close this tab." if ok else "Yoto sign-in failed. Check the terminal."
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - signature set by BaseHTTPRequestHandler
        logger.debug("callback server: " + format, *args)


class _CallbackServer(HTTPServer):
    params: dict[str, str] | None = None


def _start_callback_server() -> _CallbackServer:
    try:
        server = _CallbackServer((REDIRECT_HOST, REDIRECT_PORT), _CallbackHandler)
    except OSError as exc:
        raise AuthError(f"Could not listen on {REDIRECT_HOST}:{REDIRECT_PORT} for the sign-in callback: {exc}") from exc
    server.timeout = 1.0
    return server


def wait_for_callback(server: _CallbackServer, state: str, timeout: float = CALLBACK_TIMEOUT_SECONDS) -> str:
    """Serve requests until the redirect arrives; return the authorization code."""
    deadline = time.monotonic() + timeout
    while server.params is None:
        if time.monotonic() >= deadline:
            raise AuthError("Timed out waiting for Yoto sign-in.")
        server.handle_request()

    params = server.params
    if "error" in params:
        detail = params.get("error_description") or params["error"]
        raise AuthError(f"Yoto sign-in failed: {detail}")
    if params.get("state") != state:
        raise AuthError("Sign-in callback had a mismatched state parameter; refusing it.")
    if "code" not in params:
        raise AuthError("Sign-in callback did not include an authorization code.")
    return params["code"]


def exchange_code(client_id: str, code: str, code_verifier: str) -> TokenSet:
    logger.debug("exchanging authorization code for tokens")
    response = httpx.post(
        f"{AUTH_BASE}/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code_verifier": code_verifier,
            "code": code,
            "redirect_uri": REDIRECT_URI,
        },
    )
    if response.status_code != 200:
        raise AuthError(f"Token exchange failed ({response.status_code}): {response.text}")
    return TokenSet.from_auth_response(response.json())


def should_open_browser() -> bool:
    """False over SSH or on a Linux box with no display, where `webbrowser` would
    either do nothing or start a text browser inside the terminal."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def run_browser_login(
    on_url: Callable[[str], None] | None = None,
    open_browser: bool | None = None,
) -> TokenSet:
    """Sign in through the browser with OAuth PKCE and a loopback redirect, then store the tokens.

    `on_url` receives the authorization URL so the caller can show it in case the
    browser does not open on its own. `open_browser` defaults to `should_open_browser()`.
    On a headless machine, forward the callback port (``ssh -L 8787:127.0.0.1:8787``)
    and open the URL on another computer, or use `run_paste_login`.
    """
    logger.debug("starting PKCE browser login")
    client_id = get_client_id()
    verifier, challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(16)
    url = build_authorize_url(client_id, challenge, state)
    if open_browser is None:
        open_browser = should_open_browser()

    server = _start_callback_server()
    try:
        if on_url is not None:
            on_url(url)
        if open_browser:
            webbrowser.open(url)
        code = wait_for_callback(server, state)
    finally:
        server.server_close()

    tokens = exchange_code(client_id, code, verifier)
    save_tokens(tokens)
    return tokens


def parse_redirect(redirect: str, state: str) -> str:
    """Return the authorization code from a pasted callback URL (or its query string)."""
    redirect = redirect.strip()
    query = urlparse(redirect).query if "://" in redirect else redirect.lstrip("?")
    params = {k: v[0] for k, v in parse_qs(query).items()}
    if "error" in params:
        detail = params.get("error_description") or params["error"]
        raise AuthError(f"Yoto sign-in failed: {detail}")
    if params.get("state") != state:
        raise AuthError("Pasted address had a missing or mismatched state parameter; refusing it.")
    if "code" not in params:
        raise AuthError("Pasted address did not include an authorization code.")
    return params["code"]


def run_paste_login(on_url: Callable[[str], None], read_redirect: Callable[[], str]) -> TokenSet:
    """Sign in without a local callback server, for machines with no browser.

    Open the URL on any computer. After approving, that browser fails to load
    ``http://127.0.0.1:8787/callback?code=...``; `read_redirect` returns that address,
    pasted back by the user.
    """
    logger.debug("starting PKCE paste login")
    client_id = get_client_id()
    verifier, challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(16)
    on_url(build_authorize_url(client_id, challenge, state))
    code = parse_redirect(read_redirect(), state)
    tokens = exchange_code(client_id, code, verifier)
    save_tokens(tokens)
    return tokens


def refresh_tokens(tokens: TokenSet) -> TokenSet:
    logger.debug("refreshing access token")
    response = httpx.post(
        f"{AUTH_BASE}/oauth/token",
        json={
            "grant_type": "refresh_token",
            "client_id": get_client_id(),
            "refresh_token": tokens.refresh_token,
        },
    )
    response.raise_for_status()
    new_tokens = TokenSet.from_auth_response(response.json(), previous_refresh_token=tokens.refresh_token)
    logger.debug("token refresh successful")
    return new_tokens


def get_valid_token(interactive: bool = True) -> TokenSet:
    tokens = load_tokens()
    logger.debug(
        "get_valid_token: cached=%s needs_refresh=%s", tokens is not None, tokens.needs_refresh() if tokens else "n/a"
    )

    if tokens is not None and not tokens.needs_refresh():
        return tokens

    if tokens is not None and tokens.refresh_token:
        with _refresh_lock():
            # Another process may have refreshed while this one waited for the lock.
            current = load_tokens() or tokens
            if not current.needs_refresh():
                return current
            try:
                new_tokens = refresh_tokens(current)
                save_tokens(new_tokens)
                return new_tokens
            except httpx.HTTPStatusError:
                logger.debug("token refresh failed, will re-authenticate")
                # refresh failed, fall through to re-auth

    if not interactive or not sys.stdin.isatty():
        raise AuthError("Not authenticated. Run 'yoto auth' to log in.")

    return run_browser_login(on_url=lambda url: logger.warning("Sign in to Yoto in your browser: %s", url))
