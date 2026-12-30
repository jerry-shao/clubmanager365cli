"""A small, stateless OAuth 2.1 server for the remote MCP mode.

Assistants that run in the cloud (Claude's web and mobile apps, Muse, ChatGPT
and its dots) sign users in to a remote MCP server with OAuth; they can't send
the custom ``x-cm365-*`` headers. This module is that sign-in: the "authorization page"
is a form asking for the user's clubmanager365 login, which is checked against
the real site before any token is issued.

Nothing is stored server-side. Client registrations, authorization codes and
tokens are all encrypted blobs that only this server can open, so it works on
platforms that scale to zero or run several instances. Consequences:

- The user's club login travels *inside* the (encrypted) tokens the MCP client
  holds. ``CM365_OAUTH_SECRET`` is the key to them: treat it like a password.
- Single tokens can't be revoked. Changing ``CM365_OAUTH_SECRET`` signs
  everybody out; changing the club password makes old tokens useless.
- A code is single-use per instance only; PKCE and its short life cover replay.

Redirects only go to the callbacks of those assistants, loopback addresses, or
URIs listed in ``CM365_OAUTH_REDIRECT_URIS``. Otherwise anyone could register a client and
send the owner a genuine-looking link that delivers the token to them.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import html
import json
import math
import os
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlsplit

import anyio
import requests
from cryptography.fernet import Fernet, InvalidToken
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.shared.auth import (
    InvalidRedirectUriError,
    OAuthClientInformationFull,
    OAuthToken,
)
from pydantic import AnyUrl, Field
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .client import ClubManagerClient, LoginError, WrongPasswordError
from .config import DEFAULT_BASE_URL, ConfigError, Credentials

KNOWN_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    # Muse may use either of its hosts.
    "https://agent.meta.ai/api/hatch/oauth/callback",
    "https://muse.ai/api/hatch/oauth/callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    # From https://grok.com/oauth/mcp-client.json, trailing slashes included.
    "https://grok.com/connectors-oauth-exchange-code/",
    "https://console.x.ai/connectors-oauth-exchange-code/",
)
# ChatGPT (and its dots) gives each custom MCP server a callback of its own.
CHATGPT_REDIRECT_URI = re.compile(
    r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]+"
)
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")

LOGIN_PATH = "/login"
LOGIN_TTL = 15 * 60
CODE_TTL = 5 * 60
ACCESS_TTL = 24 * 3600
REFRESH_TTL = 90 * 24 * 3600  # restarts on every refresh

MIN_SECRET_LENGTH = 32

# Wrong passwords allowed before sign-in is refused for LOCKOUT_SECONDS. The
# limit per address is looser because people at a club can share one.
MAX_WRONG_PER_USER = 2
MAX_WRONG_PER_ADDRESS = 10
LOCKOUT_SECONDS = 15 * 60

WRONG_LOGIN = "clubmanager365 didn't accept that username and password."


def _is_loopback(uri: str) -> bool:
    parts = urlsplit(uri)
    return parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS


def _without_port(uri: str) -> tuple:
    parts = urlsplit(uri)
    return parts.scheme, parts.hostname, parts.path, parts.query


class _Client(OAuthClientInformationFull):
    def validate_redirect_uri(self, redirect_uri: Optional[AnyUrl]) -> AnyUrl:
        """Match loopback URIs ignoring the port (RFC 8252 section 7.3)."""
        try:
            return super().validate_redirect_uri(redirect_uri)
        except InvalidRedirectUriError:
            wanted = str(redirect_uri)
            if redirect_uri is not None and _is_loopback(wanted):
                for known in self.redirect_uris or []:
                    if _without_port(str(known)) == _without_port(wanted):
                        return redirect_uri
            raise

    def validate_scope(self, requested_scope: Optional[str]) -> List[str]:
        return []  # this server has no scopes; ignore whatever is asked for


class _Code(AuthorizationCode):
    username: str
    password: str = Field(repr=False)


class _Refresh(RefreshToken):
    username: str
    password: str = Field(repr=False)


class ClubAccessToken(AccessToken):
    """An access token that carries the club login it was issued for."""

    username: str
    password: str = Field(repr=False)


class _LoginLimiter:
    """Counts wrong passwords, in memory: a restart forgets them.

    An attempt counts from the moment it starts, so sending many at once
    doesn't get around the limit, and is taken back unless it was wrong.
    """

    def __init__(self) -> None:
        self._attempts: Dict[str, List[float]] = {}

    def wait(self, limits: Dict[str, int]) -> int:
        """Seconds until another attempt is allowed; 0 means now."""
        cutoff = time.time() - LOCKOUT_SECONDS
        self._attempts = {
            key: recent
            for key, times in self._attempts.items()
            if (recent := [t for t in times if t > cutoff])
        }
        waits = [
            self._attempts[key][-limit] - cutoff
            for key, limit in limits.items()
            if len(self._attempts.get(key, ())) >= limit
        ]
        return math.ceil(max(waits, default=0))

    def start(self, limits: Dict[str, int]) -> float:
        now = time.time()
        for key in limits:
            self._attempts.setdefault(key, []).append(now)
        return now

    def take_back(self, limits: Dict[str, int], started: float) -> None:
        for key in limits:
            times = self._attempts.get(key, [])
            if started in times:
                times.remove(started)

    def clear(self, key: str) -> None:
        self._attempts.pop(key, None)


class ClubOAuthProvider:
    """Implements the MCP SDK's ``OAuthAuthorizationServerProvider``."""

    def __init__(
        self,
        secret: str,
        public_url: str,
        base_url: str = DEFAULT_BASE_URL,
        allowed_users: Optional[List[str]] = None,
        extra_redirect_uris: Optional[List[str]] = None,
    ):
        if len(secret) < MIN_SECRET_LENGTH:
            raise ConfigError(
                f"CM365_OAUTH_SECRET must be at least {MIN_SECRET_LENGTH} "
                "characters. Generate one with: openssl rand -hex 32"
            )
        self.public_url = public_url.rstrip("/")
        parts = urlsplit(self.public_url)
        if not parts.hostname or parts.path or (
            parts.scheme != "https" and not _is_loopback(self.public_url)
        ):
            raise ConfigError(
                "CM365_PUBLIC_URL must be the server's public https:// address "
                "without a path, e.g. https://cm365.example.com"
            )
        self.resource = f"{self.public_url}/mcp"
        self.base_url = base_url.rstrip("/")
        self.allowed_users = {u.lower() for u in allowed_users or []}
        self.redirect_uris = {*KNOWN_REDIRECT_URIS, *(extra_redirect_uris or [])}
        self._mac_key = hashlib.sha256(b"cm365-client:" + secret.encode()).digest()
        self._fernet = Fernet(
            base64.urlsafe_b64encode(
                hashlib.sha256(b"cm365-seal:" + secret.encode()).digest()
            )
        )
        self._used_codes: Dict[str, float] = {}
        self._limiter = _LoginLimiter()

    @classmethod
    def from_env(cls) -> Optional["ClubOAuthProvider"]:
        """Build from the environment, or None when OAuth isn't configured."""
        secret = os.environ.get("CM365_OAUTH_SECRET", "").strip()
        if not secret:
            return None

        def listed(key: str) -> List[str]:
            raw = os.environ.get(key, "")
            return [v.strip() for v in raw.split(",") if v.strip()]

        return cls(
            secret=secret,
            public_url=os.environ.get("CM365_PUBLIC_URL", "").strip(),
            base_url=os.environ.get("CM365_BASE_URL") or DEFAULT_BASE_URL,
            allowed_users=listed("CM365_OAUTH_ALLOWED_USERS"),
            extra_redirect_uris=listed("CM365_OAUTH_REDIRECT_URIS"),
        )

    def auth_settings(self) -> AuthSettings:
        return AuthSettings(
            issuer_url=self.public_url,
            resource_server_url=self.resource,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            validate_token_resource=True,
        )

    # -- sealed blobs ------------------------------------------------------

    def _seal(self, kind: str, data: Dict[str, Any], ttl: Optional[int] = None) -> str:
        body = {**data, "k": kind}
        if ttl is not None:
            body["exp"] = int(time.time()) + ttl
        return self._fernet.encrypt(
            json.dumps(body, separators=(",", ":")).encode()
        ).decode()

    def _open(self, kind: str, blob: str) -> Optional[Dict[str, Any]]:
        try:
            body = json.loads(self._fernet.decrypt(blob.encode()))
        except (InvalidToken, ValueError):
            return None
        # ``kind`` stops e.g. a refresh token being used as an access token.
        if body.get("k") != kind or body.get("exp", float("inf")) < time.time():
            return None
        return body

    def _user_allowed(self, username: str) -> bool:
        return not self.allowed_users or username.lower() in self.allowed_users

    # -- client registration -----------------------------------------------

    def _client_secret(self, client_id: str) -> str:
        return hmac.new(self._mac_key, client_id.encode(), hashlib.sha256).hexdigest()

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        for uri in uris:
            if not (
                uri in self.redirect_uris
                or CHATGPT_REDIRECT_URI.fullmatch(uri)
                or _is_loopback(uri)
            ):
                raise RegistrationError(
                    "invalid_redirect_uri", f"Redirect URI not allowed: {uri}"
                )
        # The SDK sends this same object back as the registration response, so
        # replacing the id here is what makes registration stateless.
        method = client_info.token_endpoint_auth_method
        client_info.client_id = self._seal("client", {"r": uris, "m": method})
        if client_info.client_secret:
            client_info.client_secret = self._client_secret(client_info.client_id)

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        body = self._open("client", client_id)
        if body is None:
            return None
        return _Client(
            client_id=client_id,
            client_secret=(
                None if body["m"] == "none" else self._client_secret(client_id)
            ),
            redirect_uris=body["r"],
            token_endpoint_auth_method=body["m"],
        )

    # -- authorization -----------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if params.resource and params.resource.rstrip("/") not in (
            self.resource,
            self.public_url,
        ):
            raise AuthorizeError(
                "invalid_request", f"This server only serves {self.resource}"
            )
        req = self._seal(
            "login",
            {
                "c": client.client_id,
                "p": params.code_challenge,
                "r": str(params.redirect_uri),
                "x": params.redirect_uri_provided_explicitly,
                "s": params.state,
            },
            LOGIN_TTL,
        )
        return f"{self.public_url}{LOGIN_PATH}?{urlencode({'req': req})}"

    def _check_login(self, username: str, password: str) -> Optional[str]:
        """Try the login on the club site. Returns an error message or None."""
        if not self._user_allowed(username):
            return "This account isn't allowed to use this server."
        creds = Credentials(username, password, self.base_url)
        try:
            ClubManagerClient(creds).login()
        except WrongPasswordError:
            return WRONG_LOGIN
        except (LoginError, requests.RequestException):
            return "Couldn't sign in to clubmanager365 right now. Please try again."
        return None

    async def handle_login(self, request: Request) -> Response:
        """GET shows the sign-in form; POST checks it and returns to the client."""
        form = await request.form() if request.method == "POST" else {}
        req = str(form.get("req") or request.query_params.get("req") or "")
        body = self._open("login", req)
        if body is None:
            return _page(
                "<p>This sign-in link has expired. Go back to your "
                "assistant and connect again.</p>",
                status=400,
            )
        if request.method != "POST":
            return _login_form(req, body["r"])

        username = str(form.get("username") or "").strip()
        password = str(form.get("password") or "")
        if not username or not password:
            error: Optional[str] = "Enter your username and password."
        else:
            user_key = f"user:{username.casefold()}"
            limits = {user_key: MAX_WRONG_PER_USER}
            address = _client_address(request)
            if address:
                limits[f"address:{address}"] = MAX_WRONG_PER_ADDRESS
            wait = self._limiter.wait(limits)
            if wait:
                return _locked_out(wait)
            started = self._limiter.start(limits)
            error = "unchecked"
            try:
                error = await anyio.to_thread.run_sync(
                    functools.partial(self._check_login, username, password)
                )
            finally:
                if error != WRONG_LOGIN:
                    self._limiter.take_back(limits, started)
            if error is None:
                self._limiter.clear(user_key)
            elif error == WRONG_LOGIN:
                wait = self._limiter.wait(limits)
                if wait:
                    return _locked_out(wait)
                error += " You have one try left."
        if error:
            return _login_form(req, body["r"], error=error, username=username)

        code = self._seal(
            "code",
            {key: body[key] for key in ("c", "p", "r", "x")}
            | {"u": username, "w": password},
            CODE_TTL,
        )
        return RedirectResponse(
            construct_redirect_uri(body["r"], code=code, state=body["s"]),
            status_code=302,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    # -- tokens ------------------------------------------------------------

    def _issue(self, client_id: str, username: str, password: str) -> OAuthToken:
        data = {"c": client_id, "u": username, "w": password, "a": self.resource}
        return OAuthToken(
            access_token=self._seal("access", data, ACCESS_TTL),
            refresh_token=self._seal("refresh", data, REFRESH_TTL),
            expires_in=ACCESS_TTL,
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[_Code]:
        body = self._open("code", authorization_code)
        if body is None or authorization_code in self._used_codes:
            return None
        return _Code(
            code=authorization_code,
            scopes=[],
            expires_at=body["exp"],
            client_id=body["c"],
            code_challenge=body["p"],
            redirect_uri=body["r"],
            redirect_uri_provided_explicitly=body["x"],
            username=body["u"],
            password=body["w"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: _Code
    ) -> OAuthToken:
        now = time.time()
        self._used_codes = {c: e for c, e in self._used_codes.items() if e > now}
        if authorization_code.code in self._used_codes:
            raise TokenError("invalid_grant", "Authorization code already used")
        self._used_codes[authorization_code.code] = authorization_code.expires_at
        return self._issue(
            authorization_code.client_id,
            authorization_code.username,
            authorization_code.password,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[_Refresh]:
        body = self._open("refresh", refresh_token)
        if body is None or not self._user_allowed(body["u"]):
            return None
        return _Refresh(
            token=refresh_token,
            client_id=body["c"],
            scopes=[],
            expires_at=body["exp"],
            username=body["u"],
            password=body["w"],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: _Refresh,
        scopes: List[str],
    ) -> OAuthToken:
        return self._issue(
            refresh_token.client_id, refresh_token.username, refresh_token.password
        )

    async def load_access_token(self, token: str) -> Optional[ClubAccessToken]:
        body = self._open("access", token)
        if body is None or not self._user_allowed(body["u"]):
            return None
        return ClubAccessToken(
            token=token,
            client_id=body["c"],
            scopes=[],
            expires_at=body["exp"],
            resource=body["a"],
            username=body["u"],
            password=body["w"],
        )

    async def revoke_token(self, token: Any) -> None:
        """Not possible without storage; the revocation endpoint is disabled."""


# -- the sign-in page --------------------------------------------------------

_STYLE = """
:root{color-scheme:light dark}
body{font:16px/1.5 system-ui,sans-serif;max-width:22rem;margin:12vh auto;padding:0 1.25rem}
h1{font-size:1.35rem;margin:0 0 .5rem}
label{display:block;margin:1rem 0 .25rem}
input,button{box-sizing:border-box;width:100%;font:inherit;padding:.7rem;border-radius:.5rem}
input{border:1px solid #8888}
button{margin-top:1.5rem;border:0;background:#1f6f43;color:#fff;font-weight:600}
.error{color:#c62828;font-weight:600}
small{opacity:.75}
"""


def _page(content: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang=en><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>Connect clubmanager365</title><style>{_STYLE}</style>"
        f"<h1>Connect clubmanager365</h1>{content}</html>",
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "base-uri 'none'; frame-ancestors 'none'"
            ),
        },
    )


def _client_address(request: Request) -> Optional[str]:
    """The visitor's address, if the host in front of us reports one.

    Only a header that the host always sets itself can be trusted, so it has to
    be named; without one, only the limit per username applies.
    """
    header = os.environ.get("CM365_CLIENT_IP_HEADER", "").strip()
    return request.headers.get(header) if header else None


def _locked_out(seconds: int) -> HTMLResponse:
    response = _page(
        "<p class=error role=alert>Too many wrong passwords. Try again in "
        f"{math.ceil(seconds / 60)} minutes.</p>"
        "<p>If you don't remember your password, reset it on clubmanager365 "
        "first. Assistants that are already connected keep working.</p>",
        status=429,
    )
    response.headers["Retry-After"] = str(seconds)
    return response


def _login_form(
    req: str, redirect_uri: str, error: Optional[str] = None, username: str = ""
) -> HTMLResponse:
    host = urlsplit(redirect_uri).hostname or ""
    esc = functools.partial(html.escape, quote=True)
    warning = (
        "<p>This connects an app running on <b>this device</b>. Only continue "
        "if you just started that yourself.</p>"
        if _is_loopback(redirect_uri)
        else ""
    )
    return _page(
        f"<p>Sign in with your club account. <b>{esc(host)}</b> will be able to "
        "see courts, and book or cancel them for you.</p>"
        + warning
        + (f"<p class=error role=alert>{esc(error)}</p>" if error else "")
        + f"<form method=post action='{LOGIN_PATH}'>"
        f"<input type=hidden name=req value='{esc(req)}'>"
        "<label for=u>Username</label>"
        f"<input id=u name=username value='{esc(username)}' required "
        "autocomplete=username autocapitalize=none>"
        "<label for=p>Password</label>"
        "<input id=p name=password type=password required "
        "autocomplete=current-password>"
        "<button>Connect</button></form>"
        "<p><small>Your login is checked with clubmanager365 and is not stored "
        "on this server. It is kept encrypted in the connection.</small></p>",
        status=400 if error else 200,
    )
