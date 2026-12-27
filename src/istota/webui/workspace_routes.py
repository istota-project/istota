"""Authenticated browsing of the caller's current workspace places."""

import asyncio
import errno
import json
import logging
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import PurePosixPath
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from istota import db, storage
from istota.webui import nextcloud_files, share_files
from istota.credentials.google_scopes import levels_from_scopes
from istota.credentials.google_tokens import access_token_for, usable_scopes
from istota.google import drive
from istota.nextcloud import OcsError, shares
from istota.webui.chat_files import servable_roots
from istota.webui.fd_response import SANDBOX_CSP
from istota.groups.files import record_file_event
from istota.workspace.pins import validate_pin, workspace_pin_kind
from istota.webui.request_guards import BodyError, read_bounded_body
from istota.webui.router_stubs import require_auth, require_session_or_device, verify_origin
from istota.workspace.listing import ListingError, list_dir, list_file
from istota.lib.filenames import safe_filename
from istota.workspace.places import Place, list_places, place_anchor, share_index_shown
from istota.workspace.reach import deployment_notes, place_reach
from istota.workspace import config_files, editable, protected, quick_notes, recent, scripts, text_files
from istota.workspace.quick_notes import QuickNoteError
from istota.workspace.writes import delete_entry, make_folder, write_new_file

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/places")
async def api_workspace_places(request: Request, user: dict = Depends(require_auth)):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)

    def query():
        with db.get_db(config.db_path) as conn:
            places = list_places(config, conn, user["username"])
            reach = place_reach(config, conn, user["username"], places)
            payload = []
            for place in places:
                entry = {
                    "id": place.id, "kind": place.kind, "label": place.label,
                    "browsable": place.browsable, "view_root": place.view_root,
                    "writable": place.writable, "reach": asdict(reach[place.id]),
                }
                if place.kind == "share":
                    entry["remote"] = {"host": place.remote_host, "access": place.remote_access,
                                       "kind": place.remote_kind}
                payload.append(entry)
        return {"places": payload, "notes": deployment_notes(config),
                "share_index": share_index_shown(config, places)}

    return await asyncio.to_thread(query)


@router.get("/list")
async def api_workspace_list(
    request: Request, place: str, path: str = "", user: dict = Depends(require_auth),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    parts = [part for part in path.split("/") if part]

    def query():
        if place == "nextcloud":
            return nextcloud_files.list_folder(config, user["username"], parts)
        if place.startswith("share:"):
            return share_files.list_folder(config, user["username"], place, parts)
        with db.get_db(config.db_path) as conn:
            places = list_places(config, conn, user["username"])
            selected = next((p for p in places if p.id == place), None)
            if selected is None or not selected.browsable or selected.root is None:
                raise ListingError(404, "Place not found.")
            # Both branches walk from the trusted anchor with no link followed;
            # `is_file` only picks which one to take.
            anchor, walk = place_anchor(selected)
            file_root = selected.root.is_file()
            if file_root:
                if parts or not walk:
                    raise ListingError(404, "Folder not found.")
                listing = list_file(anchor, walk)
            else:
                listing = list_dir(anchor, [*walk, *parts])
        payload = {"place": selected.id, "path": "/".join(parts), **asdict(listing)}
        if file_root:
            payload["entries"][0]["view_path"] = selected.view_root
        if config.storage_is_nextcloud and selected.kind == "home":
            directory = "/".join([selected.view_root, *parts])
            _add_nextcloud_shares(config, user["username"], directory, payload)
        return payload

    try:
        return await asyncio.to_thread(query)
    except share_files.ShareListingError as exc:
        return _share_refusal(exc)
    except (ListingError, OSError) as exc:
        return _filesystem_error(config, exc, place, write=False)


@router.get("/nextcloud/preview")
async def api_workspace_nextcloud_preview(
    request: Request, path: str, user: dict = Depends(require_auth),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    parts = [part for part in path.split("/") if part]
    try:
        preview = await asyncio.to_thread(nextcloud_files.preview_file, config, user["username"], parts)
    except ListingError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    return JSONResponse(preview, headers={"Cache-Control": "private, no-store"})


@router.get("/nextcloud/file")
async def api_workspace_nextcloud_file(
    request: Request, path: str, user: dict = Depends(require_auth),
):
    """Stream one file from the caller's own Nextcloud account.

    The same response policy as `/chat/files`: `attachment` unless the first
    bytes are a raster, which is then sent `inline` under its sniffed type,
    with `nosniff` and a sandbox CSP either way.
    """
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    parts = [part for part in path.split("/") if part]
    try:
        download = await asyncio.to_thread(
            nextcloud_files.open_file, config, user["username"], parts, request.headers.get("range"),
        )
    except ListingError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    return _file_response(download)


def _file_response(download):
    """A download under the `/chat/files` policy: attachment unless a sniffed raster."""
    disposition = "attachment" if download.inline_type is None else "inline"
    headers = {
        **download.headers,
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": SANDBOX_CSP,
        "Content-Disposition": f"{disposition}; filename*=utf-8''{quote(download.name, safe='')}",
    }
    return StreamingResponse(
        download.body, status_code=download.status, headers=headers,
        media_type=nextcloud_files.download_media_type(download),
        background=BackgroundTask(download.close),
    )


def _share_refusal(exc: ListingError) -> JSONResponse:
    body = {"error": exc.message}
    if isinstance(exc, share_files.ShareListingError):
        body["code"] = exc.code
    return JSONResponse(body, status_code=exc.status)


@router.get("/share/preview")
async def api_workspace_share_preview(
    request: Request, place: str, path: str = "", user: dict = Depends(require_auth),
):
    """The viewer's preview of one file in a share from another server (#849)."""
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    parts = [part for part in path.split("/") if part]
    try:
        preview = await asyncio.to_thread(share_files.preview_file, config, user["username"],
                                          place, parts)
    except ListingError as exc:
        return _share_refusal(exc)
    return JSONResponse(preview, headers={"Cache-Control": "private, no-store"})


@router.get("/share/file")
async def api_workspace_share_file(
    request: Request, place: str, path: str = "", user: dict = Depends(require_auth),
):
    """Stream one file from a share from another server, as `/nextcloud/file` does."""
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    parts = [part for part in path.split("/") if part]
    try:
        download = await asyncio.to_thread(
            share_files.open_file, config, user["username"], place, parts,
            request.headers.get("range"),
        )
    except ListingError as exc:
        return _share_refusal(exc)
    return _file_response(download)


def _add_nextcloud_shares(config, username, directory, payload):
    entries = {}
    for entry in payload["entries"]:
        entry.update(share=None, nextcloud_url=None)
        if entry["kind"] in {"dir", "file"}:
            entries[f"{directory}/{entry['name']}"] = entry
    try:
        rows = shares.list_shares(config, path=directory, subfiles=True, timeout=5)
    except OcsError:
        logger.warning("Nextcloud share state is unavailable place=home")
        payload["notes"] = ["Nextcloud share state is unavailable."]
        return
    kinds = {0: "user", 1: "group", 3: "link"}
    for row in rows:
        entry = entries.get(row.get("path"))
        kind = kinds.get(row.get("share_type"))
        if entry is None or kind is None:
            continue
        if entry["share"] is None:
            entry["share"] = {"kind": kind, "count": 1}
        else:
            entry["share"]["count"] += 1
        target = row.get("file_target")
        if (kind == "user" and row.get("share_with") == username
                and isinstance(target, str) and target.startswith("/") and "\0" not in target):
            query = urlencode({"dir": str(PurePosixPath(target).parent)})
            entry["nextcloud_url"] = f"{config.nextcloud.url.rstrip('/')}/apps/files/files?{query}"


class _CappedMultipartParser(MultiPartParser):
    """Reject at the incoming stream, before UploadFile spools the whole body."""

    def __init__(self, headers, stream, max_bytes):
        super().__init__(headers, stream, max_files=1, max_fields=2, max_part_size=4096)
        self.max_bytes = max_bytes
        self.file_bytes = 0
        self.over_cap = False
        self.finished = False

    def on_end(self):
        self.finished = True

    async def parse(self):
        try:
            form = await super().parse()
            if not self.finished:
                raise MultiPartException("Incomplete upload")
            return form
        except BaseException:
            for file in self._files_to_close_on_error:
                file.close()
            raise

    def on_part_data(self, data, start, end):
        if self._current_part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > self.max_bytes:
                self.over_cap = True
                # MultiPartException makes Starlette close its temporary files.
                raise MultiPartException("file too large")
        super().on_part_data(data, start, end)


def _writable_place(config, username, place_id) -> Place:
    """The caller's place by id when it accepts writes, re-derived per request.

    A room, a linked folder or an unknown id get the same 404, so a client
    cannot tell a place it may only read from one it cannot see."""
    with db.get_db(config.db_path) as conn:
        place = next((p for p in list_places(config, conn, username) if p.id == place_id), None)
    if place is None or not place.writable:
        raise ListingError(404, "Place not found.")
    return place


def _record(config, place, actor, event_type, path, *, size=None) -> dict:
    """Record a group write after it landed: `{"recorded": bool}` for a group
    response, nothing for home. A failed record never fails the write."""
    if place.kind != "group":
        return {}
    group_id = place.id.partition(":")[2]
    return {"recorded": record_file_event(config, group_id, actor, event_type, path, size=size)}


def _place_kind(place_id):
    """A place id's kind for a log line: `home`, `group`, never the id itself."""
    return place_id.partition(":")[0] if isinstance(place_id, str) else "unknown"


def _filesystem_error(config, exc, place, *, write):
    if isinstance(exc, ListingError):
        body = {"error": exc.message}
        if exc.code is not None:
            body["code"] = exc.code
        return JSONResponse(body, status_code=exc.status)
    logger.warning("Workspace %s failed place=%s errno=%s", "write" if write else "listing", place, exc.errno)
    status = 500
    message = "Could not write to this folder." if write else "Could not read this folder."
    if config.storage_is_nextcloud and exc.errno in {errno.ENOTCONN, errno.EIO}:
        status, message = 503, "Your Nextcloud folder is not reachable right now."
    elif exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
        status, message = 404, "Folder not found."
    elif exc.errno == errno.EEXIST:
        status, message = 409, "A file or folder already exists."
    elif exc.errno in {errno.ENOSPC, errno.EDQUOT}:
        status, message = 507, "Workspace storage is full."
    return JSONResponse({"error": message}, status_code=status)


@router.post("/upload")
async def api_workspace_upload(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    cap = config.web.workspace.max_upload_mb * 1024 * 1024
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data;"):
        return JSONResponse({"error": "Invalid upload."}, status_code=422)
    parser = _CappedMultipartParser(request.headers, request.stream(), cap)
    try:
        form = await parser.parse()
    except (MultiPartException, ValueError):
        if parser.over_cap:
            return JSONResponse({"error": f"file exceeds {config.web.workspace.max_upload_mb} MB"}, status_code=413)
        return JSONResponse({"error": "Invalid upload."}, status_code=422)
    except OSError as exc:
        # The body is spooled to the temp dir, which has a size on the stack.
        if exc.errno != errno.ENOSPC:
            raise
        return JSONResponse(
            {"error": "There is no room for this upload right now. Try again in a moment."}, status_code=503)
    try:
        file = form.get("file")
        place, path = form.get("place"), form.get("path", "")
        if not isinstance(file, UploadFile) or not isinstance(place, str) or not isinstance(path, str):
            return JSONResponse({"error": "Invalid upload."}, status_code=422)
        parts = [part for part in path.split("/") if part]

        def write():
            selected = _writable_place(config, user["username"], place)
            filename = file.filename or "upload"
            protected.check_create(selected, parts, safe_filename(filename, fallback="upload"))
            anchor, walk = place_anchor(selected)
            chunks = iter(lambda: file.file.read(1024 * 1024), b"")
            name = write_new_file(anchor, [*walk, *parts], filename, chunks, max_bytes=cap)
            written = "/".join([*parts, name])
            return {"name": name, "path": written, "size": file.size,
                    **_record(config, selected, user["username"], "file_uploaded", written, size=file.size)}

        try:
            return await asyncio.to_thread(write)
        except (ListingError, OSError) as exc:
            return _filesystem_error(config, exc, _place_kind(place), write=True)
    finally:
        await form.close()


@router.post("/folders")
async def api_workspace_folder(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or any(not isinstance(body.get(key), str) for key in ("place", "path", "name")) or not body["name"].strip():
        return JSONResponse({"error": "Invalid folder."}, status_code=422)
    parts = [part for part in body["path"].split("/") if part]

    def write():
        selected = _writable_place(config, user["username"], body["place"])
        protected.check_create(selected, parts, safe_filename(body["name"], fallback="folder"))
        anchor, walk = place_anchor(selected)
        name = make_folder(anchor, [*walk, *parts], body["name"])
        created = "/".join([*parts, name])
        return {"path": created, **_record(config, selected, user["username"], "folder_created", created)}

    try:
        return await asyncio.to_thread(write)
    except (ListingError, OSError) as exc:
        return _filesystem_error(config, exc, _place_kind(body["place"]), write=True)


def _no_workspace(config):
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    if not config.has_workspace:
        return JSONResponse({"error": "No workspace is configured."}, status_code=503)
    return None


async def _text_file_body(request: Request, max_bytes: int):
    """The decoded JSON body, None when it is not JSON, or the refusal to answer.

    Bounded at a file of `max_bytes`, escaped at worst six bytes a character,
    plus the other fields. The file's own cap is checked on the decoded text.
    """
    try:
        return json.loads(await read_bounded_body(request, max_bytes * 6 + 64 * 1024)), None
    except BodyError as exc:
        payload = {"error": exc.message}
        if exc.status == 413:
            payload = {"error": "This file is too large.", "code": "too_large", "max_bytes": max_bytes}
        return None, JSONResponse(payload, status_code=exc.status)
    except (ValueError, RecursionError):
        return None, None


_CONFIG_FILE_NOT_FOUND = {"error": "File not found."}

# One body per save outcome. `locked` is 423 rather than the room-memory
# editor's 409, so a client can tell "try again" from "reload first".
_SAVE_REFUSALS = {
    "conflict": (409, "This file changed since it was loaded."),
    "locked": (423, "This file is being written right now. Try again."),
    "invalid": (422, "The daemon would not load this file as written."),
    "too_large": (413, "This file is too large."),
    "failed": (500, "Could not save this file."),
}


@router.get("/scripts")
async def api_workspace_scripts(
    request: Request, descriptions: bool = True, user: dict = Depends(require_auth),
):
    config = getattr(request.app.state, "istota_config", None)
    refusal = _no_workspace(config)
    if refusal is not None:
        return refusal

    def query():
        with db.get_db(config.db_path) as conn:
            index = scripts.scripts_index(
                config, conn, user["username"], descriptions=descriptions,
            )
        if index is None:
            return None
        return {
            "scripts_view_path": index.scripts_view_path,
            "files": [{
                **asdict(file),
                "referenced_by": [asdict(ref) for ref in index.referenced_by.get(file.path, [])],
                "mentioned_in": [asdict(ref) for ref in index.mentioned_in.get(file.path, [])],
            } for file in index.files],
            "broken": [{"path": path, "referenced_by": [asdict(ref) for ref in refs]}
                       for path, refs in sorted(index.broken.items())],
            "truncated": index.truncated,
            "sources": index.sources,
        }

    payload = await asyncio.to_thread(query)
    if payload is None:
        return JSONResponse({"error": "No workspace is configured."}, status_code=503)
    return payload


@router.get("/recent")
async def api_workspace_recent(request: Request, user: dict = Depends(require_auth)):
    """My files by when their content last changed, from the daemon's index."""
    config = getattr(request.app.state, "istota_config", None)
    refusal = _no_workspace(config)
    if refusal is not None:
        return refusal
    if not config.scheduler.recent_files_interval:
        return {"status": "off", "files": []}

    def query():
        with db.get_db(config.db_path) as conn:
            return recent.recent_files(conn, user["username"])

    found = await asyncio.to_thread(query)
    return {
        "status": "ready" if found["complete"] else "indexing",
        "files": [{
            "view_path": f"/Users/{user['username']}/{row['path']}",
            "path": row["path"],
            "size": row["size"],
            "changed": datetime.fromtimestamp(row["changed_at"], timezone.utc)
                       .strftime("%Y-%m-%dT%H:%M:%SZ"),
        } for row in found["files"]],
    }


@router.get("/config-files")
async def api_workspace_config_files(request: Request, user: dict = Depends(require_auth)):
    config = getattr(request.app.state, "istota_config", None)
    refusal = _no_workspace(config)
    if refusal is not None:
        return refusal
    files = await asyncio.to_thread(config_files.list_files, config, user["username"])
    return {"files": files}


@router.get("/config-files/{name:path}")
async def api_workspace_config_file(
    request: Request, name: str, user: dict = Depends(require_auth),
):
    config = getattr(request.app.state, "istota_config", None)
    refusal = _no_workspace(config)
    if refusal is not None:
        return refusal

    def query():
        file = config_files.lookup(config, user["username"], name)
        if file is None:
            return None, None
        return file, config_files.read(config, user["username"], file)

    file, text = await asyncio.to_thread(query)
    if file is None:
        return JSONResponse(_CONFIG_FILE_NOT_FOUND, status_code=404)
    if text is None:
        return JSONResponse({"error": "Could not read this file."}, status_code=500)
    return {"content": text, "revision": text_files.revision(text), "exists": bool(text.strip())}


@router.put("/config-files/{name:path}")
async def api_workspace_config_file_save(
    request: Request, name: str,
    user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = getattr(request.app.state, "istota_config", None)
    refusal = _no_workspace(config)
    if refusal is not None:
        return refusal
    body, refusal = await _text_file_body(request, storage.USER_CONFIG_READ_CAP_BYTES)
    if refusal is not None:
        return refusal
    # The revision is required: a client that may omit it can silently
    # overwrite, which is the failure the revision exists to stop.
    if (not isinstance(body, dict) or not isinstance(body.get("content"), str)
            or not isinstance(body.get("revision"), str)):
        return JSONResponse({"error": "content and revision are required"}, status_code=400)

    def write():
        file = config_files.lookup(config, user["username"], name)
        if file is None:
            return None, None
        return file, config_files.save(config, user["username"], file, body["content"], body["revision"])

    file, outcome = await asyncio.to_thread(write)
    if file is None:
        return JSONResponse(_CONFIG_FILE_NOT_FOUND, status_code=404)
    if outcome.status == "ok":
        payload = {"revision": outcome.revision}
        if file.name == "CRON.md":
            # The scheduler's sync reads the file; the web does not touch
            # `scheduled_jobs`, so the jobs change at the next sync.
            payload["applies"] = "next_sync"
        return payload
    status, message = _SAVE_REFUSALS[outcome.status]
    payload = {"error": message, "code": outcome.status}
    if outcome.status == "invalid":
        payload["errors"] = list(outcome.errors)
    if outcome.status == "too_large":
        payload["max_bytes"] = file.max_bytes
    return JSONResponse(payload, status_code=status)


# A note's JSON body: the content escaped at worst six bytes a character, plus
# the other fields. The note's own cap is checked on the decoded text.
_NOTE_BODY_LIMIT = quick_notes.QUICK_NOTE_MAX_BYTES * 6 + 4096

# Why `save` could not read the note back, beside `_SAVE_REFUSALS`.
_NOTE_READ_REFUSALS = {
    "missing": (404, "This note no longer exists."),
    "invalid_folder": (422, "The quick notes folder is not a folder in My files."),
    "not_a_file": (422, "This note is not a regular file."),
    "too_large": (413, "This file is too large."),
    "not_utf8": (422, "This note is not UTF-8 text."),
}


def _quick_note_refusal(exc: QuickNoteError) -> JSONResponse:
    return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status)


# `_filesystem_error`'s statuses, given the stable code every quick note answer carries.
_NOTE_WRITE_CODES = {
    404: "invalid_folder", 409: "too_many_names", 413: "too_large",
    503: "unreachable", 507: "storage_full",
}


def _note_write_error(config, exc: ListingError | OSError) -> JSONResponse:
    response = _filesystem_error(config, exc, "home", write=True)
    body = json.loads(response.body)
    if isinstance(exc, FileExistsError) or getattr(exc, "errno", None) == errno.EEXIST:
        code = "exists"
    else:
        code = _NOTE_WRITE_CODES.get(response.status_code, "write_failed")
    return JSONResponse({**body, "code": code}, status_code=response.status_code)


async def _note_body(request: Request):
    """The decoded JSON body, or the refusal to answer instead."""
    try:
        return json.loads(await read_bounded_body(request, _NOTE_BODY_LIMIT)), None
    except BodyError as exc:
        code = "too_large" if exc.status == 413 else "invalid_body"
        return None, JSONResponse({"error": exc.message, "code": code}, status_code=exc.status)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, JSONResponse({"error": "invalid JSON", "code": "invalid_body"}, status_code=400)


@router.post("/notes")
async def api_workspace_note_create(
    request: Request, user: dict = Depends(require_session_or_device("notes")),
):
    """Create a quick note in the user's quick notes folder.

    The session with the origin check, or a device token with the `notes`
    scope, which is how the shell's native sheet sends. Create is the only
    note route a token reaches: it can add files to one folder, never read or
    overwrite one. 201 for a new file, 200 when `client_note_id` replays one
    already written.
    """
    config = getattr(request.app.state, "istota_config", None)
    refusal = _no_workspace(config)
    if refusal is not None:
        return refusal
    body, refusal = await _note_body(request)
    if refusal is not None:
        return refusal
    if (not isinstance(body, dict) or not isinstance(body.get("content"), str)
            or not isinstance(body.get("client_note_id"), (str, type(None)))):
        return JSONResponse({"error": "content is required", "code": "invalid_body"}, status_code=400)
    user_id = user["username"]

    def write():
        with db.get_db(config.db_path) as conn:
            return quick_notes.create(config, conn, user_id, body["content"], body.get("client_note_id"))

    try:
        result = await asyncio.to_thread(write)
    except QuickNoteError as exc:
        return _quick_note_refusal(exc)
    except sqlite3.OperationalError:
        logger.warning("Quick note create: database busy", exc_info=True)
        return JSONResponse({"error": "Could not save the note right now. Try again.", "code": "busy"},
                            status_code=503)
    except (ListingError, OSError) as exc:
        return _note_write_error(config, exc)
    return JSONResponse(asdict(result), status_code=201 if result.created else 200)


@router.put("/notes")
async def api_workspace_note_save(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    """Replace a quick note the web editor created. Session only: never a bearer."""
    config = getattr(request.app.state, "istota_config", None)
    refusal = _no_workspace(config)
    if refusal is not None:
        return refusal
    body, refusal = await _note_body(request)
    if refusal is not None:
        return refusal
    if not isinstance(body, dict) or any(not isinstance(body.get(key), str) for key in ("path", "content", "revision")):
        return JSONResponse({"error": "path, content and revision are required", "code": "invalid_body"}, status_code=400)

    def write():
        return quick_notes.save(config, user["username"], body["path"], body["content"], body["revision"])

    try:
        outcome = await asyncio.to_thread(write)
    except QuickNoteError as exc:
        return _quick_note_refusal(exc)
    except OSError as exc:
        return _note_write_error(config, exc)
    if outcome.status == "ok":
        return {"revision": outcome.revision}
    if outcome.status == "read_refused":
        status, message = _NOTE_READ_REFUSALS.get(outcome.reason, (422, "Could not read this note."))
        return JSONResponse({"error": message, "code": outcome.reason or "unreadable"}, status_code=status)
    status, message = _SAVE_REFUSALS[outcome.status]
    return JSONResponse({"error": message, "code": outcome.status}, status_code=status)


def _edit_refusal(config, exc, place):
    if not isinstance(exc, editable.EditRefused):
        return _filesystem_error(config, exc, _place_kind(place), write=False)
    payload = {"error": exc.message, "code": exc.code}
    if exc.code == "too_large":
        payload["max_bytes"] = editable.MAX_BYTES
    return JSONResponse(payload, status_code=exc.status)


@router.get("/files")
async def api_workspace_text_file(
    request: Request, place: str, path: str, name: str, user: dict = Depends(require_auth),
):
    """One text file in a writable place, for the Workspace editor (ISSUE-734)."""
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    parts = [part for part in path.split("/") if part]

    def query():
        selected = _writable_place(config, user["username"], place)
        return editable.read(config, user["username"], selected, parts, name)

    try:
        text = await asyncio.to_thread(query)
    except (ListingError, OSError) as exc:
        return _edit_refusal(config, exc, place)
    return JSONResponse(
        {"content": text, "revision": text_files.revision(text), "exists": bool(text.strip())},
        headers={"Cache-Control": "private, no-store"},
    )


@router.put("/files")
async def api_workspace_text_file_save(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    body, refusal = await _text_file_body(request, editable.MAX_BYTES)
    if refusal is not None:
        return refusal
    keys = ("place", "path", "name", "content", "revision")
    if not isinstance(body, dict) or any(not isinstance(body.get(key), str) for key in keys):
        return JSONResponse({"error": "place, path, name, content and revision are required"}, status_code=400)
    parts = [part for part in body["path"].split("/") if part]

    def write():
        selected = _writable_place(config, user["username"], body["place"])
        outcome = editable.save(
            config, user["username"], selected, parts, body["name"], body["content"], body["revision"],
        )
        recorded = {}
        if outcome.status == "ok":
            recorded = _record(config, selected, user["username"], "file_edited",
                               "/".join([*parts, body["name"]]))
        return outcome, recorded

    try:
        outcome, recorded = await asyncio.to_thread(write)
    except (ListingError, OSError) as exc:
        return _edit_refusal(config, exc, body["place"])
    if outcome.status == "ok":
        return {"revision": outcome.revision, **recorded}
    status, message = _SAVE_REFUSALS[outcome.status]
    payload = {"error": message, "code": outcome.status}
    if outcome.status == "too_large":
        payload["max_bytes"] = editable.MAX_BYTES
    return JSONResponse(payload, status_code=status)


@router.delete("/files")
async def api_workspace_delete(
    request: Request, place: str, path: str, name: str,
    user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    parts = [part for part in path.split("/") if part]

    def write():
        selected = _writable_place(config, user["username"], place)
        protected.check_delete(selected, parts, name)
        anchor, walk = place_anchor(selected)
        delete_entry(anchor, [*walk, *parts], name)
        recent.forget_file(config, user["username"], anchor.joinpath(*walk, *parts, name))
        return {"status": "ok",
                **_record(config, selected, user["username"], "file_deleted", "/".join([*parts, name]))}

    try:
        return await asyncio.to_thread(write)
    except (ListingError, OSError) as exc:
        return _filesystem_error(config, exc, _place_kind(place), write=True)


def _drive_token(config, username):
    with db.get_db(config.db_path) as conn:
        scopes = usable_scopes(conn, config, username)
        if not config.google_workspace.enabled or levels_from_scopes(scopes or []).get("drive") not in {"readonly", "full"}:
            raise drive.DriveError(409, "drive_not_granted")
        token = access_token_for(conn, config, username)
    if token is None:
        raise drive.DriveError(502, drive.RECONNECT_MESSAGE)
    return token


@router.get("/drive/parent")
async def api_workspace_drive_parent(
    request: Request, file_id: str, user: dict = Depends(require_auth),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)

    def query():
        if not drive.DRIVE_ID.fullmatch(file_id):
            raise drive.DriveError(400, "Invalid Drive file.")
        return {"folder": drive.parent_folder(_drive_token(config, user["username"]), file_id)}

    try:
        return await asyncio.to_thread(query)
    except drive.DriveError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)


@router.get("/drive/list")
async def api_workspace_drive_list(
    request: Request, folder: str = "root", page_token: str | None = None,
    user: dict = Depends(require_auth),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)

    def query():
        drive.validate_folder(folder)
        token = _drive_token(config, user["username"])
        items, next_page = drive.list_folder(token, folder, page_token)
        return {"items": [asdict(item) for item in items], "next_page_token": next_page}

    try:
        return await asyncio.to_thread(query)
    except drive.DriveError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)


@router.get("/pins")
async def api_workspace_pins(request: Request, user: dict = Depends(require_auth)):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)

    def query():
        with db.get_db(config.db_path) as conn:
            roots = servable_roots(config, conn, user["username"])
            pins = db.list_pins(conn, user["username"])
            for pin in pins:
                pin["available"] = True
                pin["is_dir"] = pin["mime_type"] == "application/vnd.google-apps.folder"
                if pin["provider"] == "workspace":
                    try:
                        pin["is_dir"] = workspace_pin_kind(config, user["username"], pin["ref"], roots)
                    except (ListingError, OSError):
                        pin["available"] = False
            return {"pins": pins}

    return await asyncio.to_thread(query)


@router.put("/pins")
async def api_workspace_pin_put(
    request: Request, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)
    try:
        body = await request.json()
    except ValueError:
        body = None

    def write():
        with db.get_db(config.db_path) as conn:
            roots = servable_roots(config, conn, user["username"])
            values, is_dir = validate_pin(config, user["username"], body, roots)
            pin = db.add_pin(conn, user["username"], **values)
            if pin is None:
                raise ListingError(409, "pin_limit")
            return {"pin": {**pin, "available": True, "is_dir": is_dir}}

    try:
        return await asyncio.to_thread(write)
    except (ListingError, OSError) as exc:
        return _filesystem_error(config, exc, "pins", write=True)


@router.delete("/pins/{pin_id}")
async def api_workspace_pin_delete(
    request: Request, pin_id: int, user: dict = Depends(require_auth), _csrf: None = Depends(verify_origin),
):
    config = getattr(request.app.state, "istota_config", None)
    if config is None:
        return JSONResponse({"error": "config unavailable"}, status_code=503)

    def write():
        with db.get_db(config.db_path) as conn:
            return db.delete_pin(conn, user["username"], pin_id)

    if not await asyncio.to_thread(write):
        return JSONResponse({"error": "Pin not found."}, status_code=404)
    return {"status": "ok"}
