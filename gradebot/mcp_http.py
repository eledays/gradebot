"""Streamable HTTP tools, OAuth endpoints, and the browser consent flow."""

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any
from urllib.parse import urlsplit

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
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from typing_extensions import TypedDict

from .logging_setup import audit
from .mcp_auth import (
    CHATGPT_CALLBACK,
    SCOPE,
    SECRET_PATTERN,
    McpOAuth,
    digest,
)
from .mcp_data import GradeData, GradeResult, SheetStatus, WorkbookInfo
from .web.consent import BrowserConsent
from .web.forms import form_request, oauth_form, unique_fields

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

    def caller() -> tuple[int, GradeData]:
        """Recheck live consent before disclosing anything, including sheet metadata."""
        token = get_access_token()
        if token is None or token.subject is None:
            raise ToolError("The connection is no longer authorized")
        telegram_id = int(token.subject)
        store = oauth.access_store(digest(token.token))
        row = store.mcp_access(digest(token.token))
        if row is None or row["telegram_id"] != telegram_id or store.mcp_profile(telegram_id) is None:
            raise ToolError("The connection is no longer authorized")
        return telegram_id, GradeData(store, interval)

    @server.tool(annotations=READ_ONLY, meta=TOOL_AUTH, structured_output=True)
    async def list_grade_sheets() -> SheetsOutput:
        """List approved sheets grouped by Google Sheets file. Use sheet_id for grade and status calls."""
        _, data = caller()
        return {"workbooks": data.list_sheets()}

    @server.tool(annotations=READ_ONLY, meta=TOOL_AUTH, structured_output=True)
    async def get_sheet_status(sheet_id: SheetId) -> StatusOutput:
        """Get one sheet's layout, cached record count and last successful fetch in UTC."""
        _, data = caller()
        return {"sheet": data.sheet_status(sheet_id)}

    @server.tool(annotations=READ_ONLY, meta=TOOL_AUTH, structured_output=True)
    async def get_my_grades(sheet_ids: SheetId | SheetIds | None = None) -> GradesOutput:
        """Read your grades from cached sheets. Omit sheet_ids for all, or pass one ID or an array of IDs."""
        telegram_id, data = caller()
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
        if len(request.scope["query_string"]) > 8192 or not unique_fields(params.multi_items()):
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
        form = await oauth_form(request)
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
        return await token_handler.handle(form_request(request, form))

    async def revoke(request: Request) -> Response:
        """Validate the same form limits before revoking a connection."""
        form = await oauth_form(request)
        if form is None:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        form.setdefault("client_secret", "")
        return await revocation_handler.handle(form_request(request, form))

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
