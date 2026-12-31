"""Sites a user's own chats may reach: what the user asks for, and what an admin decides.

A user files, withdraws and removes for themselves, taken from the session. Approving,
denying and revoking for somebody else sit behind `require_admin`, which is the only
check on who decides: `rooms.network_decisions` makes none.

Bodies are read bounded and parsed by hand, since a framework validation error echoes
its input. No log line and no refusal names a site, a reason or a note: a chat request's
are a model's words. The admin page shows its reason with undrawn characters spelled out.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from istota import db, doctor
from istota.groups.policy import user_label
from istota.lib.visible_text import visible_line
from istota.rooms import egress, network_decisions, network_requests
from istota.webui.router_stubs import require_auth, verify_origin
from istota.webui.settings_http import (
    NO_STORE, not_found, parse_id, read_string_body, refusal, request_config,
)

logger = logging.getLogger(__name__)

router = APIRouter()

#: How long a denial stays on the user's own card.
DENIED_SHOWN_DAYS = 30

#: What is wrong with the host itself. Every other refusal is a state that can change.
_BAD_HOST = frozenset({"invalid_host", "not_a_public_host", "own_host"})


def require_admin(request: Request, user: dict = Depends(require_auth)) -> dict:
    # The host overrides this with its web admin gate, including local mode.
    config = getattr(request.app.state, "istota_config", None)
    if config is None or not config.is_named_admin(user["username"]):
        raise HTTPException(403, "admin only")
    return user


async def _answer(config, work) -> JSONResponse:
    """`work(conn)` in one transaction, its result as the answer. A refusal is raised,
    so nothing `work` wrote before it is committed."""
    def run():
        with db.get_db(Path(config.db_path)) as conn:
            return work(conn)

    try:
        result = await asyncio.to_thread(run)
    except LookupError:
        return not_found()
    except network_decisions.AlreadyDecided:
        return refusal(409, "already_decided", "This request is no longer waiting.")
    except network_requests.RequestRefused as exc:
        if exc.reason in _BAD_HOST:
            return refusal(400, exc.reason, str(exc), "host")
        return refusal(409, exc.reason, str(exc))
    except egress.EntryRefused as exc:
        return refusal(400, "invalid_host", str(exc))
    except sqlite3.Error as exc:
        logger.error("network_request_web failed: %s", type(exc).__name__)
        return refusal(500, "error", "Something went wrong. Try again.")
    return JSONResponse(result, headers=NO_STORE)


# ---------------------------------------------------------------------------
# The user's own
# ---------------------------------------------------------------------------


@router.get("/settings/chat-network")
async def settings_chat_network(request: Request, user: dict = Depends(require_auth)):
    user_id = user["username"]

    def work(conn):
        requests = network_requests.list_for_user(conn, user_id)
        since = db.iso_utc_days_ago(DENIED_SHOWN_DAYS)
        return {
            "approved": [
                {"host": grant["host"], "approved_at": grant["decided_at"]}
                for grant in network_decisions.list_grants(conn, user_id)
            ],
            "pending": [
                {key: item[key] for key in ("id", "host", "reason", "created_at")}
                for item in requests if item["status"] == "pending"
            ],
            "denied": [
                {key: item[key] for key in ("id", "host", "note", "decided_at")}
                for item in requests if item["status"] == "denied" and item["decided_at"] >= since
            ],
        }

    return await _answer(request_config(request), work)


@router.post("/settings/chat-network/requests")
async def settings_chat_network_ask(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = request_config(request)
    body = await read_string_body(request, {"host", "reason"})
    if isinstance(body, JSONResponse):
        return body

    def work(conn):
        _row, new = network_requests.create(
            conn, config, user["username"], body["host"], body["reason"], via="web")
        return {"ok": True, "status": "requested" if new else "already_requested"}

    return await _answer(config, work)


@router.post("/settings/chat-network/requests/{request_id}/withdraw")
async def settings_chat_network_withdraw(
    request_id: str, request: Request,
    user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    user_id, parsed = user["username"], parse_id(request_id)
    if parsed is None:
        return not_found()

    def work(conn):
        if not network_requests.withdraw(conn, user_id, parsed):
            row = network_requests.get(conn, parsed)
            if row is None or row["user_id"] != user_id:
                raise LookupError
            raise network_decisions.AlreadyDecided
        return {"ok": True}

    return await _answer(request_config(request), work)


@router.post("/settings/chat-network/remove")
async def settings_chat_network_remove(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = request_config(request)
    body = await read_string_body(request, {"host"})
    if isinstance(body, JSONResponse):
        return body
    user_id = user["username"]
    return await _answer(config, lambda conn: _revoke(conn, config, user_id, body["host"], by=user_id))


def _revoke(conn, config, user_id: str, host: str, *, by: str) -> dict:
    if not network_decisions.revoke(conn, config, user_id, host, by=by):
        raise LookupError
    return {"ok": True}


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------


@router.get("/admin/network")
async def admin_network(request: Request, _admin: dict = Depends(require_admin)):
    config = request_config(request)

    def person(user_id: str | None) -> dict | None:
        return user_label(config, user_id) if user_id else None

    def work(conn):
        approved = [
            {
                "user": person(grant["user_id"]), "host": grant["host"],
                "reason": visible_line(grant["reason"] or ""),
                "approved_by": person(grant["decided_by"]), "approved_at": grant["decided_at"],
            }
            for grant in network_decisions.list_grants(conn)
        ]
        decided = [
            {
                **_request_view(item, person), "status": item["status"], "note": item["note"],
                "decided_by": person(item["decided_by"]), "decided_at": item["decided_at"],
            }
            for item in network_requests.list_decided(conn)
        ]
        return {
            "programs_limited": _programs_limited(config),
            "pending": _pending(conn, person), "approved": approved, "decided": decided,
        }

    return await _answer(config, work)


def _request_view(item: dict, person) -> dict:
    return {
        "id": item["id"], "user": person(item["user_id"]), "host": item["host"],
        "reason": visible_line(item["reason"]), "created_via": item["created_via"],
        "created_at": item["created_at"],
    }


def _pending(conn, person) -> list[dict]:
    """What waits, with what an admin should know before answering. Only whether there is
    a credential for the site is said, never its name."""
    waiting = network_requests.list_pending(conn)
    asked, stored = {}, {}
    for user_id in {item["user_id"] for item in waiting}:
        asked[user_id] = network_requests.list_for_user(conn, user_id)
        stored[user_id] = {
            host for hosts in egress.offered_credentials(conn, user_id).values() for host in hosts}
    return [
        {
            **_request_view(item, person),
            "has_credential": item["host"] in stored[item["user_id"]],
            "earlier_denials": [
                {
                    "decided_by": person(earlier["decided_by"]),
                    "decided_at": earlier["decided_at"], "note": earlier["note"],
                }
                for earlier in asked[item["user_id"]]
                if earlier["status"] == "denied" and earlier["host"] == item["host"]
            ],
        }
        for item in waiting
    ]


def _programs_limited(config) -> bool:
    """Whether a decision here changes anything: a task's proxy runs only with both on,
    and holds a program only where the daemon could build the sandbox."""
    security = config.security
    return bool(
        security.sandbox_enabled and security.network.enabled
        and doctor.daemon_sandbox_verdict(config) is not False
    )


async def _decide(request: Request, request_id: str, admin: dict, decision) -> JSONResponse:
    config, parsed = request_config(request), parse_id(request_id)
    if parsed is None:
        return not_found()
    body = await read_string_body(request, {"note"})
    if isinstance(body, JSONResponse):
        return body

    def work(conn):
        decision(conn, config, parsed, admin_id=admin["username"], note=body["note"])
        return {"ok": True}

    return await _answer(config, work)


@router.post("/admin/network/requests/{request_id}/approve")
async def admin_network_approve(
    request_id: str, request: Request,
    admin: dict = Depends(require_admin), _csrf: None = Depends(verify_origin),
):
    return await _decide(request, request_id, admin, network_decisions.approve)


@router.post("/admin/network/requests/{request_id}/deny")
async def admin_network_deny(
    request_id: str, request: Request,
    admin: dict = Depends(require_admin), _csrf: None = Depends(verify_origin),
):
    return await _decide(request, request_id, admin, network_decisions.deny)


@router.post("/admin/network/revoke")
async def admin_network_revoke(
    request: Request, admin: dict = Depends(require_admin), _csrf: None = Depends(verify_origin),
):
    config = request_config(request)
    body = await read_string_body(request, {"user_id", "host"})
    if isinstance(body, JSONResponse):
        return body
    return await _answer(config, lambda conn: _revoke(
        conn, config, body["user_id"], body["host"], by=admin["username"]))
