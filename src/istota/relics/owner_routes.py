"""What Files > Relics calls (``/istota/api/relics``): the list, removing a relic or a device, the link for a
new one, and sharing.

Every route is the signed-in user's own and takes no user. The list also has what
others shared with them, which nothing here changes. A relic that is
somebody else's, one that does not exist and every relic while
``[relics] enabled`` is off get one 404.

A device link made here is the owner's own click, so it names no task and says
nothing about other work. Its address is in the answer and nowhere else, and it
is a one-use link like any other: the same cap, the same lifetime, and a new one
ends the last for the same relic.

Sharing here is the owner's own click too, held to the version the dialog showed
by its digest. Whom the owner may name is asked again in the share's own
transaction. The address of a public link is in the answers of the share's own
route and never in the list.

`link_would_be_dead` is a stub `webui/app.py` overrides; `require_auth` and
`verify_origin` are the ones every module router shares.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from istota.config import is_loopback_hostname
from istota.db import get_db
from istota.i18n.languages import language_for
from istota.lib.date_parse import iso_utc
from istota.relics import audience, sharing, store
from istota.relics.routes import address, listed_share
from istota.relics.share_routes import source_page
from istota.webui import secret_links
from istota.webui.origin import external_origin
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import require_auth, verify_origin
from istota.webui.settings_http import NO_STORE, not_found, parse_id, refusal, request_config

logger = logging.getLogger("istota.relics.owner_routes")

router = APIRouter()

_NO_ADDRESS = "This server has no web address for a link to open."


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
    if share is None:
        return None
    with get_db(config.db_path) as conn:
        return sharing.described(conn, config, share, relic.digest)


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
    with get_db(config.db_path) as conn:
        shared = [listed_share(config, share) for share in store.shared_with(conn, config, user["username"])]
    return JSONResponse({"max_devices": store.MAX_DEVICES, "relics": relics, "shared_with_you": shared},
                        headers=NO_STORE)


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
            return refusal(409, "no_address", _NO_ADDRESS)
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
_ENTRIES = {"apart": False, "together": True}
_MAX_SHARE_BODY = 16 * 1024
_CANNOT_SHARE = {
    "changed": "This relic was saved again while you were looking at it. Look at it again, then share it.",
    "missing": "This relic's file is gone. Ask for it to be saved again.",
    "no_key": "This server has no key to keep the link with. Ask whoever runs it.",
    "no_audience": "Pick somebody to share it with, or let anyone with the link open it.",
    "too_many_readers": f"A relic can be shared with {store.MAX_READERS} people and groups at most.",
    "unknown_reader": "Somebody you picked can no longer be added. Look at the list again.",
}


@dataclass(frozen=True)
class _Choices:
    """What one press of Share asks for: the version, how long, and the whole audience."""

    digest: str
    follows: bool
    days: int | None
    by_link: bool
    readers: tuple[store.Reader, ...]
    together: bool


@router.get("/relics/{relic_id}/share")
async def relic_share(relic_id: str, request: Request, user: dict = Depends(require_auth)) -> Response:
    """The version the relic has now, for a person to look at, its share with the addresses, and whom to share with."""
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
    with get_db(config.db_path) as conn:
        described = share and {
            **sharing.described(conn, config, share, digest), "digest": share.digest,
            "address": sharing.address_of(config, share),
        }
        options = _options(conn, config, user_id)
    origin = secret_links.link_origin(config)
    return JSONResponse({
        "digest": digest, "share": described, "options": options,
        "page_address": f"{origin}{address(relic_id)}" if origin else None,
        "this_computer_only": is_loopback_hostname(external_origin(config)[0]),
    }, headers=NO_STORE)


def _options(conn: sqlite3.Connection, config, user_id: str) -> dict:
    offered: dict[str, list[dict]] = {"user": [], "group": []}
    for reader in audience.options(conn, config, user_id):
        offered[reader.kind].append({"id": reader.name, "label": audience.label(conn, config, reader)})
    for listed in offered.values():
        listed.sort(key=lambda option: (option["label"].casefold(), option["id"]))
    return {"users": offered["user"], "groups": offered["group"]}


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
    """Share the version ``digest`` names: ``{"digest", "version": "this" | "later", "days": 7 | 30 | null,
    "link": bool, "users": [id], "groups": [id], "entries": "apart" | "together"}``.

    Every field is required, so a page from before one of them was added shares
    nothing. A relic already shared takes the new choices, the audience whole.
    """
    config = request_config(request)
    if not config.relics.enabled or not store.valid_id(relic_id):
        return not_found()
    asked = _share_choices(await _body(request))
    if asked is None:
        return refusal(400, "bad_request", "That is not a way to share a relic.")
    return await asyncio.to_thread(_make_share, config, user["username"], relic_id, asked)


async def _body(request: Request) -> bytes:
    try:
        return await read_bounded_body(request, _MAX_SHARE_BODY)
    except BodyError:
        return b""


def _share_choices(body: bytes) -> _Choices | None:
    try:
        sent = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(sent, dict) or sent.keys() != {
        "digest", "version", "days", "link", "users", "groups", "entries",
    }:
        return None
    digest, version, days, entries = sent["digest"], sent["version"], sent["days"], sent["entries"]
    if not all(isinstance(value, str) for value in (digest, version, entries)):
        return None
    if version not in _VERSIONS or entries not in _ENTRIES:
        return None
    if type(days) not in (int, type(None)) or days not in store.SHARE_DAYS or type(sent["link"]) is not bool:
        return None
    readers: list[store.Reader] = []
    for kind, names in (("user", sent["users"]), ("group", sent["groups"])):
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            return None
        readers += [store.Reader(kind, name) for name in names]
    return _Choices(digest, _VERSIONS[version], days, sent["link"], tuple(readers), _ENTRIES[entries])


def _make_share(config, user_id: str, relic_id: str, asked: _Choices) -> Response:
    if asked.by_link and secret_links.link_origin(config) is None:
        return refusal(409, "no_address", _NO_ADDRESS)
    try:
        with get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if store.get_for_owner(config.db_path, user_id, relic_id) is None:
                return not_found()
            held = store.share_of(config.db_path, user_id, relic_id)
            # An entry that lets nobody in any more may stay, since it is the owner's to take out.
            may_name = {*audience.options(conn, config, user_id), *(held.readers if held else ())}
            if not may_name.issuperset(asked.readers):
                return refusal(409, "unknown_reader", _CANNOT_SHARE["unknown_reader"])
            share, _token = store.share(
                conn, config.db_path, user_id, relic_id, digest=asked.digest, follows=asked.follows, days=asked.days,
                via="web", readers=asked.readers, by_link=asked.by_link, together=asked.together,
            )
    except store.RelicError as exc:
        return refusal(409, exc.reason, _CANNOT_SHARE[exc.reason])
    store.drop_old_copies(config.db_path, relic_id)
    people = sum(reader.kind == "user" for reader in share.readers)
    logger.info("relic %s: shared in Files with %d people, %d groups and %s link",
                relic_id, people, len(share.readers) - people, "a" if share.by_link else "no")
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
