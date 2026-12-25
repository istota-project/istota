"""ntfy push surface.

ntfy is a one-way push channel (bot → device). Folding it into the transport
abstraction makes it a first-class delivery target so there is no parallel
delivery path left in the codebase — the daemon's POST lives here and nowhere
else, and goes out through `sandbox.service_http`, like the skill's. ``notifications._send_ntfy`` is now a thin sync shim that builds
``DeliveryOptions`` and calls this transport via ``run_coro``.

ntfy is a per-user connected service: there is no global ``[ntfy]`` block. Each
user supplies their own server URL, topic, and (optional) auth via the
encrypted ``secrets`` table; ``ntfy_settings`` resolves them. A user with no
topic configured gets ``resolve_target() -> None`` and no delivery.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import sqlite3
from functools import partial
from typing import TYPE_CHECKING

from istota.notifications import ntfy_headers
from istota.sandbox import service_http
from .._types import DeliveryOptions, IncomingMessage, TransportCapabilities

if TYPE_CHECKING:
    from ... import db
    from ...config import Config

logger = logging.getLogger("istota.transport.ntfy")

_NTFY_DEFAULT_PRIORITY = 3
_NTFY_DEFAULT_SERVER = "https://ntfy.sh"
_REQUEST_TIMEOUT = 10.0
_REQUEST_DEADLINE = 30.0
_MAX_RESPONSE_BYTES = 1024 * 1024

__all__ = ["NtfyTransport", "ntfy_settings", "send_ntfy_async"]


def ntfy_settings(config: "Config", user_id: str) -> dict[str, str] | None:
    """Resolve the user's ntfy settings from the encrypted secrets table.

    Returns None if the user hasn't configured a topic, or if the secrets DB is
    unreachable (missing path, no secrets table). Notifications are best-effort:
    a misconfigured DB must not raise into a heartbeat or scheduler loop. One
    SELECT fetches all ntfy keys at once — heartbeat polling fires this on every
    check, and 5× separate connections per send adds real WAL contention.
    """
    from istota.credentials import store as secrets_store

    db_path = config.db_path
    if not db_path:
        return None

    try:
        rows = secrets_store.get_service_secrets(db_path, user_id, "ntfy")
    except (sqlite3.Error, OSError, TypeError) as e:
        logger.warning("ntfy settings lookup failed for user %s: %s", user_id, e)
        return None

    topic = rows.get("topic")
    if not topic:
        return None
    return {
        "topic": topic,
        "server_url": rows.get("server_url") or _NTFY_DEFAULT_SERVER,
        "token": rows.get("token", ""),
        "username": rows.get("username", ""),
        "password": rows.get("password", ""),
    }


def _build_headers(
    settings: dict[str, str], options: DeliveryOptions, *, ascii_only: bool = False,
) -> dict[str, str]:
    """Assemble the request headers.

    Free-text values go through ``encode_header_value``, which RFC 2047-encodes
    anything non-ASCII — httpx serializes headers as ASCII, so an emoji title
    would otherwise raise and take the whole notification with it (ISSUE-213).
    ``ascii_only`` is the lossy fallback used by the retry below.
    """
    encode = ntfy_headers.ascii_header_value if ascii_only else ntfy_headers.encode_header_value

    headers: dict[str, str] = {}
    if settings["token"]:
        headers["Authorization"] = f"Bearer {settings['token']}"
    elif settings["username"]:
        credentials = base64.b64encode(
            f"{settings['username']}:{settings['password']}".encode()
        ).decode()
        headers["Authorization"] = f"Basic {credentials}"
    if options.title:
        title = encode(options.title)
        if title:
            headers["Title"] = title
    headers["Priority"] = str(
        options.priority if options.priority is not None else _NTFY_DEFAULT_PRIORITY
    )
    if options.tags:
        tags = encode(options.tags)
        if tags:
            headers["Tags"] = tags
    if options.markdown:
        # Rendered in ntfy's web app; a phone popup shows the source either way.
        # Set unconditionally — it's a fixed ASCII literal, so the lossy retry
        # has nothing to flatten and must not silently downgrade the render mode.
        headers["Markdown"] = "yes"
    return headers


def _post_ntfy_blocking(
    settings: dict[str, str], message: str, options: DeliveryOptions,
    raise_errors: bool = False, *, private_hosts=(),
) -> bool:
    """The blocking POST. Runs in a thread executor so it never blocks the
    persistent asyncio loop the transport is awaited on. ``private_hosts`` is
    ``config.ntfy.private_hosts``: without it only a public server is reached."""
    for ascii_only in (False, True):
        try:
            url = (f"{service_http.base_url(settings['server_url'])}/"
                   f"{service_http.path_segment(settings['topic'])}")
            response = service_http.send(
                "POST", url, consumer="ntfy", private_hosts=private_hosts, content=message,
                headers=_build_headers(settings, options, ascii_only=ascii_only),
                timeout=_REQUEST_TIMEOUT, deadline_seconds=_REQUEST_DEADLINE,
                max_bytes=_MAX_RESPONSE_BYTES,
            )
            response.raise_for_status()
            return True
        except UnicodeEncodeError as e:
            # Shouldn't happen — encode_header_value emits pure ASCII — but a
            # title must never cost us the body, so flatten and try once more.
            if ascii_only:
                if raise_errors:
                    raise
                logger.error("Failed to send ntfy notification: %s", e)
                return False
            logger.warning(
                "ntfy header encoding failed (%s); retrying with ASCII-only headers", e,
            )
        except Exception as e:
            if raise_errors:
                raise
            logger.error("Failed to send ntfy notification: %s", e)
            return False
    return False


async def send_ntfy_async(
    config: "Config", user_id: str, message: str,
    options: DeliveryOptions | None = None,
) -> bool:
    """Resolve the user's ntfy settings and POST (off-loop). The single ntfy
    delivery code path; both ``NtfyTransport.deliver`` and the
    ``notifications._send_ntfy`` shim funnel through here."""
    settings = ntfy_settings(config, user_id)
    if settings is None:
        logger.warning("ntfy not configured for user %s", user_id)
        return False
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, partial(
        _post_ntfy_blocking, settings, message, options or DeliveryOptions(),
        private_hosts=config.ntfy.private_hosts,
    ))


class NtfyTransport:
    """One-way push adapter over a user's ntfy server."""

    name = "ntfy"
    capabilities = TransportCapabilities(
        supports_edit=False,
        supports_threading=False,
        supports_progress_ack=False,
        supports_typing=False,
        max_message_length=None,
        surface_class="push",
    )

    def __init__(self, config: "Config"):
        self._config = config

    async def poll(self) -> list[IncomingMessage]:
        return []

    async def deliver(
        self, target: str, text: str, *,
        task: "db.Task | None" = None,
        reply_to: int | None = None,
        reference_id: str | None = None,
        threaded: bool = False,
        options: DeliveryOptions | None = None,
    ) -> int | None:
        """Push ``text`` to the task user's ntfy topic. The user id comes from
        the task (the topic + auth are resolved from that user's secrets);
        ``target`` is advisory. Returns None — ntfy has no message-id concept."""
        if task is None:
            return None
        await send_ntfy_async(self._config, task.user_id, text, options)
        return None

    async def edit(self, target: str, message_id: int, text: str) -> None:
        return None

    async def download_attachment(self, remote_ref: str, local_path: str) -> None:
        return None

    def resolve_target(self, task: "db.Task") -> str | None:
        """The user's ntfy topic, or None when unconfigured."""
        settings = ntfy_settings(self._config, task.user_id)
        return settings["topic"] if settings else None
