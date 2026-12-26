"""A relic's pages: the viewer (``/istota/relics/<id>/``), and the document, version and data it asks for.

Who may have any of them is one question, asked per request for one id
(`_may_open`). Nobody, somebody else, an administrator and an id that does not
exist get the same answer, so none of them tells whether a relic exists.

``/document`` answers with the page or a 404 and never with a redirect: a
content policy stops checking the path once a request was redirected, and the
viewer's `frame-src` names a path.

`current_config`, `signed_in_user` and `page_origin` are stubs `webui/app.py`
overrides, and `verify_origin` the one every module router shares.
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from istota.relics import document, policy, store, viewer
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import verify_origin

logger = logging.getLogger("istota.relics.routes")

router = APIRouter()

# Room for a full copy with every character escaped, which is six bytes for one.
MAX_BODY_BYTES = 6 * store.MAX_DATA_BYTES + 64 * 1024
_NO_STORE = {"Cache-Control": "private, no-store"}
# `private`, because the answer may carry a renewed session cookie.
_KEPT = {"Cache-Control": "private, max-age=31536000, immutable"}
_ASSET_TYPES = {"js": "text/javascript", "css": "text/css"}


def current_config():
    """The loaded config; `webui/app.py` overrides this."""
    return None


def signed_in_user(request: Request) -> str | None:
    """The user the request's web session belongs to, or None; `webui/app.py` overrides this."""
    return None


def page_origin(request: Request) -> str | None:
    """The origin the browser that sent ``request`` is at, or None; `webui/app.py` overrides this."""
    return None


def _may_open(config, user_id: str | None, relic_id: str) -> store.Relic | None:
    """The relic, when ``user_id`` may open it."""
    if config is None or not config.relics.enabled or user_id is None:
        return None
    return store.get_for_owner(config.db_path, user_id, relic_id)


def _address(relic_id: str, what: str = "") -> str:
    return f"/istota/relics/{relic_id}/{what}"


@router.get("/istota/relics/{relic_id}/", include_in_schema=False)
def relic_viewer(
    relic_id: str,
    request: Request,
    config=Depends(current_config),
    user_id: str | None = Depends(signed_in_user),
    origin: str | None = Depends(page_origin),
) -> Response:
    files = viewer.assets()
    if files is None:
        logger.warning("no relic can open: the web build has no viewer")
        return Response("This page isn't available here. Ask whoever runs Istota to build the web app.",
                        status_code=503, media_type="text/plain", headers=policy.message_headers())
    sign_in = "/istota/login" + (f"?next=relic-{relic_id}" if store.valid_id(relic_id) else "")
    relic = _may_open(config, user_id, relic_id)
    if relic is None:
        return _message(files, "refused", "This opens only for its owner", config, 404, sign_in=sign_in)
    # The document would be refused for the same reason, inside the frame.
    if policy.document_request_refusal(request.headers) == "no_fetch_metadata":
        return _message(files, "old_browser", relic.title, config)
    if relic.missing:
        logger.warning("relic %s not shown: file_missing", relic_id)
        return _message(files, "missing", relic.title, config)
    if origin is None:
        logger.warning("relic %s not shown: no_origin", relic_id)
        return Response("Not found", status_code=404, media_type="text/plain", headers=policy.message_headers())
    view = {
        "state": "open", "title": relic.title, "sandbox": policy.FRAME_SANDBOX, "version": relic.digest,
        "document": _address(relic_id, "document"), "data": _address(relic_id, "data"),
        "check": _address(relic_id, "version"), "sign_in": sign_in,
    }
    return Response(viewer.page(view, relic.title, files), media_type="text/html; charset=utf-8",
                    headers=policy.viewer_headers(origin, view["document"]))


def _message(files: viewer.Assets, state: str, title: str, config, status: int = 200, **fields: str) -> Response:
    """A page with no frame. ``state`` names the text `web/src/relic-viewer/Message.svelte` shows."""
    view = {"state": state, "bot_name": config.bot_name if config else "Istota", **fields}
    return Response(viewer.page(view, title, files), status_code=status, media_type="text/html; charset=utf-8",
                    headers=policy.message_headers())


@router.get("/istota/relics/viewer-{digest}.{kind}", include_in_schema=False)
def viewer_asset(digest: str, kind: str) -> Response:
    """One of the viewer's own files, the same for everybody, under the name `viewer.assets` gave it."""
    files = viewer.assets()
    asked = f"/istota/relics/viewer-{digest}.{kind}"
    for asset in (files.script, files.style) if files else ():
        if asset.path == asked:
            return Response(asset.content, media_type=_ASSET_TYPES[kind], headers=_KEPT)
    return Response("Not found", status_code=404, media_type="text/plain", headers=_NO_STORE)


@router.get("/istota/relics/{relic_id}/version", include_in_schema=False)
def relic_version(
    relic_id: str, config=Depends(current_config), user_id: str | None = Depends(signed_in_user),
) -> Response:
    """What an open page compares with the version it was loaded with."""
    relic = _may_open(config, user_id, relic_id)
    if relic is None:
        return _refused(401, "unauthorized")
    return JSONResponse({"version": relic.digest}, headers=_NO_STORE)


@router.get("/istota/relics/{relic_id}/document", include_in_schema=False)
def relic_document(
    relic_id: str,
    request: Request,
    config=Depends(current_config),
    user_id: str | None = Depends(signed_in_user),
) -> Response:
    page = None
    if policy.document_request_refusal(request.headers) is None and _may_open(config, user_id, relic_id):
        page = _page(config, user_id, relic_id)
    if page is None:
        return Response("Not found", status_code=404, media_type="text/plain", headers=policy.document_headers())
    return Response(page, media_type="text/html; charset=utf-8", headers=policy.document_headers())


def _page(config, user_id: str, relic_id: str) -> bytes | None:
    html = store.read_document(config.db_path, relic_id)
    data = store.read_data(config.db_path, user_id, relic_id)
    if html is None:
        logger.warning("relic %s not served: file_missing", relic_id)
        return None
    if data is None:
        return None
    return document.compose(html.decode("utf-8"), data)


@router.put("/istota/relics/{relic_id}/data", include_in_schema=False)
async def relic_data(
    relic_id: str,
    request: Request,
    config=Depends(current_config),
    user_id: str | None = Depends(signed_in_user),
    _csrf: None = Depends(verify_origin),
) -> Response:
    """Merge what a page changed: ``{"clear": bool, "remove": [key], "set": {key: value}}``.

    Each field may be left out, and `clear` is applied first.
    """
    if not await asyncio.to_thread(_may_open, config, user_id, relic_id):
        return _refused(401, "unauthorized")
    try:
        change = _change(await read_bounded_body(request, MAX_BODY_BYTES))
    except BodyError as exc:
        return _refused(exc.status, "too_large" if exc.status == 413 else "bad_request")
    if change is None:
        return _refused(400, "bad_request")
    try:
        saved = await asyncio.to_thread(store.merge_data, config.db_path, user_id, relic_id, change)
    except store.RelicError as exc:
        return _refused(413, exc.reason)
    # Removed while the body was read.
    if not saved:
        return _refused(401, "unauthorized")
    return Response(status_code=204, headers=_NO_STORE)


def _refused(status: int, reason: str) -> JSONResponse:
    return JSONResponse({"error": reason}, status_code=status, headers=_NO_STORE)


def _change(body: bytes) -> store.DataChange | None:
    """The change ``body`` asks for, or None when it is not one."""
    try:
        sent = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(sent, dict) or not sent or not sent.keys() <= {"clear", "remove", "set"}:
        return None
    clear, remove, items = sent.get("clear", False), sent.get("remove", []), sent.get("set", {})
    if not isinstance(clear, bool) or not isinstance(remove, list) or not isinstance(items, dict):
        return None
    if not all(isinstance(text, str) for text in (*remove, *items.values())):
        return None
    # A key in both has no order to go by.
    if not items.keys().isdisjoint(remove):
        return None
    return store.DataChange(set=items, remove=tuple(remove), clear=clear)
