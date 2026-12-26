"""A relic's document and its saved data: ``/istota/relics/<id>/document`` and ``/data``.

Who may have either is one question, asked per request for one id
(`_may_open`). Nobody, somebody else, an administrator and an id that does not
exist get the same answer, so none of them tells whether a relic exists.

``/document`` answers with the page or a 404 and never with a redirect: a
content policy stops checking the path once a request was redirected, and the
viewer's `frame-src` names a path.

`current_config` and `signed_in_user` are stubs `webui/app.py` overrides, and
`verify_origin` the one every module router shares.
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from istota.relics import document, policy, store
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import verify_origin

logger = logging.getLogger("istota.relics.routes")

router = APIRouter()

# Room for a full copy with every character escaped, which is six bytes for one.
_MAX_BODY_BYTES = 6 * store.MAX_DATA_BYTES + 64 * 1024
_NO_STORE = {"Cache-Control": "private, no-store"}


def current_config():
    """The loaded config; `webui/app.py` overrides this."""
    return None


def signed_in_user(request: Request) -> str | None:
    """The user the request's web session belongs to, or None; `webui/app.py` overrides this."""
    return None


def _may_open(config, user_id: str | None, relic_id: str) -> bool:
    if config is None or not config.relics.enabled or user_id is None:
        return False
    return store.get_for_owner(config.db_path, user_id, relic_id) is not None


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
        change = _change(await read_bounded_body(request, _MAX_BODY_BYTES))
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
