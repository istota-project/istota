"""What the per-user settings routers share: the refusal shape, the id parser, the body of
strings, the config.

A refusal carries fixed text and never echoes a body, because a validation error echoes
its input and what a task wrote can carry data.
"""

from __future__ import annotations

import json
import logging

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from istota.webui.request_guards import BodyError, read_bounded_body

logger = logging.getLogger(__name__)

NO_STORE = {"Cache-Control": "no-store"}
_MAX_ID_DIGITS = 18
MAX_BODY_BYTES = 8 * 1024


def refusal(
    status: int, error: str, detail: str, field: str | None = None, *, state: str | None = None,
) -> JSONResponse:
    body = {"error": error, "detail": detail, "field": field}
    if state is not None:
        body["state"] = state
    return JSONResponse(body, status_code=status, headers=NO_STORE)


def not_found() -> JSONResponse:
    return refusal(404, "not_found", "There is no such item.")


def request_config(request: Request):
    config = getattr(request.app.state, "istota_config", None)
    if config is None or not getattr(config, "db_path", None):
        raise HTTPException(503, "Config not loaded")
    return config


def parse_id(text: str) -> int | None:
    """A row id from a path, or None. Taken as text, since a typed path parameter's
    validation error echoes what it was sent. Bounded, or SQLite cannot bind it."""
    if text.isascii() and text.isdigit() and len(text) <= _MAX_ID_DIGITS:
        return int(text)
    return None


async def read_string_body(request: Request, fields: set[str]) -> dict | JSONResponse:
    """The body as exactly these string fields, or a refusal that echoes none of it."""
    try:
        raw = await read_bounded_body(request, MAX_BODY_BYTES)
        body = json.loads(raw)
    except BodyError as exc:
        return refusal(exc.status, "invalid_body", "That request is too large.")
    except (ValueError, UnicodeDecodeError, RecursionError):
        return refusal(400, "invalid_body", "The request body is not JSON.")
    if not isinstance(body, dict) or set(body) != fields:
        return refusal(400, "invalid_body", "The request does not have the expected fields.")
    if not all(isinstance(value, str) and _is_text(value) for value in body.values()):
        return refusal(400, "invalid_body", "The request does not have the expected fields.")
    return body


def _is_text(value: str) -> bool:
    """False for half a surrogate pair, which JSON can spell and SQLite cannot store."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def offered_credentials(config, conn, user_id: str) -> list[dict] | None:
    """The stored credentials this user could approve for a job or an assignment, name
    and sites, never a value. None with the broker off, where no approval is checked."""
    from istota.rooms import egress

    if not config.security.credential_broker.enabled:
        return None
    return [
        {"name": name, "hosts": hosts}
        for name, hosts in egress.offered_credentials(conn, user_id).items()
    ]


def usable_external_skills(config, user_id: str) -> dict:
    """The `external` skills this user could use at all, name to metadata."""
    from istota.skills._loader import usable_external_skills as usable

    try:
        return usable(config, user_id)
    except Exception as exc:  # noqa: BLE001 — a page with no skills to offer still works
        logger.warning("egress_skills_unavailable: %s", type(exc).__name__)
        return {}
