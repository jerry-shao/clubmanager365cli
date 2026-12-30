"""End-to-end test of the OAuth mode: the real server process, the MCP SDK's
own OAuth client, and a stand-in for the club website."""

import asyncio
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.auth import OAuthClientMetadata

from cm365.config import ConfigError
from cm365.oauth import ClubOAuthProvider

SECRET = "s" * 40
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
LOGIN_FORM = (
    "<form id=aspnetForm><input type=hidden name=__VIEWSTATE value=v>"
    "<input name='HeaderBarSection_NHP$LoginView5$UserLogin$UserName'></form>"
)


class FakeClub(BaseHTTPRequestHandler):
    def _send(self, body, cookie=None):
        self.send_response(200)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if "ActionHandler" not in self.path:
            return self._send(LOGIN_FORM)
        if "user=pat smith" not in self.headers.get("Cookie", ""):
            return self._send("<!DOCTYPE html>Error Page")
        self._send(json.dumps({"Bookings": [{"BookingID": 7, "Court": "Court 1"}]}))

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        prefix = "HeaderBarSection_NHP$LoginView5$UserLogin$"
        if form[prefix + "Password"] == ["p&ss word"]:
            return self._send("welcome", f"user={form[prefix + 'UserName'][0]}")
        self._send(LOGIN_FORM)

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def run_server(club_url, port, **extra):
    env = {
        **os.environ,
        "CM365_MCP_TRANSPORT": "http",
        "CM365_MCP_STATELESS": "1",
        "CM365_MCP_PORT": str(port),
        "CM365_PUBLIC_URL": f"http://127.0.0.1:{port}",
        "CM365_OAUTH_SECRET": SECRET,
        "CM365_BASE_URL": club_url,
        "NO_PROXY": "127.0.0.1",
        "no_proxy": "127.0.0.1",
        **extra,
    }
    proc = subprocess.Popen([sys.executable, "-m", "cm365.mcp_server"], env=env)
    try:
        for _ in range(100):
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            time.sleep(0.1)
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        proc.wait()


@pytest.fixture(scope="module")
def club():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeClub)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


@pytest.fixture(scope="module")
def server(club):
    with run_server(club, free_port()) as url:
        yield url


class Storage:
    tokens = client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, info):
        self.client = info


def submit(login_url, username, password):
    with httpx.Client(trust_env=False) as http:
        page = http.get(login_url, follow_redirects=True)
        req = re.search(r"name=req value='([^']+)'", page.text).group(1)
        return http.post(
            str(page.url.copy_with(query=None)),
            data={"req": req, "username": username, "password": password},
        )


async def call_my_bookings(url, storage, sign_in=True):
    seen = {}

    async def redirect(authorize_url):
        assert sign_in, "should not have needed to sign in"
        bad = submit(authorize_url, "pat smith", "wrong")
        assert bad.status_code == 400 and "accept that username" in bad.text
        good = submit(authorize_url, "pat smith", "p&ss word")
        assert good.status_code == 302, good.text
        assert good.headers["location"].startswith(CALLBACK)
        seen.update(parse_qs(urlsplit(good.headers["location"]).query))

    async def callback():
        return seen["code"][0], seen["state"][0]

    auth = OAuthClientProvider(
        server_url=f"{url}/mcp",
        client_metadata=OAuthClientMetadata(
            redirect_uris=[CALLBACK], token_endpoint_auth_method="none"
        ),
        storage=storage,
        redirect_handler=redirect,
        callback_handler=callback,
    )
    async with streamablehttp_client(f"{url}/mcp", auth=auth) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            return await session.call_tool("my_bookings", {})


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")


def test_sign_in_call_restart_and_refresh(club):
    port, storage = free_port(), Storage()
    with run_server(club, port) as url:
        result = asyncio.run(call_my_bookings(url, storage))
        assert not result.isError and '"booking_id": 7' in result.content[0].text
        assert "p&ss" not in storage.tokens.access_token

    # A fresh process (scale to zero, new instance) still honours the token.
    with run_server(club, port) as url:
        result = asyncio.run(call_my_bookings(url, storage, sign_in=False))
        assert not result.isError

        form = {
            "grant_type": "refresh_token",
            "refresh_token": storage.tokens.refresh_token,
            "client_id": storage.client.client_id,
        }
        fresh = httpx.post(f"{url}/token", data=form, trust_env=False)
        assert fresh.status_code == 200 and fresh.json()["refresh_token"]
        form["refresh_token"] = storage.tokens.access_token  # wrong kind
        bad = httpx.post(f"{url}/token", data=form, trust_env=False)
        assert bad.json()["error"] == "invalid_grant"

    # Rotating the secret signs everyone out.
    with run_server(club, port, CM365_OAUTH_SECRET="t" * 40) as url:
        assert post_mcp(url, storage.tokens.access_token).status_code == 401


def post_mcp(url, token=None, **headers):
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.post(f"{url}/mcp", json={}, headers=headers, trust_env=False)


def test_unauthenticated_requests_are_refused(server):
    resp = post_mcp(server, **{"x-cm365-username": "a", "x-cm365-password": "b"})
    assert resp.status_code == 401
    meta_url = re.search(
        r'resource_metadata="([^"]+)"', resp.headers["www-authenticate"]
    ).group(1)
    meta = httpx.get(meta_url, trust_env=False).json()
    assert meta["resource"] == f"{server}/mcp"


def register(url, uri):
    return httpx.post(
        f"{url}/register", json={"redirect_uris": [uri]}, trust_env=False
    )


def test_only_known_redirect_uris(server):
    evil = register(server, "https://evil.example/cb")
    assert evil.status_code == 400
    assert evil.json()["error"] == "invalid_redirect_uri"
    # userinfo and look-alike hosts must not pass as loopback
    assert register(server, "http://localhost@evil.example/cb").status_code == 400
    assert register(server, "http://localhost.evil.example/cb").status_code == 400

    client_id = register(server, "http://localhost/callback").json()["client_id"]
    query = {
        "client_id": client_id,
        "response_type": "code",
        "code_challenge": "x",
        "redirect_uri": "http://localhost:3118/callback",
    }
    ok = httpx.get(f"{server}/authorize", params=query, trust_env=False)
    assert ok.status_code == 302 and "/login?" in ok.headers["location"]
    query["redirect_uri"] = "http://localhost:3118/other"
    bad = httpx.get(f"{server}/authorize", params=query, trust_env=False)
    assert bad.status_code == 400


def test_assistant_redirect_uris(server):
    for uri in (
        CALLBACK,
        "https://agent.meta.ai/api/hatch/oauth/callback",
        "https://muse.ai/api/hatch/oauth/callback",
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://grok.com/connectors-oauth-exchange-code/",
        "https://chatgpt.com/connector/oauth/aB3_x-9",
    ):
        assert register(server, uri).status_code == 201, uri
    for uri in (
        "https://chatgpt.com/connector/oauth/",
        "https://chatgpt.com/connector/oauth/a/../../x",
        "https://chatgpt.com/connector/oauth/a?next=x",
        "https://chatgpt.com.evil.example/connector/oauth/a",
        "https://agent.meta.ai/other",
    ):
        assert register(server, uri).status_code == 400, uri


def test_read_only_tools_are_marked():
    from cm365.mcp_server import mcp

    tools = asyncio.run(mcp.list_tools())
    read_only = {t.name for t in tools if t.annotations.readOnlyHint}
    assert read_only == {
        "list_slots", "my_bookings", "search_players", "list_match_types",
    }


def test_one_slow_user_does_not_block_others(monkeypatch):
    from cm365 import mcp_server

    both_running = threading.Barrier(2, timeout=5)

    class Manager:
        def my_bookings(self):
            both_running.wait()  # fails unless two calls overlap
            return []

    monkeypatch.setattr(mcp_server, "_manager", lambda ctx: Manager())

    async def two_calls():
        call = mcp_server.mcp.call_tool
        await asyncio.gather(call("my_bookings", {}), call("my_bookings", {}))

    asyncio.run(two_calls())


@pytest.fixture
def sign_in(monkeypatch):
    """Posts to the sign-in page of a provider whose club site is a stub."""
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from cm365 import client, oauth

    class Site:
        down = False

        def __init__(self, creds):
            self.creds = creds

        def login(self):
            if Site.down:
                raise client.LoginError("HTTP 500")
            if self.creds.password != "right":
                raise client.WrongPasswordError("no")

    monkeypatch.setattr(oauth, "ClubManagerClient", Site)
    monkeypatch.setenv("CM365_CLIENT_IP_HEADER", "X-Real-Address")
    provider = ClubOAuthProvider(SECRET, "https://x.example")
    app = Starlette(
        routes=[Route("/login", provider.handle_login, methods=["GET", "POST"])]
    )
    web = TestClient(app, follow_redirects=False)
    req = provider._seal(
        "login", {"c": "c", "p": "p", "r": CALLBACK, "x": True, "s": "s"}, 3600
    )

    def post(username, password, address="1.1.1.1"):
        return web.post(
            "/login",
            data={"req": req, "username": username, "password": password},
            headers={"X-Real-Address": address},
        )

    post.site = Site
    return post


def test_two_wrong_passwords_lock_the_username(sign_in, monkeypatch):
    first = sign_in("pat", "wrong")
    assert first.status_code == 400 and "one try left" in first.text
    assert sign_in("pat", "right").status_code == 302  # starts the count again
    assert sign_in("pat", "wrong").status_code == 400
    second = sign_in("PAT", "wrong", address="2.2.2.2")
    assert second.status_code == 429 and "15 minutes" in second.text
    assert 0 < int(second.headers["Retry-After"]) <= 900
    assert sign_in("pat", "right", address="3.3.3.3").status_code == 429
    assert sign_in("eve", "right").status_code == 302

    later = time.time() + 15 * 60 + 1
    monkeypatch.setattr("cm365.oauth.time.time", lambda: later)
    assert sign_in("pat", "right").status_code == 302


def test_many_usernames_from_one_address_are_stopped(sign_in):
    codes = [sign_in(f"user{i}", "wrong").status_code for i in range(11)]
    assert codes == [400] * 9 + [429] * 2
    assert sign_in("pat", "right").status_code == 429
    assert sign_in("pat", "right", address="2.2.2.2").status_code == 302


def test_club_site_trouble_does_not_count(sign_in):
    sign_in.site.down = True
    for _ in range(3):
        assert "right now" in sign_in("pat", "right").text
    sign_in.site.down = False
    assert sign_in("pat", "right").status_code == 302


def test_allowed_users():
    provider = ClubOAuthProvider(SECRET, "https://x.example", allowed_users=["Pat"])
    assert "isn't allowed" in provider._check_login("eve", "pw")
    token = provider._issue("c", "eve", "pw").access_token
    assert asyncio.run(provider.load_access_token(token)) is None
    token = provider._issue("c", "pat", "p&w").access_token
    loaded = asyncio.run(provider.load_access_token(token))
    assert loaded.username == "pat" and "p&w" not in repr(loaded)


@pytest.mark.parametrize(
    "secret, url",
    [("short", "https://x.example"), (SECRET, ""), (SECRET, "http://x.example"),
     (SECRET, "https://x.example/mcp")],
)
def test_bad_configuration(secret, url):
    with pytest.raises(ConfigError):
        ClubOAuthProvider(secret, url)
