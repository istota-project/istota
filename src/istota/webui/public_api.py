"""Signed-out pages: the one convention for a page that needs no session.

A signed-out page (the held-mail review link first) is a SvelteKit route in
``web/src/routes/(public)/``, listed in ``web/src/lib/publicPages.ts`` and
rendered without the app's shell. It has two server halves, both here:

- **The shell.** The page's address carries its token in the query
  (``/istota/secret?token=``), so its document is never the static mount's: a
  Python route answers it with `shell_response`, the prerendered HTML of the
  route with `HEADERS`. ``Referrer-Policy: no-referrer`` is what keeps the
  token out of the ``Referer`` of every chunk the page loads, which nginx's
  ``/istota/`` access log would record; ``no-store`` keeps it out of caches.
  A route that serves a shell is prerendered with ``trailingSlash = 'never'``,
  so the build writes ``<page>.html`` with asset paths relative to the address
  it is answered at.
- **The JSON calls**, under `PREFIX`, outside ``/istota/api/``, whose body
  guard refuses a request with no session before reading it. Every response,
  refusals included, goes through `answer`: `HEADERS` and a body
  ``{"state": <code>, ...}`` whose code the page turns into fixed text, never
  exception text and never anything the request carried. A POST body is read
  only through `read_json`: ``application/json`` (a cross-site form cannot send
  it without a preflight, which nothing answers), from the page's own origin
  (the app's `_verify_origin`), carrying in `CSRF_HEADER` the token the page's
  GET handed out with the session cookie, under `BODY_LIMIT` (or the route's
  own limit), with exactly the string fields the route names.

nginx's location for `PREFIX` keeps no access log, since a GET carries a token
in its query, and caps a body at twice `BODY_LIMIT`; a route with a limit of its
own has an exact location with twice that. The web half of the convention is
``web/src/lib/publicApi.ts``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from .request_guards import BodyError, read_bounded_body, unique_fields

PREFIX = "/istota/public/api"
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex",
    "Content-Security-Policy": "frame-ancestors 'none'",
}
BODY_LIMIT = 16 * 1024
CSRF_HEADER = "x-csrf-token"
_JSON_TYPES = ("application/json", "application/json; charset=utf-8")


class Refusal(Exception):
    """A request refused before its route did anything, as ``(status, state)``."""

    def __init__(self, status: int, state: str) -> None:
        super().__init__(state)
        self.status = status
        self.state = state


def answer(state: str, status: int = 200, **fields) -> JSONResponse:
    """The one response shape: the state code, the route's own fields, `HEADERS`."""
    return JSONResponse({"state": state, **fields}, status_code=status, headers=HEADERS)


def shell_response(static_dir: Path, page: str) -> HTMLResponse | None:
    """The prerendered document of the signed-out route ``page``, with `HEADERS`.

    None when the build holds no such document (a checkout with no web build),
    for the caller to answer in its own words. Read on every request, so a
    rebuilt bundle is served without a restart.
    """
    try:
        document = (static_dir / f"{page}.html").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    return HTMLResponse(document, headers=HEADERS)


async def read_json(
    request: Request, *, fields: frozenset[str], verify_origin: Callable[[Request], None],
    verify_csrf: Callable[[Request, str], bool], limit: int = BODY_LIMIT,
) -> dict[str, str]:
    """The POST body as exactly ``fields``, each a string, or `Refusal`.

    The content type, the origin and the CSRF token are checked before a byte
    is read. ``verify_origin`` is the app's own check, and anything it raises
    refuses; ``verify_csrf`` is handed the request and `CSRF_HEADER`'s value.
    ``limit`` is `BODY_LIMIT` unless the route carries a credential value,
    whose nginx location then needs a cap of its own.
    """
    content_types = request.headers.getlist("content-type")
    if len(content_types) != 1 or content_types[0].strip().lower() not in _JSON_TYPES:
        raise Refusal(415, "invalid_request")
    try:
        verify_origin(request)
    except Exception:
        raise Refusal(403, "forbidden") from None
    if not verify_csrf(request, request.headers.get(CSRF_HEADER, "")):
        raise Refusal(403, "expired")
    try:
        raw = await read_bounded_body(request, limit, require_length=False)
    except BodyError as exc:
        raise Refusal(413 if exc.status == 413 else 400, "invalid_request") from None
    try:
        body = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=unique_fields)
    except (ValueError, UnicodeError, RecursionError):
        raise Refusal(400, "invalid_request") from None
    if not isinstance(body, dict) or set(body) != fields:
        raise Refusal(400, "invalid_request")
    if any(not isinstance(value, str) for value in body.values()):
        raise Refusal(400, "invalid_request")
    return body
