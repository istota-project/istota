"""What Files > Relics calls (``/istota/api/relics``): the list, removing a relic or a device, the link for a
new one, and sharing.

Every route is the signed-in user's own and takes no user. A relic that is
somebody else's, one that does not exist and every relic while
``[relics] enabled`` is off get one 404.

A device link made here is the owner's own click, so it names no task and says
nothing about other work. Its address is in the answer and nowhere else, and it
is a one-use link like any other: the same cap, the same lifetime, and a new one
ends the last for the same relic.

Sharing here is the owner's own click too, held to the version the dialog showed
by its digest. The share's address is in the answers of its own route and never
in the list.

`link_would_be_dead` is a stub `webui/app.py` overrides; `require_auth` and
`verify_origin` are the ones every module router shares.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from istota.config import is_loopback_hostname
from istota.db import get_db
from istota.i18n.languages import language_for
from istota.lib.date_parse import iso_utc
from istota.relics import sharing, store
from istota.relics.routes import address
from istota.relics.share_routes import source_page
from istota.webui import secret_links
from istota.webui.origin import external_origin
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import require_auth, verify_origin
from istota.webui.settings_http import NO_STORE, not_found, parse_id, refusal, request_config

logger = logging.getLogger("istota.relics.owner_routes")

router = APIRouter()


def link_would_be_dead() -> Callable[[sqlite3.Connection, str], bool]:
    """Whether a link made for a user would open nothing; `webui/app.py` overrides this."""
    return lambda _conn, _user_id: False


def _devices(config, relic: store.Relic) -> list[dict]:
    return [
        {"id": device.id, "label": device.label, "added_at": iso_utc(device.created_at),
         "last_used_at": iso_utc(device.last_used_at)}
        for device in store.list_devices(config.db_path, relic.user_id, relic.id)
    ]


def _share(config, relic: store.Relic) -> dict | None:
    share = store.share_of(config.db_path, relic.user_id, relic.id)
    return sharing.described(share, relic.digest) if share else None


def _listed(config, relic: store.Relic) -> dict:
    return {
        "id": relic.id, "name": relic.slug, "title": relic.title, "address": address(relic.id),
        "source_path": relic.source_path, "saved_at": iso_utc(relic.updated_at), "missing": relic.missing,
        "devices": _devices(config, relic), "share": _share(config, relic),
    }


@router.get("/relics")
def relics_list(request: Request, user: dict = Depends(require_auth)) -> Response:
    config = request_config(request)
    if not config.relics.enabled:
        return not_found()
    relics = [_listed(config, relic) for relic in store.list_for_user(config.db_path, user["username"])]
    return JSONResponse({"max_devices": store.MAX_DEVICES, "relics": relics}, headers=NO_STORE)


@router.delete("/relics/{relic_id}")
async def relic_remove(
    relic_id: str, request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
) -> Response:
    config = request_config(request)
    if not config.relics.enabled or not store.valid_id(relic_id) or not await asyncio.to_thread(
        store.remove, config.db_path, user["username"], relic_id,
    ):
        return not_found()
    logger.info("relic %s: removed", relic_id)
    return Response(status_code=204, headers=NO_STORE)


@router.delete("/relics/{relic_id}/devices/{device_id}")
async def relic_device_remove(
    relic_id: str, device_id: str, request: Request,
    user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
) -> Response:
    config = request_config(request)
    device = parse_id(device_id)
    if not config.relics.enabled or device is None or not store.valid_id(relic_id) or not await asyncio.to_thread(
        store.remove_device, config.db_path, user["username"], relic_id, device,
    ):
        return not_found()
    logger.info("relic %s: device %s removed", relic_id, device)
    return Response(status_code=204, headers=NO_STORE)


@router.post("/relics/{relic_id}/device-link")
async def relic_device_link(
    relic_id: str, request: Request,
    user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
    would_be_dead: Callable[[sqlite3.Connection, str], bool] = Depends(link_would_be_dead),
) -> Response:
    """A one-use link that lets one browser open the relic: its address, its lifetime and the devices there now."""
    config = request_config(request)
    if not config.relics.enabled or not store.valid_id(relic_id):
        return not_found()
    return await asyncio.to_thread(_make_link, config, user["username"], relic_id, would_be_dead)


def _make_link(config, user_id: str, relic_id: str, would_be_dead) -> Response:
    origin = secret_links.link_origin(config)
    with get_db(config.db_path) as conn:
        # Held to the end, so a device in the answer was let in before the link
        # and one that appears later came through it.
        conn.execute("BEGIN IMMEDIATE")
        relic = store.get_for_owner(config.db_path, user_id, relic_id)
        if relic is None:
            return not_found()
        if origin is None:
            return refusal(409, "no_address", "This server has no web address for a link to open.")
        if would_be_dead(conn, user_id):
            return refusal(409, "account_not_ready", "A link made for your account would not open.")
        devices = _devices(config, relic)
        if len(devices) >= store.MAX_DEVICES:
            return refusal(
                409, "too_many_devices",
                f"{store.MAX_DEVICES} devices can open this relic already. Remove one first.",
            )
        try:
            token, link = secret_links.issue(
                conn, user_id=user_id, intent="relic_device", params={"relic_id": relic_id, "clean": True},
                task_id=secret_links.NO_TASK, room_token="", ttl_seconds=config.secret_links.ttl_seconds,
            )
        except secret_links.SecretLinkError as exc:
            if exc.reason != "too_many_links":
                raise
            return refusal(
                409, "too_many_links", "You have too many unused links open. Use one, or wait for one to expire.",
            )
        language = language_for(conn, config, user_id)
    logger.info("relic %s: device link %s made in Files", relic_id, link.id)
    left = secret_links.expiry(link.expires_at) - datetime.now(timezone.utc)
    return JSONResponse({
        "address": secret_links.address(origin, token, language),
        "expires_in": max(0, int(left.total_seconds())),
        "this_computer_only": is_loopback_hostname(external_origin(config)[0]),
        "devices": devices,
    }, headers=NO_STORE)


# --- sharing ------------------------------------------------------------------

_VERSIONS = {"this": False, "later": True}
_MAX_SHARE_BODY = 1024
_CANNOT_SHARE = {
    "changed": "This relic was saved again while you were looking at it. Look at it again, then share it.",
    "missing": "This relic's file is gone. Ask for it to be saved again.",
    "no_key": "This server has no key to keep the link with. Ask whoever runs it.",
}


@router.get("/relics/{relic_id}/share")
async def relic_share(relic_id: str, request: Request, user: dict = Depends(require_auth)) -> Response:
    """The version the relic has now, for a person to look at, and its share with the address."""
    config = request_config(request)
    if not config.relics.enabled or not store.valid_id(relic_id):
        return not_found()
    return await asyncio.to_thread(_share_state, config, user["username"], relic_id)


def _share_state(config, user_id: str, relic_id: str) -> Response:
    relic = store.get_for_owner(config.db_path, user_id, relic_id)
    if relic is None:
        return not_found()
    digest = store.document_digest(config.db_path, relic_id)
    share = store.share_of(config.db_path, user_id, relic_id)
    return JSONResponse({
        "digest": digest,
        "share": {**sharing.described(share, digest), "address": sharing.address_of(config, share)} if share else None,
        "this_computer_only": is_loopback_hostname(external_origin(config)[0]),
    }, headers=NO_STORE)


@router.get("/relics/{relic_id}/source")
def relic_source(relic_id: str, request: Request, user: dict = Depends(require_auth)) -> Response:
    """The relic's HTML as text."""
    config = request_config(request)
    relic = store.get_for_owner(config.db_path, user["username"], relic_id) if config.relics.enabled else None
    return source_page(store.read_document(config.db_path, relic.id) if relic else None)


@router.post("/relics/{relic_id}/share")
async def relic_share_make(
    relic_id: str, request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
) -> Response:
    """Share the version ``digest`` names: ``{"digest", "version": "this" | "later", "days": 7 | 30 | null}``.

    A relic already shared keeps its link and takes the new choices.
    """
    config = request_config(request)
    if not config.relics.enabled or not store.valid_id(relic_id):
        return not_found()
    asked = _share_choices(await _body(request))
    if asked is None:
        return refusal(400, "bad_request", "That is not a way to share a relic.")
    return await asyncio.to_thread(_make_share, config, user["username"], relic_id, *asked)


async def _body(request: Request) -> bytes:
    try:
        return await read_bounded_body(request, _MAX_SHARE_BODY)
    except BodyError:
        return b""


def _share_choices(body: bytes) -> tuple[str, bool, int | None] | None:
    try:
        sent = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(sent, dict) or sent.keys() != {"digest", "version", "days"}:
        return None
    digest, version, days = sent["digest"], sent["version"], sent["days"]
    if not isinstance(digest, str) or not isinstance(version, str) or version not in _VERSIONS:
        return None
    if type(days) not in (int, type(None)) or days not in store.SHARE_DAYS:
        return None
    return digest, _VERSIONS[version], days


def _make_share(config, user_id: str, relic_id: str, digest: str, follows: bool, days: int | None) -> Response:
    if secret_links.link_origin(config) is None:
        return refusal(409, "no_address", "This server has no web address for a link to open.")
    try:
        with get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            store.share(conn, config.db_path, user_id, relic_id, digest=digest, follows=follows, days=days, via="web",
                        readers=(), by_link=True, together=False)
    except store.RelicError as exc:
        if exc.reason == "not_found":
            return not_found()
        return refusal(409, exc.reason, _CANNOT_SHARE[exc.reason])
    store.drop_old_copies(config.db_path, relic_id)
    logger.info("relic %s: shared in Files", relic_id)
    return _share_state(config, user_id, relic_id)


@router.delete("/relics/{relic_id}/share")
async def relic_unshare(
    relic_id: str, request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
) -> Response:
    config = request_config(request)
    if not config.relics.enabled or not store.valid_id(relic_id) or not await asyncio.to_thread(
        store.unshare, config.db_path, user["username"], relic_id,
    ):
        return not_found()
    logger.info("relic %s: no longer shared", relic_id)
    return Response(status_code=204, headers=NO_STORE)
