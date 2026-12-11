"""Streamable HTTP tools, OAuth endpoints, and the browser consent flow."""

import asyncio
import base64
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from importlib.resources import files
from typing import Annotated, Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import uvicorn
from mcp.server import MCPServer
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import construct_redirect_uri
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, Field
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from typing_extensions import TypedDict

from .logging_setup import audit
from .mcp_auth import (
    CHATGPT_CALLBACK,
    CODE_LIFETIME,
    REQUEST_LIFETIME,
    SCOPE,
    SECRET_PATTERN,
    McpOAuth,
    approval_key,
    approval_label,
    digest,
)
from .mcp_data import GradeData, GradeResult, SheetStatus, WorkbookInfo
from .messages import messages

SheetId = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
SheetIds = Annotated[list[SheetId], Field(min_length=1, max_length=100)]
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
TOOL_AUTH = {"securitySchemes": [{"type": "oauth2", "scopes": [SCOPE]}]}


class SheetsOutput(TypedDict):
    """Configured sheets grouped by table."""

    workbooks: list[WorkbookInfo]


class StatusOutput(TypedDict):
    """Requested sheet, or null if there is no approved sheet with that ID."""

    sheet: SheetStatus | None


class GradesOutput(TypedDict):
    """Requested sheets and the caller's corresponding grades."""

    sheets: list[GradeResult]


async def _audit_discovery(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
    """Record handshake and tool discovery outcomes without logging request data."""
    if ctx.method not in {"initialize", "server/discover", "tools/list"}:
        return await call_next(ctx)
    try:
        result = await call_next(ctx)
    except Exception:
        audit("mcp_discovery", mcp_method=ctx.method, mcp_result="failed")
        raise
    tool_descriptors = result.get("tools") if isinstance(result, dict) else None
    details = {"count": len(tool_descriptors)} if isinstance(tool_descriptors, list) else {}
    audit("mcp_discovery", mcp_method=ctx.method, mcp_result="ok", **details)
    return result


def create_mcp_app(oauth: McpOAuth, interval: int) -> Starlette:
    """Build the OAuth-protected MCP endpoint and browser consent routes."""
    origin, resource = oauth.config.origin, oauth.config.resource
    resource_urls = {resource, resource + "/"}
    issuer_url = AnyHttpUrl(oauth.config.issuer)
    registration = ClientRegistrationOptions(enabled=False, valid_scopes=[SCOPE], default_scopes=[SCOPE])
    revocation = RevocationOptions(enabled=True)
    server = MCPServer(
        "Gradebot",
        auth=AuthSettings(
            issuer_url=issuer_url, resource_server_url=AnyHttpUrl(resource), validate_token_resource=True,
            required_scopes=[SCOPE], client_registration_options=registration, revocation_options=revocation,
        ),
        auth_server_provider=oauth,
        middleware=[_audit_discovery],
    )
    data = GradeData(oauth.db, interval)

    def caller() -> int:
        """Recheck live consent before disclosing anything, including sheet metadata."""
        token = get_access_token()
        if token is None or token.subject is None:
            raise ToolError("The connection is no longer authorized")
        telegram_id = int(token.subject)
        row = oauth.db.mcp_access(digest(token.token))
        if row is None or oauth.db.mcp_profile(telegram_id) is None:
            raise ToolError("The connection is no longer authorized")
        return telegram_id

    @server.tool(annotations=READ_ONLY, meta=TOOL_AUTH, structured_output=True)
    async def list_grade_sheets() -> SheetsOutput:
        """List approved sheets grouped by Google Sheets file. Use sheet_id for grade and status calls."""
        caller()
        return {"workbooks": data.list_sheets()}

    @server.tool(annotations=READ_ONLY, meta=TOOL_AUTH, structured_output=True)
    async def get_sheet_status(sheet_id: SheetId) -> StatusOutput:
        """Get one sheet's layout, cached record count and last successful fetch in UTC."""
        caller()
        return {"sheet": data.sheet_status(sheet_id)}

    @server.tool(annotations=READ_ONLY, meta=TOOL_AUTH, structured_output=True)
    async def get_my_grades(sheet_ids: SheetId | SheetIds | None = None) -> GradesOutput:
        """Read your grades from cached sheets. Omit sheet_ids for all, or pass one ID or an array of IDs."""
        telegram_id = caller()
        ids = [sheet_ids] if isinstance(sheet_ids, int) else sheet_ids
        return {"sheets": data.my_grades(telegram_id, ids)}

    host = urlsplit(origin).netloc
    callback_origins = {
        f"{uri.scheme}://{urlsplit(str(uri)).netloc}"
        for client in oauth.config.clients.values() for uri in client.redirect_uris
    }
    chatgpt_origin = f"https://{urlsplit(CHATGPT_CALLBACK).netloc}"
    callback_origins.add(chatgpt_origin)
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, max_request_body_size=65536,
        transport_security=TransportSecuritySettings(allowed_hosts=[host], allowed_origins=[origin, chatgpt_origin]),
    )
    authorization = AuthorizationHandler(oauth)
    authenticator = ClientAuthenticator(oauth)
    token_handler = TokenHandler(oauth, authenticator)
    revocation_handler = RevocationHandler(oauth, authenticator)
    metadata = build_metadata(issuer_url, None, registration, revocation)
    metadata.authorization_response_iss_parameter_supported = True
    metadata.client_id_metadata_document_supported = True
    methods = sorted({"none"} | {client.token_endpoint_auth_method for client in oauth.config.clients.values()})
    metadata.token_endpoint_auth_methods_supported = methods
    metadata.revocation_endpoint_auth_methods_supported = methods

    async def authorization_metadata(_: Request) -> Response:
        """Advertise the configured issuer, fixed scope and supported client authentication."""
        return JSONResponse(metadata.model_dump(mode="json", exclude_none=True))

    async def authorize(request: Request) -> Response:
        """Reject ambiguous requests and require an exact redirect and S256 challenge."""
        params = request.query_params
        if len(request.scope["query_string"]) > 8192 or not _unique(params.multi_items()):
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        challenge = params.get("code_challenge", "")
        if params.get("code_challenge_method") != "S256" or not re.fullmatch(SECRET_PATTERN, challenge):
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        if params.get("resource", resource) not in resource_urls:
            return JSONResponse({"error": "invalid_target"}, status_code=400)
        client_id = params.get("client_id", "")
        client = await oauth.get_client(client_id)
        if client is None or params.get("redirect_uri") not in [str(uri) for uri in client.redirect_uris]:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        response = await authorization.handle(request)
        location = response.headers.get("location")
        if location and not location.startswith(origin + "/mcp/connect?"):
            response.headers["location"] = construct_redirect_uri(location, iss=oauth.config.issuer)
        return response

    async def token(request: Request) -> Response:
        """Validate OAuth form bounds and the target resource before SDK token exchange."""
        form = await _oauth_form(request)
        if form is None:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        if form.get("resource", resource) not in resource_urls:
            return JSONResponse({"error": "invalid_target"}, status_code=400)
        if (form.get("grant_type") == "authorization_code"
                and not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", form.get("code_verifier", ""))):
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        if form.get("grant_type") == "authorization_code":
            configured = await oauth.get_client(form.get("client_id", ""))
            if configured is not None and form.get("redirect_uri") not in [str(uri) for uri in configured.redirect_uris]:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return await token_handler.handle(_form_request(request, form))

    async def revoke(request: Request) -> Response:
        """Validate the same form limits before revoking a connection."""
        form = await _oauth_form(request)
        if form is None:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        form.setdefault("client_secret", "")
        return await revocation_handler.handle(_form_request(request, form))

    async def guard(request: Request, next_handler: Callable[[Request], Awaitable[Response]]) -> Response:
        """Require the public host and prevent storage, referrer and framing of sensitive responses."""
        if request.headers.getlist("host") != [host]:
            return Response(status_code=400)
        path = request.scope["path"]
        # Some clients append a slash before discovery. Use the same authenticated route
        # without redirecting JSON-RPC POSTs or publishing a second OAuth audience.
        if path in {"/mcp/", "/.well-known/oauth-protected-resource/mcp/"}:
            path = path.removesuffix("/")
            request.scope["path"] = path
            request.scope["raw_path"] = path.encode("ascii")
        response = await next_handler(request)
        if request.method == "POST" and path == "/token":
            audit("mcp_oauth_token", http_status=int(response.status_code))
        if path == "/mcp":
            has_bearer = request.headers.get("authorization", "").lower().startswith("bearer ")
            audit("mcp_http", http_status=int(response.status_code), has_bearer=has_bearer)
        response.headers.update({
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                # Some browsers check form-action again at the OAuth redirect.
                f"form-action 'self' {' '.join(sorted(callback_origins))}; "
                "base-uri 'none'; frame-ancestors 'none'"
            ),
        })
        return response

    replacements = {
        "/.well-known/oauth-authorization-server": Route(
            "/.well-known/oauth-authorization-server", authorization_metadata,
        ),
        "/authorize": Route("/authorize", authorize),
        "/token": Route("/token", token, methods=["POST"]),
        "/revoke": Route("/revoke", revoke, methods=["POST"]),
    }
    app.router.routes[:] = [
        replacements.get(getattr(route, "path", ""), route) for route in app.routes
    ] + BrowserConsent(oauth).routes()
    app.router.redirect_slashes = False
    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    return app


def _unique(params: list[tuple[str, str]]) -> bool:
    """Reject duplicate keys so validation and downstream OAuth parsing agree."""
    return len(params) == len({key for key, _ in params})


async def _form_fields(request: Request) -> dict[str, str] | None:
    """Read a bounded URL-encoded form with unique field names."""
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/x-www-form-urlencoded":
        return None
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 8192:
            return None
        raw.extend(chunk)
    try:
        pairs = parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                          max_num_fields=20, errors="strict")
        return dict(pairs) if _unique(pairs) else None
    except ValueError:
        return None


async def _oauth_form(request: Request) -> dict[str, str] | None:
    """Read OAuth fields and reject conflicting client credentials."""
    values = await _form_fields(request)
    if values is None:
        return None
    try:
        auth_header = request.headers.get("authorization", "")
        if auth_header:
            if not auth_header.startswith("Basic ") or "client_secret" in values:
                return None
            credentials = base64.b64decode(auth_header[6:], validate=True).decode("utf-8")
            client, separator, _ = credentials.partition(":")
            if not separator or values.setdefault("client_id", unquote(client)) != unquote(client):
                return None
        return values
    except ValueError:
        return None


def _form_request(request: Request, form: dict[str, str]) -> Request:
    """Give the SDK the exact form already validated by the OAuth endpoint."""
    async def receive() -> dict[str, object]:
        """Replay the validated URL-encoded body once."""
        return {"type": "http.request", "body": urlencode(form).encode(), "more_body": False}

    return Request(request.scope, receive)


class BrowserConsent:
    """Join the original OAuth browser to a Telegram confirmation."""

    def __init__(self, oauth: McpOAuth) -> None:
        """Use one fixed origin for redirects and for the consent POST."""
        self.oauth = oauth

    def routes(self) -> list[Route]:
        """Serve the browser handoff and same-browser completion."""
        return [
            Route("/mcp/connect", self.begin),
            Route("/mcp/connect.css", self.style),
            Route("/mcp/connect.js", self.script),
            Route("/mcp/connect/{request_id}/status", self.status),
            Route("/mcp/connect/{request_id}", self.finish, methods=["GET", "POST"]),
        ]

    async def begin(self, request: Request) -> Response:
        """Consume the handoff and redirect to a URL that carries no secret."""
        bootstrap = request.query_params.get("request", "")
        if not re.fullmatch(SECRET_PATTERN, bootstrap):
            return _page("web_expired", status=410)
        browser_secret = secrets.token_urlsafe(32)
        request_id = self.oauth.db.open_mcp_request(digest(bootstrap), digest(browser_secret),
                                                    digest(approval_key(browser_secret)))
        if request_id is None:
            return _page("web_expired", status=410)
        response = RedirectResponse(f"/mcp/connect/{request_id}", status_code=303)
        response.set_cookie(_cookie(request_id), browser_secret, max_age=REQUEST_LIFETIME,
                            httponly=True, secure=True, samesite="lax")
        return response

    async def status(self, request: Request) -> Response:
        """Poll only the current browser's approval, without disclosing any identity."""
        request_id, secret = _browser_credentials(request)
        row = self.oauth.db.mcp_browser_request(request_id, digest(secret)) if secret else None
        if row is None:
            return JSONResponse({"ready": False}, status_code=410)
        return JSONResponse({"ready": row["user_id"] is not None or bool(row["denied"])})

    async def finish(self, request: Request) -> Response:
        """Show the one-time Telegram link or issue a PKCE-bound authorization code."""
        request_id, browser_secret = _browser_credentials(request)
        if not browser_secret:
            return _page("web_expired", status=410)
        if request.method == "POST":
            origins = request.headers.getlist("origin")
            # Browsers can send Origin: null on a navigation under Referrer-Policy: no-referrer.
            if origins not in ([], ["null"], [self.oauth.config.origin]):
                return Response(status_code=403)
            form = await _form_fields(request)
            token = form.get("csrf", "") if form is not None else ""
            if not re.fullmatch(r"[a-f0-9]{64}", token) or not secrets.compare_digest(token, _csrf_token(browser_secret)):
                return Response(status_code=403)
        browser_hash = digest(browser_secret)
        row = self.oauth.db.mcp_browser_request(request_id, browser_hash)
        client_name = self.oauth.client_name(row["client_id"], row["client_key"]) if row else None
        if row is None or client_name is None:
            return _page("web_expired", status=410)
        if request.method == "POST":
            fields = {"state": row["state"], "iss": self.oauth.config.issuer}
            if row["denied"] and self.oauth.db.discard_mcp_denial(request_id, browser_hash):
                fields["error"] = "access_denied"
            elif row["user_id"] is not None:
                code = secrets.token_urlsafe(32)
                if not self.oauth.db.issue_mcp_code(
                    request_id, browser_hash, row["client_key"], digest(code), int(time.time()) + CODE_LIFETIME,
                ):
                    return _page("web_expired", status=410)
                fields["code"] = code
            else:
                return self._consent_page(request_id, browser_secret, client_name)
            response = RedirectResponse(construct_redirect_uri(row["redirect_uri"], **fields), status_code=303)
            response.delete_cookie(_cookie(request_id), secure=True, httponly=True, samesite="lax")
            return response
        if row["user_id"] is not None or row["denied"]:
            return _page("web_ready", footer=_completion(request_id, browser_secret))
        return self._consent_page(request_id, browser_secret, client_name)

    def _consent_page(self, request_id: str, browser_secret: str, client: str) -> HTMLResponse:
        """Render the link using only a validated bot name and derived challenge."""
        challenge = approval_key(browser_secret)
        link = f"https://t.me/{self.oauth.bot_username}?start=mcp_{challenge}"
        code = approval_label(challenge)
        code_label = messages.render("mcp.web_code", code=code)
        digits = "".join(f'<span class="digit" aria-hidden="true">{digit}</span>' for digit in code)
        open_label = messages.render("mcp.web_open")
        footer = (
            f'<div class="code" role="group" aria-label="{code_label}">{digits}</div>'
            f'<a class="primary" href="{link}" target="_blank" rel="noopener noreferrer">{open_label}</a>'
            f'{_completion(request_id, browser_secret)}'
        )
        return _page("web_instructions", footer=footer, client=client)

    async def style(self, _: Request) -> Response:
        """Serve the local stylesheet under the same-origin content policy."""
        return Response(files("gradebot").joinpath("connect.css").read_bytes(), media_type="text/css")

    async def script(self, _: Request) -> Response:
        """Complete automatically in the original browser once Telegram confirms."""
        return Response(files("gradebot").joinpath("connect.js").read_bytes(), media_type="text/javascript")


def _browser_credentials(request: Request) -> tuple[str, str]:
    """Read one well-formed host-only cookie for the current request."""
    request_id = request.path_params["request_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{16}", request_id):
        return "", ""
    secret = request.cookies.get(_cookie(request_id), "")
    return request_id, secret if re.fullmatch(SECRET_PATTERN, secret) else ""


def _cookie(request_id: str) -> str:
    """Allow multiple consent tabs without letting them share a credential."""
    return f"__Host-gradebot-{request_id}"


def _csrf_token(browser_secret: str) -> str:
    """Derive a form-only token distinct from the browser cookie and Telegram challenge."""
    return digest("gradebot-consent-csrf:" + browser_secret)


def _completion(request_id: str, browser_secret: str) -> str:
    """Render the same browser-bound POST for manual and automatic completion."""
    label = messages.render("mcp.web_continue")
    return (
        f'<form id="consent" method="post" action="/mcp/connect/{request_id}">'
        f'<input type="hidden" name="csrf" value="{_csrf_token(browser_secret)}">'
        f'<button type="submit" class="secondary">{label}</button></form>'
        '<script src="/mcp/connect.js" defer></script>'
    )


def _page(key: str, *, status: int = 200, footer: str = "", **values: str) -> HTMLResponse:
    """Render consent copy with escaped dynamic values and no external assets."""
    title = messages.render("mcp.web_expired_title" if status == 410 else "mcp.web_title")
    body = messages.render(f"mcp.{key}", **values)
    return HTMLResponse(
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<link rel="stylesheet" href="/mcp/connect.css">'
        f"<title>{title}</title></head><body><main><h1>{title}</h1><p>{body}</p>{footer}</main></body></html>",
        status_code=status,
    )


class _EmbeddedServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Leave process signals under the Telegram dispatcher's control."""
        yield


@asynccontextmanager
async def serve_mcp(oauth: McpOAuth, interval: int) -> AsyncIterator[asyncio.Task[None]]:
    """Serve MCP on the configured internal address until Telegram shutdown."""
    server = _EmbeddedServer(uvicorn.Config(
        create_mcp_app(oauth, interval), host=oauth.config.bind_host, port=oauth.config.port,
        access_log=False, log_config=None, proxy_headers=False, lifespan="on",
        timeout_graceful_shutdown=5, limit_concurrency=64,
    ))

    async def serve() -> None:
        """Convert Uvicorn's bind failure into a normal task error."""
        try:
            await server.serve()
        except SystemExit:
            raise RuntimeError("Could not start the MCP HTTP server") from None

    task = asyncio.create_task(serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("The MCP HTTP server stopped during startup")
                await asyncio.sleep(0.025)
        yield task
    finally:
        server.should_exit = True
        await task
