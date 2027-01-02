"""Settings > Preferences, Reading: how the signed-in user reads text, on every device.

Own row only: the user is the session's and no parameter names one. No row means the
defaults, and a stored value that no list has reads as the default. A change may name some
of the fields; the others keep their values, so two that cross both survive.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from istota import db
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import require_auth, verify_origin
from istota.webui.settings_http import NO_STORE, refusal, request_config

logger = logging.getLogger(__name__)

router = APIRouter()

_MAX_BODY_BYTES = 1024

# `web/src/lib/reading/preferences.svelte.ts` has the same values and what each one sets.
CHOICES: dict[str, tuple[str | int, ...]] = {
    "font": ("system", "serif", "monospace"),
    "size_percent": (90, 100, 110, 120, 135, 150),
    "spacing": ("tight", "normal", "loose"),
    "width": ("narrow", "normal", "wide", "full"),
}
DEFAULTS: dict[str, str | int] = {
    "font": "system", "size_percent": 100, "spacing": "normal", "width": "normal",
}


def _allowed(field: str, value: object) -> bool:
    """By type as well, since True and 1.0 are equal to 1."""
    return any(type(value) is type(choice) and value == choice for choice in CHOICES[field])


def load_prefs(conn: sqlite3.Connection, user_id: str) -> dict[str, str | int]:
    row = conn.execute(
        "SELECT font, size_percent, spacing, width FROM reading_prefs WHERE user_id = ?", (user_id,),
    ).fetchone()
    if row is None:
        return dict(DEFAULTS)
    return {field: row[field] if _allowed(field, row[field]) else default
            for field, default in DEFAULTS.items()}


def save_prefs(conn: sqlite3.Connection, user_id: str, changes: dict) -> dict[str, str | int]:
    """Write the named fields, which `_changes` has checked, and answer the whole record."""
    fields = [field for field in CHOICES if field in changes]
    conn.execute(
        f"INSERT INTO reading_prefs (user_id, {', '.join(fields)}) "
        f"VALUES (?, {', '.join('?' for _ in fields)}) "
        f"ON CONFLICT(user_id) DO UPDATE SET "
        f"{', '.join(f'{field} = excluded.{field}' for field in fields)}, updated_at = datetime('now')",
        (user_id, *(changes[field] for field in fields)),
    )
    return load_prefs(conn, user_id)


def prefs_or_defaults(db_path: Path | str | None, user_id: str) -> dict[str, str | int]:
    """The stored preferences, and the defaults where they cannot be read: no page is
    worth refusing over a font."""
    try:
        with db.get_db_if_present(db_path) as conn:
            return dict(DEFAULTS) if conn is None else load_prefs(conn, user_id)
    except (sqlite3.Error, OSError) as exc:
        logger.warning("reading_prefs_unreadable: %s", type(exc).__name__)
        return dict(DEFAULTS)


async def _changes(request: Request) -> dict | JSONResponse:
    """The fields to change, or a refusal that repeats nothing it was sent."""
    try:
        body = json.loads(await read_bounded_body(request, _MAX_BODY_BYTES))
    except BodyError as exc:
        return refusal(exc.status, "invalid_body", "That request is too large.")
    except (ValueError, RecursionError):
        return refusal(400, "invalid_body", "The request body is not JSON.")
    if not isinstance(body, dict) or not body or set(body) - set(CHOICES):
        return refusal(400, "invalid_body", f"Send one or more of these fields: {', '.join(CHOICES)}")
    for field, value in body.items():
        if not _allowed(field, value):
            choices = ", ".join(str(choice) for choice in CHOICES[field])
            return refusal(400, "invalid_field", f"{field} must be one of: {choices}", field)
    return body


@router.get("/settings/reading")
async def reading_get(request: Request, user: dict = Depends(require_auth)):
    config = request_config(request)
    prefs = await asyncio.to_thread(prefs_or_defaults, config.db_path, user["username"])
    return JSONResponse(prefs, headers=NO_STORE)


@router.put("/settings/reading", dependencies=[Depends(verify_origin)])
async def reading_put(request: Request, user: dict = Depends(require_auth)):
    config = request_config(request)
    changes = await _changes(request)
    if isinstance(changes, JSONResponse):
        return changes

    def work() -> JSONResponse:
        try:
            with db.get_db(config.db_path) as conn:
                return JSONResponse(save_prefs(conn, user["username"], changes), headers=NO_STORE)
        except (sqlite3.Error, OSError) as exc:
            logger.error("reading_prefs_unwritable: %s", type(exc).__name__)
            return refusal(500, "error", "Something went wrong. Try again.")

    return await asyncio.to_thread(work)
