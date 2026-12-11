"""OAuth identity and token persistence for the Gradebot MCP server."""

import asyncio
import base64
import json
import re
import secrets
import time
from dataclasses import dataclass
from hashlib import sha256
from ipaddress import ip_address, ip_network
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl

from .db import Database

SCOPE = "grades:read"
REQUEST_LIFETIME = 300
CODE_LIFETIME = 60
ACCESS_LIFETIME = 3600
CONNECTION_LIFETIME = 30 * 86400
SECRET_PATTERN = r"[A-Za-z0-9_-]{43}"
MCP_LAN_NETWORKS = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
CHATGPT_CLIENT_ID = "https://chatgpt.com/oauth/client.json"
CHATGPT_CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"


def digest(value: str) -> str:
    """Hash an opaque credential before storing or looking it up."""
    return sha256(value.encode()).hexdigest()


def approval_key(browser_secret: str) -> str:
    """Derive a Telegram challenge without giving Telegram the browser credential."""
    value = sha256(("gradebot-telegram:" + browser_secret).encode()).digest()
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def approval_label(challenge: str) -> str:
    """Show the same short confirmation number in the browser and Telegram."""
    return f"{int(digest(challenge)[:12], 16) % 1_000_000:06d}"


@dataclass(frozen=True)
class McpConfig:
    """Explicit registrants, public HTTPS origin and internal HTTP bind address."""

    origin: str
    port: int
    clients: dict[str, OAuthClientInformationFull]
    bind_host: str = "127.0.0.1"

    @property
    def resource(self) -> str:
        """Return the canonical audience."""
        return self.origin + "/mcp"

    @property
    def issuer(self) -> str:
        """Use the same issuer spelling as OAuth metadata and discovery."""
        return str(AnyHttpUrl(self.origin))

    def client_key(self, client: OAuthClientInformationFull) -> str:
        """Invalidate credentials when the client registration or audience changes."""
        if client.client_id == CHATGPT_CLIENT_ID:
            return self.chatgpt_client_key()
        return digest(self.resource + "\n" + client.model_dump_json())

    def chatgpt_client_key(self) -> str:
        """Bind ChatGPT credentials to the pinned CIMD registration and this audience."""
        return digest("\n".join((self.resource, CHATGPT_CLIENT_ID, CHATGPT_CALLBACK, "none")))

    @classmethod
    def parse(cls, origin: str, port: str, registrations: str, *, bind_host: str = "127.0.0.1") -> "McpConfig":
        """Validate startup configuration without putting credentials in errors."""
        try:
            address = ip_address(bind_host.strip())
            if not address.is_loopback and not any(address in network for network in MCP_LAN_NETWORKS):
                raise ValueError
        except ValueError:
            raise ValueError("MCP_BIND_HOST должен быть конкретным loopback или частным IP-адресом") from None
        try:
            url = AnyHttpUrl(origin)
            if (url.scheme != "https" or not url.host or url.username is not None or url.password is not None
                    or url.path not in (None, "", "/") or url.query is not None or url.fragment is not None):
                raise ValueError
            port_number = int(port)
            if not 1 <= port_number <= 65535:
                raise ValueError
            items = json.loads(registrations) if registrations.strip() else []
            if not isinstance(items, list):
                raise ValueError
            clients: dict[str, OAuthClientInformationFull] = {}
            for item in items:
                client = _registered_client(item)
                assert client.client_id is not None
                if client.client_id in clients:
                    raise ValueError
                clients[client.client_id] = client
            return cls(str(url).rstrip("/"), port_number, clients, bind_host=str(address))
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError("Проверьте настройки MCP_PUBLIC_ORIGIN, MCP_PORT и MCP_CLIENTS") from None


def _registered_client(item: dict[str, object]) -> OAuthClientInformationFull:
    """Accept an explicitly named client and exact, safe redirect URLs."""
    client_id, client_name, redirects = item["client_id"], item["client_name"], item["redirect_uris"]
    if not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", client_id):
        raise ValueError
    if (not isinstance(client_name, str) or not 1 <= len(client_name) <= 80
            or not client_name.strip() or not client_name.isprintable()):
        raise ValueError
    if not isinstance(redirects, list) or not 1 <= len(redirects) <= 10:
        raise ValueError
    for redirect in redirects:
        _validate_redirect(redirect)
    method = item.get("token_endpoint_auth_method", "none")
    secret = item.get("client_secret")
    if method not in ("none", "client_secret_post", "client_secret_basic"):
        raise ValueError
    valid_secret = secret is None if method == "none" else isinstance(secret, str) and len(secret) >= 32
    if not valid_secret:
        raise ValueError
    return OAuthClientInformationFull(
        client_id=client_id, client_name=client_name, redirect_uris=redirects, client_secret=secret,
        token_endpoint_auth_method=method, scope=SCOPE, response_types=["code"],
        grant_types=["authorization_code", "refresh_token"],
    )


def _validate_redirect(value: str) -> None:
    """Allow HTTPS callbacks and RFC 8252 loopback IPs with explicitly configured ports."""
    uri = AnyUrl(value)
    loopback = uri.scheme == "http" and uri.host in ("127.0.0.1", "[::1]") and uri.port is not None
    reserved = parse_qs(urlsplit(value).query, keep_blank_values=True).keys() & {"code", "state", "error", "iss"}
    if ((uri.scheme != "https" and not loopback) or not uri.host or uri.fragment is not None
            or uri.username is not None or uri.password is not None or reserved or str(uri) != value):
        raise ValueError


class McpOAuth:
    """Use the SDK's OAuth handlers with Gradebot's persistent consent and tokens."""

    def __init__(self, db: Database, config: McpConfig, bot_username: str, *,
                 session: aiohttp.ClientSession | None = None) -> None:
        """Connect the OAuth provider to the bot's database."""
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", bot_username):
            raise ValueError("Для MCP требуется username Telegram-бота")
        self.db, self.config, self.bot_username = db, config, bot_username
        self._session = session
        self._chatgpt_client: OAuthClientInformationFull | None = None
        self._chatgpt_cache_until = 0.0
        self._chatgpt_lock = asyncio.Lock()

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """Resolve a static client or read the trusted ChatGPT CIMD document."""
        if client_id != CHATGPT_CLIENT_ID:
            return self.config.clients.get(client_id)
        if time.monotonic() >= self._chatgpt_cache_until:
            async with self._chatgpt_lock:
                if time.monotonic() >= self._chatgpt_cache_until:
                    self._chatgpt_client = await self._load_chatgpt_client()
                    self._chatgpt_cache_until = time.monotonic() + (3600 if self._chatgpt_client else 30)
        return self._chatgpt_client

    async def _load_chatgpt_client(self) -> OAuthClientInformationFull | None:
        """Fetch only the pinned HTTPS document and validate its PKCE client metadata."""
        if self._session is None:
            return None
        try:
            async with self._session.get(
                CHATGPT_CLIENT_ID, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=5),
            ) as response:
                if response.status != 200:
                    return None
                body = bytearray()
                async for chunk in response.content.iter_chunked(4096):
                    if len(body) + len(chunk) > 16_384:
                        return None
                    body.extend(chunk)
            document = json.loads(body)
            if not isinstance(document, dict) or document.get("client_id") != CHATGPT_CLIENT_ID:
                return None
            methods = document.get("token_endpoint_auth_methods_supported", [document.get("token_endpoint_auth_method")])
            redirects = document.get("redirect_uris")
            grants = document.get("grant_types")
            if (not isinstance(methods, list) or "none" not in methods
                    or not isinstance(redirects, list) or CHATGPT_CALLBACK not in redirects):
                return None
            if (document.get("response_types") != ["code"] or not isinstance(grants, list)
                    or not {"authorization_code", "refresh_token"}.issubset(grants)):
                return None
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError):
            return None
        return OAuthClientInformationFull(
            client_id=CHATGPT_CLIENT_ID, client_name="ChatGPT", redirect_uris=[CHATGPT_CALLBACK],
            token_endpoint_auth_method="none", scope=SCOPE, response_types=["code"],
            grant_types=["authorization_code", "refresh_token"],
        )

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Create a pending browser-to-Telegram consent request."""
        bootstrap = secrets.token_urlsafe(32)
        assert client.client_id is not None
        if not self.db.create_mcp_request(
            secrets.token_urlsafe(12), digest(bootstrap), client.client_id, self.config.client_key(client),
            str(params.redirect_uri), params.redirect_uri_provided_explicitly, params.state, params.code_challenge,
            int(time.time()) + REQUEST_LIFETIME,
        ):
            raise AuthorizeError("temporarily_unavailable", "Too many pending requests")
        return self.config.origin + "/mcp/connect?" + urlencode({"request": bootstrap})

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str,
    ) -> AuthorizationCode | None:
        """Load the stored challenge so the SDK can verify PKCE and redirect binding."""
        row = self.db.mcp_code(digest(authorization_code), self.config.client_key(client))
        if row is None:
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=[SCOPE], expires_at=row["expires_at"], client_id=row["client_id"],
            code_challenge=row["challenge"], redirect_uri=row["redirect_uri"],
            redirect_uri_provided_explicitly=bool(row["redirect_explicit"]), resource=self.config.resource,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        """Consume a verified authorization code and create its tokens."""
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        if not self.db.exchange_mcp_code(
            digest(authorization_code.code), self.config.client_key(client), digest(access), digest(refresh),
            now + ACCESS_LIFETIME, now + CONNECTION_LIFETIME,
        ):
            raise TokenError("invalid_grant", "The request has expired or the connection limit was reached")
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=ACCESS_LIFETIME, scope=SCOPE)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        """Load a token bound to this client, including a spent token for replay detection."""
        row = self.db.mcp_refresh(digest(refresh_token), self.config.client_key(client))
        if row is None:
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=[SCOPE], expires_at=row["expires_at"])

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str],
    ) -> OAuthToken:
        """Rotate both tokens and keep the original connection expiry."""
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        expires = min(refresh_token.expires_at or now, now + ACCESS_LIFETIME)
        if not self.db.rotate_mcp_tokens(
            digest(refresh_token.token), self.config.client_key(client), digest(access), digest(refresh), expires,
        ):
            raise TokenError("invalid_grant", "The connection has expired or was revoked")
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=expires - now, scope=SCOPE)

    async def load_access_token(self, token: str) -> AccessToken | None:
        """Resolve the authenticated Telegram account and recheck live access."""
        if not re.fullmatch(SECRET_PATTERN, token):
            return None
        row = self.db.mcp_access(digest(token))
        if row is None or self.db.mcp_profile(row["telegram_id"]) is None:
            return None
        if self.client_name(row["client_id"], row["client_key"]) is None:
            return None
        return AccessToken(
            token=token, client_id=row["client_id"], scopes=[SCOPE], expires_at=row["access_expires"],
            resource=self.config.resource, subject=str(row["telegram_id"]), claims={"iss": self.config.issuer},
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Revoke the entire connection for either token."""
        self.db.revoke_mcp_token(digest(token.token), token.client_id)

    def client_name(self, client_id: str, client_key: str) -> str | None:
        """Show the trusted, configured name only for the original registration."""
        if client_id == CHATGPT_CLIENT_ID:
            return "ChatGPT" if client_key == self.config.chatgpt_client_key() else None
        client = self.config.clients.get(client_id)
        return client.client_name if client and self.config.client_key(client) == client_key else None
