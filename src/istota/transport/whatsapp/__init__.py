"""WhatsApp through Meta's hosted Cloud API.

Private chats and Baileys groups own rooms, but neither is an external view
of the canonical transcript. Group registration still comes from `groups.py`,
and only a group's own turns are answered into it.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from typing import TYPE_CHECKING

from .._types import DeliveryOptions, IncomingMessage, TransportCapabilities
from ._types import (
    LOCAL_TERMINAL_STATES,
    REACHED_META,
    InboundWhatsAppEvent,
    WhatsAppDeliveryEvent,
    WhatsAppDeliveryStatus,
    WhatsAppEvent,
    WhatsAppMessageKind,
    WhatsAppSendFailure,
    WhatsAppSendOutcome,
    WhatsAppSendRequest,
    WhatsAppSendResult,
    WhatsAppUserIdentity,
)

if TYPE_CHECKING:
    from ... import db
    from ...config import Config
    from ._types import WhatsAppDeliveryRecord


def whatsapp_conversation_token(user_id: str) -> str:
    """One stable conversation token per Istota user.

    Derived from the Istota user id alone, so it survives a number change, a
    username change, a re-enrollment and a new send id — the four things that
    move underneath a WhatsApp identity — and the task-history fallback keeps
    working across all of them. It carries no Meta identifier and no phone
    number, because a conversation token reaches task rows, log lines and the
    admin task views, none of which are private operator surfaces.

    This stable surface ref binds the private chat to its separately minted
    canonical room token.
    """
    digest = hashlib.sha256(f"istota-whatsapp-v1\0{user_id}".encode()).hexdigest()
    return "whatsapp-" + digest[:24]


def bsuid_fingerprint(value: str) -> str:
    """The one-way stand-in for a BSUID in a log line or an alert body."""
    from ...user_profiles import short_fingerprint

    return short_fingerprint("istota-whatsapp-bsuid-v1", value, length=12)


def jid_fingerprint(value: str) -> str:
    """The one-way stand-in for a Baileys JID in a log line or an alert body.

    `bsuid_fingerprint`'s twin, and it matters more: a BSUID is an opaque
    business-scoped identifier, while a JID is `<number>@s.whatsapp.net` with
    the subscriber's phone number in plain digits. The rotating app log is
    read back by the admin Logs pane and an alert body reaches a notification
    surface, so neither may carry one.

    Its own salt domain, for the reason `short_fingerprint` states: two
    surfaces fingerprinting the same person must not agree, or one log becomes
    a lookup table for the other. Here that is not hypothetical — the same
    number can be a user's SMS binding and their WhatsApp bootstrap number, so
    a shared domain would join the two logs on it.
    """
    from ...user_profiles import short_fingerprint

    return short_fingerprint("istota-whatsapp-jid-v1", value, length=12)


def message_fingerprint(value: str | None) -> str:
    """The one-way stand-in for a Meta message id in a log line.

    Here rather than in each module that logs one, because the **salt domain
    is load-bearing**: `webhook.py` fingerprints inbound message ids and
    `outbound.py` fingerprints outbound and delivery ones, and the whole point
    of the value is that two mentions of one message match. Two copies of the
    domain string that drifted would leave a send and its own status callback
    fingerprinting differently, with log correlation silently gone and nothing
    red to say so.
    """
    from ...user_profiles import short_fingerprint

    return short_fingerprint("istota-whatsapp-message-v1", value or "", length=12)


def _answers_own_turn(task, user_id: str, logical_key: str) -> bool:
    """Whether this send is a task's own answer to its owner's turn.

    The one shape that may carry an image out of `user_id`'s workspace
    (ISSUE-639). A confirmation prompt, an alert and a notification are keyed
    otherwise and stay text. A guest's turn runs as the room's host with every
    scope withheld, and the image would be read by the daemon, outside that
    withholding, so it stays text too.
    """
    if task is None or task.user_id != user_id:
        return False
    if getattr(task, "guest_participant_id", None) is not None:
        return False
    return logical_key == f"task-result:{task.id}"


def _quoted_provider_id(config: "Config", task_id: int) -> str | None:
    """The provider id of the message ``task_id`` answers, when the rule says
    to quote it, else None. A failed read sends unquoted."""
    import logging  # noqa: PLC0415

    from ... import db  # noqa: PLC0415
    from ..reply_quote import quoted_trigger  # noqa: PLC0415

    if not config.db_path or not os.path.exists(config.db_path):
        return None
    try:
        with db.get_db(config.db_path) as conn:
            trigger = quoted_trigger(conn, task_id)
    except Exception as e:
        logging.getLogger(__name__).debug(
            "whatsapp.outbound.quote_check_failed task=%s: %s", task_id, type(e).__name__,
        )
        return None
    if trigger is None:
        return None
    return trigger.external_ids.get("whatsapp") or None


class WhatsAppTransport:
    """The `whatsapp` surface: an interactive, user-routable push transport.

    Inbound turns belong to rooms. `room_view` and `user_turn_mirror` remain
    None: a phone thread shows its own half, and sends must be explicit.

    `max_message_length` is `None` too, and for the opposite kind of reason: the
    limit exists (4,096 characters) but the generic splitter must not apply it.
    Splitting one answer into three messages multiplies the per-message cost
    and gives the recipient three chances to read a third of an answer, so
    `render_whatsapp` caps one message instead.
    """

    name = "whatsapp"
    capabilities = TransportCapabilities(
        supports_edit=False,
        supports_threading=False,
        supports_progress_ack=False,
        supports_typing=False,
        max_message_length=None,
        surface_class="push",
        user_routable=True,
        room_view=None,
        inbound_room_role="member",
        user_turn_mirror=None,
    )

    def __init__(self, config: "Config") -> None:
        self._config = config

    async def poll(self) -> list[IncomingMessage]:
        """Nothing. Inbound arrives as a signed webhook, not by polling."""
        return []

    async def deliver(
        self, target: str, text: str, *, task: "db.Task | None" = None,
        reply_to: int | None = None, reference_id: str | None = None,
        threaded: bool = False, options: DeliveryOptions | None = None,
    ) -> int | None:
        await self.send_record(
            target, text, task=task, reference_id=reference_id,
        )
        # No surface-native message id of our own: Meta's belongs to the
        # ledger row, and returning it here would invite a caller to edit or
        # reply to it on a surface that supports neither.
        return None

    async def send_record(
        self, target: str, text: str, *, task: "db.Task | None" = None,
        user_id: str | None = None, reference_id: str | None = None,
        buttons: tuple[tuple[str, str], ...] = (),
        ignore_opt_out: bool = False,
        generated_image: bytes | None = None,
    ) -> "WhatsAppDeliveryRecord | None":
        """`deliver`, returning the ledger record instead of a message id.

        The scheduler's owed-confirmation arm has to know whether the question
        reached anybody, and `Transport.deliver`'s contract has nowhere to put
        that. `None` means no user could be resolved, which is the one case
        that writes no ledger row at all.

        `target` is accepted and ignored, deliberately. It is the planner's
        advisory channel — the stable conversation token, never a Meta
        identifier — and the destination is resolved from the user's *current*
        binding inside `deliver_whatsapp`, immediately before the call.

        `reference_id` is the caller's stable logical id and is what makes a
        repeated send cost nothing. The random fallback is honest — with no key
        there is nothing to deduplicate against — but every caller without one
        mints a fresh ledger row and, on a metered surface, a fresh message,
        and a failure then writes a fresh alert row and fires a fresh push. It
        is logged rather than refused, because refusing would turn a caller's
        oversight into a lost answer; no shipped caller takes that branch.

        `generated_image` is passed through to `deliver_whatsapp`: a picture
        the daemon made for this answer, which needs no `attach_media`.
        """
        import logging  # noqa: PLC0415

        from .outbound import deliver_whatsapp  # noqa: PLC0415

        log = logging.getLogger(__name__)
        if not user_id:
            user_id = task.user_id if task is not None else None
        if not user_id:
            # A `deliver()` with no task resolves nobody, which is what keeps
            # `commands._deliver_result` from sending a command reply a second
            # time — but it reports `delivered=True` regardless, so silence
            # here would make a genuine misroute indistinguishable from that.
            log.warning(
                "whatsapp.outbound.no_recipient: nothing sent, no ledger row "
                "written; the caller passed neither a user nor a task",
            )
            return None
        from .outbound import group_room_for_task, is_group_task  # noqa: PLC0415

        # A group's own turn answers into the group (multiplayer D6), and
        # only when the planner's channel is that group's room: the token is
        # re-derived from the task here rather than trusted off `target`.
        group_room = group_room_for_task(self._config, task)
        if group_room is not None and target != group_room:
            group_room = None
        if group_room is None and is_group_task(self._config, task):
            log.warning(
                "whatsapp.outbound.group_unavailable task=%s: the group this "
                "answer belongs to is archived or unbound; nothing sent",
                task.id,
            )
            return None
        logical_key = reference_id
        if not logical_key:
            logical_key = (
                f"task-result:{task.id}"
                if task is not None
                else f"notification:{uuid.uuid4()}"
            )
            if task is None:
                log.warning(
                    "whatsapp.outbound.unkeyed_send user=%s: no reference_id, "
                    "so this send deduplicates against nothing",
                    user_id,
                )
        # A task's answer, and a question it asks in place of one, quote the
        # message they answer once the chat has moved on past it (ISSUE-641).
        # Nothing else this surface sends answers a particular message.
        reply_to_message_id = None
        if task is not None and (
            logical_key == f"task-result:{task.id}"
            or logical_key.startswith(("confirmation:", "confirmation-task:"))
        ):
            reply_to_message_id = await asyncio.to_thread(
                _quoted_provider_id, self._config, task.id,
            )
        return await deliver_whatsapp(
            self._config, logical_key=logical_key, user_id=user_id, text=text,
            task_id=task.id if task is not None else None,
            buttons=buttons, ignore_opt_out=ignore_opt_out,
            group_room=group_room,
            attach_media=_answers_own_turn(task, user_id, logical_key),
            reply_to_message_id=reply_to_message_id,
            generated_image=generated_image,
        )

    async def edit(self, target: str, message_id: int, text: str) -> None:
        return None

    async def download_attachment(self, remote_ref: str, local_path: str) -> None:
        return None

    def resolve_target(self, task: "db.Task") -> str | None:
        """The advisory channel a resolved destination carries.

        The **stable conversation token**, not the send id and not the phone
        number. A resolved `Destination` reaches log lines, stored origin
        descriptors and the admin task views, none of which is a private
        operator surface, and this value has to survive being written down. It
        also answers the only question the planner asks of it — whether the
        user is enrolled at all — without the planner learning anything about
        who they are.
        """
        from .outbound import current_destination, group_room_for_task, is_group_task

        # A WhatsApp group's room token: still a conversation token rather
        # than the group's JID, and only for that group's own turns. A group
        # that can no longer be reached has no channel, never the user's chat.
        group_room = group_room_for_task(self._config, task)
        if group_room is not None:
            return group_room
        if is_group_task(self._config, task):
            return None
        if not task.user_id or not current_destination(self._config, task.user_id):
            return None
        return whatsapp_conversation_token(task.user_id)


__all__ = [
    "LOCAL_TERMINAL_STATES",
    "bsuid_fingerprint",
    "REACHED_META",
    "InboundWhatsAppEvent",
    "WhatsAppDeliveryEvent",
    "WhatsAppDeliveryStatus",
    "WhatsAppEvent",
    "WhatsAppMessageKind",
    "WhatsAppSendFailure",
    "WhatsAppSendOutcome",
    "WhatsAppSendRequest",
    "WhatsAppSendResult",
    "WhatsAppTransport",
    "WhatsAppUserIdentity",
    "jid_fingerprint",
    "message_fingerprint",
    "whatsapp_conversation_token",
]
