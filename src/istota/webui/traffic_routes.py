"""Admin > Network access, Traffic: where tasks sent something, what an admin makes of a
finding, and the transcript it kept.

Admins see whose task it was and where it sent, in an incognito room too. A refusal and
a log line name neither a destination nor a reason. A destination and a job's name are
answered with undrawn characters spelled out, since a task chose them. So is what a
transcript holds, and who may read one is the admin task page's rule.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from istota import db
from istota.groups.policy import user_label
from istota.groups.rooms import task_readable_by
from istota.lib.date_parse import iso_utc
from istota.lib.visible_text import visible_line, visible_text
from istota.notifications.resolvers import traffic_finding
from istota.outbound import evidence, report, store, transcript
from istota.outbound.paths import PATHS
from istota.webui.router_stubs import require_auth, verify_origin
from istota.webui.settings_http import (
    NO_STORE, not_found, parse_id, read_string_body, refusal, request_config,
)

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_REASON_CHARS = 300
DEFAULT_DAYS = "7"


def require_admin(request: Request, user: dict = Depends(require_auth)) -> dict:
    # The host overrides this with its web admin gate, including local mode.
    config = getattr(request.app.state, "istota_config", None)
    if config is None or not config.is_named_admin(user["username"]):
        raise HTTPException(403, "admin only")
    return user


async def _in_db(config, work):
    """`work(conn)` in one transaction on a thread, or the refusal for a failed read."""
    def run():
        with db.get_db(Path(config.db_path)) as conn:
            return work(conn)

    try:
        return await asyncio.to_thread(run)
    except sqlite3.Error as exc:
        logger.error("traffic_web failed: %s", type(exc).__name__)
        return refusal(500, "error", "Something went wrong. Try again.")


@router.get("/admin/traffic")
async def admin_traffic(request: Request, _admin: dict = Depends(require_admin)):
    config = request_config(request)
    filters = _filters(request)
    if isinstance(filters, JSONResponse):
        return filters

    def work(conn):
        view = report.read(
            conn, filters, retention_days=config.scheduler.traffic_retention_days)
        users = sorted(
            (user_label(config, user_id) for user_id in view.pop("users")),
            key=lambda user: user["display_name"].casefold(),
        )
        for row in view["rows"]:
            row["users"] = [user_label(config, user_id) for user_id in row["users"]]
            for item in (row, *row["entries"]):
                _name(config, item)
        for item in view["paths"]["incomplete"]:
            _name(config, item)
        copied = {copy.task_id for copy in evidence.copies(conn)}
        return {
            "notify": config.traffic.notify,
            "evidence_full": evidence.is_full(config),
            "findings": [_finding(config, finding, copied) for finding in store.list_findings(conn)],
            "users": users, **view,
        }

    result = await _in_db(config, work)
    return result if isinstance(result, JSONResponse) else JSONResponse(result, headers=NO_STORE)


def _filters(request: Request) -> report.Filters | JSONResponse:
    """The filters of the query, or a refusal. Read by hand, since a framework validation
    error echoes its input."""
    query = request.query_params
    days, group = query.get("days", DEFAULT_DAYS), query.get("group", report.DESTINATION)
    path, named_by = query.get("path", ""), query.get("named_by", "")
    for name, value, allowed in (
        ("days", days, {str(period) for period in report.PERIODS}),
        ("group", group, set(report.GROUPS)),
        ("path", path, {"", *PATHS}),
        ("named_by", named_by, {"", *report.NAMED_BY}),
    ):
        if value not in allowed:
            return refusal(400, "invalid_filter", "There is no such filter.", name)
    return report.Filters(
        days=int(days), user=query.get("user", ""), path=path, named_by=named_by, group=group)


def _name(config, item: dict) -> None:
    """Users by their display name, and text a task chose with nothing hidden in it."""
    if "user_id" in item:
        item["user"] = user_label(config, item.pop("user_id"))
    for name in ("destination", "job_name"):
        if item.get(name):
            item[name] = visible_line(item[name])


def _finding(config, finding: store.Finding, copied: Iterable[int]) -> dict:
    """``copied``: the tasks that have a transcript, whatever finding lists them."""
    view = asdict(finding)
    view["transcripts"] = [task_id for task_id in finding.task_ids if task_id in copied]
    _name(config, view)
    view["closed_by"] = user_label(config, finding.closed_by) if finding.closed_by else None
    return view


@router.post("/admin/traffic/findings/{finding_id}")
async def admin_traffic_finding(
    finding_id: str, request: Request,
    admin: dict = Depends(require_admin), _csrf: None = Depends(verify_origin),
):
    config, parsed = request_config(request), parse_id(finding_id)
    if parsed is None:
        return not_found()
    body = await read_string_body(request, {"state", "reason"})
    if isinstance(body, JSONResponse):
        return body
    state, reason = body["state"], body["reason"].strip()
    if state not in store.STATES:
        return refusal(400, "invalid_state", "There is no such state.", "state")
    if len(reason) > MAX_REASON_CHARS or len(reason.splitlines()) > 1:
        return refusal(
            400, "invalid_reason", f"A reason is one line of at most {MAX_REASON_CHARS} characters.",
            "reason")

    def work(conn):
        decision = store.set_state(conn, parsed, state, admin=admin["username"], reason=reason)
        if decision.done and state != store.OPEN:
            traffic_finding.close(conn, parsed, by="web")
        gone = []
        if decision.done and state == store.EXPECTED and decision.finding is not None:
            gone = evidence.drop_rows(conn, config, decision.finding.task_ids)
        listed = decision.finding.task_ids if decision.finding else []
        return decision, gone, {copy.task_id for copy in evidence.copies(conn, listed)}

    answered = await _in_db(config, work)
    if isinstance(answered, JSONResponse):
        return answered
    decision, gone, copied = answered
    await asyncio.to_thread(evidence.remove_files, config, gone)
    if decision.finding is None:
        return not_found()
    view = _finding(config, decision.finding, copied)
    if not decision.done:
        detail = (
            "This finding is already closed." if decision.finding.id == parsed
            else "There is a newer finding about the same thing.")
        return JSONResponse(
            {"error": "conflict", "detail": detail, "field": None, "finding": view},
            status_code=409, headers=NO_STORE)
    logger.info("traffic_finding id=%s state=%s admin=%r", parsed, state, admin["username"])
    return JSONResponse({"finding": view}, headers=NO_STORE)


@router.get("/admin/traffic/findings/{finding_id}/transcript")
async def admin_traffic_transcript(
    finding_id: str, request: Request, admin: dict = Depends(require_admin),
):
    """A page of one copy of a task's transcript, the newest unless ``file`` names another.
    One 404 for everything that is missing, misspelt or not for this reader."""
    config, query = request_config(request), request.query_params
    finding_key, task_id = parse_id(finding_id), parse_id(query.get("task", ""))
    file_id, after = parse_id(query.get("file", "")), parse_id(query.get("after", "0"))
    if finding_key is None or task_id is None or after is None or (file_id is None and "file" in query):
        return not_found()
    reader = admin["username"]

    def work(conn):
        finding = store.finding(conn, finding_key)
        if finding is None or task_id not in finding.task_ids:
            return None
        task = db.get_task(conn, task_id)
        # Asked first: a task that is gone is in no room that could refuse it.
        if task is None or not task_readable_by(conn, task, reader):
            return None
        copies = evidence.copies(conn, [task_id])
        chosen = [copy for copy in copies if file_id in (None, copy.id)]
        if not chosen:
            return None
        listed = {copy.task_id for copy in evidence.copies(conn, finding.task_ids)}
        return task, copies, chosen[-1], _finding(config, finding, listed)

    found = await _in_db(config, work)
    if found is None:
        return not_found()
    if isinstance(found, JSONResponse):
        return found
    task, copies, copy, finding = found
    owner, asked = task.user_id == reader, task.confirmation_prompt is not None

    def read():
        with os.fdopen(evidence.open_copy(config, copy), encoding="utf-8", errors="replace") as handle:
            return transcript.page(handle, copy.format, owner=owner, asked=asked, after=after)

    try:
        entries, following = await asyncio.to_thread(read)
    except OSError:
        return not_found()
    return JSONResponse({
        "finding": finding,
        "task": {
            "id": task.id, "user": user_label(config, task.user_id), "source_type": task.source_type,
            "created_at": iso_utc(task.created_at), "completed_at": iso_utc(task.completed_at),
        },
        "asked": visible_text(task.prompt[:transcript.MAX_ENTRY_CHARS]),
        "files": [
            {"id": each.id, "attempt": each.attempt, "format": each.format, "left_out": each.left_out}
            for each in copies],
        "file": copy.id,
        "entries": [asdict(entry) for entry in entries],
        "next": following,
        "model_text_hidden": asked and not owner,
    }, headers=NO_STORE)
