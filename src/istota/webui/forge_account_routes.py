"""Settings > Connections, Git accounts: a user's own account per forge, and the name on their commits.

Own rows only: the user is the session's and no parameter names one. The routes exist for
who can use an account, in tasks or in their devbox; for anybody else each is a 404, asked
on every request and before the body.

A token goes in and never comes out: no answer says what it is or how long it is. Bodies
are read bounded and parsed by hand, because a framework validation error echoes its input.
What may be saved is decided in ``credentials/forge_accounts.py`` alone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from istota import db
from istota.credentials import forge_accounts, names, store
from istota.credentials.broker.grants import get_grant
from istota.sandbox.developer_scope import Owner, developer_scope
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import require_auth, verify_origin
from istota.webui.settings_http import NO_STORE, request_config

logger = logging.getLogger(__name__)

router = APIRouter()

_MAX_BODY_BYTES = 16 * 1024
_IDENTITY_FIELDS = {"name", "email"}


def _refused(status: int, reason: str, detail: str, field: str | None = None) -> JSONResponse:
    """The mail account routes' shape, which the credential forms on the page read."""
    return JSONResponse({"detail": detail, "field": field, "reason": reason},
                        status_code=status, headers=NO_STORE)


def _not_found() -> JSONResponse:
    return _refused(404, "not_found", "There is no such item.")


def _used_in(config, conn: sqlite3.Connection, user_id: str) -> dict[str, bool] | None:
    """Where this user's accounts are used, or None for a user who has no use for one."""
    if not (config.developer.enabled and config.developer.repos_dir):
        return None
    used_in = {
        "tasks": developer_scope(config, conn, user_id) is not None,
        "devbox": user_id in config.devbox.forge_users,
    }
    return used_in if any(used_in.values()) else None


def _withheld(config, user_id: str) -> str | None:
    return names.vault_isolation_refusal(config, user_id, sandboxed=names.tasks_sandboxed(config))


def _entry(config, conn: sqlite3.Connection, user_id: str, forge: str, account, used_in: dict) -> dict:
    """One forge's row. ``has_grant`` is False only where the missing grant keeps tasks from
    the account, and None where no grant decides: no account, no use in tasks, or no broker."""
    has_grant = None
    if account is not None and used_in["tasks"] and config.security.credential_broker.enabled:
        has_grant = get_grant(conn, user_id, f"forge.{forge}") is not None
    state = "none" if account is None else "connected" if account.readable else "unreadable"
    return {
        "forge": forge, "label": forge_accounts.LABELS[forge], "state": state,
        "url": account.url if account else "",
        "username": account.username if account else "",
        "default_owner": account.default_owner if account else "",
        "reviewer": account.reviewer if account else "",
        "has_grant": has_grant,
        "default_url": forge_accounts.default_address(config, forge),
    }


def _identity(config, conn: sqlite3.Connection, owner: Owner) -> dict | None:
    identity = forge_accounts.commit_identity(config, owner, connection=conn)
    return None if identity is None else {"name": identity.name, "email": identity.email}


# --- the work, each on its own connection and off the event loop ----------------


def _page(config, conn: sqlite3.Connection, user_id: str, used_in: dict) -> dict:
    owner = Owner("user", user_id)
    accounts = forge_accounts.load_accounts(config, owner, connection=conn)
    return {
        "forges": [_entry(config, conn, user_id, forge, accounts.get(forge), used_in)
                   for forge in forge_accounts.CONNECTABLE],
        "identity": _identity(config, conn, owner),
        "used_in": used_in,
        "broker_enabled": bool(config.security.credential_broker.enabled),
        "refusal": _withheld(config, user_id) or "",
    }


def _save_account(config, conn: sqlite3.Connection, user_id: str, used_in: dict, forge: str, body: dict) -> dict:
    owner = Owner("user", user_id)
    forge_accounts.save_account(conn, config, owner, forge, body, actor=user_id)
    account = forge_accounts.load_accounts(config, owner, connection=conn).get(forge)
    return {"account": _entry(config, conn, user_id, forge, account, used_in)}


def _delete_account(config, conn: sqlite3.Connection, user_id: str, used_in: dict, forge: str) -> dict:
    return {"deleted": forge_accounts.delete_account(
        conn, config, Owner("user", user_id), forge, actor=user_id)}


def _save_identity(config, conn: sqlite3.Connection, user_id: str, used_in: dict, body: dict) -> dict:
    if set(body) - _IDENTITY_FIELDS:
        raise forge_accounts.ForgeAccountError("unknown_field", "Use only these fields: name, email")
    owner = Owner("user", user_id)
    forge_accounts.save_identity(conn, owner, body.get("name"), body.get("email"), actor=user_id)
    return {"identity": _identity(config, conn, owner)}


def _delete_identity(config, conn: sqlite3.Connection, user_id: str, used_in: dict) -> dict:
    return {"deleted": forge_accounts.delete_identity(conn, Owner("user", user_id))}


def _answer(work, config, user_id: str, *args) -> JSONResponse:
    try:
        with db.get_db(config.db_path) as conn:
            used_in = _used_in(config, conn, user_id)
            if used_in is None:
                return _not_found()
            result = work(config, conn, user_id, used_in, *args)
    except forge_accounts.ForgeAccountError as exc:
        return _refused(404 if exc.reason == "unknown_forge" else 400, exc.reason, str(exc), exc.field)
    except (store.SecretKeyMissingError, store.SecretKeyTooWeakError):
        return _refused(503, "no_master_key", "The credential store is not configured")
    except Exception as exc:  # noqa: BLE001 - its text can hold what was submitted
        logger.error("forge account request failed: %s", type(exc).__name__)
        return _refused(500, "error", "That could not be done.")
    return JSONResponse(result, headers=NO_STORE)


def _write_refusal(config, user_id: str) -> JSONResponse | None:
    with db.get_db(config.db_path) as conn:
        if _used_in(config, conn, user_id) is None:
            return _not_found()
    withheld = _withheld(config, user_id)
    return _refused(403, "isolation", withheld) if withheld else None


async def _read_body(request: Request) -> dict | JSONResponse:
    try:
        body = json.loads(await read_bounded_body(request, _MAX_BODY_BYTES))
    except BodyError as exc:
        if exc.status == 413:
            return _refused(413, "too_large", "That is too long.")
        return _refused(exc.status, "invalid_body", "The request could not be read.")
    except (ValueError, RecursionError):
        return _refused(400, "invalid_body", "The request body is not JSON.")
    if not isinstance(body, dict):
        return _refused(400, "invalid_body", "The request body is not an object.")
    return body


async def _write(request: Request, user: dict, work, *args, reads_body: bool = False) -> JSONResponse:
    config = request_config(request)
    user_id = user["username"]
    refusal = await asyncio.to_thread(_write_refusal, config, user_id)
    if refusal is not None:
        return refusal
    if reads_body:
        body = await _read_body(request)
        if isinstance(body, JSONResponse):
            return body
        args = (*args, body)
    return await asyncio.to_thread(_answer, work, config, user_id, *args)


# --- routes ---------------------------------------------------------------------


@router.get("/settings/forge-accounts")
async def forge_accounts_page(request: Request, user: dict = Depends(require_auth)):
    return await asyncio.to_thread(_answer, _page, request_config(request), user["username"])


# Ahead of `/{forge}`, which would take `identity` for a forge.
@router.put("/settings/forge-accounts/identity")
async def forge_accounts_identity_save(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    return await _write(request, user, _save_identity, reads_body=True)


@router.delete("/settings/forge-accounts/identity")
async def forge_accounts_identity_delete(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    return await _write(request, user, _delete_identity)


@router.put("/settings/forge-accounts/{forge}")
async def forge_account_save(
    forge: str, request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    return await _write(request, user, _save_account, forge, reads_body=True)


@router.delete("/settings/forge-accounts/{forge}")
async def forge_account_delete(
    forge: str, request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    return await _write(request, user, _delete_account, forge)
