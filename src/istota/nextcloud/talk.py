"""Nextcloud Talk API client."""

import logging
import re
from collections.abc import Callable
from contextlib import asynccontextmanager

import httpx

from istota.config import Config
from .ocs import OcsError, ocs_data

logger = logging.getLogger("istota.nextcloud.talk")

# Pages of a filtered search read before giving a short answer.
_SEARCH_MAX_PAGES = 10

# Backward-compat exports: a few tests / callers still import these. The
# resolver no longer drives off them — it walks messageParameters and
# dispatches on each param's `type` (see _resolve_param) — but the bare-{file}
# leak (ISSUE-132) is why the old `\d+`-anchored file pattern is gone.
FILE_PLACEHOLDER_PATTERN = re.compile(r'\{file\d*\}')
MENTION_PLACEHOLDER_PATTERN = re.compile(r'\{(mention-(?:user|call|federated-user)\d+)\}')


# Nextcloud answering a Talk read with something that is not an OCS envelope.
# An alias, not a subclass: `istota.nextcloud.ocs.ocs_data` raises the shared type, and
# every `except TalkResponseError` / `pytest.raises(TalkResponseError)` in the
# tree has to keep catching what this file's reads actually raise.
TalkResponseError = OcsError


def _write_data(response, what: str) -> dict:
    """``ocs.data`` from a Talk write, as a dict the caller can read an id off.

    ``ocs_data``'s ``default`` substitutes for a JSON ``null`` only, and PHP
    encodes an empty ``data`` as ``[]`` rather than ``{}`` — so folding a
    non-dict onto the same empty default is what stops an `AttributeError` on
    a write that Nextcloud accepted. The three writes share it because all
    three of their id-reading callers would otherwise carry the check.
    """
    data = ocs_data(response, what, default={})
    return data if isinstance(data, dict) else {}


def _last_given(response) -> int | None:
    """The last comment a chat read covered, from ``X-Chat-Last-Given``.

    Talk drops expired and invisible comments from the body of a window it
    read whole, so a page can come back short, or empty, with more after it.
    This header names the last comment the window held, hidden or not, and is
    the only safe place to page on (ISSUE-1235). ``None`` when it is absent.
    """
    raw = response.headers.get("X-Chat-Last-Given")
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    # `isdigit` alone accepts "²", which `int` then refuses.
    if not (raw.isascii() and raw.isdigit()):
        return None
    return int(raw)


def _resolve_param(key: str, param: dict, bot_username: str | None) -> str | None:
    """Render a single Nextcloud Talk rich-object param to its display form.

    Dispatches on the param's `type` so the whole class of objects is covered
    at once instead of one regex per type (ISSUE-132). `key` (the placeholder
    name, e.g. ``file0`` / ``mention-user1``) is a fallback when a cached/legacy
    param omits `type`. Returns the replacement string, or ``None`` to mean
    "strip" (the bot's own mention).
    """
    obj_type = param.get("type", "")
    name = param.get("name") or param.get("id") or ""

    # Legacy / cache params often omit `type`; fall back to the key prefix so a
    # bare {file0} (name-only param) still renders as a file attachment.
    if not obj_type:
        if key.startswith("file"):
            obj_type = "file"
        elif key.startswith("mention-"):
            obj_type = "user"

    if obj_type in ("user", "federated-user"):
        if bot_username is not None and param.get("id") == bot_username:
            return None  # strip the bot's own mention from the prompt
        return f"@{name}" if name else ""
    if obj_type == "guest":
        return f"@{name}" if name else ""
    if obj_type in ("call", "mention-call"):
        return "@all"
    if obj_type == "file":
        return f"[{param.get('name', 'file')}]"
    if obj_type == "talk-poll":
        return f"[poll: {name}]" if name else "[poll]"
    if obj_type == "deck-card":
        return f"[card: {name}]" if name else "[card]"
    if obj_type in ("geo-location", "location"):
        return f"[location: {name}]" if name else "[location]"
    # Unknown rich object: best-effort name/id, else strip the token.
    return name


def clean_message_content(message: dict, bot_username: str | None = None) -> str:
    """
    Clean up message content, replacing rich-object placeholders with readable text.

    Walks ``messageParameters`` and substitutes every ``{key}`` it finds in the
    body with the param's display form, dispatched on its ``type`` — files,
    @mentions (user / federated / guest / call), polls, deck cards, locations,
    and an id/name fallback for anything else. This resolves the whole family of
    Nextcloud Talk rich objects rather than the two narrow cases (``{fileN}`` /
    ``{mention-…N}``) the old regex pair handled, so single-file ``{file}``
    shares and every non-mention object stop leaking literal tokens into the web
    transcript (ISSUE-132).

    When ``bot_username`` is provided, the bot's own @mention is stripped from
    the body (so its prompt reads naturally); other mentions become @DisplayName.
    """
    content = message.get("message", "")
    message_params = message.get("messageParameters", {})

    # Handle case where messageParameters is an empty list instead of dict.
    if not isinstance(message_params, dict) or not message_params:
        return content

    stripped_any = False
    for key, param in message_params.items():
        token = "{" + key + "}"
        if token not in content or not isinstance(param, dict):
            continue
        replacement = _resolve_param(key, param, bot_username)
        if replacement is None:
            replacement = ""
            stripped_any = True
        content = content.replace(token, replacement)

    # Collapse whitespace left behind by a stripped bot mention. Gated on the
    # strip actually happening so other content is returned byte-for-byte.
    if stripped_any:
        content = re.sub(r'  +', ' ', content).strip()

    return content


class TalkClient:
    """Client for Nextcloud Talk user API (not bot API).

    Two auth modes: the default basic-auth mode acts as the configured bot
    account; ``bearer_token`` switches every request to
    ``Authorization: Bearer <token>`` — a *user-scoped* OAuth2 access token,
    so the client acts as that user (post-as-user mirroring, read-marker
    sync). Bearer instances are short-lived, constructed per request in the
    web process; the daemon's persistent singleton stays basic-auth.
    """

    # Default timeout for short API calls (list rooms, send message, etc.).
    # httpx default is 5s which is too aggressive when the server is busy
    # (e.g. during task execution).
    DEFAULT_TIMEOUT = 15

    def __init__(
        self,
        config: Config,
        bearer_token: str | None = None,
        timeout: float | None = None,
    ):
        self.config = config
        self.base_url = config.nextcloud.url.rstrip("/")
        self.bearer_token = bearer_token
        # Per-instance default timeout override — the short-lived bearer
        # clients in the web request path use a tighter bound (~5s) than the
        # daemon's DEFAULT_TIMEOUT so a slow NC can't stall a web request.
        self._timeout = timeout if timeout is not None else self.DEFAULT_TIMEOUT
        # httpx treats auth=None as "no auth" — bearer mode carries its
        # credential in the Authorization header instead.
        self.auth = (
            None
            if bearer_token
            else (config.nextcloud.username, config.nextcloud.app_password)
        )
        # Persistent httpx client, created lazily on the persistent asyncio loop
        # via get_talk_client(). Until Stage 6 the methods below still open a
        # transient client per call; this one is created and idle.
        self._client: httpx.AsyncClient | None = None
        self._closed = False

    def _headers(self, *, json_body: bool = False) -> dict:
        """Standard OCS headers, plus the bearer credential when in user mode."""
        headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        return headers

    @property
    def is_closed(self) -> bool:
        return self._closed

    async def _ensure_open(self) -> httpx.AsyncClient:
        """Return the persistent httpx client, creating it on first use.

        Must be awaited on the loop that will run the requests (the persistent
        runtime loop), so the client's connection pool is bound to that loop.
        """
        if self._closed:
            raise RuntimeError("TalkClient is closed")
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def aclose(self) -> None:
        """Close the persistent httpx client. Idempotent."""
        self._closed = True
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def send_message(
        self,
        conversation_token: str,
        message: str,
        reply_to: int | None = None,
        reference_id: str | None = None,
    ) -> dict:
        """Send a message to a Talk conversation using user API.

        Returns the posted message's ``ocs.data`` dict — its ``id`` is what
        every caller wants — like every other read on this client. It answered
        the whole response body until ISSUE-463, which is why three callers
        unwrapped the envelope themselves.
        """
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat/{conversation_token}"

        data = {"message": message}
        if reply_to:
            data["replyTo"] = reply_to
        if reference_id:
            data["referenceId"] = reference_id

        logger.debug("Sending message to %s (%d chars)", conversation_token, len(message))
        client = await self._ensure_open()
        response = await client.post(
            url,
            auth=self.auth,
            headers=self._headers(json_body=True),
            json=data,
        )
        response.raise_for_status()
        return _write_data(response, f"send message to {conversation_token}")

    async def edit_message(
        self,
        conversation_token: str,
        message_id: int,
        message: str,
    ) -> dict:
        """Edit an existing message in a Talk conversation.

        Returns the edited message's ``ocs.data`` dict."""
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat"
            f"/{conversation_token}/{message_id}"
        )

        logger.debug(
            "Editing message %d in %s (%d chars)",
            message_id, conversation_token, len(message),
        )
        client = await self._ensure_open()
        response = await client.put(
            url,
            auth=self.auth,
            headers=self._headers(json_body=True),
            json={"message": message},
        )
        response.raise_for_status()
        return _write_data(
            response, f"edit message {message_id} in {conversation_token}",
        )

    async def delete_message(
        self, conversation_token: str, message_id: int,
    ) -> dict:
        """Delete a message from a Talk conversation.

        Returns the placeholder message's ``ocs.data`` dict.

        Talk replaces the message with a "Message deleted by …" placeholder
        rather than removing the row, and only the author (or a moderator) may
        do it — so which credential this client carries decides whether the
        call succeeds. A `403` therefore means "not yours to delete", not a
        misconfiguration, and callers propagating a web-side delete treat it as
        an expected outcome.
        """
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat"
            f"/{conversation_token}/{message_id}"
        )
        logger.debug(
            "Deleting message %d in %s", message_id, conversation_token,
        )
        client = await self._ensure_open()
        response = await client.delete(
            url, auth=self.auth, headers=self._headers(),
        )
        response.raise_for_status()
        return _write_data(
            response, f"delete message {message_id} in {conversation_token}",
        )

    async def add_reaction(
        self, conversation_token: str, message_id: int, reaction: str,
    ) -> dict:
        """React to a message with one emoji (ISSUE-655).

        Returns the ``ocs.data`` dict, the message's reactions. Talk answers
        200 when the reaction is already there and 201 when it added it; both
        are success.
        """
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/reaction"
            f"/{conversation_token}/{message_id}"
        )
        client = await self._ensure_open()
        response = await client.post(
            url,
            auth=self.auth,
            headers=self._headers(json_body=True),
            json={"reaction": reaction},
        )
        response.raise_for_status()
        return _write_data(
            response, f"react to message {message_id} in {conversation_token}",
        )

    async def create_conversation(
        self, name: str, room_type: int = 2,
    ) -> dict:
        """Create a Talk conversation (default roomType=2, a group room) owned
        by the configured account. Returns the new room's ``ocs.data`` dict
        (carrying its ``token``). Used by the web "Also open in Talk" promote."""
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room"
        client = await self._ensure_open()
        response = await client.post(
            url,
            auth=self.auth,
            headers=self._headers(json_body=True),
            json={"roomType": room_type, "roomName": name[:200]},
        )
        response.raise_for_status()
        return ocs_data(response, f"create conversation {name!r}", default={})

    async def add_participant(
        self, conversation_token: str, participant: str, source: str = "users",
    ) -> dict:
        """Add a participant to a conversation (default source=users — a
        Nextcloud user id)."""
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room"
            f"/{conversation_token}/participants"
        )
        client = await self._ensure_open()
        response = await client.post(
            url,
            auth=self.auth,
            headers=self._headers(json_body=True),
            json={"newParticipant": participant, "source": source},
        )
        response.raise_for_status()
        return ocs_data(
            response, f"add participant to {conversation_token}", default={},
        )

    async def rename_conversation(
        self, conversation_token: str, name: str,
    ) -> None:
        """Rename a Talk conversation (propagates a web room rename to Talk)."""
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room"
            f"/{conversation_token}"
        )
        client = await self._ensure_open()
        response = await client.put(
            url,
            auth=self.auth,
            headers=self._headers(json_body=True),
            json={"roomName": name[:200]},
        )
        response.raise_for_status()

    async def set_conversation_description(
        self, conversation_token: str, description: str,
    ) -> None:
        """Set a conversation's description."""
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room"
            f"/{conversation_token}/description"
        )
        client = await self._ensure_open()
        response = await client.put(
            url,
            auth=self.auth,
            headers=self._headers(json_body=True),
            json={"description": description[:500]},
        )
        response.raise_for_status()

    async def leave_conversation(self, conversation_token: str) -> None:
        """Remove the authenticated account from a conversation."""
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room"
            f"/{conversation_token}/participants/self"
        )
        client = await self._ensure_open()
        response = await client.delete(
            url, auth=self.auth, headers=self._headers(),
        )
        response.raise_for_status()

    async def delete_conversation(self, conversation_token: str) -> None:
        """Delete a conversation for everyone. Destructive."""
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room/{conversation_token}"
        client = await self._ensure_open()
        response = await client.delete(
            url, auth=self.auth, headers=self._headers(),
        )
        response.raise_for_status()

    async def search_mentions(
        self, conversation_token: str, search: str, limit: int = 20,
    ) -> list[dict]:
        """Candidates the bot could @mention in a conversation."""
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat"
            f"/{conversation_token}/mentions"
        )
        client = await self._ensure_open()
        response = await client.get(
            url,
            auth=self.auth,
            headers=self._headers(),
            params={"search": search, "limit": limit},
        )
        response.raise_for_status()
        return ocs_data(
            response, f"search mentions in {conversation_token}", default=[],
        )

    async def share_file(self, conversation_token: str, path: str) -> dict:
        """Post a file into a conversation.

        A Talk attachment is a share of type 10 whose ``shareWith`` is the
        conversation token — the one operation that bridges the file and chat
        surfaces.
        """
        url = f"{self.base_url}/ocs/v2.php/apps/files_sharing/api/v1/shares"
        client = await self._ensure_open()
        response = await client.post(
            url,
            auth=self.auth,
            headers=self._headers(),
            data={
                "path": path,
                "shareType": 10,
                "shareWith": conversation_token,
            },
        )
        response.raise_for_status()
        return ocs_data(
            response, f"share file into {conversation_token}", default={},
        )

    async def search_messages(
        self, query: str, conversation_token: str | None = None, limit: int = 20,
        *, keep: Callable[[list[dict]], list[dict]] | None = None,
    ) -> dict:
        """Search Talk messages through the unified-search provider.

        The same endpoint the ``!search`` command reads, so one implementation
        serves both the user-facing command and the agent.

        ``conversation_token`` restricts results to that conversation, and is
        applied here rather than server-side. The provider's ``from`` parameter
        means "the page I am currently on" and makes it *exclude* that
        conversation — passing the token there returned every room except the
        one asked for, which is worse than not filtering at all.

        ``keep`` filters each page's entries. With either filter, pages are read
        until ``limit`` entries are left, the results end or
        ``_SEARCH_MAX_PAGES`` is reached, so an entry left out neither takes a
        place in the answer nor shows as a gap in it.
        """
        url = f"{self.base_url}/ocs/v2.php/search/providers/talk-message/search"
        wanted = max(1, limit)
        filtering = bool(conversation_token or keep)
        params: dict[str, str] = {
            "term": query,
            "limit": str(wanted * 5 if filtering else wanted),
        }
        client = await self._ensure_open()
        kept: list[dict] = []
        data: dict = {}
        for _ in range(_SEARCH_MAX_PAGES if filtering else 1):
            response = await client.get(
                url, auth=self.auth, headers=self._headers(), params=params,
            )
            response.raise_for_status()
            data = ocs_data(response, f"search messages for {query!r}", default={})
            if not filtering or not isinstance(data, dict):
                return data
            page = data.get("entries") or []
            entries = [
                e for e in page
                if not conversation_token
                or (e.get("attributes") or {}).get("conversation") == conversation_token
            ]
            kept += keep(entries) if keep else entries
            cursor = data.get("cursor")
            if len(kept) >= wanted or not page or not data.get("isPaginated"):
                break
            if cursor is None or str(cursor) == params.get("cursor"):
                break
            params = {**params, "cursor": str(cursor)}
        return {**data, "entries": kept[:wanted]}

    async def mark_conversation_read(
        self, conversation_token: str, *, raise_on_error: bool = False,
    ) -> bool:
        """Mark a whole conversation read for the authenticated identity.

        ``POST /chat/{token}/read`` with no ``lastReadMessage`` marks everything
        read (Talk capability ``chat-read-last``). Used with a user bearer token
        to sync the web UI's mark-read into Nextcloud Talk.

        `raise_on_error` decides who handles a failure. The default swallows
        everything and returns a bool, which is what a fire-and-forget caller
        wants. But swallowing here means the caller never sees a *status*, and a
        401 on a stale-but-present access token is then indistinguishable from a
        moved endpoint or a Talk outage — so the one place that can actually act
        on the difference could not (ISSUE-333). Pass True to get the
        `httpx.HTTPStatusError` and decide for yourself.

        The failure log carries the status either way. Without it the warning
        named the exception and not the code, which is what made the reported
        incident unreadable from the log.
        """
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat"
            f"/{conversation_token}/read"
        )
        try:
            client = await self._ensure_open()
            response = await client.post(
                url,
                auth=self.auth,
                headers=self._headers(),
                timeout=5,
            )
            response.raise_for_status()
            return True
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            logger.warning(
                "mark_conversation_read failed for %s: status=%s %s: %s",
                conversation_token, status, type(e).__name__, e,
            )
            if raise_on_error:
                raise
            return False

    async def list_conversations(self) -> list[dict]:
        """List all conversations the user is part of."""
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room"

        client = await self._ensure_open()
        response = await client.get(
            url,
            auth=self.auth,
            headers=self._headers(),
        )
        response.raise_for_status()
        return ocs_data(response, "list conversations", default=[])

    async def poll_messages(
        self,
        conversation_token: str,
        last_known_message_id: int | None = None,
        timeout: int = 30,
        limit: int = 50,
    ) -> list[dict]:
        """
        Poll for messages in a conversation.

        If last_known_message_id is provided:
            Uses lookIntoFuture=1 for long-polling - blocks until new messages
            arrive or timeout is reached. Returns empty list on timeout (304).

        If last_known_message_id is None or 0:
            Fetches recent message history (lookIntoFuture=0). Returns messages
            in oldest-first order for processing.
        """
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat/{conversation_token}"

        if last_known_message_id:
            # Normal long-poll for new messages
            params = {
                "lookIntoFuture": 1,
                "timeout": timeout,
                "limit": limit,
                "lastKnownMessageId": last_known_message_id,
            }
            request_timeout = timeout + 10
        else:
            # First poll - fetch recent history (non-blocking)
            params = {
                "lookIntoFuture": 0,
                "limit": limit,
            }
            request_timeout = 30  # standard timeout for history fetch

        client = await self._ensure_open()
        # Per-request timeout override: the persistent client's default is
        # DEFAULT_TIMEOUT, but a long-poll needs timeout+10 (history fetch 30).
        response = await client.get(
            url,
            auth=self.auth,
            headers=self._headers(),
            params=params,
            timeout=request_timeout,
        )
        # 304 means no new messages (timeout)
        if response.status_code == 304:
            return []
        response.raise_for_status()

        messages = ocs_data(
            response, f"poll {conversation_token}", default=[],
        )

        # History fetch returns newest-first, reverse for oldest-first processing
        if not last_known_message_id and messages:
            messages = list(reversed(messages))

        return messages

    async def get_latest_message_id(self, conversation_token: str) -> int | None:
        """
        Get the ID of the most recent message in a conversation.

        Used for initializing poll state without processing historical messages.
        """
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat/{conversation_token}"

        client = await self._ensure_open()
        response = await client.get(
            url,
            auth=self.auth,
            headers=self._headers(),
            params={"lookIntoFuture": 0, "limit": 1},
        )
        response.raise_for_status()
        messages = ocs_data(
            response, f"latest message id {conversation_token}", default=[],
        )
        if messages:
            return messages[0].get("id")
        return None

    async def fetch_chat_history(
        self, conversation_token: str, limit: int = 100,
        timeout: float = 30,
    ) -> list[dict]:
        """Fetch recent chat messages for context building.

        Returns up to ``limit`` messages in oldest-first order.
        Uses lookIntoFuture=0 (history fetch) without lastKnownMessageId
        to get the most recent messages.

        ``timeout`` defaults to the 30s this read has always used. The Talk
        transport's idempotency readback passes a much tighter one: it runs
        inside a retry ladder on a thread that is blocking a task's start or
        its completion, so a slow-but-reachable Nextcloud would otherwise
        multiply the wait rather than shorten it (ISSUE-405).
        """
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat/{conversation_token}"

        client = await self._ensure_open()
        response = await client.get(
            url,
            auth=self.auth,
            headers=self._headers(),
            params={"lookIntoFuture": 0, "limit": limit},
            timeout=timeout,
        )
        response.raise_for_status()
        messages = ocs_data(
            response, f"chat history {conversation_token}", default=[],
        )
        # History fetch returns newest-first, reverse for oldest-first
        if messages:
            messages = list(reversed(messages))
        return messages

    async def get_signaling_settings(self) -> dict:
        """Talk's signaling settings for the authenticated account.

        Returns ``server`` (the HPB URL), ``signalingMode`` and
        ``helloAuthParams`` carrying both a ``1.0`` (userid + ticket) and a
        ``2.0`` (JWT) form (``SignalingController.php:263-289``);
        ``transport/talk/signaling.parse_settings`` reads the shape.

        No ``token`` parameter — the neutral point, which is what a
        non-room-specific call wants. The credential it mints is per *user*,
        so one fetch serves every room's connection, and the settings call is
        the thing a burst of reconnects shares rather than repeats.

        **Called before every non-resume hello, uncached beyond a few
        seconds.** Talk mints the JWT ``exp = iat + 60`` (``lib/Config.php:815``)
        and the signaling server allows a minute of leeway either way
        (``hub.go:147``), so a token held across a backoff of more than a
        minute or two comes back ``token_expired``.
        """
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v3/signaling/settings"
        )

        client = await self._ensure_open()
        response = await client.get(
            url,
            auth=self.auth,
            headers=self._headers(),
        )
        response.raise_for_status()
        return ocs_data(response, "signaling settings", default={})

    async def join_room_session(self, conversation_token: str) -> str:
        """Create a Talk session for this account in a room, and return its id.

        ``POST …/participants/active``. This is what puts istota in the room's
        participant list and what the signaling server's ping loop then keeps
        warm; the returned id is the ``sessionid`` of the signaling room-join
        frame. ``force: true`` is what the reference client sends and what
        supersedes a previous session (``participantsService.js:32-34``,
        ``RoomController.php:2165-2172``).

        An answer with no ``sessionId`` raises rather than returning an empty
        string. A room join built without one does not degrade to a
        user-scoped join: the signaling server substitutes its own public
        session id for the empty one (``hub.go:1937-1943``) and Nextcloud
        answers the generic ``no_such_room``, which also means "no such room"
        and "not a participant". Naming the real cause here is the only place
        it can be named.
        """
        url = (
            f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room"
            f"/{conversation_token}/participants/active"
        )

        client = await self._ensure_open()
        response = await client.post(
            url,
            auth=self.auth,
            headers=self._headers(json_body=True),
            json={"force": True},
        )
        response.raise_for_status()
        data = ocs_data(
            response, f"join room session {conversation_token}", default={},
        )
        raw = data.get("sessionId") if isinstance(data, dict) else None
        session_id = raw.strip() if isinstance(raw, str) else None
        if not session_id:
            raise TalkResponseError(
                f"join room session {conversation_token}: no sessionId in the "
                f"OCS data (keys: {sorted(data) if isinstance(data, dict) else type(data).__name__})"
            )
        return session_id

    async def get_participants(self, conversation_token: str) -> list[dict]:
        """Get participants of a conversation."""
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room/{conversation_token}/participants"

        client = await self._ensure_open()
        response = await client.get(
            url,
            auth=self.auth,
            headers=self._headers(),
        )
        response.raise_for_status()
        return ocs_data(
            response, f"participants of {conversation_token}", default=[],
        )

    async def get_conversation_info(self, conversation_token: str) -> dict:
        """Get conversation metadata (displayName, type, etc.)."""
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v4/room/{conversation_token}"

        client = await self._ensure_open()
        response = await client.get(
            url,
            auth=self.auth,
            headers=self._headers(),
        )
        response.raise_for_status()
        return ocs_data(
            response, f"conversation info {conversation_token}", default={},
        )

    async def fetch_full_history(
        self, conversation_token: str, batch_size: int = 200,
    ) -> list[dict]:
        """Fetch complete message history by paginating backwards.

        Returns all messages in oldest-first order.
        """
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat/{conversation_token}"
        all_messages: list[dict] = []
        last_known_id: int | None = None

        client = await self._ensure_open()
        while True:
            params: dict = {"lookIntoFuture": 0, "limit": batch_size}
            if last_known_id is not None:
                params["lastKnownMessageId"] = last_known_id

            response = await client.get(
                url,
                auth=self.auth,
                headers=self._headers(),
                params=params,
                timeout=30,
            )
            if response.status_code == 304:
                break
            response.raise_for_status()

            messages = ocs_data(
                response, f"full history {conversation_token}", default=[],
            )
            # API returns newest-first; collect all then reverse at end
            all_messages.extend(messages)

            # A short page is not the end when the header is there: only a
            # 304 is. Without it, the oldest message returned and a short page
            # are all there is to go on.
            given = _last_given(response)
            if given is not None:
                if last_known_id is not None and given >= last_known_id:
                    break
                last_known_id = given
                continue
            if not messages:
                break
            last_known_id = messages[-1]["id"]
            if len(messages) < batch_size:
                break

        # Reverse to oldest-first order
        all_messages.reverse()
        return all_messages

    async def fetch_messages_since(
        self, conversation_token: str, since_id: int, batch_size: int = 200,
        *, timeout: float = 30, max_pages: int | None = None,
    ) -> list[dict]:
        """Fetch messages newer than since_id by paginating forward.

        Returns messages in oldest-first order, read until Talk answers 304,
        which costs one request more than the pages that held messages: a
        short page proves nothing when Talk can drop comments from the body.
        A failure on any request, that last one included, raises and discards
        what was read, so the caller refetches from the same cursor.
        ``max_pages`` and a short
        ``timeout`` bound a caller that needs only the first few messages
        (the answer-quote check, ISSUE-641).
        """
        url = f"{self.base_url}/ocs/v2.php/apps/spreed/api/v1/chat/{conversation_token}"
        all_messages: list[dict] = []
        current_id = since_id

        client = await self._ensure_open()
        pages = 0
        while True:
            params = {
                "lookIntoFuture": 1,
                "timeout": 0,
                "limit": batch_size,
                "lastKnownMessageId": current_id,
            }

            response = await client.get(
                url,
                auth=self.auth,
                headers=self._headers(),
                params=params,
                timeout=timeout,
            )
            pages += 1
            if response.status_code == 304:
                break
            response.raise_for_status()

            messages = ocs_data(
                response, f"messages since {since_id} in {conversation_token}",
                default=[],
            )
            all_messages.extend(messages)
            if max_pages is not None and pages >= max_pages:
                break

            # Paged on the header, so a window Talk returned short reads on
            # rather than leaving the rest above the cursor (ISSUE-1235).
            given = _last_given(response)
            if given is not None:
                if given <= current_id:
                    break
                current_id = given
                continue
            if not messages:
                break
            current_id = messages[-1]["id"]
            if len(messages) < batch_size:
                break

        return all_messages

    async def download_attachment(
        self,
        file_path: str,
        local_path: str,
    ) -> None:
        """Download a file attachment from Nextcloud via WebDAV.

        Note: This only works for files in the bot user's own storage.
        For Talk attachments, files are automatically synced to the bot's
        Talk folder when the bot user is a conversation participant.
        """
        url = f"{self.base_url}/remote.php/webdav/{file_path.lstrip('/')}"

        client = await self._ensure_open()
        response = await client.get(url, auth=self.auth)
        response.raise_for_status()

        with open(local_path, "wb") as f:
            f.write(response.content)


@asynccontextmanager
async def transient_client(config: Config):
    """A short-lived TalkClient for a process with no persistent runtime.

    The daemon holds a single pooled client on the persistent asyncio loop, and
    no daemon path may construct its own (see .claude/rules/transport.md). The
    skill CLI is the documented exemption: it is a one-shot subprocess making
    one or two requests, so spinning up the persistent runtime would cost more
    than it buys. **Only the nextcloud skill CLI should use this.**
    """
    client = TalkClient(config)
    try:
        yield client
    finally:
        await client.aclose()


_FENCE_LINE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")


def _cut_point(text: str, limit: int) -> int:
    """Where to cut ``text`` so the part before it fits in ``limit``.

    A paragraph break, then a newline, then a sentence end, each only in the
    second half of the chunk, and a hard cut as the last resort.
    """
    chunk = text[:limit]
    split_pos = chunk.rfind("\n\n")

    if split_pos < limit // 2:
        split_pos = chunk.rfind("\n")

    if split_pos < limit // 2:
        for sep in (". ", "! ", "? "):
            pos = chunk.rfind(sep)
            if pos >= limit // 2:
                split_pos = pos + len(sep) - 1  # include the punctuation
                break

    if split_pos < limit // 2:
        split_pos = limit

    # Never zero, whatever the branches above decided. Only reachable once
    # `limit` is 1 or less, the degenerate regime `split_message` floors; the
    # two together are what stop a small `max_length` hanging the caller
    # rather than splitting badly.
    return max(split_pos, 1)


def _open_fence(text: str) -> tuple[int, str, str] | None:
    """The code fence still open at the end of ``text``, or None.

    Returns the offset of its opening line, that line, and the line that
    closes it. Pairing follows CommonMark: the closer uses the opener's
    character, is at least as long, and carries no info string, and a
    backtick fence's info string holds no backtick. Two other copies of the
    pairing serve other purposes: ``lib.markdown_headings.closed_fence_lines``
    ignores an unclosed fence by design, and ``lib.markdown_plain`` strips
    fences; neither applies the backtick rule. An unclosed fence counts here,
    because Talk renders it as code to the end of the part.
    """
    open_at: int | None = None
    opener_line = closer = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        m = _FENCE_LINE.match(line.rstrip("\n"))
        if m is not None:
            indent, run, rest = m.groups()
            if open_at is None:
                # A backtick fence's info string may not hold a backtick.
                if not (run[0] == "`" and "`" in rest):
                    open_at, opener_line, closer = offset, line.rstrip("\n"), indent + run
            elif run[0] == closer.lstrip()[0] and len(run) >= len(closer.lstrip()) \
                    and not rest.strip():
                open_at = None
        offset += len(line)
    if open_at is None:
        return None
    return open_at, opener_line, closer


def _closes(line: str, closer: str) -> bool:
    m = _FENCE_LINE.match(line)
    return (
        m is not None
        and m.group(2)[0] == closer.lstrip()[0]
        and len(m.group(2)) >= len(closer.lstrip())
        and not m.group(3).strip()
    )


def _at_line_break(text: str, pos: int) -> bool:
    return "\n" in text[max(pos - 1, 0):pos + 1]


def _off_a_fence_run(text: str, pos: int) -> int:
    """Move a mid-line cut back until the rest of its line is not a fence.

    The text after a cut starts a line of its own in the next part, so a hard
    cut just before the ``` that ends a long code line would turn it into a
    closing fence.
    """
    while (
        pos > 1
        and not _at_line_break(text, pos)
        and _FENCE_LINE.match(text[pos:].split("\n", 1)[0])
    ):
        pos -= 1
    return pos


def split_message(message: str, max_length: int = 4000) -> list[str]:
    """Split a message into chunks that fit Talk's character limit.

    Splits on paragraph boundaries (double newline), then single newlines,
    then sentence endings. Every part gets a page indicator like "(1/3)".

    A cut inside a fenced code block closes the fence at the end of the part
    and reopens it, info string and all, at the start of the next, so each
    part renders on its own (ISSUE-1236). A block that opens in the second
    half of the chunk moves to the next part whole instead.
    """
    if len(message) <= max_length:
        return [message]

    parts = []
    remaining = message

    # Reserve space for page indicator suffix like " (1/3)"
    # Use conservative estimate — 10 chars covers up to " (99/99)"
    # Floored at 1: at `max_length <= 10` the reservation took the whole
    # budget, so every branch below landed on 0 and the loop appended an
    # empty part and re-examined the same text for ever.
    effective_max = max(1, max_length - 10)

    while remaining:
        # The last part gets a marker too, so it fits the same budget.
        if len(remaining) <= effective_max:
            parts.append(remaining)
            break

        split_pos = _cut_point(remaining, effective_max)
        split_pos = _off_a_fence_run(remaining, split_pos)
        fence = _open_fence(remaining[:split_pos])
        if fence is not None and 0 < fence[0] and fence[0] >= effective_max // 2:
            split_pos, fence = fence[0], None
        elif fence is not None:
            # Room for the closing line, and enough left over that reopening
            # the fence in the next part still makes progress.
            overhead = len(fence[2]) + 1
            if len(fence[1]) + overhead >= effective_max // 2:
                fence = None
            elif len(remaining[:split_pos].rstrip()) + overhead > effective_max:
                split_pos = _cut_point(remaining, effective_max - overhead)
                split_pos = _off_a_fence_run(remaining, split_pos)
                fence = _open_fence(remaining[:split_pos])

        part = remaining[:split_pos].rstrip()
        remaining = remaining[split_pos:].lstrip("\n")
        if fence is not None:
            _, opener_line, closer = fence
            part = f"{part}\n{closer}"
            first, _, after = remaining.partition("\n")
            if _closes(first, closer):
                # The cut fell just before the block's own closing line.
                remaining = after.lstrip("\n")
            else:
                remaining = f"{opener_line}\n{remaining}"
        parts.append(part)

    if len(parts) > 1:
        total = len(parts)
        marked = []
        for i, part in enumerate(parts):
            last_line = part.rsplit("\n", 1)[-1]
            # A fence line with anything after it is no longer a fence line.
            sep = "\n" if _FENCE_LINE.match(last_line) else " "
            marked.append(f"{part}{sep}({i + 1}/{total})")
        parts = marked

    return parts


def truncate_message(message: str, max_length: int = 4000) -> str:
    """Truncate a message to fit Talk's limits, adding indicator if truncated.

    Deprecated: prefer split_message() for sending multiple parts.
    """
    if len(message) <= max_length:
        return message

    truncation_notice = "\n\n[Message truncated - full response available in task log]"
    return message[: max_length - len(truncation_notice)] + truncation_notice
