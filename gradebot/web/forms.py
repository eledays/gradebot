import base64
from urllib.parse import parse_qsl, unquote, urlencode

from starlette.requests import Request


def unique_fields(params: list[tuple[str, str]]) -> bool:
    """Reject duplicate keys so validation and downstream OAuth parsing agree."""
    return len(params) == len({key for key, _ in params})


async def form_fields(request: Request) -> dict[str, str] | None:
    """Read a bounded URL-encoded form with unique field names."""
    if (
        request.headers.get("content-type", "").split(";", 1)[0].lower()
        != "application/x-www-form-urlencoded"
    ):
        return None
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 8192:
            return None
        raw.extend(chunk)
    try:
        pairs = parse_qsl(
            raw.decode("ascii"),
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=20,
            errors="strict",
        )
        return dict(pairs) if unique_fields(pairs) else None
    except ValueError:
        return None


async def oauth_form(request: Request) -> dict[str, str] | None:
    """Read OAuth fields and reject conflicting client credentials."""
    values = await form_fields(request)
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


def form_request(request: Request, form: dict[str, str]) -> Request:
    """Give the SDK the exact form already validated by the OAuth endpoint."""

    async def receive() -> dict[str, object]:
        """Replay the validated URL-encoded body once."""
        return {"type": "http.request", "body": urlencode(form).encode(), "more_body": False}

    return Request(request.scope, receive)
