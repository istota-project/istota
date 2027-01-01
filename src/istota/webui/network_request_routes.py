"""Sites a user's own chats may reach, and the sites an admin allowed or blocked.

A user files, withdraws and removes for themselves, taken from the session. Everything
that decides for somebody else sits behind `require_admin`, which is the only check on
who decides: `rooms.network_decisions` makes none.

`sites` is one list of two stores, one user's allow being a chat approval and the rest
rows of `site_rules`. `/admin/network/sites/remove` takes what a row says and picks the
store, so that the page need not know there are two. A user's own card says that a block
covers their site, and never whose block it is, what it names or its note.

Bodies are read bounded and parsed by hand, since a framework validation error echoes
its input. No log line names a site, a reason or a note: a chat request's are a model's
words. No refusal does either, but that an admin is told which block is in the way. The
admin page shows a request's reason with undrawn characters spelled out.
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
from istota.groups.system import account_ids
from istota.lib.visible_text import visible_line
from istota.rooms import egress, network_decisions, network_requests, site_rules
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
        blocked = site_rules.read(conn, user_id).blocked
        requests = network_requests.list_for_user(conn, user_id)
        since = db.iso_utc_days_ago(DENIED_SHOWN_DAYS)
        return {
            "approved": [
                {
                    "host": grant["host"], "approved_at": grant["decided_at"],
                    "blocked": site_rules.blocking(blocked, grant["host"]) is not None,
                }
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
            "sites": _sites(conn, person),
            "users": sorted(
                (user_label(config, user_id) for user_id in _user_ids(conn, config)),
                key=lambda user: (user["display_name"].casefold(), user["user_id"]),
            ),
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


def _sites(conn, person) -> list[dict]:
    """Every allow and block, the newest first. An allow says which block is over it: for
    everyone only one that is for everyone, since past another it still holds for the rest."""
    rules = site_rules.list_rules(conn)
    blocks: dict[str, set[str]] = {"": set()}
    for rule in rules:
        if rule["rule"] == "block":
            blocks.setdefault(rule["user_id"], set()).add(rule["host"])
    grants = [
        {
            "host": grant["host"], "user_id": grant["user_id"], "rule": "allow",
            "note": grant["note"] or "", "set_by": grant["decided_by"], "set_at": grant["decided_at"],
        }
        for grant in network_decisions.list_grants(conn)
    ]
    return [
        {
            "host": item["host"], "rule": item["rule"], "user": person(item["user_id"]),
            "note": item["note"], "set_by": person(item["set_by"]), "set_at": item["set_at"],
            "blocked_by": site_rules.blocking(
                blocks[""] | blocks.get(item["user_id"], set()), item["host"],
            ) if item["rule"] == "allow" else None,
        }
        for item in sorted([*rules, *grants], key=lambda item: item["set_at"] or "", reverse=True)
    ]


def _user_ids(conn, config) -> set[str]:
    """Whom a rule can be for. Somebody whose sign-in is disabled too, since their jobs go
    on, and the one local user, who may have no account."""
    local = {config.local_user_id} if config.web.has_method("none") else set()
    return account_ids(conn, config) | local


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


async def _site_body(request: Request, *more: str) -> dict | JSONResponse:
    """`host`, `rule`, `user_id` (empty for everyone) and ``more``, or a refusal."""
    body = await read_string_body(request, {"host", "rule", "user_id", *more})
    if isinstance(body, dict) and body["rule"] not in ("allow", "block"):
        return refusal(400, "invalid_rule", "There is no such rule.", "rule")
    return body


@router.post("/admin/network/sites")
async def admin_network_add_site(
    request: Request, admin: dict = Depends(require_admin), _csrf: None = Depends(verify_origin),
):
    config, body = request_config(request), await _site_body(request, "note")
    if isinstance(body, JSONResponse):
        return body

    def work(conn):
        # Under the lock: a rule for an account that goes now would wait for the next
        # person to get its id.
        network_requests.begin(conn)
        if body["user_id"] and body["user_id"] not in _user_ids(conn, config):
            raise LookupError
        write = network_decisions.allow_site if body["rule"] == "allow" else network_decisions.block_site
        write(
            conn, config, body["host"], admin_id=admin["username"], user_id=body["user_id"],
            note=body["note"])
        return {"ok": True}

    return await _answer(config, work)


@router.post("/admin/network/sites/remove")
async def admin_network_remove_site(
    request: Request, admin: dict = Depends(require_admin), _csrf: None = Depends(verify_origin),
):
    """Take one row of `sites` off, by what the row says. A user that is gone is no
    reason to refuse, or what they left could not be removed."""
    config, body = request_config(request), await _site_body(request)
    if isinstance(body, JSONResponse):
        return body
    host, rule, user_id, by = body["host"], body["rule"], body["user_id"], admin["username"]

    def work(conn):
        if rule == "allow" and user_id:
            return _revoke(conn, config, user_id, host, by=by)
        if not network_decisions.remove_site_rule(conn, host, rule, user_id=user_id, by=by):
            raise LookupError
        return {"ok": True}

    return await _answer(config, work)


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
