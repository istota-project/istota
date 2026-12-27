"""A relic's pages: the viewer (``/istota/relics/<id>/``), and the document, version and data it asks for.

Who may have any of them is one question, asked per request for one id
(`_may_open`): the owner's web session, a browser the owner let in for this
relic (`store.Device`), whose cookie the browser sends to this relic's paths
alone, or the web session of somebody the owner shared it with
(`store.share_for_reader`). Nobody, another member, an administrator, a device
or a share that has ended and an id that does not exist are refused alike, so no
answer tells whether a relic exists. Where a script asks, it is told whether its
browser is signed in: 401 when it is not, 403 ``no_access`` when it is.

A device acts for the owner and a reader does not. What a reader gets is in
`Access`: the shared version with its own title, and the saved data only where
the owner chose that entries are used together. A public link never gets that
data, whatever its share says of its readers (`shared_page`).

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

from istota.db import get_db
from istota.groups.policy import user_label
from istota.lib.date_parse import iso_utc
from istota.relics import audience, document, policy, store, viewer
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
    """What opens a relic. A route answers with `title` and `version`: ``relic`` has the owner's, which a
    reader may not be shown."""

    relic: store.Relic
    #: The device that let the request in, which acts for the owner.
    device: store.Device | None = None
    #: The share that let a reader in, or None for the owner and their devices.
    share: store.Share | None = None
    reader: str | None = None

    @property
    def title(self) -> str:
        return self.share.title if self.share else self.relic.title

    @property
    def version(self) -> str:
        """The digest of the page this request is served."""
        if self.share and not self.share.follows:
            return self.share.digest
        return self.relic.digest

    @property
    def uses_saved_data(self) -> bool:
        """Whether this request sees and changes what is saved in the relic, which is the owner's."""
        return self.share is None or self.share.together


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
        access = Access(relic) if relic else _as_reader(config, relic_id, user_id)
    return access


def _as_reader(config, relic_id: str, user_id: str) -> Access | None:
    share = live_share(config, store.share_for_reader(config.db_path, relic_id, user_id))
    relic = store.get_for_owner(config.db_path, share.user_id, relic_id) if share else None
    return Access(relic, share=share, reader=user_id) if relic else None


def live_share(config, share: store.Share | None) -> store.Share | None:
    """``share``, unless its owner is gone from the config or what it serves from the disk."""
    if share is None or share.user_id not in config.users:
        return None
    if share.missing:
        logger.warning("the share of relic %s opens nothing: copy_missing", share.relic_id)
        return None
    return share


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


def listed_share(config, share: store.Share) -> dict:
    """What a list says of a relic to those it is shared with: the title they are served, and nothing of a newer one."""
    return {
        "id": share.relic_id, "title": share.title, "address": address(share.relic_id),
        "owner": user_label(config, share.user_id), "expires_at": iso_utc(share.expires_at),
    }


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
        return message_page(files, "refused", "You can't open this page", config, 404, sign_in=sign_in)
    # The document would be refused for the same reason, inside the frame.
    if policy.document_request_refusal(request.headers) == "no_fetch_metadata":
        return message_page(files, "old_browser", access.title, config)
    # A reader's version was looked for with their share.
    if access.share is None and access.relic.missing:
        logger.warning("relic %s not shown: file_missing", relic_id)
        return message_page(files, "missing", access.title, config)
    if origin is None:
        logger.warning("relic %s not shown: no_origin", relic_id)
        return Response("Not found", status_code=404, media_type="text/plain", headers=policy.message_headers())
    view = {
        "state": "open", "title": access.title, "sandbox": policy.FRAME_SANDBOX, "version": access.version,
        "document": address(relic_id, "document"), "check": address(relic_id, "version"), "sign_in": sign_in,
        "device": access.device is not None, **_entries(config, access),
    }
    page = viewer.page(view, access.title, files, manifest=address(relic_id, "manifest.webmanifest"))
    return Response(page, media_type="text/html; charset=utf-8",
                    headers=policy.viewer_headers(origin, view["document"]))


def _entries(config, access: Access) -> dict:
    """Where what is entered in the page goes, and what the line under it says of that."""
    saved = {"data": address(access.relic.id, "data"), "data_version": access.relic.data_version}
    if access.share is None:
        return saved | _told_to_owner(config, access.relic)
    owner = user_label(config, access.share.user_id)["display_name"]
    if access.uses_saved_data:
        return {**saved, "line": {"kind": "reader_together", "name": owner}}
    # Two members may use one browser, so the share's id alone would mix their entries.
    return {"shared": f"{access.share.id}:{access.reader}", "line": {"kind": "reader", "name": owner}}


def _told_to_owner(config, relic: store.Relic) -> dict:
    """The line that says how many people and groups the owner's entries reach now, or nothing for none."""
    share = live_share(config, store.share_of(config.db_path, relic.user_id, relic.id))
    if share is None or not share.together:
        return {}
    with get_db(config.db_path) as conn:
        kinds = [reader.kind for reader in share.readers
                 if audience.state(conn, config, share.user_id, reader) == "ok"]
    if not kinds:
        return {}
    return {"line": {"kind": "owner_together", "people": kinds.count("user"), "groups": kinds.count("group")}}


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
def relic_version(
    access: Access | None = Depends(_may_open), user_id: str | None = Depends(signed_in_user),
) -> Response:
    """What an open page compares with what it was loaded with: the page's own version, and its saved data's.

    The second is null for a reader who does not use that data, also when their page was opened while they did.
    ``device`` tells the page a link opens whether this browser was let in
    already, which only a request to this path can say: the cookie is sent
    nowhere else.
    """
    if access is None:
        return _no_access(user_id)
    return JSONResponse({
        "version": access.version, "data_version": access.relic.data_version if access.uses_saved_data else None,
        "device": access.device is not None,
    }, headers=_NO_STORE)


@router.get("/istota/relics/{relic_id}/manifest.webmanifest", include_in_schema=False)
def relic_manifest(access: Access | None = Depends(_may_open)) -> Response:
    """What a phone reads when the page is put on its home screen.

    ``start_url`` holds the launch key for a device, and only for the device
    that asks. A web session, the owner's or a reader's, has none to give.
    """
    if access is None:
        return Response("Not found", status_code=404, media_type="text/plain", headers=_NO_STORE)
    home = address(access.relic.id)
    start = f"{home}?k={access.device.launch_key}" if access.device else home
    manifest = {
        "name": access.title, "short_name": access.title, "id": home, "scope": home,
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
        page = _page(config, access)
    if page is None:
        return Response("Not found", status_code=404, media_type="text/plain", headers=policy.document_headers())
    return Response(page, media_type="text/html; charset=utf-8", headers=policy.document_headers())


def _page(config, access: Access) -> bytes | None:
    relic, share = access.relic, access.share
    if share and not access.uses_saved_data:
        return shared_page(config, share)
    if share:
        html = store.shared_document(config.db_path, share)
    else:
        html = store.read_document(config.db_path, relic.id)
    data = store.read_data(config.db_path, relic.user_id, relic.id)
    if html is None:
        logger.warning("relic %s not served: %s", relic.id, "copy_missing" if share else "file_missing")
        return None
    if data is None:
        return None
    return document.compose(html.decode("utf-8"), data)


def shared_page(config, share: store.Share) -> bytes | None:
    """The version ``share`` serves, with none of the owner's saved data, for its link and for readers with
    entries of their own."""
    html = store.shared_document(config.db_path, share)
    if html is None:
        logger.warning("the share of relic %s opens nothing: copy_missing", share.relic_id)
        return None
    return document.compose_for_visitor(html.decode("utf-8"))


@router.put("/istota/relics/{relic_id}/data", include_in_schema=False)
async def relic_data(
    request: Request,
    config=Depends(current_config),
    access: Access | None = Depends(_may_open),
    user_id: str | None = Depends(signed_in_user),
    _csrf: None = Depends(verify_origin),
) -> Response:
    """Merge what a page changed: ``{"clear": bool, "remove": [key], "set": {key: value}}``.

    Each field may be left out, and `clear` is applied first. The answer is the
    counter on both sides of the merge. A page that knew another ``before``
    learns that somebody else wrote. The data is the owner's, so a reader is
    refused as ``apart`` unless the owner shared the entries too.
    """
    if access is None:
        return _no_access(user_id)
    if not access.uses_saved_data:
        return _refused(403, "apart")
    try:
        change = _change(await read_bounded_body(request, MAX_BODY_BYTES))
    except BodyError as exc:
        return _refused(exc.status, "too_large" if exc.status == 413 else "bad_request")
    if change is None:
        return _refused(400, "bad_request")
    try:
        merged = await asyncio.to_thread(
            store.merge_data, config.db_path, access.relic.user_id, access.relic.id, change, reader=access.reader)
    except store.RelicError as exc:
        return _refused(403 if exc.reason == "apart" else 413, exc.reason)
    # Removed, or no longer shared, while the body was read.
    if merged is None:
        return _no_access(user_id)
    return JSONResponse({"before": merged.before, "after": merged.after}, headers=_NO_STORE)


def _no_access(user_id: str | None) -> JSONResponse:
    """Whether the browser is signed in, and nothing of the relic it asked for."""
    return _refused(403, "no_access") if user_id is not None else _refused(401, "unauthorized")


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
