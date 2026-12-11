"""Render the consent screens from packaged templates and the message catalog."""

from functools import cache
from html import escape
from importlib.resources import files
from string import Template

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from ..messages import messages


@cache
def _template(name: str) -> Template:
    """Load a packaged HTML fragment by its internal name."""
    return Template(files(__package__).joinpath("templates", name + ".html").read_text(encoding="utf-8"))


def _page(title: str, body: str, controls: str = "", *, status: int = 200) -> HTMLResponse:
    """Assemble already-rendered copy and controls into the common layout."""
    return HTMLResponse(
        _template("page").substitute(title=title, body=body, controls=controls), status_code=status
    )


def _completion(request_id: str, csrf: str) -> str:
    """Render the browser-bound form shared by both active screens."""
    return _template("completion").substitute(
        request_id=escape(request_id), csrf=escape(csrf), label=messages.render("mcp.web_continue")
    )


def expired_page() -> HTMLResponse:
    """Show an expired or consumed request."""
    return _page(messages.render("mcp.web_expired_title"), messages.render("mcp.web_expired"), status=410)


def ready_page(request_id: str, csrf: str) -> HTMLResponse:
    """Show the completion form for a decided request."""
    return _page(
        messages.render("mcp.web_title"), messages.render("mcp.web_ready"), _completion(request_id, csrf)
    )


def approval_page(client: str, link: str, code: str, request_id: str, csrf: str) -> HTMLResponse:
    """Show the Telegram link and the code to compare in the chat."""
    digits = "".join(_template("digit").substitute(digit=escape(digit)) for digit in code)
    approval = _template("approval").substitute(
        code_label=messages.render("mcp.web_code", code=code),
        digits=digits,
        link=escape(link),
        open_label=messages.render("mcp.web_open"),
    )
    return _page(
        messages.render("mcp.web_title"),
        messages.render("mcp.web_instructions", client=client),
        approval + _completion(request_id, csrf),
    )


async def stylesheet(_: Request) -> Response:
    """Serve the bundled stylesheet at its original public URL."""
    return Response(files(__package__).joinpath("static", "connect.css").read_bytes(), media_type="text/css")


async def javascript(_: Request) -> Response:
    """Serve the browser polling script at its original public URL."""
    return Response(
        files(__package__).joinpath("static", "connect.js").read_bytes(), media_type="text/javascript"
    )
