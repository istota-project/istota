"""Settings > Email > Aliases: a user's own alias addresses and the mail filed under them.

Own rows only, an admin's too: the user is the session's, no parameter names one, and
another user's id is the same 404 as a missing one. Every route refuses with catch-all
mode off, as every other surface does. No log line carries an address, a label or a mail.

What is read here was written by whoever has the address. It leaves as JSON text, a
listing carries none of it but the sender domains, and Istota's own sign-in mail is
counted and withheld. ``links`` is the bell's link, whose path can hold no query.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse

from istota import db
from istota.credentials.names import generated_entry_names
from istota.mail import aliases
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import require_auth, verify_origin
from istota.webui.settings_http import NO_STORE, not_found, parse_id, refusal, request_config

logger = logging.getLogger(__name__)

router = APIRouter()
links = APIRouter()

_MAX_BODY_BYTES = 8 * 1024
_MAX_DOMAINS = 20
_MESSAGES_PER_PAGE = 20
# Reading the text out of a hostile page can take a second or two, so a page of
# messages ends early once this is spent. The next one goes on from there.
_READ_SECONDS = 2.0

_REFUSED = {
    "catchall_off": (409, "catch-all mode is off"),
    "limit": (409, "You have as many aliases as this server allows. Turn one off first."),
    "feed_gone": (
        409, "The feeds this address was for have been removed. Make a new one in the Feeds settings."),
    "signup_alias": (
        409, "This address belongs to a stored credential. Remove the credential to turn it off."),
}


def _row(alias: aliases.Alias, domains: dict[int, list[str]]) -> dict:
    senders = domains.get(alias.id, [])
    return {
        "id": alias.id, "alias": alias.alias, "label": alias.label, "service": alias.service,
        "purpose": alias.purpose, "status": alias.status, "created_at": alias.created_at,
        "last_received_at": alias.last_received_at, "received_count": alias.received_count,
        "sender_domains": senders[:_MAX_DOMAINS], "sender_domain_count": len(senders),
        "credential": (
            generated_entry_names(alias.service)[0] if alias.purpose == "signup" else None),
    }


def _list(conn, config, user_id: str) -> dict:
    domains = aliases.sender_domains(conn, user_id)
    return {
        "aliases": [_row(alias, domains) for alias in aliases.list_aliases(conn, user_id)],
        "send_as": config.email.send_as,
    }


def _make(conn, config, user_id: str, body: dict) -> dict | JSONResponse:
    label, notify = body.get("label"), body.get("notify")
    if not isinstance(label, str) or not label.strip():
        return refusal(400, "invalid", "Say what the address is for.", "label")
    if len(label) > aliases.LABEL_MAX_CHARS:
        return refusal(
            400, "invalid", f"Use at most {aliases.LABEL_MAX_CHARS} characters.", "label")
    if not isinstance(notify, bool):
        return refusal(400, "invalid", "Say whether to tell you of mail.", "notify")
    alias = aliases.mint_alias(
        conn, config, user_id, aliases.service_for_label(label),
        purpose="notify" if notify else "discard", label=label,
    )
    return {"alias": _row(alias, {})}


def _turn(conn, config, user_id: str, alias_id: int, on: bool) -> dict | None:
    if on:
        aliases.restore_alias(conn, config, user_id, alias_id)
    else:
        aliases.revoke_alias(conn, user_id, alias_id)
    alias = aliases.get_own_alias_by_id(conn, user_id, alias_id)
    return {"alias": _row(alias, aliases.sender_domains(conn, user_id))} if alias else None


def _messages(conn, config, user_id: str, alias_id: int, before: int | None) -> dict | None:
    if aliases.get_own_alias_by_id(conn, user_id, alias_id) is None:
        return None
    found = aliases.list_messages(
        conn, user_id, alias_id, limit=_MESSAGES_PER_PAGE + 1, before=before)
    older = len(found) > _MESSAGES_PER_PAGE
    readable = {m.id for m in aliases.without_sign_in_mail(conn, found)}
    shown, withheld, last = [], 0, None
    stop_at = time.monotonic() + _READ_SECONDS
    for message in found[:_MESSAGES_PER_PAGE]:
        if shown and time.monotonic() >= stop_at:
            older = True
            break
        last = message.id
        if message.id not in readable:
            withheld += 1
            continue
        shown.append({
            "id": message.id, "received_at": message.received_at,
            "sender": message.sender_email, "subject": message.subject,
            "body": None if message.body is None else aliases.message_text(message.body),
            "body_expired": message.body_blanked_at is not None,
        })
    return {"messages": shown, "sign_in_mail_withheld": withheld, "before": last if older else None}


def _answer(work, config, user_id: str, *args) -> JSONResponse:
    try:
        aliases.require_catchall(config)
        with db.get_db(Path(config.db_path)) as conn:
            result = work(conn, config, user_id, *args)
    except aliases.AliasRefused as exc:
        status, detail = _REFUSED.get(exc.reason, (400, "Something went wrong. Try again."))
        return refusal(status, exc.reason, detail)
    except sqlite3.Error as exc:
        logger.error("alias request failed: %s", type(exc).__name__)
        return refusal(500, "error", "Something went wrong. Try again.")
    if result is None:
        return not_found()
    if isinstance(result, JSONResponse):
        return result
    return JSONResponse(result, headers=NO_STORE)


async def _own(work, request: Request, user: dict, alias_id: str, *args) -> JSONResponse:
    parsed = parse_id(alias_id)
    if parsed is None:
        return not_found()
    config = request_config(request)
    return await asyncio.to_thread(_answer, work, config, user["username"], parsed, *args)


@router.get("/settings/aliases")
async def alias_list(request: Request, user: dict = Depends(require_auth)):
    return await asyncio.to_thread(_answer, _list, request_config(request), user["username"])


@router.post("/settings/aliases")
async def alias_make(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = request_config(request)
    try:
        body = json.loads(await read_bounded_body(request, _MAX_BODY_BYTES))
    except BodyError as exc:
        if exc.status == 413:
            return refusal(413, "too_large", "That is too long.")
        return refusal(exc.status, "invalid_body", "The request could not be read.")
    except (ValueError, RecursionError):
        return refusal(400, "invalid_body", "The request body is not JSON.")
    if not isinstance(body, dict):
        return refusal(400, "invalid_body", "The request body is not an object.")
    answer = await asyncio.to_thread(_answer, _make, config, user["username"], body)
    if answer.status_code == 200:
        logger.info("alias_web operation=make user=%s", user["username"])
    return answer


@router.get("/settings/aliases/{alias_id}/messages")
async def alias_messages(
    alias_id: str, request: Request, before: str | None = None,
    user: dict = Depends(require_auth),
):
    cursor = None if before is None else parse_id(before)
    if before is not None and cursor is None:
        return not_found()
    return await _own(_messages, request, user, alias_id, cursor)


async def _switch(request: Request, user: dict, alias_id: str, on: bool) -> JSONResponse:
    answer = await _own(_turn, request, user, alias_id, on)
    if answer.status_code == 200:
        logger.info("alias_web operation=%s user=%s alias_id=%s",
                    "restore" if on else "revoke", user["username"], alias_id)
    return answer


@router.post("/settings/aliases/{alias_id}/revoke")
async def alias_revoke(
    alias_id: str, request: Request, user: dict = Depends(require_auth),
    _csrf: None = Depends(verify_origin),
):
    return await _switch(request, user, alias_id, False)


@router.post("/settings/aliases/{alias_id}/restore")
async def alias_restore(
    alias_id: str, request: Request, user: dict = Depends(require_auth),
    _csrf: None = Depends(verify_origin),
):
    return await _switch(request, user, alias_id, True)


@links.get("/settings/email/open/{alias_id}")
async def alias_open(alias_id: str):
    """Says nothing of whose alias it is, so it asks no session: the page does, and
    leaves an id that is not among the user's own."""
    parsed = parse_id(alias_id)
    page = "/istota/settings/email"
    return RedirectResponse(page if parsed is None else f"{page}?alias={parsed}", status_code=302)
