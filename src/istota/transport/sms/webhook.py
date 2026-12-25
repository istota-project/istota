"""Provider-neutral inbound and delivery event handling."""

from __future__ import annotations

import asyncio
import logging
import sqlite3

from istota import commands, confirmations, db
from istota.rooms import veto as room_veto
from ...config import Config
from ...user_profiles import is_e164, short_fingerprint
from ..ingest import record_phone_turn
from . import sms_conversation_token
from ._types import SmsEventResult
from .outbound import (
    MAX_PROVIDER_MESSAGE_ID,
    apply_delivery_event,
    deliver_sms,
    delivery_may_park,
)
from .providers._types import InboundSmsEvent, SmsDeliveryEvent
from .providers.registry import SmsProviderRegistry

_MMS_REPLY = "MMS is not supported. Please resend the request as text."
logger = logging.getLogger(__name__)


def _number_fingerprint(number: str) -> str:
    return short_fingerprint("istota-sms-number-v1", number)


def _claim_inbound(conn, event: InboundSmsEvent, user_id: str) -> bool:
    try:
        conn.execute(
            "INSERT INTO processed_sms (provider, provider_message_id, provider_event_id, "
            "user_id, from_number, to_number, disposition, opt_out_action, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'received', ?, datetime('now'))",
            (
                event.provider, event.provider_message_id, event.provider_event_id,
                user_id, event.from_number, event.to_number, event.opt_out_action,
            ),
        )
        return True
    except sqlite3.IntegrityError:
        return False


def _set_disposition(conn, event: InboundSmsEvent, disposition: str, task_id=None) -> None:
    conn.execute(
        "UPDATE processed_sms SET disposition = ?, task_id = ? "
        "WHERE provider = ? AND provider_message_id = ?",
        (disposition, task_id, event.provider, event.provider_message_id),
    )


def _own_parked_confirmation(conn, user_id: str, token: str):
    """The question parked in this SMS conversation, or ``None``.

    `confirmations.resolve` falls through to Path C, the user's single open
    question on any surface, which is right for Talk and web — one question,
    answerable wherever you happen to read it. It is not right here. A phone
    number is the weakest credential any surface authenticates with (the spec
    names SIM swap and number recycling), so a texted `Y` reaching Path C could
    approve the untrusted-email confirmation gate — and `apply_answer` with
    `trust_sender` then writes a permanent trust row for the sender whose mail
    is parked in that task.

    Path A is unreachable from SMS (no Talk response id), so this is Path B
    alone: the newest question an SMS task parked in this SMS conversation,
    selected in the query, so a newer park of another source cannot hide it.
    A cron job delivering into the room is not this chat's question (#1127;
    `_other_parked_confirmation`). `!confirm <id> yes|no` reaches only this
    chat's questions too.
    """
    if _deleted_room_alias(conn, token):
        return None
    return db.get_pending_confirmation(conn, token, user_id=user_id, source_type="sms")


def _other_parked_confirmation(conn, user_id: str, token: str):
    """The newest question another source parked in this SMS conversation (a
    cron job whose room is the SMS room), or ``None``.

    SMS may not approve it. A bare answer to it is still handled here rather
    than falling through to task creation, whose `cancel_for_conversation`
    would cancel the question a YES is sent to approve elsewhere (#1127).
    """
    if _deleted_room_alias(conn, token):
        return None
    return db.get_pending_confirmation(conn, token, user_id=user_id)


def _deleted_room_alias(conn, token: str) -> bool:
    """Whether ``token`` is the alias of a room that was deleted: its history
    went with the room, and so did any question parked under it."""
    return bool(conn.execute(
        "SELECT 1 FROM room_token_migration WHERE old_token=?", (token,),
    ).fetchone()) and db.get_room(
        conn, db._canonical_room_token(conn, token, cross_surface=False),
    ) is None


def record_sms_turn(
    conn, config, user_id, text, *, record_only=False, external_id=None,
    reply_to_content=None,
):
    """Record an accepted SMS turn and its permanent pre-room identity."""
    return record_phone_turn(
        conn, config, surface="sms", surface_ref=sms_conversation_token(user_id),
        user_id=user_id, text=text, channel_name="SMS", record_only=record_only,
        external_id=external_id, reply_to_content=reply_to_content,
    )


def handle_provider_event(
    conn,
    config: Config,
    event: InboundSmsEvent | SmsDeliveryEvent,
    *,
    active_provider_ready: bool = True,
) -> SmsEventResult:
    """Apply one normalized event inside the caller's database transaction."""
    if isinstance(event, SmsDeliveryEvent):
        # The delivery path used to run under no explicit transaction, which
        # was harmless while it only read a row and updated it. It stopped
        # being harmless when `apply_delivery_event` gained a park: a status
        # whose id has not been written yet is parked on the strength of a
        # lookup that found no row, and unless the write lock is held across
        # both, the outcome write can commit the id in between — leaving a
        # parked row nothing will ever drain and a `failed` lost exactly as
        # before.
        #
        # Only that path needs the lock, and `delivery_may_park` is what keeps
        # the other three from paying for it; see its docstring for why the
        # unlocked pre-read is safe. The inbound branch below takes its own
        # `BEGIN IMMEDIATE` for the analogous reason, and the two cannot
        # collide because this branch returns.
        if delivery_may_park(conn, event):
            conn.execute("BEGIN IMMEDIATE")
        disposition, delivery, pending_alert = apply_delivery_event(conn, event)
        return SmsEventResult(
            disposition=disposition, delivery=delivery, pending_alert=pending_alert,
        )

    if not config.sms.enabled or not active_provider_ready:
        return SmsEventResult("unconfigured_provider")
    if event.provider != config.sms.provider:
        return SmsEventResult("inactive_provider")
    if (
        not event.provider_message_id
        or len(event.provider_message_id) > MAX_PROVIDER_MESSAGE_ID
    ):
        return SmsEventResult("invalid_message_id")
    if not is_e164(event.from_number):
        return SmsEventResult("invalid_sender")
    user_id = config.find_user_by_sms_number(event.from_number)
    if user_id is None:
        logger.info(
            "sms.inbound.rejected provider=%s reason=unknown_sender "
            "number_fingerprint=%s number_suffix=%s",
            event.provider, _number_fingerprint(event.from_number), event.from_number[-4:],
        )
        return SmsEventResult("unknown_sender")
    from istota.transport.whatsapp.holds import sms_number_held

    token = sms_conversation_token(user_id)
    # Before the lock: the reply classifier's model call would hold it.
    offer_reply = None
    redelivered = conn.execute(
        "SELECT 1 FROM processed_sms WHERE provider = ? AND provider_message_id = ?",
        (event.provider, event.provider_message_id),
    ).fetchone() is not None
    if (
        not event.opt_out_action and event.media_count == 0 and not redelivered
        and not sms_number_held(conn, config, user_id)
    ):
        from istota.rooms import offers as reply_offers

        offer_reply = reply_offers.classify_ahead(
            config, user_id=user_id, surface="sms", room_ref=token, text=event.text,
        )
    conn.execute("BEGIN IMMEDIATE")
    if not _claim_inbound(conn, event, user_id):
        return SmsEventResult("duplicate")
    if event.opt_out_action:
        disposition = event.opt_out_action
        if disposition == "stop":
            conn.execute(
                "INSERT INTO sms_opt_outs (phone_number, opted_out_at, updated_at) "
                "VALUES (?, datetime('now'), datetime('now')) "
                "ON CONFLICT(phone_number) DO UPDATE SET updated_at = datetime('now')",
                (event.from_number,),
            )
        elif disposition == "start":
            conn.execute(
                "DELETE FROM sms_opt_outs WHERE phone_number = ?", (event.from_number,),
            )
        _set_disposition(conn, event, disposition)
        return SmsEventResult(disposition)
    if sms_number_held(conn, config, user_id):
        # The same number's WhatsApp account changed, so its texts may be
        # somebody else's too. Below the opt-out, which is the number's own.
        _set_disposition(conn, event, "number_held")
        return SmsEventResult("number_held")
    if event.media_count > 0:
        _set_disposition(conn, event, "unsupported_media")
        return SmsEventResult(
            "unsupported_media", user_id=user_id, response_text=_MMS_REPLY,
            response_logical_key=(
                f"unsupported-media:{event.provider}:{event.provider_message_id}"
            ),
            preferred_from_number=event.to_number,
        )
    # Stripped once and used for every test below, as the WhatsApp webhook
    # does: a keyboard or a paste can put whitespace before a `!` (ISSUE-1071).
    text = event.text.strip()
    if not text:
        _set_disposition(conn, event, "empty")
        return SmsEventResult("empty")
    token = db.resolve_room_token(conn, "sms", token) or token
    if room_veto.is_vetoed(conn, token):
        _set_disposition(conn, event, "vetoed")
        return SmsEventResult("vetoed")
    # Ahead of the bare-answer parse and the `!` command dispatch, which
    # refuses `reply` off a room: `!relay reply ID yes` answers the relay and
    # can never approve a parked task.
    from istota.relay.relays import _REPLY_NOTICES, match_sms_reply

    relay_reply = match_sms_reply(
        conn, config, actor_user_id=user_id,
        inbound_id=f"sms:{event.provider}:{event.provider_message_id}", text=event.text,
    )
    if relay_reply is not None:
        outcome, task_id = relay_reply
        disposition = "relay_answer" if outcome == "accepted" else "relay_rejected"
        _set_disposition(conn, event, disposition, task_id)
        return SmsEventResult(
            disposition, user_id=user_id, task_id=task_id,
            response_text=_REPLY_NOTICES[outcome],
            response_logical_key=f"relay-reply:{event.provider}:{event.provider_message_id}",
            preferred_from_number=event.to_number,
        )
    offered = _offer_reply(conn, config, event, user_id, token, text, ahead=offer_reply)
    if offered is not None:
        return offered
    answer = confirmations.parse_answer(event.text)
    if answer is not None:
        # No ambiguity arm: this conversation holds at most one parked
        # question, so there is never a set to disambiguate. The listing arm
        # existed only for Path C's "any surface" fallthrough.
        parked = (
            _own_parked_confirmation(conn, user_id, token)
            or _other_parked_confirmation(conn, user_id, token)
        )
        if parked is not None:
            turn = record_sms_turn(conn, config, user_id, text, record_only=True)
            # A yes SMS may not give (a relay-held park from before #1127, or
            # a cron job's question in this room) is answered here and leaves
            # the question parked for the bell. It must not fall through to
            # task creation, whose `cancel_for_conversation` would cancel that
            # very question. A no declines either: a weak surface may decline
            # what it was asked.
            if answer.approve and not confirmations.weak_surface_may_approve(
                conn, parked, "sms",
            ):
                response = confirmations.WEAK_APPROVAL_REFUSAL
                disposition = "confirmation_refused"
            else:
                response = confirmations.apply_answer(
                    conn, parked, answer, config, by="sms",
                )
                disposition = "confirmation_answer"
            _ack_in_private_room(conn, user_id, turn.room_token, response)
            _set_disposition(conn, event, disposition)
            return SmsEventResult(
                disposition, user_id=user_id, response_text=response,
                response_logical_key=(
                    f"confirmation-answer:{event.provider}:{event.provider_message_id}"
                ),
                preferred_from_number=event.to_number,
            )
    if text.startswith("!"):
        turn = record_sms_turn(conn, config, user_id, text, record_only=True)
        _set_disposition(conn, event, "command")
        return SmsEventResult(
            "command", user_id=user_id, command_text=text, room_token=turn.room_token,
            response_logical_key=f"command:{event.provider}:{event.provider_message_id}",
            preferred_from_number=event.to_number,
        )
    turn = record_sms_turn(
        conn, config, user_id, text,
        external_id=f"{event.provider}:{event.provider_message_id}",
    )
    confirmations.cancel_for_conversation(conn, turn.room_token, user_id, by="sms")
    task_id = turn.task_id
    _set_disposition(conn, event, "task", task_id)
    return SmsEventResult("task", user_id=user_id, task_id=task_id)


def _offer_reply(conn, config, event, user_id, token, text, *, ahead) -> SmsEventResult | None:
    """Act on the reply classifier's verdict on the chat's own question,
    inside the webhook's transaction (#1333).

    None, and the text goes on to the exact-match answer and task creation,
    when it was not classified, the verdict is ``other``, or the question is
    no longer the one classified. SMS keeps its gates: a decline declines, and
    an approve the question may not take from SMS
    (`confirmations.weak_surface_may_approve`) is refused and leaves it
    parked, as a typed YES is.
    """
    from istota.rooms import offers as reply_offers

    if ahead is None:
        return None
    _offered, verdict = ahead
    current = reply_offers.recheck(conn, ahead, user_id=user_id, surface="sms", room_ref=token)
    reply_offers.record_decision(
        conn, user_id=user_id, room_token=token, surface="sms",
        message_ref=f"{event.provider}:{event.provider_message_id}", verdict=verdict,
        offers=current,
    )
    if current is None or not verdict.acts or len(current.task_ids) != 1:
        return None
    parked = db.get_task(conn, current.task_ids[0])
    turn = record_sms_turn(conn, config, user_id, text, record_only=True)
    if verdict.answer == reply_offers.APPROVE and not confirmations.weak_surface_may_approve(
        conn, parked, "sms",
    ):
        response = confirmations.WEAK_APPROVAL_REFUSAL
        disposition = "confirmation_refused"
    else:
        response = confirmations.apply_answer(
            conn, parked, reply_offers.answer_for(verdict), config, by="sms",
        )
        disposition = "confirmation_answer"
    _ack_in_private_room(conn, user_id, turn.room_token, response)
    _set_disposition(conn, event, disposition)
    return SmsEventResult(
        disposition, user_id=user_id, response_text=response,
        response_logical_key=f"confirmation-answer:{event.provider}:{event.provider_message_id}",
        preferred_from_number=event.to_number,
    )


def _ack_in_private_room(conn, user_id, room_token, ack):
    """Put a confirmation answer's ack beside the answer, in the private room only."""
    from ..routing import is_private_phone_room

    if is_private_phone_room(conn, "sms", user_id, room_token):
        confirmations.record_ack(conn, room_token, ack=ack, origin_surface="sms")


async def deliver_event_response(
    config: Config,
    providers: SmsProviderRegistry,
    result: SmsEventResult,
) -> None:
    """Run command work and idempotent replies after the inbound commit."""
    if result.pending_alert is not None:
        # The delivery callback raised this inside the write transaction that
        # has now committed; nothing else will push it.
        #
        # Off the SMS route. This alert says an SMS reached nobody, so sending
        # it over SMS addresses it to exactly the person who has just been
        # shown to be unreachable — the loop `transport/_alerts.py` exists to
        # break, which `outbound._raise_failure_alert` already obeyed on the
        # send path while this, the callback path, did not.
        from .._alerts import push_off_surface
        try:
            push_off_surface(
                config, result.pending_alert,
                exclude_surface="sms", reference_prefix="sms-failure",
            )
        except Exception:
            logger.warning("sms.delivery.alert_not_delivered", exc_info=True)

    response = result.response_text
    if result.command_text:
        if result.user_id is None:
            return
        # No registry argument: `dispatch` builds one on demand and
        # `make_registry` does no I/O. An empty one is strictly worse than
        # none — `!route` and its neighbours read it and would report that the
        # deployment has no surfaces at all.
        command = await commands.dispatch(
            config, result.user_id, result.room_token or sms_conversation_token(result.user_id),
            result.command_text, surface="sms",
        )
        response = command.text or ""
    if not response or not result.response_logical_key or not result.user_id:
        return
    try:
        await deliver_sms(
            config, providers, logical_key=result.response_logical_key,
            user_id=result.user_id, text=response,
            preferred_from_number=result.preferred_from_number,
        )
    finally:
        if result.command_text:
            # The command is already a turn in the room; its reply joins it,
            # after the send and whatever the send returned.
            from istota.notifications.delivery import mirror_phone_command_reply

            await asyncio.to_thread(
                mirror_phone_command_reply, config, "sms", result.user_id,
                result.room_token, response, result.response_logical_key,
            )
