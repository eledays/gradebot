import re
import secrets
import time

from mcp.server.auth.provider import construct_redirect_uri
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from ..mcp_auth import (
    CODE_LIFETIME,
    REQUEST_LIFETIME,
    SECRET_PATTERN,
    McpOAuth,
    approval_key,
    approval_label,
    digest,
)
from .forms import form_fields
from .views import approval_page, expired_page, javascript, ready_page, stylesheet


class BrowserConsent:
    """Join the original OAuth browser to a Telegram confirmation."""

    def __init__(self, oauth: McpOAuth) -> None:
        """Use one fixed origin for redirects and for the consent POST."""
        self.oauth = oauth

    def routes(self) -> list[Route]:
        """Serve the browser handoff and same-browser completion."""
        return [
            Route("/mcp/connect", self.begin),
            Route("/mcp/connect.css", stylesheet),
            Route("/mcp/connect.js", javascript),
            Route("/mcp/connect/{request_id}/status", self.status),
            Route("/mcp/connect/{request_id}", self.finish, methods=["GET", "POST"]),
        ]

    async def begin(self, request: Request) -> Response:
        """Consume the handoff and redirect to a URL that carries no secret."""
        bootstrap = request.query_params.get("request", "")
        if not re.fullmatch(SECRET_PATTERN, bootstrap):
            return expired_page()
        browser_secret = secrets.token_urlsafe(32)
        request_id = self.oauth.db.open_mcp_request(
            digest(bootstrap), digest(browser_secret), digest(approval_key(browser_secret))
        )
        if request_id is None:
            return expired_page()
        response = RedirectResponse(f"/mcp/connect/{request_id}", status_code=303)
        response.set_cookie(
            _cookie(request_id),
            browser_secret,
            max_age=REQUEST_LIFETIME,
            httponly=True,
            secure=True,
            samesite="lax",
        )
        return response

    async def status(self, request: Request) -> Response:
        """Poll only the current browser's approval, without disclosing any identity."""
        request_id, secret = _browser_credentials(request)
        row = self.oauth.browser(request_id, digest(secret)).mcp_browser_request(request_id, digest(secret)) if secret else None
        if row is None:
            return JSONResponse({"ready": False}, status_code=410)
        return JSONResponse({"ready": row["user_id"] is not None or bool(row["denied"])})

    async def finish(self, request: Request) -> Response:
        """Show the one-time Telegram link or issue a PKCE-bound authorization code."""
        request_id, browser_secret = _browser_credentials(request)
        if not browser_secret:
            return expired_page()
        if request.method == "POST":
            origins = request.headers.getlist("origin")
            # Browsers can send Origin: null on a navigation under Referrer-Policy: no-referrer.
            if origins not in ([], ["null"], [self.oauth.config.origin]):
                return Response(status_code=403)
            form = await form_fields(request)
            token = form.get("csrf", "") if form is not None else ""
            if not re.fullmatch(r"[a-f0-9]{64}", token) or not secrets.compare_digest(
                token, _csrf_token(browser_secret)
            ):
                return Response(status_code=403)
        browser_hash = digest(browser_secret)
        db = self.oauth.browser(request_id, browser_hash)
        row = db.mcp_browser_request(request_id, browser_hash)
        client_name = self.oauth.client_name(row["client_id"], row["client_key"]) if row else None
        if row is None or client_name is None:
            return expired_page()
        if request.method == "POST":
            fields = {"state": row["state"], "iss": self.oauth.config.issuer}
            if row["denied"] and db.discard_mcp_denial(request_id, browser_hash):
                fields["error"] = "access_denied"
            elif row["user_id"] is not None:
                code = secrets.token_urlsafe(32)
                if not db.issue_mcp_code(
                    request_id,
                    browser_hash,
                    row["client_key"],
                    digest(code),
                    int(time.time()) + CODE_LIFETIME,
                ):
                    return expired_page()
                fields["code"] = code
            else:
                return self._consent_page(request_id, browser_secret, client_name)
            response = RedirectResponse(
                construct_redirect_uri(row["redirect_uri"], **fields), status_code=303
            )
            response.delete_cookie(_cookie(request_id), secure=True, httponly=True, samesite="lax")
            return response
        if row["user_id"] is not None or row["denied"]:
            return ready_page(request_id, _csrf_token(browser_secret))
        return self._consent_page(request_id, browser_secret, client_name)

    def _consent_page(self, request_id: str, browser_secret: str, client: str) -> HTMLResponse:
        """Render the link using only a validated bot name and derived challenge."""
        challenge = approval_key(browser_secret)
        link = f"https://t.me/{self.oauth.bot_username}?start=mcp_{challenge}"
        code = approval_label(challenge)
        return approval_page(client, link, code, request_id, _csrf_token(browser_secret))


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
