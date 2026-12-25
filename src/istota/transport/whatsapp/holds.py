"""The hold on a WhatsApp number that was set up on another phone (#1384).

A binding is found by its phone number, and a number changes hands. When
something says the account behind it is not the one the binding trusts,
nothing arriving from the number runs as the user and nothing is sent to it
until the user, or an admin, says it is still theirs.

**What opens one.** On Baileys: WhatsApp's notice that the contact's main
phone changed (`note_notice`), another identity key for that phone or another
LID on a message. On Cloud: another BSUID on the user's number. None of them
proves a new holder, since a reinstall changes the key too, so the user is
asked rather than refused.

**What ends one.** The code mailed to the user, typed in the held chat; the
user's own answer on web or Talk; an admin. `hold_id` names the contested
identity and is what a code is bound to, so a third account writing from the
number rotates it and the earlier code is dead. Nothing ends a hold by
itself: a message with the old key again proves nothing.

What was sent while held is not replayed. The sender sends it again.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timedelta, timezone

from ... import db
from . import message_fingerprint
from .identity import (
    account_change,
    jid_number,
    normalize_jid,
    normalize_key,
    normalize_lid,
)

logger = logging.getLogger(__name__)

CODE_REPLY = (
    "This number was set up on another phone. I've emailed a code to the "
    "account holder. Reply with it here to continue."
)
NO_CODE_REPLY = (
    "This number was set up on another phone, so I can't answer here until "
    "the account holder confirms it in the web app or in Talk. The person who "
    "runs this assistant can confirm it too."
)
WRONG_CODE_REPLY = "That code isn't right. Check the email and try again."
CONFIRMED_REPLY = "This number is confirmed. Please send your last message again."

#: How long the reply that offers no code stays unrepeated.
NO_CODE_REPEAT = timedelta(hours=6)

_CODE_RE = re.compile(r"\s*\d{3}[\s-]?\d{3}\s*", re.ASCII)


def _new_hold_id() -> str:
    return secrets.token_urlsafe(16)


def _sql_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc) if value else None
    except ValueError:
        return None


def note_account(conn, user_id: str, identity) -> tuple[object, ...]:
    """Compare the account that wrote with the one trusted for ``user_id``.

    Learns the first LID and key seen, holds the number on a different one,
    and returns the alerts for the caller to push after its commit. The caller
    re-reads the binding: `held_at` is what decides the message.

    Called once the message id is claimed, so a redelivery changes nothing.
    """
    binding = db.get_whatsapp_binding(conn, user_id)
    if binding is None:
        return ()
    lid, key = normalize_lid(identity.lid), normalize_key(identity.key)
    bsuid = identity.bsuid or ""
    if binding.held_at is not None:
        recorded = ((binding.hold_lid, lid), (binding.hold_key, key), (binding.hold_bsuid, bsuid))
        if any(old and new and old != new for old, new in recorded):
            from istota.notifications.resolvers import whatsapp_hold

            _contest(conn, binding, binding.hold_reason, lid=lid, key=key, bsuid=bsuid)
            # Unread again: what the user would confirm is another account now.
            raised = whatsapp_hold.write(conn, user_id)
            return () if raised is None else (raised,)
        db.fill_whatsapp_hold(conn, user_id, lid=lid, key=key)
        return ()
    reason = account_change(binding, identity)
    if not reason:
        jid = normalize_jid(identity.jid)
        db.learn_whatsapp_lid(conn, user_id, jid=jid, lid=lid)
        db.learn_whatsapp_key(conn, user_id, jid=jid, key=key)
        return ()
    return _open(conn, binding, reason, lid=lid, key=key, bsuid=bsuid if reason == "bsuid" else "")


def note_notice(conn, notice) -> tuple[str | None, tuple[object, ...]]:
    """WhatsApp says a contact's main phone changed. ``(user_id, alerts)``.

    The notice names the number but not the new key, so the hold it opens
    learns the contested identity from the next message. One from before the
    number was last confirmed or enrolled is about a change already settled:
    WhatsApp delivers what an offline session missed, late and more than once.
    """
    jid, lid = normalize_jid(notice.jid), normalize_lid(notice.lid)
    binding = db.get_whatsapp_binding_by_jid(conn, jid) if jid else None
    if binding is None and lid:
        binding = db.get_whatsapp_binding_by_lid(conn, lid)
    if binding is None or not binding.jid:
        return None, ()
    settled = _sql_time(binding.number_confirmed_at)
    if binding.held_at is not None or (settled is not None and notice.changed_at <= settled):
        return binding.user_id, ()
    return binding.user_id, _open(conn, binding, "notice")


def _contest(conn, binding, reason: str, *, lid: str = "", key: str = "", bsuid: str = "") -> None:
    from istota.webui import auth

    db.set_whatsapp_hold(
        conn, binding.user_id, hold_id=_new_hold_id(), reason=reason, lid=lid, key=key, bsuid=bsuid,
    )
    auth.retire_number_codes(conn, binding.user_id)


def _open(conn, binding, reason: str, **identity) -> tuple[object, ...]:
    from istota.notifications.resolvers import task_alert, whatsapp_hold

    user_id = binding.user_id
    _contest(conn, binding, reason, **identity)
    logger.warning("whatsapp.number.held user=%s reason=%s", user_id, reason)
    alerts = [whatsapp_hold.write(conn, user_id)]
    hold_id = db.get_whatsapp_binding(conn, user_id).hold_id
    for reader in task_alert.user_and_admins(user_id):
        if reader == user_id:
            continue
        alerts.append(task_alert.write(
            conn, reader,
            dedup_key=f"whatsapp-number-hold:{user_id}:{message_fingerprint(hold_id)}",
            title=f"WhatsApp number of {user_id} is on hold",
            body=(
                f"The WhatsApp number of user {user_id} was set up on another phone or account. "
                "Nothing from it runs as this user, and nothing is sent to it, until they confirm "
                "it is still theirs. If you know that it is, run `istota user ensure --name "
                f"{user_id} --confirm-whatsapp-number`. If the number belongs to somebody else "
                f"now, run `istota user ensure --name {user_id} --clear-whatsapp`, with "
                "`--clear-sms-number` if they had the same number for SMS."
            ),
        ))
    return tuple(alert for alert in alerts if alert is not None)


def release(conn, user_id: str, *, by: str) -> bool:
    """Trust the contested account and end the hold. False when there was none,
    or when another user holds the Cloud identity it would move to."""
    from istota.notifications.resolvers import whatsapp_hold
    from istota.webui import auth

    binding = db.get_whatsapp_binding(conn, user_id)
    if binding is None or binding.held_at is None:
        return False
    try:
        released = db.release_whatsapp_hold(conn, user_id, bsuid=binding.hold_bsuid)
    except ValueError:
        logger.warning("whatsapp.number.release_conflict user=%s by=%s", user_id, by)
        return False
    if released:
        auth.retire_number_codes(conn, user_id)
        whatsapp_hold.close(conn, user_id, by=by)
        logger.warning("whatsapp.number.released user=%s by=%s", user_id, by)
    return released


def looks_like_code(text: str) -> bool:
    return _CODE_RE.fullmatch(text) is not None


def redeem(conn, binding, text: str) -> str:
    """``ok`` (and released), ``bad``, or ``dead`` when no code is live."""
    from istota.webui import auth

    if not auth.number_code_live(conn, binding.user_id, binding.hold_id):
        return "dead"
    answer = auth.redeem_number_code(conn, binding.user_id, binding.hold_id, text)
    if answer == "ok" and not release(conn, binding.user_id, by="whatsapp"):
        return "dead"
    return answer


def issue_challenge(config, user_id: str, hold_id: str) -> str | None:
    """What to say to a held number that wrote, or ``None`` for nothing.

    Mails a code first when one can be sent. At most one reply per code, so a
    number that keeps writing is not answered each time. Blocks on SMTP and
    opens its own transactions: call it after the commit, off the event loop.
    """
    from istota.webui import auth, auth_mail

    user = config.users.get(user_id)
    addresses = getattr(user, "email_addresses", None) or [""]
    policy = auth.policy_from_config(config)
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        binding = db.get_whatsapp_binding(conn, user_id)
        if binding is None or binding.held_at is None or binding.hold_id != hold_id:
            return None
        if auth.number_code_live(conn, user_id, hold_id):
            return None
        opened = (
            auth.open_number_code(conn, policy, user_id, hold_id, addresses[0])
            if auth_mail.can_send(config) else None
        )
        if opened is None:
            return _no_code_reply(conn, binding)
    _request_id, code, address = opened
    message = auth_mail.build_number_hold_email(
        config.bot_name, getattr(user, "display_name", "") or "", code,
        config.web.auth_step_up_ttl_minutes,
    )
    if auth_mail.send_auth_email(config, address, *message):
        return CODE_REPLY
    logger.warning("whatsapp.number.code_not_mailed user=%s", user_id)
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        binding = db.get_whatsapp_binding(conn, user_id)
        if binding is None or binding.held_at is None or binding.hold_id != hold_id:
            return None
        auth.retire_number_codes(conn, user_id)
        return _no_code_reply(conn, binding)


def _no_code_reply(conn, binding) -> str | None:
    last = _sql_time(binding.hold_replied_at)
    if last is not None and datetime.now(timezone.utc) - last < NO_CODE_REPEAT:
        return None
    db.stamp_whatsapp_hold_reply(conn, binding.user_id)
    return NO_CODE_REPLY


def contested_address(binding, address: str) -> str:
    """Where the reply to a held number goes: the account that wrote."""
    return binding.hold_bsuid or address


def sms_left_behind(binding, sms_number: str) -> bool:
    """Whether taking the held number off WhatsApp would leave it, unheld, as
    the user's SMS number. `sms_number_held` can only see a hold on a binding."""
    return bool(
        binding is not None and binding.held_at is not None and sms_number
        and sms_number in (binding.bootstrap_phone_number, jid_number(binding.jid))
    )


SMS_LEFT_BEHIND = (
    "This number is on hold on WhatsApp and is also the user's SMS number. "
    "Change or clear the SMS number too, or whoever has the number now could "
    "text as this user. If it is still theirs, confirm it first."
)


def sms_number_held(conn, config, user_id: str) -> bool:
    """Whether the user's SMS number is the WhatsApp number on hold.

    Whoever has the number now gets its texts as well.
    """
    number = config.sms_phone_number_for(user_id)
    return bool(number) and sms_left_behind(db.get_whatsapp_binding(conn, user_id), number)


__all__ = [
    "SMS_LEFT_BEHIND",
    "contested_address",
    "issue_challenge",
    "looks_like_code",
    "note_account",
    "note_notice",
    "redeem",
    "release",
    "sms_left_behind",
    "sms_number_held",
]
