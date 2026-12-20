"""Shared SOCKS5 configuration for Telegram and Google Sheets transports."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TypedDict
from urllib.parse import quote, unquote, urlsplit

import aiohttp
from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp_socks import ProxyConnector, ProxyType


class ProxyOptions(TypedDict):
    """Validated SOCKS5 connector arguments."""

    proxy_type: ProxyType
    host: str
    port: int
    username: str | None
    password: str | None
    rdns: bool


class ProxyConfigurationError(ValueError):
    pass


def proxy_options(url: str | None) -> ProxyOptions | None:
    """Validate SOCKS proxy settings for HTTP clients."""
    if not url or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
        if (
            parts.scheme not in ("socks5", "socks5h")
            or not parts.hostname
            or port is None
            or not 1 <= port <= 65535
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
        ):
            raise ValueError
        username = unquote(parts.username) if parts.username is not None else None
        password = unquote(parts.password) if parts.password is not None else None
        if username and ":" in username:
            raise ValueError
        return {
            "proxy_type": ProxyType.SOCKS5,
            "host": parts.hostname,
            "port": port,
            "username": username,
            "password": password,
            "rdns": True,
        }
    except ValueError:
        raise ProxyConfigurationError("PROXY_URL: укажите socks5://[login:password@]host:port") from None


@asynccontextmanager
async def network_sessions(proxy_url: str | None = None) -> AsyncIterator[tuple[AiohttpSession, aiohttp.ClientSession]]:
    """Open Telegram and Google HTTP sessions with shared proxy settings."""
    options = proxy_options(proxy_url)
    telegram_proxy, connector = None, None
    if options:
        host = options["host"]
        if ":" in host:
            host = f"[{host}]"
        auth = ""
        if options["username"] is not None:
            # Aiogram decodes each URL component once before SOCKS authentication.
            auth = f"{quote(options['username'], safe='')}:{quote(options['password'] or '', safe='')}@"
        telegram_proxy = f"socks5://{auth}{host}:{options['port']}"
    async with AiohttpSession(proxy=telegram_proxy) as telegram:
        if options:
            connector = ProxyConnector(**options)
        async with aiohttp.ClientSession(connector=connector) as sheets:
            yield telegram, sheets
