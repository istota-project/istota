"""A relic's pages: the viewer (``/istota/relics/<id>/``), and the document, version and data it asks for.

Who may have any of them is one question, asked per request for one id
(`_may_open`): the owner's web session, or a browser the owner let in for this
relic (`store.Device`), whose cookie the browser sends to this relic's paths
alone. Nobody, somebody else, an administrator, a device that has ended and an
id that does not exist get the same answer, so none of them tells whether a
relic exists.

The cookie is set in two places: `remember_device` here on every opening, and
the answer of the page a `relic_device` link opens (`webui/app.py`). An icon on
a phone's home screen may start without it, so its address carries a launch key
(`relic_manifest`). The viewer takes that key once and answers with the cookie,
and its script takes the key out of the address.

``/document`` answers with the page or a 404 and never with a redirect: a
content policy stops checking the path once a request was redirected, and the
viewer's `frame-src` names a path.

`current_config`, `signed_in_user`, `page_origin` and `cookies_are_secure` are
stubs `webui/app.py` overrides, and `verify_origin` the one every module router shares.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass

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
_COOKIE_SECONDS = store.DEVICE_DAYS * 86400
_ICONS = [
    {"src": f"/istota/logo-{size}.png", "sizes": f"{size}x{size}", "type": "image/png"} for size in (192, 512)
]
NO_VIEWER = "This page isn't available here. Ask whoever runs Istota to build the web app."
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


def cookies_are_secure(request: Request) -> bool:
    """Whether the browser is on https and so keeps a `Secure` cookie; `webui/app.py` overrides this."""
    return True


@dataclass(frozen=True)
class Access:
    relic: store.Relic
    #: The device that let the request in, or None for the owner's own session.
    device: store.Device | None = None


def _may_open(
    relic_id: str,
    request: Request,
    config=Depends(current_config),
    user_id: str | None = Depends(signed_in_user),
) -> Access | None:
    """The relic and what opens it, for this one id."""
    if config is None or not config.relics.enabled:
        return None
    device = store.device_for_cookie(config.db_path, relic_id, request.cookies.get(_cookie_name(relic_id), ""))
    access = _by_device(config, device)
    if access is None and user_id is not None:
        relic = store.get_for_owner(config.db_path, user_id, relic_id)
        access = Access(relic) if relic else None
    return access


def _by_device(config, device: store.Device | None) -> Access | None:
    if device is None or device.user_id not in config.users:
        return None
    relic = store.get_for_owner(config.db_path, device.user_id, device.relic_id)
    return Access(relic, device) if relic else None


def _by_launch_key(config, relic_id: str, key: str) -> Access | None:
    """What a home-screen icon's address opens. The key then becomes that browser's cookie."""
    if config is None or not config.relics.enabled:
        return None
    return _by_device(config, store.device_for_launch_key(config.db_path, relic_id, key))


def _cookie_name(relic_id: str) -> str:
    return f"istota_relic_{relic_id}"


def remember_device(response: Response, relic_id: str, cookie: str, *, secure: bool) -> None:
    """Give the browser the cookie that opens this one relic, or renew it."""
    response.set_cookie(_cookie_name(relic_id), cookie, max_age=_COOKIE_SECONDS, path=address(relic_id),
                        secure=secure, httponly=True, samesite="lax")


def address(relic_id: str, what: str = "") -> str:
    return f"/istota/relics/{relic_id}/{what}"


@router.get("/istota/relics/{relic_id}/", include_in_schema=False)
def relic_viewer(
    relic_id: str,
    request: Request,
    config=Depends(current_config),
    access: Access | None = Depends(_may_open),
    origin: str | None = Depends(page_origin),
    secure: bool = Depends(cookies_are_secure),
) -> Response:
    # Before the owner's session, which ends one day, while the icon must still open.
    cookie = request.cookies.get(_cookie_name(relic_id), "")
    if access is None or access.device is None:
        cookie = request.query_params.get("k", "")
        access = _by_launch_key(config, relic_id, cookie) or access
    answer = _viewer_page(relic_id, request, config, access, origin)
    if access and access.device:
        remember_device(answer, relic_id, cookie, secure=secure)
    return answer


def _viewer_page(relic_id: str, request: Request, config, access: Access | None, origin: str | None) -> Response:
    files = viewer.assets()
    if files is None:
        logger.warning("no relic can open: the web build has no viewer")
        return Response(NO_VIEWER, status_code=503, media_type="text/plain", headers=policy.message_headers())
    sign_in = "/istota/login" + (f"?next=relic-{relic_id}" if store.valid_id(relic_id) else "")
    if access is None:
        return message_page(files, "refused", "This opens only for its owner", config, 404, sign_in=sign_in)
    relic = access.relic
    # The document would be refused for the same reason, inside the frame.
    if policy.document_request_refusal(request.headers) == "no_fetch_metadata":
        return message_page(files, "old_browser", relic.title, config)
    if relic.missing:
        logger.warning("relic %s not shown: file_missing", relic_id)
        return message_page(files, "missing", relic.title, config)
    if origin is None:
        logger.warning("relic %s not shown: no_origin", relic_id)
        return Response("Not found", status_code=404, media_type="text/plain", headers=policy.message_headers())
    view = {
        "state": "open", "title": relic.title, "sandbox": policy.FRAME_SANDBOX, "version": relic.digest,
        "data_version": relic.data_version,
        "document": address(relic_id, "document"), "data": address(relic_id, "data"),
        "check": address(relic_id, "version"), "sign_in": sign_in, "device": access.device is not None,
    }
    page = viewer.page(view, relic.title, files, manifest=address(relic_id, "manifest.webmanifest"))
    return Response(page, media_type="text/html; charset=utf-8",
                    headers=policy.viewer_headers(origin, view["document"]))


def message_page(
    files: viewer.Assets, state: str, title: str, config, status: int = 200, **fields: str,
) -> Response:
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
def relic_version(access: Access | None = Depends(_may_open)) -> Response:
    """What an open page compares with what it was loaded with: the page's own version, and its saved data's.

    ``device`` tells the page a link opens whether this browser was let in
    already, which only a request to this path can say: the cookie is sent
    nowhere else.
    """
    if access is None:
        return _refused(401, "unauthorized")
    relic = access.relic
    return JSONResponse(
        {"version": relic.digest, "data_version": relic.data_version, "device": access.device is not None},
        headers=_NO_STORE)


@router.get("/istota/relics/{relic_id}/manifest.webmanifest", include_in_schema=False)
def relic_manifest(access: Access | None = Depends(_may_open)) -> Response:
    """What a phone reads when the page is put on its home screen.

    ``start_url`` holds the launch key for a device, and only for the device
    that asks. The owner's own session has none to give.
    """
    if access is None:
        return Response("Not found", status_code=404, media_type="text/plain", headers=_NO_STORE)
    home = address(access.relic.id)
    start = f"{home}?k={access.device.launch_key}" if access.device else home
    manifest = {
        "name": access.relic.title, "short_name": access.relic.title, "id": home, "scope": home,
        "start_url": start, "display": "standalone", "icons": _ICONS,
    }
    return Response(json.dumps(manifest), media_type="application/manifest+json", headers=_NO_STORE)


@router.get("/istota/relics/{relic_id}/document", include_in_schema=False)
def relic_document(
    request: Request,
    config=Depends(current_config),
    access: Access | None = Depends(_may_open),
) -> Response:
    page = None
    if access and policy.document_request_refusal(request.headers) is None:
        page = _page(config, access.relic)
    if page is None:
        return Response("Not found", status_code=404, media_type="text/plain", headers=policy.document_headers())
    return Response(page, media_type="text/html; charset=utf-8", headers=policy.document_headers())


def _page(config, relic: store.Relic) -> bytes | None:
    html = store.read_document(config.db_path, relic.id)
    data = store.read_data(config.db_path, relic.user_id, relic.id)
    if html is None:
        logger.warning("relic %s not served: file_missing", relic.id)
        return None
    if data is None:
        return None
    return document.compose(html.decode("utf-8"), data)


@router.put("/istota/relics/{relic_id}/data", include_in_schema=False)
async def relic_data(
    request: Request,
    config=Depends(current_config),
    access: Access | None = Depends(_may_open),
    _csrf: None = Depends(verify_origin),
) -> Response:
    """Merge what a page changed: ``{"clear": bool, "remove": [key], "set": {key: value}}``.

    Each field may be left out, and `clear` is applied first. The answer is the
    counter on both sides of the merge. A page that knew another ``before``
    learns that somebody else wrote.
    """
    if access is None:
        return _refused(401, "unauthorized")
    try:
        change = _change(await read_bounded_body(request, MAX_BODY_BYTES))
    except BodyError as exc:
        return _refused(exc.status, "too_large" if exc.status == 413 else "bad_request")
    if change is None:
        return _refused(400, "bad_request")
    try:
        merged = await asyncio.to_thread(store.merge_data, config.db_path, access.relic.user_id, access.relic.id, change)
    except store.RelicError as exc:
        return _refused(413, exc.reason)
    # Removed while the body was read.
    if merged is None:
        return _refused(401, "unauthorized")
    return JSONResponse({"before": merged.before, "after": merged.after}, headers=_NO_STORE)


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
