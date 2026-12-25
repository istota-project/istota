"""The headers every answer of the web app and the first-run setup server carries.

Set here and not in nginx, where a location with an ``add_header`` of its own
drops the inherited ones, and where a checkout and the setup server have none.
Added outermost, so a refusal from another middleware has them as well. Only
Starlette's own answer to an unhandled exception, a fixed line of plain text,
is made outside it.

A header the answer already has is left alone: the signed-out pages say
``frame-ancestors 'none'`` and ``no-referrer``, a download has its sandbox
policy, and an avatar or an event stream its own ``Cache-Control``.
"""

from __future__ import annotations

FRAME_POLICY = "frame-ancestors 'self'"
# `web/src/lib/basemap.ts` and the feed players send the origin where a map or
# video host asks for one.
REFERRER_POLICY = "same-origin"

_API_PREFIX = "/istota/api/"
_ASSET_PREFIX = "/istota/_app/"

# The types a browser runs as a script when `nosniff` is set (WHATWG MIME
# Sniffing, "JavaScript MIME type").
_SCRIPT_TYPES = frozenset({
    "application/ecmascript", "application/javascript", "application/x-ecmascript",
    "application/x-javascript", "text/ecmascript", "text/javascript", "text/javascript1.0",
    "text/javascript1.1", "text/javascript1.2", "text/javascript1.3", "text/javascript1.4",
    "text/javascript1.5", "text/jscript", "text/livescript", "text/x-ecmascript",
    "text/x-javascript",
})


class ResponseHeaders:
    """ASGI middleware: the browser policy, and what a cache may keep.

    - Every answer: `FRAME_POLICY`, `REFERRER_POLICY` and ``nosniff``.
    - The API: ``private, no-store`` where the route says nothing. A script is
      sent as ``application/octet-stream``, because the only scripts the pages
      load are the bundle's and a user's file must not pass for one.
    - A bundle asset: no session cookie, which is renewed on whatever request
      comes next, and no ``Vary: Cookie``, since it is the same for everybody.
    """

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        path = scope["path"]

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                _apply(path, message)
            await send(message)

        await self.inner(scope, receive, send_with_headers)


def _apply(path: str, message) -> None:
    from starlette.datastructures import MutableHeaders

    message.setdefault("headers", [])
    headers = MutableHeaders(scope=message)
    headers.setdefault("Content-Security-Policy", FRAME_POLICY)
    headers.setdefault("Referrer-Policy", REFERRER_POLICY)
    headers.setdefault("X-Content-Type-Options", "nosniff")
    if path.startswith(_API_PREFIX):
        headers.setdefault("Cache-Control", "private, no-store")
        # A browser splits the value on commas and may use any part, and an
        # upload's own type can come back here.
        parts = headers.get("content-type", "").lower().split(",")
        if any(part.split(";")[0].strip() in _SCRIPT_TYPES for part in parts):
            headers["Content-Type"] = "application/octet-stream"
    elif path.startswith(_ASSET_PREFIX):
        del headers["set-cookie"]
        vary = [name.strip() for name in headers.get("vary", "").split(",")]
        kept = [name for name in vary if name and name.lower() != "cookie"]
        del headers["vary"]
        if kept:
            headers["Vary"] = ", ".join(kept)
