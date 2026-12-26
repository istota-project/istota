"""Health document extraction, handed from the web process to the daemon.

The three extract routes (a lab panel, a visit document, an immunization list)
call the model with the ``Read`` tool on an uploaded document, and on the two
Claude brains that grant is confined by bubblewrap and nothing else
(``_brain_call``). The web container cannot build a namespace: the stack gives
it Docker's default seccomp and AppArmor profiles and no ``systempaths`` grant,
so ``build_bwrap_cmd`` handed the command back unchanged and the CLI ran
unconfined in a container that mounts all of ``/data`` (ISSUE-697). So a route
leaves a request here and the daemon's ``health-extract-request`` gate runs the
extraction on its next tick, the shape shared-block Run now has
(``briefings/shared_block_runs.py``): a request stays pending until it is
answered, so a daemon restarted mid-run answers it on the next tick rather than
leaving the page waiting on a request nobody holds.

The queue and the staged upload are ``webui/daemon_requests.py``'s. A panel is
read from the requesting user's own uploads directory. An upload is staged in
``{temp_dir}/.health-extract/``, not in the user's own work directory
``{temp_dir}/{user_id}``: that is bound read-write into their tasks, so a task
could swap the staged file for a symlink while the daemon, which is not
sandboxed, was about to read it.

The daemon also keeps the encounter and immunization uploads as documents, as
the routes did, because the staged copy is the only copy and the daemon holds
it: a storage failure still returns the extracted rows with ``document_id``
null and a warning.
"""

from __future__ import annotations

import contextlib
import logging
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from istota.sandbox.daemon_staging import staging_dir
from istota.webui import daemon_requests
from istota.webui.daemon_requests import (  # noqa: F401 - read off this module by its callers
    ANSWERED, PENDING, UNKNOWN, TooManyRequests,
)

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

EXTRACT_NAMESPACE = "_health_extract"

PANEL = "panel"
ENCOUNTER = "encounter"
IMMUNIZATION = "immunization"
KINDS = (PANEL, ENCOUNTER, IMMUNIZATION)

#: The staging directory, under ``config.temp_dir``
#: (``sandbox/daemon_staging.py``).
_STAGING_DIR_NAME = ".health-extract"
#: Pending requests one user may hold; one queue serves every user.
MAX_PENDING_PER_USER = 3


def _staging_dir(config: "Config") -> Path:
    return staging_dir(config, _STAGING_DIR_NAME)


def stage_upload(config: "Config", raw: bytes, suffix: str) -> str:
    """Write an upload where the daemon's extractor can read it, and return its
    bare file name."""
    return daemon_requests.stage_upload(config, _STAGING_DIR_NAME, raw, suffix)


@contextlib.contextmanager
def staged_copy(config: "Config | None", src_fd: int, size: int, suffix: str):
    """A daemon-side copy of the first ``size`` bytes of ``src_fd``.

    For a source opened out of the user's tree: ``pdftotext`` and the
    extractor's bind take a path, and a path into that tree could be swapped
    after the open (ISSUE-781). Copied in chunks, never held whole, and
    removed when the block ends.
    """
    from istota.sandbox.attachment_source import copy_fd  # noqa: PLC0415

    with tempfile.NamedTemporaryFile(
        dir=_staging_dir(config), prefix="upload-", suffix=suffix or ".bin",
        delete=False,
    ) as tmp:
        name = Path(tmp.name).name
        try:
            copy_fd(src_fd, tmp.fileno(), limit=size)
        except BaseException:
            discard_staged(config, name)
            raise
    try:
        yield _staging_dir(config) / name
    finally:
        discard_staged(config, name)


def discard_staged(config: "Config", name: str) -> None:
    """Remove a staged upload no request will name. Never raises."""
    daemon_requests.discard_staged(config, _STAGING_DIR_NAME, name)


def request_extract(
    config: "Config",
    user_id: str,
    kind: str,
    *,
    panel_id: int | None = None,
    staged: str | None = None,
    mime: str | None = None,
    filename: str | None = None,
    document_mime: str | None = None,
) -> str:
    """Ask the daemon to run one extraction on its next tick. Returns its id.

    ``mime`` is what the extractor reads the file as; ``document_mime`` is the
    declared type the kept document is stored with, which the routes passed
    separately and still do.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown extraction kind {kind!r}")
    return daemon_requests.queue(
        config, EXTRACT_NAMESPACE, user_id,
        {
            "kind": kind, "panel_id": panel_id, "staged": staged, "mime": mime,
            "filename": filename, "document_mime": document_mime,
        },
        max_pending=MAX_PENDING_PER_USER,
    )


def requests_pending(config: "Config") -> bool:
    """Whether any extraction is waiting. One indexed read, for the dispatch loop."""
    return daemon_requests.requests_pending(config, EXTRACT_NAMESPACE)


def next_request(config: "Config") -> dict | None:
    """The oldest pending request, left in place until it is answered."""
    return daemon_requests.next_request(config, EXTRACT_NAMESPACE)


def extract_state(config: "Config", user_id: str, request_id: str) -> dict:
    """Where one of ``user_id``'s requests stands. Reading an answer removes it:
    it is medical data, and the framework database is not where that lives."""
    return daemon_requests.request_state(config, EXTRACT_NAMESPACE, user_id, request_id)


def keep_import_document(
    ctx, result, *, raw: bytes, filename: str, mime: str | None, max_bytes: int,
):
    """Persist an import upload and stamp ``document_id`` on its result.

    A storage failure must not cost the user the extraction they just waited
    for — losing the file is bad, losing both is worse. So the rows come back
    with ``document_id: null`` and a warning appended instead.
    """
    import sqlite3

    from istota.health import db as health_db
    from istota.health import documents as health_documents

    if not isinstance(result, dict):
        return result
    ocr_text = result.get("ocr_text") or result.get("text") or None
    try:
        with health_db.connect(ctx.db_path) as conn:
            doc, _created = health_documents.store_document(
                conn, ctx, raw=raw, filename=filename, mime=mime,
                source="import", ocr_text=ocr_text, max_bytes=max_bytes,
            )
            conn.commit()
    except (health_documents.DocumentError, OSError, sqlite3.Error) as e:
        logger.error(
            "health_import_document_store_failed user=%s filename=%s error=%s",
            ctx.user_id, filename, e,
        )
        warnings = list(result.get("warnings") or [])
        warnings.append(f"The uploaded file could not be kept: {e}")
        return {**result, "document_id": None, "warnings": warnings}
    return {**result, "document_id": doc.id}


def _health_context(config: "Config", user_id: str):
    from istota.health._loader import resolve_for_user
    from istota.health._migrate import ensure_initialised

    ctx = resolve_for_user(user_id, config)
    ensure_initialised(ctx)
    return ctx


def run_extract(config: "Config", request: dict) -> dict:
    """Run one request's extraction, daemon-side, and return what the page gets.

    An ``error`` key is a failure the page shows instead of a review table. The
    staged upload is removed whatever happens.
    """
    from istota.health import db as health_db
    from istota.health import documents as health_documents
    from istota.health._loader import UserNotFoundError

    user_id = request.get("user_id")
    kind = request.get("kind")
    staged = None
    if not isinstance(user_id, str) or not user_id:
        return {"error": "extraction request names no user"}
    if kind != PANEL:
        staged = daemon_requests.staged_path(
            config, _STAGING_DIR_NAME, request.get("staged"),
        )
    try:
        try:
            ctx = _health_context(config, user_id)
        except UserNotFoundError as e:
            return {"error": str(e)}

        if kind == PANEL:
            from istota.health.ocr import extract_from_panel

            with health_db.connect(ctx.db_path) as conn:
                panel = health_db.get_panel(conn, request.get("panel_id"))
            if panel is None:
                return {"error": "panel not found"}
            try:
                return extract_from_panel(ctx, panel, config=config)
            except health_documents.DocumentTooLarge:
                return {"error": "the source file is too large to extract"}

        if kind not in (ENCOUNTER, IMMUNIZATION):
            return {"error": f"unknown extraction kind {kind!r}"}
        raw = daemon_requests.read_staged(staged) if staged is not None else None
        if raw is None:
            return {"error": "the uploaded file is no longer available"}
        mime = request.get("mime") or "application/octet-stream"
        if kind == ENCOUNTER:
            from istota.health.encounter_ocr import extract_from_file

            result = extract_from_file(staged, mime, config=config, user_id=user_id)
        else:
            from istota.health.immunization_ocr import extract_from_file

            with health_db.connect(ctx.db_path) as conn:
                refs = health_db.list_immunization_refs(conn)
            result = extract_from_file(staged, mime, refs, config=config, user_id=user_id)
        return keep_import_document(
            ctx, result, raw=raw,
            filename=request.get("filename") or "",
            mime=request.get("document_mime"),
            max_bytes=health_documents.max_document_bytes(config),
        )
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def answer_pending(config: "Config") -> None:
    """Answer every pending request, oldest first (ISSUE-697).

    Here rather than in the web process because the daemon is the process
    that can build the extractor's namespace.
    """
    daemon_requests.answer_pending(
        config, EXTRACT_NAMESPACE, lambda request: run_extract(config, request),
        failed={"error": "extraction failed"},
    )
