"""Admin › Languages: each language's translations of the string catalog, and the admin's hand.

Admin only, on the host's web admin gate. A request names a language and a
template id; the language must be one the operator lists and not English, and
the id must be in the registry, or the answer is 404. An edit goes through
`validate.check`, the rule the translator's output passes, and a refusal is
400 ``{error, code}`` with the code's fixed sentence (`validate.MESSAGES`),
never the submitted text. Writes are the store's own short transactions:
`store_ok(origin="admin")`, `mark_reviewed`, `reject` and `forget`.

No log line carries a translation or the English: the action, the language,
the template id and the admin only.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from istota import db
from istota.groups.routes import require_admin
from istota.i18n import languages, registry, store, validate
from istota.lib.date_parse import iso_utc
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import verify_origin
from istota.webui.settings_http import NO_STORE, request_config

logger = logging.getLogger(__name__)

router = APIRouter()

# A translation may be at most 3 × the English + 40 characters, and the
# longest template is a few hundred; JSON escaping can grow it several-fold.
_MAX_BODY_BYTES = 16 * 1024


def _refusal(status: int, code: str, error: str) -> JSONResponse:
    return JSONResponse({"error": error, "code": code}, status_code=status, headers=NO_STORE)


def _not_found() -> JSONResponse:
    return _refusal(404, "not_found", "There is no such language or string.")


def _language(config, value: str) -> str | None:
    """The normalized tag when the operator lists it and it is not English, else None."""
    if not config.i18n.enabled:
        return None
    try:
        tag = languages.normalize(value)
    except ValueError:
        return None
    if not tag or tag == languages.ENGLISH or tag not in languages.allowed(config):
        return None
    return tag


def _names(tag: str) -> dict:
    locale = languages.babel_locale(tag)
    return {
        "name": locale.get_display_name(languages.ENGLISH) or tag,
        "native_name": locale.get_display_name(locale) or tag,
    }


def _summary(config) -> dict:
    out = []
    with db.get_db(Path(config.db_path)) as conn:
        for tag, users in languages.in_use(conn, config).items():
            counts = store.summary(conn, tag)
            out.append({
                "code": tag,
                **_names(tag),
                "users": len(users),
                "ok": counts["ok"],
                "rejected": counts["rejected"],
                "failed": counts["failed"],
                "pending": counts["pending"],
                "stuck": counts["stuck"],
            })
    return {"enabled": config.i18n.enabled, "languages": out}


def _row_view(template: registry.Template, row: dict | None) -> dict:
    """One template with its row for this language, or the English-only state when there is none."""
    view = {
        "id": template.id,
        "english": template.english,
        "note": template.note,
        "safety": template.safety,
        "protected": list(template.protected),
        "text": None,
        "status": "pending",
        "origin": None,
        "failure": None,
        "failure_message": None,
        "attempts": 0,
        "reviewed_at": None,
        "reviewed_by": None,
        "updated_at": None,
        "stale": False,
    }
    if row is None:
        return view
    failure = row["failure"]
    view.update({
        "text": row["text"],
        "status": row["status"],
        "origin": row["origin"],
        "failure": failure,
        "failure_message": validate.MESSAGES.get(failure) if failure else None,
        "attempts": row["attempts"],
        "reviewed_at": iso_utc(row["reviewed_at"]),
        "reviewed_by": row["reviewed_by"],
        "updated_at": iso_utc(row["updated_at"]),
        "stale": bool(row["stale"]),
    })
    return view


def _rows(config, language: str) -> list[dict]:
    with db.get_db(Path(config.db_path)) as conn:
        stored = {row["template_id"]: row for row in store.rows(conn, language)}
    return [_row_view(template, stored.get(template.id))
            for template in registry.TEMPLATES.values()]


def _one(config, language: str, template_id: str) -> dict:
    template = registry.TEMPLATES[template_id]
    with db.get_db(Path(config.db_path)) as conn:
        row = next((r for r in store.rows(conn, language) if r["template_id"] == template_id), None)
    return _row_view(template, row)


def _log(action: str, language: str, template_id: str, admin: str, outcome: str) -> None:
    logger.info("admin_i18n action=%s language=%s template=%s admin=%s outcome=%s",
                action, language, template_id, admin, outcome)


async def _read_text(request: Request) -> str | JSONResponse:
    try:
        raw = await read_bounded_body(request, _MAX_BODY_BYTES)
        body = json.loads(raw)
    except BodyError as exc:
        return _refusal(exc.status, "invalid_body", "That request is too large.")
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _refusal(400, "invalid_body", "The request body is not JSON.")
    if not isinstance(body, dict) or set(body) != {"text"} or not isinstance(body["text"], str):
        return _refusal(400, "invalid_body", "The request must carry the translation as text.")
    return body["text"]


@router.get("/admin/i18n")
async def admin_i18n_languages(request: Request, _: dict = Depends(require_admin)):
    config = request_config(request)
    return JSONResponse(await asyncio.to_thread(_summary, config), headers=NO_STORE)


@router.get("/admin/i18n/{language}")
async def admin_i18n_rows(language: str, request: Request, _: dict = Depends(require_admin)):
    config = request_config(request)
    tag = _language(config, language)
    if tag is None:
        return _not_found()
    rows = await asyncio.to_thread(_rows, config, tag)
    return JSONResponse({"language": {"code": tag, **_names(tag)}, "rows": rows}, headers=NO_STORE)


@router.put("/admin/i18n/{language}/{template_id}")
async def admin_i18n_edit(language: str, template_id: str, request: Request,
                          user: dict = Depends(require_admin), _csrf: None = Depends(verify_origin)):
    config = request_config(request)
    tag = _language(config, language)
    template = registry.TEMPLATES.get(template_id)
    if tag is None or template is None:
        return _not_found()
    text = await _read_text(request)
    if isinstance(text, JSONResponse):
        return text
    failure = validate.check(template, text)
    if failure is not None:
        _log("edit", tag, template_id, user["username"], failure)
        return _refusal(400, failure, validate.MESSAGES[failure])

    def write():
        with db.get_db(Path(config.db_path)) as conn:
            store.store_ok(conn, tag, template, text, origin="admin", model=None,
                           by=user["username"])
        return _one(config, tag, template_id)

    row = await asyncio.to_thread(write)
    _log("edit", tag, template_id, user["username"], "ok")
    return JSONResponse({"row": row}, headers=NO_STORE)


async def _act(request: Request, language: str, template_id: str, user: dict, action: str):
    config = request_config(request)
    tag = _language(config, language)
    if tag is None or template_id not in registry.TEMPLATES:
        return _not_found()
    admin = user["username"]

    def write():
        with db.get_db(Path(config.db_path)) as conn:
            if action == "review":
                done = store.mark_reviewed(conn, tag, template_id, admin)
            elif action == "reject":
                done = store.reject(conn, tag, template_id, admin)
            else:
                done = store.forget(conn, tag, template_id)
        return _one(config, tag, template_id) if done else None

    row = await asyncio.to_thread(write)
    _log(action, tag, template_id, admin, "ok" if row is not None else "no_row")
    if row is None:
        return _not_found()
    return JSONResponse({"row": row}, headers=NO_STORE)


@router.post("/admin/i18n/{language}/{template_id}/review")
async def admin_i18n_review(language: str, template_id: str, request: Request,
                            user: dict = Depends(require_admin),
                            _csrf: None = Depends(verify_origin)):
    return await _act(request, language, template_id, user, "review")


@router.post("/admin/i18n/{language}/{template_id}/reject")
async def admin_i18n_reject(language: str, template_id: str, request: Request,
                            user: dict = Depends(require_admin),
                            _csrf: None = Depends(verify_origin)):
    return await _act(request, language, template_id, user, "reject")


@router.post("/admin/i18n/{language}/{template_id}/retranslate")
async def admin_i18n_retranslate(language: str, template_id: str, request: Request,
                                 user: dict = Depends(require_admin),
                                 _csrf: None = Depends(verify_origin)):
    return await _act(request, language, template_id, user, "retranslate")
