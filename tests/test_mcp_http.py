"""Exercise OAuth, Telegram consent and MCP tools with synthetic records."""

import asyncio
import base64
import json
import re
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from httpx2 import ASGITransport, AsyncClient, Response
from mcp import Client
from mcp.client.client import ConnectMode
from mcp.client.streamable_http import streamable_http_client

from gradebot.bot import create_router
from gradebot.db import Database
from gradebot.mcp_auth import CHATGPT_CALLBACK, CHATGPT_CLIENT_ID, McpConfig, McpOAuth, digest
from gradebot.mcp_http import create_mcp_app, serve_mcp
from gradebot.sheets import Sheet

ORIGIN = "https://grades.test"
REDIRECT = "https://client.test/callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@pytest.fixture
def oauth(tmp_path: Path) -> Iterator[McpOAuth]:
    """Set up a verified and an unverified Telegram profile without real data."""
    db = Database(str(tmp_path / "mcp.sqlite3"))
    db.execute("INSERT INTO settings VALUES('admin','999')")
    db.register(100, "Тестовый Студент")
    db.register(200, "Другой Студент")
    config = McpConfig.parse(ORIGIN, "8090", """[
        {"client_id":"client","client_name":"Grade Client","redirect_uris":["https://client.test/callback"]},
        {"client_id":"other","client_name":"Other","redirect_uris":["https://other.test/callback"]}
    ]""")
    yield McpOAuth(db, config, "gradebot_test")
    db.close()


async def _begin(client: AsyncClient, **changes: str) -> tuple[str, str]:
    """Start OAuth and extract the current browser URL and one-time Telegram challenge."""
    args = {
        "client_id": "client", "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
        "code_challenge_method": "S256", "state": "opaque-state", "response_type": "code", "resource": ORIGIN + "/mcp",
    }
    arguments = args | changes
    response = await client.get("/authorize", params=arguments)
    assert response.status_code == 302
    bootstrap_url = response.headers["location"]
    handoff = await client.get(bootstrap_url)
    assert handoff.status_code == 303
    assert (await client.get(bootstrap_url)).status_code == 410
    assert "HttpOnly" in handoff.headers["set-cookie"] and "Secure" in handoff.headers["set-cookie"]
    browser_url = handoff.headers["location"]
    page = await client.get(browser_url)
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    redirect = urlsplit(arguments["redirect_uri"])
    assert f"{redirect.scheme}://{redirect.netloc}" in page.headers["content-security-policy"]
    match = re.search(r"\?start=mcp_([A-Za-z0-9_-]{43})", page.text)
    assert match is not None
    return browser_url, match[1]


async def _send(dispatcher: Dispatcher, bot: Bot, user_id: int, text: str, *, callback: bool = False) -> None:
    """Feed a synthetic Telegram private update through the existing router and middleware."""
    sender = User(id=user_id, first_name="Test", is_bot=False)
    message = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=user_id, type="private"),
                      from_user=sender, text=None if callback else text)
    if callback:
        event = CallbackQuery(id="q", from_user=sender, chat_instance="test", message=message, data=text)
        update = Update(update_id=1, callback_query=event)
    else:
        update = Update(update_id=1, message=message)
    await asyncio.wait_for(dispatcher.feed_update(bot, update), timeout=3)


def _dispatch(oauth: McpOAuth) -> tuple[Dispatcher, Bot]:
    """Build a Telegram router whose outgoing Bot API methods are captured."""
    dispatcher = Dispatcher()
    dispatcher.include_router(create_router(oauth.db, None, mcp_oauth=oauth))
    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    bot.session = AsyncMock()
    return dispatcher, bot


async def _finish(client: AsyncClient, browser_url: str, *,
                  error: str | None = None, redirect: str = REDIRECT) -> str:
    """Read the callback and check it remains bound to the initiating OAuth state and issuer."""
    response = await client.post(browser_url, headers={"Origin": ORIGIN})
    assert response.status_code == 303
    callback = urlsplit(response.headers["location"])
    expected = urlsplit(redirect)
    assert (callback.scheme, callback.netloc, callback.path) == (expected.scheme, expected.netloc, expected.path)
    args = parse_qs(callback.query)
    assert args["state"] == ["opaque-state"]
    assert args["iss"] == [ORIGIN + "/"]
    if error is not None:
        assert args["error"] == [error] and "code" not in args
        return ""
    return args["code"][0]


async def _code_exchange(client: AsyncClient, code: str, **changes: str) -> Response:
    """Use the registered client and PKCE verifier for token exchange."""
    return await client.post("/token", data={
        "grant_type": "authorization_code", "client_id": "client", "code": code, "redirect_uri": REDIRECT,
        "code_verifier": VERIFIER, "resource": ORIGIN + "/mcp",
    } | changes)


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_oauth_telegram_and_mcp_read_tools(oauth: McpOAuth, mode: ConnectMode) -> None:
    """Connect through the bot, call each tool through the SDK and revoke via /connections."""
    db = oauth.db
    url = "https://docs.google.com/spreadsheets/d/test/edit"
    sheet = db.add_sheet("Тест", url, 1, (1,), 100, "approved", parsed=Sheet([
        ["Студент", "Работа"], ["Тестовый Студент", "0"], ["Другой Студент", "hidden-value"],
    ]))
    other = db.add_sheet("Лист", url + "#gid=2", 1, (1,), 100, "approved")
    dispatcher, bot = _dispatch(oauth)
    app = create_mcp_app(oauth, 60)
    async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app), base_url=ORIGIN) as client:
        unauthorized = await client.post("/mcp", json={})
        assert unauthorized.status_code == 401
        assert (await client.post("/mcp", headers={"Host": "other.test"}, json={})).status_code == 400
        not_registered = await client.get("/authorize", params={"client_id": "client", "redirect_uri": "https://other.test"})
        assert not_registered.status_code == 400 and "location" not in not_registered.headers
        protected = await client.get("/.well-known/oauth-protected-resource/mcp")
        issuer = await client.get("/.well-known/oauth-authorization-server")
        assert protected.json()["authorization_servers"] == [issuer.json()["issuer"]]
        assert issuer.json()["code_challenge_methods_supported"] == ["S256"]
        assert issuer.json()["token_endpoint_auth_methods_supported"] == ["none"]
        browser_url, challenge = await _begin(client)
        await _send(dispatcher, bot, 300, f"/start mcp_{challenge}")
        assert "активный профиль" in bot.session.await_args.args[1].text
        await _send(dispatcher, bot, 100, f"/start mcp_{challenge}")
        prompt = bot.session.await_args.args[1]
        assert prompt.parse_mode == "HTML"
        approve = prompt.reply_markup.inline_keyboard[0][0].callback_data
        await _send(dispatcher, bot, 100, approve, callback=True)
        await _send(dispatcher, bot, 100, approve, callback=True)
        assert (await client.get(browser_url + "/status")).json() == {"ready": True}
        assert (await client.post(browser_url, headers={"Origin": "https://other.test"})).status_code == 403
        async with AsyncClient(transport=ASGITransport(app), base_url=ORIGIN) as other_browser:
            assert (await other_browser.post(browser_url, headers={"Origin": ORIGIN})).status_code == 410
        code = await _finish(client, browser_url)
        assert (await _code_exchange(client, code, code_verifier="x" * 43)).status_code == 400
        assert (await _code_exchange(client, code, resource="https://other.test/mcp")).status_code == 400
        tokens = await _code_exchange(client, code)
        assert tokens.status_code == 200
        assert (await _code_exchange(client, code)).status_code == 400
        bearer = {"Authorization": f"Bearer {tokens.json()['access_token']}"}
        async with AsyncClient(transport=ASGITransport(app), headers=bearer) as transport:
            stream = streamable_http_client(ORIGIN + "/mcp", http_client=transport)
            async with Client(stream, mode=mode) as session:
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                assert set(tools) == {"list_grade_sheets", "get_sheet_status", "get_my_grades"}
                assert all(tool.annotations and tool.annotations.read_only_hint for tool in tools.values())
                listed = await session.call_tool("list_grade_sheets")
                assert listed.structured_content is not None
                entries = listed.structured_content["workbooks"][0]["sheets"]
                assert [item["sheet_id"] for item in entries] == [sheet, other]
                status = await session.call_tool("get_sheet_status", {"sheet_id": sheet})
                assert status.structured_content is not None
                assert status.structured_content["sheet"]["record_count"] == 2
                for ids in (None, sheet, [sheet, other]):
                    args = {} if ids is None else {"sheet_ids": ids}
                    result = await session.call_tool("get_my_grades", args)
                    assert not result.is_error
                    assert result.structured_content is not None
                    assert result.structured_content["sheets"][0]["grades"] == [{"label": "Работа", "value": "0"}]
                    assert "hidden-value" not in str(result.structured_content)
                assert (await session.call_tool("get_my_grades", {"sheet_ids": [True]})).is_error
        await _send(dispatcher, bot, 100, "/connections")
        button = bot.session.await_args.args[1].reply_markup.inline_keyboard[0][0]
        await _send(dispatcher, bot, 200, button.callback_data, callback=True)
        assert await oauth.load_access_token(tokens.json()["access_token"]) is not None
        await _send(dispatcher, bot, 100, button.callback_data, callback=True)
        assert (await client.post("/mcp", headers=bearer, json={})).status_code == 401


async def test_oauth_refresh_replay_and_denial(oauth: McpOAuth) -> None:
    """Rotate refresh credentials and revoke the family when a spent refresh token returns."""
    app = create_mcp_app(oauth, 60)
    async with AsyncClient(transport=ASGITransport(app), base_url=ORIGIN) as client:
        browser_url, approval = await _begin(client)
        assert not oauth.db.decide_mcp_request(digest(approval), 300, allow=True)
        assert oauth.db.decide_mcp_request(digest(approval), 100, allow=False)
        await _finish(client, browser_url, error="access_denied")
        browser_url, approval = await _begin(client)
        assert oauth.db.decide_mcp_request(digest(approval), 100, allow=True)
        code = await _finish(client, browser_url)
        assert (await _code_exchange(
            client, code, client_id="other", redirect_uri="https://other.test/callback",
        )).status_code == 400
        old = (await _code_exchange(client, code)).json()
        form = {"grant_type": "refresh_token", "client_id": "client", "refresh_token": old["refresh_token"]}
        refreshed = await client.post("/token", data=form)
        assert refreshed.status_code == 200
        assert await oauth.load_access_token(old["access_token"]) is None
        current = refreshed.json()["access_token"]
        assert await oauth.load_access_token(current) is not None
        assert (await client.post("/token", data=form)).status_code == 400
        assert await oauth.load_access_token(current) is None


async def test_mcp_tokens_persist_but_profile_changes_revoke_them(oauth: McpOAuth, tmp_path: Path) -> None:
    """Preserve an approved connection on restart and revoke it permanently on profile change."""
    app = create_mcp_app(oauth, 60)
    async with AsyncClient(transport=ASGITransport(app), base_url=ORIGIN) as client:
        browser_url, approval = await _begin(client)
        assert oauth.db.decide_mcp_request(digest(approval), 100, allow=True)
        code = await _finish(client, browser_url)
        tokens = (await _code_exchange(client, code)).json()
    reopened = Database(str(tmp_path / "mcp.sqlite3"))
    try:
        restarted = McpOAuth(reopened, oauth.config, oauth.bot_username)
        assert await restarted.load_access_token(tokens["access_token"]) is not None
        assert reopened.change_name(100, "Новое Имя")
        assert reopened.mcp_profile(100) is not None
        assert await restarted.load_access_token(tokens["access_token"]) is None
        assert await restarted.load_refresh_token(oauth.config.clients["client"], tokens["refresh_token"]) is None
    finally:
        reopened.close()


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2"])
async def test_embedded_mcp_uses_configured_address(oauth: McpOAuth, host: str) -> None:
    """Verify the actual HTTP listener uses the configured address and shuts down."""
    with socket.socket() as reservation:
        try:
            reservation.bind((host, 0))
        except OSError:
            if host == "127.0.0.1":
                raise
            pytest.skip("The host has no secondary loopback address")
        port = reservation.getsockname()[1]
    service = McpOAuth(oauth.db, replace(oauth.config, port=port, bind_host=host), oauth.bot_username)
    async with serve_mcp(service, 60) as task, AsyncClient(timeout=3, trust_env=False) as client:
        response = await client.get(
            f"http://{host}:{port}/.well-known/oauth-authorization-server", headers={"Host": "grades.test"},
        )
        assert response.status_code == 200
        assert not task.done()
    assert task.done()


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "8.8.8.8", "host.example"])
def test_mcp_rejects_unsafe_bind_addresses(host: str) -> None:
    """Keep the HTTP backend off public interfaces and wildcard addresses."""
    with pytest.raises(ValueError, match="MCP_BIND_HOST"):
        McpConfig.parse(ORIGIN, "8090", "[]", bind_host=host)


def _chatgpt_metadata_session(**changes: object) -> tuple[SimpleNamespace, list[str]]:
    """Respond to the single allowed metadata URL with ChatGPT's published auth methods."""
    payload = {
        "client_id": CHATGPT_CLIENT_ID,
        "redirect_uris": [CHATGPT_CALLBACK],
        "token_endpoint_auth_method": "private_key_jwt",
        "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        "response_types": ["code"],
        "grant_types": ["authorization_code", "refresh_token"],
    } | changes
    urls: list[str] = []

    async def chunks(_: int) -> AsyncIterator[bytes]:
        """Stream the synthetic JSON document like aiohttp would."""
        yield json.dumps(payload).encode()

    @asynccontextmanager
    async def get(url: str, *, allow_redirects: bool, timeout: object) -> AsyncIterator[SimpleNamespace]:
        """Record fetches without ever using production account or network data."""
        urls.append(url)
        assert url == CHATGPT_CLIENT_ID and not allow_redirects
        yield SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=chunks))

    return SimpleNamespace(get=get), urls


async def test_chatgpt_cimd_login_without_static_client(oauth: McpOAuth) -> None:
    """Register ChatGPT from its stable document, authorize in Telegram and exchange without a secret."""
    metadata_session, fetches = _chatgpt_metadata_session()
    config = McpConfig.parse(ORIGIN, "8090", "")
    assert config.clients == {}
    db = oauth.db
    db.register(500, "Новый Студент")
    automatic = McpOAuth(db, config, oauth.bot_username, session=metadata_session)
    dispatcher, bot = _dispatch(automatic)
    app = create_mcp_app(automatic, 60)
    async with AsyncClient(transport=ASGITransport(app), base_url=ORIGIN) as client:
        metadata = (await client.get("/.well-known/oauth-authorization-server")).json()
        assert metadata["client_id_metadata_document_supported"] is True
        assert metadata["token_endpoint_auth_methods_supported"] == ["none"]
        browser_url, challenge = await _begin(client, client_id=CHATGPT_CLIENT_ID, redirect_uri=CHATGPT_CALLBACK)
        consent_page = await client.get(browser_url)
        assert "form-action 'self' https://chatgpt.com" in consent_page.headers["content-security-policy"]
        await _send(dispatcher, bot, 500, f"/start mcp_{challenge}")
        prompt = bot.session.await_args.args[1]
        assert "<b>ChatGPT</b>" in prompt.text
        approve = prompt.reply_markup.inline_keyboard[0][0].callback_data
        await _send(dispatcher, bot, 500, approve, callback=True)
        code = await _finish(client, browser_url, redirect=CHATGPT_CALLBACK)
        exchange = await _code_exchange(client, code, client_id=CHATGPT_CLIENT_ID, redirect_uri=CHATGPT_CALLBACK)
        assert exchange.status_code == 200
        tokens = exchange.json()
        # A live access token and the Telegram connection label survive a cold metadata cache.
        cold = McpOAuth(db, config, oauth.bot_username)
        assert await cold.load_access_token(tokens["access_token"]) is not None
        assert fetches == [CHATGPT_CLIENT_ID]
        assert db.block(500)
        assert await cold.load_access_token(tokens["access_token"]) is None


async def test_chatgpt_cimd_rejects_untrusted_metadata_and_caches_failure(oauth: McpOAuth) -> None:
    """Do not follow client-supplied URLs or allow an unexpected callback from a fetched document."""
    metadata_session, fetches = _chatgpt_metadata_session(redirect_uris=["https://other.test/callback"])
    automatic = McpOAuth(oauth.db, oauth.config, oauth.bot_username, session=metadata_session)
    assert await automatic.get_client("https://other.test/client.json") is None
    assert fetches == []
    assert await automatic.get_client(CHATGPT_CLIENT_ID) is None
    assert await automatic.get_client(CHATGPT_CLIENT_ID) is None
    assert fetches == [CHATGPT_CLIENT_ID]
