"""A profile picture or the bot icon, handed from the web process to the daemon.

The web container cannot build a namespace, so it decodes no image
(`sandbox/decode_worker.py`, ISSUE-1506). The upload route stages the bytes, leaves a
request (`daemon_requests`) and waits for the answer inside the same HTTP
request; the daemon's `avatar-upload` gate normalizes the picture on its next
tick and stores it. The page sees the answer it always had. The route has
checked who may set which picture: a request names its user, and `bot` only
from the admin route.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from . import daemon_requests, shutdown
from .avatars import AvatarError

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

AVATAR_NAMESPACE = "_avatar_upload"
_STAGING_DIR_NAME = ".avatar-upload"

USER = "user"
BOT = "bot"

#: One user's uploads waiting at once.
MAX_PENDING_PER_USER = 2
#: How long the route waits. The gate looks once a second and a decode takes
#: well under one, so this is a daemon that is down or busy.
WAIT_SECONDS = 30.0
_LOOK_SECONDS = 0.25

_NO_ANSWER = "the server could not process the picture just now, please try again"


async def store_upload(
    config: "Config", user_id: str, target: str, raw: bytes, declared_format: str | None,
) -> dict:
    """Have the daemon normalize and store `raw`. Returns `{"hash", "bytes"}`.

    Raises `AvatarError` with the refusal the daemon answered, or a 503 when it
    did not answer in time, in which case the request is taken back.
    """
    request_id, staged = await asyncio.to_thread(
        _leave_request, config, user_id, target, raw, declared_format,
    )
    deadline = time.monotonic() + WAIT_SECONDS
    state = {"state": daemon_requests.PENDING}
    left = True
    try:
        while state["state"] == daemon_requests.PENDING and time.monotonic() < deadline:
            if not await shutdown.sleep_unless_shutdown(_LOOK_SECONDS):
                break
            state = await asyncio.to_thread(
                daemon_requests.request_state, config, AVATAR_NAMESPACE, user_id, request_id,
            )
        if state["state"] != daemon_requests.ANSWERED:
            left = False
            state = await asyncio.to_thread(
                _give_up, config, user_id, request_id, staged,
            )
    finally:
        # A client that went away cancels the wait, so this must not await.
        if left and state["state"] != daemon_requests.ANSWERED:
            asyncio.get_running_loop().run_in_executor(
                None, _take_back, config, request_id, staged,
            )
    result = state.get("result")
    if not isinstance(result, dict):
        logger.warning("avatar_upload_unanswered user=%s", user_id)
        raise AvatarError(503, _NO_ANSWER)
    if "hash" not in result:
        raise AvatarError(int(result.get("status", 503)), str(result.get("error") or _NO_ANSWER))
    return result


def _leave_request(
    config: "Config", user_id: str, target: str, raw: bytes, declared_format: str | None,
) -> tuple[str, str]:
    staged = daemon_requests.stage_upload(config, _STAGING_DIR_NAME, raw, ".img")
    try:
        request_id = daemon_requests.queue(
            config, AVATAR_NAMESPACE, user_id,
            {"target": target, "staged": staged, "declared": declared_format},
            max_pending=MAX_PENDING_PER_USER,
        )
    except BaseException as exc:
        daemon_requests.discard_staged(config, _STAGING_DIR_NAME, staged)
        if isinstance(exc, daemon_requests.TooManyRequests):
            raise AvatarError(429, "another picture is still being processed") from None
        raise
    return request_id, staged


def _give_up(config: "Config", user_id: str, request_id: str, staged: str) -> dict:
    """Take the request back, or its answer where the daemon was first."""
    if _take_back(config, request_id, staged):
        return {"state": daemon_requests.UNKNOWN}
    return daemon_requests.request_state(config, AVATAR_NAMESPACE, user_id, request_id)


def _take_back(config: "Config", request_id: str, staged: str) -> bool:
    withdrawn = False
    try:
        withdrawn = daemon_requests.withdraw(config, AVATAR_NAMESPACE, request_id)
    except Exception as exc:  # noqa: BLE001 - the daemon answers and prunes it instead
        logger.warning("avatar_upload_not_withdrawn err=%s", type(exc).__name__)
    daemon_requests.discard_staged(config, _STAGING_DIR_NAME, staged)
    return withdrawn


def requests_pending(config: "Config") -> bool:
    return daemon_requests.requests_pending(config, AVATAR_NAMESPACE)


def answer_pending(config: "Config") -> None:
    """Normalize and store every waiting upload, daemon-side."""
    daemon_requests.answer_pending(
        config, AVATAR_NAMESPACE, lambda request: _run(config, request),
        failed={"status": 503, "error": _NO_ANSWER},
    )


def _run(config: "Config", request: dict) -> dict:
    from istota import db

    from . import avatars

    user_id, target = request.get("user_id"), request.get("target")
    path = daemon_requests.staged_path(config, _STAGING_DIR_NAME, request.get("staged"))
    if path is None or not isinstance(user_id, str) or target not in (USER, BOT):
        return {"status": 400, "error": "not an upload"}
    try:
        raw = daemon_requests.read_staged(path)
        if raw is None:
            return {"status": 503, "error": _NO_ANSWER}
        image, digest = avatars.normalize(
            raw, declared_format=request.get("declared"),
            max_bytes=config.web.max_avatar_kb * 1024, config=config,
        )
    except AvatarError as exc:
        return {"status": exc.status, "error": exc.message}
    finally:
        path.unlink(missing_ok=True)
    with db.get_db(config.db_path) as conn:
        # In one write transaction with the store, so a page that was told the
        # upload failed does not find it stored.
        conn.execute("BEGIN IMMEDIATE")
        if not daemon_requests.still_waiting(conn, AVATAR_NAMESPACE, request["id"]):
            return {"status": 503, "error": _NO_ANSWER}
        if target == BOT:
            avatars.put_bot_avatar(conn, image=image, content_hash=digest)
        else:
            avatars.put_user_avatar(
                conn, user_id, source=avatars.SOURCE_UPLOAD, image=image, content_hash=digest,
            )
    return {"hash": digest, "bytes": len(image)}
