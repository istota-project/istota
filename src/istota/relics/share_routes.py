"""A shared relic's public address (``/r/<token>``), and the preview its owner looks at before sharing it.

The link is the whole credential. No session, cookie or header says who asks:
`NoCookies` takes the cookies off a request before anything reads them, so the
owner gets what everybody gets. The page never gets the link: its document has
a key of its own (`store.frame_key`), since its code can read the address it
was loaded from.

A link that was stopped, has expired or never was, one whose relic, copy or
owner is gone, and every link while ``[relics] enabled`` is off get one page.
What a visitor enters stays in their browser, so there is no route for it here.

Two in-memory limits an hour, as the calendar feed has. ``ADDRESS_MAX_HITS``
for each client address is asked before anything is looked up.
``SHARE_MAX_HITS`` is for each share, after the lookup, so that made-up links
take no room. An opening is two requests. ``_MAKING`` bounds how many documents
of up to 10 MB are put together at one time.

The preview (``/istota/relics/preview/<key>/``) opens in whatever browser the
one-use link was opened in, signed in or not. It lives as long as that link
(`secret_links.preview_key`) and serves only the bytes the link was made for.

`client_address` is a stub `webui/app.py` overrides; the rest are `routes.py`'s.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from istota.lib.rate_limit import SlidingWindow
from istota.relics import document, policy, store, viewer
from istota.relics.routes import NO_VIEWER, current_config, message_page, page_origin
from istota.webui import secret_links

logger = logging.getLogger("istota.relics.share_routes")

router = APIRouter()

WINDOW_SECONDS = 3600
ADDRESS_MAX_HITS = 300
SHARE_MAX_HITS = 600
_ROBOTS = {"X-Robots-Tag": "noindex, nofollow"}
_MAKING = asyncio.Semaphore(4)

_address_window = SlidingWindow(WINDOW_SECONDS, ADDRESS_MAX_HITS)
_share_window = SlidingWindow(WINDOW_SECONDS, SHARE_MAX_HITS)


def reset_limits() -> None:
    """Forget every recorded hit; for tests."""
    global _address_window, _share_window
    _address_window = SlidingWindow(WINDOW_SECONDS, ADDRESS_MAX_HITS)
    _share_window = SlidingWindow(WINDOW_SECONDS, SHARE_MAX_HITS)


def client_address(request: Request) -> str | None:
    """The client's address when a trusted proxy names it; `webui/app.py` overrides this."""
    return None


class NoCookies:
    """ASGI middleware: a request under ``/r/`` carries no cookie from here on."""

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/r/"):
            kept = [(name, value) for name, value in scope["headers"] if name.lower() != b"cookie"]
            scope = {**scope, "headers": kept}
        await self.inner(scope, receive, send)


def _too_many(headers: dict[str, str]) -> Response:
    return Response("Too many people are opening this. Try again in a few minutes.", status_code=429,
                    media_type="text/plain", headers={**headers, "Retry-After": "300"})


def _over_address_limit(address: str | None) -> bool:
    return address is not None and not _address_window.admit(address, time.monotonic())


def _over_share_limit(share: store.Share) -> bool:
    return not _share_window.admit(share.id, time.monotonic())


def _live(config, share: store.Share | None) -> store.Share | None:
    if share is None or share.user_id not in config.users:
        return None
    if share.missing:
        logger.warning("the share of relic %s opens nothing: copy_missing", share.relic_id)
        return None
    return share


def _switched_on(config) -> bool:
    return config is not None and config.relics.enabled


@router.get("/r/{token}", include_in_schema=False)
def shared_viewer(
    token: str,
    request: Request,
    config=Depends(current_config),
    address: str | None = Depends(client_address),
    origin: str | None = Depends(page_origin),
) -> Response:
    headers = {**policy.message_headers(), **_ROBOTS}
    if _over_address_limit(address):
        return _too_many(headers)
    share = _live(config, store.share_for_token(config.db_path, token)) if _switched_on(config) else None
    if share is not None and _over_share_limit(share):
        return _too_many(headers)
    path = f"/r/{store.frame_key(token)}/document"
    answer = _viewer(request, config, origin, title=share and share.title, shared=share and share.id, path=path)
    answer.headers.update(_ROBOTS)
    return answer


@router.get("/r/{key}/document", include_in_schema=False)
async def shared_document(
    key: str,
    request: Request,
    config=Depends(current_config),
    address: str | None = Depends(client_address),
) -> Response:
    headers = {**policy.document_headers(), **_ROBOTS}
    if _over_address_limit(address):
        return _too_many(headers)
    page = None
    if policy.document_request_refusal(request.headers) is None and _switched_on(config):
        share = _live(config, await asyncio.to_thread(store.share_for_frame, config.db_path, key))
        if share is not None and _over_share_limit(share):
            return _too_many(headers)
        if share is not None:
            async with _MAKING:
                page = await asyncio.to_thread(_shared_page, config, share)
    return _document(page, headers)


def _shared_page(config, share: store.Share) -> bytes | None:
    html = store.shared_document(config.db_path, share)
    if html is None:
        logger.warning("the share of relic %s opens nothing: copy_missing", share.relic_id)
        return None
    return document.compose_for_visitor(html.decode("utf-8"))


def _document(page: bytes | None, headers: dict[str, str]) -> Response:
    if page is None:
        return Response("Not found", status_code=404, media_type="text/plain", headers=headers)
    return Response(page, media_type="text/html; charset=utf-8", headers=headers)


def _viewer(
    request: Request, config, origin: str | None, *, title: str | None, shared: str | None, path: str,
) -> Response:
    """The page around the document at ``path``, or the one that says a link opens nothing."""
    files = viewer.assets()
    if files is None:
        logger.warning("no relic can open: the web build has no viewer")
        return Response(NO_VIEWER, status_code=503, media_type="text/plain", headers=policy.message_headers())
    if title is None or origin is None:
        return message_page(files, "ended", "This link opens nothing", config, 404)
    if policy.document_request_refusal(request.headers) == "no_fetch_metadata":
        return message_page(files, "old_browser", title, config)
    view = {
        "state": "open", "shared": shared, "title": title, "sandbox": policy.FRAME_SANDBOX, "document": path,
        "bot_name": config.bot_name,
    }
    return Response(viewer.page(view, title, files), media_type="text/html; charset=utf-8",
                    headers=policy.viewer_headers(origin, path))


# --- the preview ----------------------------------------------------------------


def preview_address(key: str, what: str = "") -> str:
    return f"/istota/relics/preview/{key}/{what}"


def _previewed(key: str, config=Depends(current_config)) -> tuple[store.Relic, bytes] | None:
    """The relic a live share link is about, with the bytes the link was made for."""
    if not _switched_on(config):
        return None
    link = secret_links.link_for_preview(config.db_path, key)
    if link is None or link.user_id not in config.users:
        return None
    relic = store.get_for_owner(config.db_path, link.user_id, link.params["relic_id"])
    html = store.read_document(config.db_path, relic.id) if relic else None
    if relic is None or html is None or hashlib.sha256(html).hexdigest() != link.params["digest"]:
        return None
    return relic, html


@router.get("/istota/relics/preview/{key}/", include_in_schema=False)
def preview_viewer(
    key: str, request: Request, config=Depends(current_config), found=Depends(_previewed),
    origin: str | None = Depends(page_origin),
) -> Response:
    return _viewer(request, config, origin, title=found and found[0].title, shared=None,
                   path=preview_address(key, "document"))


@router.get("/istota/relics/preview/{key}/document", include_in_schema=False)
def preview_document(request: Request, found=Depends(_previewed)) -> Response:
    page = None
    if found and policy.document_request_refusal(request.headers) is None:
        page = document.compose_for_visitor(found[1].decode("utf-8"))
    return _document(page, policy.document_headers())


@router.get("/istota/relics/preview/{key}/source", include_in_schema=False)
def preview_source(found=Depends(_previewed)) -> Response:
    return source_page(found and found[1])


def source_page(html: bytes | None) -> Response:
    """A relic's HTML as text a browser shows and does not run."""
    if html is None:
        return Response("Not found", status_code=404, media_type="text/plain", headers=policy.source_headers())
    return Response(html, media_type="text/plain; charset=utf-8", headers=policy.source_headers())


# Last, so an address of any other shape is refused as an unknown link is, and
# nothing answers it with a redirect.
@router.get("/r/{rest:path}", include_in_schema=False)
def not_a_link(
    request: Request, config=Depends(current_config), address: str | None = Depends(client_address),
) -> Response:
    if _over_address_limit(address):
        return _too_many({**policy.message_headers(), **_ROBOTS})
    answer = _viewer(request, config, None, title=None, shared=None, path="")
    answer.headers.update(_ROBOTS)
    return answer
