"""Centralized notification dispatcher for Talk, Email, and ntfy.

Dispatch is driven through the transport routing helpers: a ``surface`` string
is an ``output_target`` descriptor (``talk`` / ``email`` / ``ntfy`` / ``both``
/ ``all`` / ``talk:<token>`` / comma lists), parsed into destinations and
looped — there is no per-surface ``if surface == "both"`` chain. The actual
ntfy POST lives in ``transport.ntfy`` (the single ntfy delivery path); the
``_send_ntfy`` shim here just adapts the sync notification signature to it.
"""

import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

# Re-exported so existing references (and the is_channel_configured probe) keep
# working; the canonical home is the ntfy transport.
from istota.transport.ntfy import _NTFY_DEFAULT_PRIORITY  # noqa: F401
from istota.transport.ntfy import ntfy_settings as _ntfy_settings
from istota.transport.registry import make_registry

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.notifications.delivery")


# Purpose names for the per-user routing table.
PURPOSES = ("reply", "alert", "log", "briefing", "notification")


def resolve_destinations(config: "Config", user_id: str, purpose: str):
    """Resolve the ordered list of delivery ``Destination``s for a user + purpose.

    Precedence:
      1. the user's ``routing[purpose]`` descriptor (a full comma-list — every
         destination, not just the first),
      2. legacy per-purpose fields (alerts_channel → ``alert``;
         log_channel → ``log``; first briefing token → ``briefing``),
      3. the user's ``default_destination`` descriptor,
      4. instance fallback ``[talk]`` (channel ``None`` → resolve at delivery / DM).

    A returned Talk destination may carry ``channel=None``, meaning "resolve the
    user's Talk channel at delivery time." Always returns at least one entry.
    """
    from istota.transport import Destination, parse_output_target

    uc = config.users.get(user_id)

    if uc and uc.routing:
        spec = uc.routing.get(purpose)
        if spec:
            dests = parse_output_target(spec)
            if dests:
                return dests

    if uc:
        if purpose == "alert" and uc.alerts_channel:
            return [Destination("talk", uc.alerts_channel)]
        if purpose == "log" and uc.log_channel:
            return [Destination("talk", uc.log_channel)]
        if purpose == "briefing":
            for briefing in uc.briefings:
                if briefing.conversation_token:
                    return [Destination("talk", briefing.conversation_token)]

    if uc and uc.default_destination:
        dests = parse_output_target(uc.default_destination)
        if dests:
            return dests

    return [Destination("talk", None)]


def resolve_destination(config: "Config", user_id: str, purpose: str):
    """The primary (first) delivery ``Destination`` for a user + purpose.

    Thin wrapper over :func:`resolve_destinations` for callers that only need a
    single channel. See that function for the precedence rules.
    """
    return resolve_destinations(config, user_id, purpose)[0]


def _descriptor_for_destination(dest) -> str:
    """Render a ``Destination`` back into an ``output_target`` descriptor leaf."""
    return dest.surface if dest.channel is None else f"{dest.surface}:{dest.channel}"


def surface_for_purpose(config: "Config", user_id: str, purpose: str) -> str:
    """The ``output_target`` descriptor string the routing table resolves a
    purpose to (a comma list when the user routes a purpose to several surfaces).

    Used where a surface *string* is needed rather than ``Destination``s — e.g.
    heartbeat's :func:`is_channel_configured` probe.
    """
    dests = resolve_destinations(config, user_id, purpose)
    return ",".join(_descriptor_for_destination(d) for d in dests) or "talk"


def effective_log_destinations(config: "Config", user_id: str):
    """Resolve where a user's verbose execution log goes — and whether it is
    enabled at all.

    The log channel is **opt-in**, so this deliberately does *not* reuse
    :func:`resolve_destinations` (whose generic fall-through to
    ``default_destination`` / bare ``talk`` would silently turn the verbose log
    on for every user). Sources, in precedence order:

      1. the user's ``routing["log"]`` descriptor,
      2. the legacy ``log_channel`` Talk token (→ ``talk:<token>``),
      3. otherwise ``[]`` — the log channel is disabled for this user.

    Resolved destinations are filtered to surfaces that are registered **and**
    ``user_routable`` (each drop logged at WARNING). A bare ``talk`` destination
    (no explicit ``:token``) has its channel resolved via
    :func:`resolve_conversation_token`; if that yields nothing the destination is
    dropped. Returns a deduplicated list; never raises into the caller.
    """
    from istota.transport import Destination, parse_output_target

    try:
        uc = config.users.get(user_id)
        if not uc:
            return []

        if uc.routing and uc.routing.get("log"):
            dests = parse_output_target(uc.routing["log"])
        elif uc.log_channel:
            dests = [Destination("talk", uc.log_channel)]
        else:
            return []

        registry = make_registry(config)
        resolved: list[Destination] = []
        seen: set[tuple[str, str | None]] = set()
        for dest in dests:
            transport = registry.get(dest.surface)
            if transport is None:
                logger.warning(
                    "Dropping log destination %r for user %s: surface not registered",
                    dest.surface, user_id,
                )
                continue
            if not getattr(transport.capabilities, "user_routable", True):
                logger.warning(
                    "Dropping log destination %r for user %s: surface not user-routable",
                    dest.surface, user_id,
                )
                continue
            channel = dest.channel
            if dest.surface == "talk" and channel is None:
                # Bare `talk` for the log purpose means "the user's logs room":
                # prefer the provisioned log_channel, fall back to the default
                # Talk channel / DM only if no logs room is set.
                channel = uc.log_channel or resolve_conversation_token(config, user_id)
                if not channel:
                    logger.warning(
                        "Dropping bare talk log destination for user %s: no "
                        "resolvable Talk channel", user_id,
                    )
                    continue
            elif dest.surface == "web" and channel is None:
                # Bare `web` log route lands in the user's default room.
                from istota.transport.web import default_web_room_token
                channel = default_web_room_token(config, user_id)
                if not channel:
                    logger.warning(
                        "Dropping bare web log destination for user %s: no "
                        "resolvable web room", user_id,
                    )
                    continue
            key = (dest.surface, channel)
            if key in seen:
                continue
            seen.add(key)
            resolved.append(Destination(dest.surface, channel))
        from istota.transport.routing import refuse_shared_rooms
        return refuse_shared_rooms(config, user_id, resolved, purpose="log")
    except Exception:
        logger.warning(
            "effective_log_destinations failed for user %s", user_id, exc_info=True,
        )
        return []


def resolve_conversation_token(
    config: "Config", user_id: str, conn=None,
) -> str | None:
    """Resolve Talk conversation token for a user.

    Priority: an explicit Talk route (``routing["alert"]`` / ``routing["reply"]``)
    > alerts_channel > the configured `default_room`'s Talk binding > briefing
    token > auto-detected 1:1 DM. Retains the
    unconditional Talk auto-DM fallback so routing a purpose off-Talk does not
    make this report Talk as unconfigured (which would corrupt heartbeat's
    ``consecutive_errors`` accounting).

    ``conn`` is an open connection the caller already holds, and a caller that
    has one must pass it. Only the `default_room` rung touches the database, and
    only to read, so a nested connection would not deadlock under WAL — but it
    would be opened at `get_db`'s 30s busy timeout on a path
    `transport.routing._room_for_destination` reaches per destination per
    message from inside the email poller's write transaction, and that
    function's own comment forbids taking a second connection on a database its
    caller already holds. Passing one through is cheaper than reasoning about
    when it is safe not to.
    """
    user_config = config.users.get(user_id)
    if not user_config:
        return None

    # Honour an explicit Talk route for the alert/reply purposes first.
    if user_config.routing:
        from istota.transport import parse_output_target
        for purpose in ("alert", "reply"):
            spec = user_config.routing.get(purpose)
            if not spec:
                continue
            for dest in parse_output_target(spec):
                if dest.surface == "talk" and dest.channel:
                    return dest.channel

    if user_config.alerts_channel:
        return user_config.alerts_channel

    # The user's configured default room, when it is on Talk (ISSUE-477). Below
    # the two rungs above and above the two below, because those are the ones
    # that are provisioned or explicitly set: putting it higher would move every
    # existing Talk user's alerts out of their alerts channel on upgrade, which
    # is a behaviour change nobody asked for. What it does replace is the guess.
    #
    # Read from the row rather than from `user_config`, unlike `alerts_channel`
    # beside it. The web rung reads the row too — it lives in `db.py` with a
    # connection in hand — and one setting with two readers that disagree about
    # where it is stored is the drift this issue exists to remove.
    if config.db_path:
        try:
            from istota import db
            # get_db would create a missing database (the relative default path
            # included); with no database there is no configured room to read.
            with db.get_db_if_present(config.db_path, conn) as reader:
                token = (
                    db.configured_delivery_room(reader, user_id, "talk")
                    if reader is not None else None
                )
            if token:
                return token
        except Exception as e:
            # No `exc_info`, and a warning rather than an error: this runs per
            # message on the delivery path and once per user per heartbeat
            # sweep, so a stack trace per call would bury the event that caused
            # it. The ladder carries on to the rungs below.
            logger.warning(
                "configured default room lookup failed for user %s: %s", user_id, e,
            )

    for briefing in user_config.briefings:
        if briefing.conversation_token:
            return briefing.conversation_token

    # Fall back to auto-detected 1:1 DM from talk poller
    try:
        from istota.transport.talk import get_dm_token
        dm_token = get_dm_token(user_id)
        if dm_token:
            return dm_token
    except ImportError:
        pass

    return None


async def _send_talk(
    config: "Config", user_id: str, message: str,
    conversation_token: str | None = None,
) -> int | None:
    """Send a notification via Talk. Returns message_id on success, None on failure."""
    token = conversation_token or resolve_conversation_token(config, user_id)
    if not token:
        logger.warning("No conversation token for notification (user: %s)", user_id)
        return None

    if not config.nextcloud.url:
        logger.warning("Nextcloud not configured for notifications")
        return None

    from istota.transport.talk import TalkTransport
    return await TalkTransport(config).deliver(token, message)


def alert_route_is_email_only(config: "Config", user_id: str) -> bool:
    """Whether a user's alerts go to their mailbox and nowhere else."""
    return {d.surface for d in resolve_destinations(config, user_id, "alert")} == {"email"}


def _keepers_of(config: "Config", user_id: str) -> tuple[str, tuple[str, ...]] | None:
    """The account's label and who gets its notices instead, or None to use its
    own routes: a normal account, one nobody keeps now, or a failed read."""
    from istota import db
    from istota.notifications import keepers

    try:
        if not db.database_present(config.db_path):
            return None
        # Some callers hold the write lock on a connection of their own.
        with db.get_db(config.db_path, busy_timeout_ms=_MIRROR_LOCK_WAIT_MS) as conn:
            keeping = keepers.keeping_for(conn, config, user_id)
        if keeping is None or not keeping.members:
            return None
        return keepers.account_label(config, user_id), keeping.members
    except Exception as exc:
        logger.warning("Could not read who answers for %s (%s); using its own routes",
                       user_id, type(exc).__name__)
        return None


def _to_each(user_id: str, members: tuple[str, ...], send: Callable[[str], bool]) -> bool:
    """Send to every keeper of ``user_id``. True when one was reached."""
    reached = False
    for member in members:
        try:
            reached = bool(send(member)) or reached
        except Exception as exc:
            logger.warning("A notification of %s could not be sent to %s (%s)",
                           user_id, member, type(exc).__name__)
    return reached


def _labelled(message: str, title: str | None, label: str) -> str:
    """``message`` saying whose it is, its own leading copy of the title included,
    so that `strip_leading_title` still finds it."""
    bold = f"**{title}**"
    if title and message.startswith(bold):
        return f"**{label}: {title}**{message[len(bold):]}"
    return f"{label}: {message}"


def send_confirmation_prompt(
    config: "Config",
    user_id: str,
    message: str,
    *,
    conversation_token: str | None = None,
    task_id: int | None = None,
    own_mail_message: str | None = None,
) -> tuple[bool, int | None]:
    """Ask the user to approve a held task, on whatever surface they read.

    Returns ``(delivered, talk_message_id)``. The Talk id is what
    ``handle_confirmation_reply``'s Path A matches a *reply* against, so it is
    handed back even though every other surface has no equivalent; it is None
    when Talk was not among the destinations or the post failed.

    Routed through the ``alert`` purpose rather than a hardwired Talk send
    (ISSUE-241). A confirmation is the one notification the user *must* see —
    the task is cancelled unanswered at ``confirmation_timeout_minutes`` and,
    for an inbound email, the message was marked processed in the same
    transaction, so a prompt nobody reads is silent mail loss. Routing it means
    a user who has pointed alerts at web or ntfy is actually asked;
    ``resolve_destinations`` still falls back to Talk, so a deployment that has
    configured nothing behaves exactly as before.

    ``conversation_token`` overrides the channel of a *bare* talk destination
    only (the caller's ``alerts_channel``), matching ``send_notification``.

    ``task_id`` names the task in a mailed request's subject, which is how a
    reply to it is read as an answer (ISSUE-649).

    ``own_mail_message`` is the question worded for a mail, given for held mail
    that claims to be from the user. It is mailed to them when the ``alert``
    route is email alone, and when the route reached nobody: the default route
    is Talk, and a user of an install without it would mail the bot and never
    hear that their mail waits (#1412).

    For an account with keepers (`notifications.keepers`) each of them is told
    where to answer and not what is asked: their "yes" in a chat of their own
    would answer nothing, since the question is not theirs.
    """
    from istota.confirmations import record_request_message_id, request_subject
    from istota.notifications.keepers import push_title

    kept = _keepers_of(config, user_id)
    if kept is not None:
        label, members = kept
        title = f"{label}: {push_title('confirmation', '')}"
        text = f"{label} has a question waiting. Open your notifications in Istota to answer it."
        return _to_each(user_id, members, lambda member: send_notification(
            config, member, f"{title}\n\n{text}", purpose="alert", title=title,
            reference_id=f"keeper-question:{task_id}:{member}" if task_id else None,
        )), None

    dests = resolve_destinations(config, user_id, "alert")
    mailed: list[str] = []
    if own_mail_message and {d.surface for d in dests} == {"email"}:
        message = own_mail_message
    result = _dispatch(config, user_id, message, dests,
                       conversation_token=conversation_token,
                       purpose="confirmation",
                       email_subject=request_subject(task_id) if task_id else None,
                       email_message_ids=mailed)
    if own_mail_message and not result[0] and not any(d.surface == "email" for d in dests):
        sent = _send_email(
            config, user_id,
            request_subject(task_id) if task_id else "Your mail is waiting for your answer",
            own_mail_message, message_ids=mailed,
        )
        result = (sent, None)
    if task_id and mailed:
        record_request_message_id(config, user_id, task_id, mailed[-1])
    return result


def _send_email(
    config: "Config", user_id: str, subject: str, body: str,
    message_ids: list[str] | None = None,
) -> bool:
    """Send a notification via email. Returns True on success.

    ``message_ids`` collects the sent mail's Message-ID, for a caller that
    has to recognise a reply to it (the confirmation request, ISSUE-649).
    """
    user_config = config.users.get(user_id)
    if not user_config or not user_config.email_addresses:
        logger.warning("No email address for notification (user: %s)", user_id)
        return False

    if not config.email.enabled:
        logger.warning("Email not configured for notifications")
        return False

    try:
        from istota.mail.send import OutboundMail, bot_sender, deliver
        from istota.mail.support import get_email_config
        sent = deliver(
            config, user_id=user_id, sender=bot_sender(get_email_config(config)),
            mail=OutboundMail(
                to=(user_config.email_addresses[0],), subject=subject, body=body,
            ),
            origin="system", limited=False, system_caller="notification",
        )
        message_id = sent.message_id
        if message_ids is not None and isinstance(message_id, str) and message_id:
            message_ids.append(message_id)
        return True
    except Exception as e:
        logger.error("Failed to send email notification (user: %s): %s", user_id, e)
        return False


def _send_ntfy(
    config: "Config", user_id: str, message: str,
    title: str | None = None,
    priority: int | None = None,
    tags: str | None = None,
) -> bool:
    """Send a notification via the user's own ntfy server. Returns True on success.

    Thin sync shim: builds ``DeliveryOptions`` and calls the ntfy transport
    (the single ntfy delivery path) on the persistent loop via ``run_coro``.
    """
    from istota.async_runtime import run_coro
    from istota.transport._types import DeliveryOptions
    from istota.transport.ntfy import send_ntfy_async

    return bool(run_coro(send_ntfy_async(
        config, user_id, message,
        DeliveryOptions(title=title, priority=priority, tags=tags),
    )))


def _send_web(
    config: "Config", user_id: str, message: str,
    conversation_token: str | None = None,
    title: str | None = None,
) -> bool:
    """Post a notification into the user's web chat room. Returns True on success.

    The room token is the explicit ``web:<token>`` channel if given, else the
    user's default room. The message is appended via ``WebTransport`` as a
    ``role='system'`` row in the canonical ``messages`` store, rendered as a
    system message in the room and pushed live by the room stream.
    """
    from istota.async_runtime import run_coro
    from istota.transport._types import DeliveryOptions
    from istota.transport.web import WebTransport, default_web_room_token

    token = conversation_token or default_web_room_token(config, user_id)
    if not token:
        logger.warning("No web room for notification (user: %s)", user_id)
        return False
    msg_id = run_coro(WebTransport(config).deliver(
        token, message, options=DeliveryOptions(title=title),
    ))
    return msg_id is not None


def _send_sms(
    config: "Config", user_id: str, message: str, reference_id: str | None,
) -> bool:
    """Send one notification over SMS. Returns True when a provider took it.

    Through `SmsTransport`, the way `_send_web` goes through `WebTransport`,
    rather than reaching past it to `deliver_sms`: the transport owns the
    provider registry and caches it, so calling `make_provider_registry` here
    would build a second one — a fresh HTTP client and connection pool — on
    every notification.

    `reference_id` is the caller's stable logical id and is what makes a repeat
    raise cost nothing. Without one the send falls back to a random key, which
    is honest but not free: see `SmsTransport.send_record`.
    """
    from istota.async_runtime import run_coro
    from istota.transport.sms import SmsTransport
    from istota.transport.sms._types import REACHED_PROVIDER

    record = run_coro(SmsTransport(config).send_record(
        "", message, user_id=user_id, reference_id=reference_id,
    ))
    return record is not None and record.status in REACHED_PROVIDER


def _send_whatsapp(
    config: "Config", user_id: str, message: str, reference_id: str | None,
) -> bool:
    """Send one notification over WhatsApp. True when Meta took it.

    Through `WhatsAppTransport`, the way `_send_sms` goes through
    `SmsTransport`, rather than reaching past it to `deliver_whatsapp`: the
    transport owns how a logical key is derived when the caller supplies none.

    `reference_id` is what makes a repeat raise cost nothing, and on this
    surface it costs *money* rather than a row — without one every raise mints
    a fresh ledger key and a fresh billable message.
    """
    from istota.async_runtime import run_coro
    from istota.transport.whatsapp import WhatsAppTransport
    from istota.transport.whatsapp._types import REACHED_META

    record = run_coro(WhatsAppTransport(config).send_record(
        "", message, user_id=user_id, reference_id=reference_id,
    ))
    return record is not None and record.status in REACHED_META


# How long the transcript mirror waits for the write lock before giving up. Well
# under the 30s default, because a caller holding a transaction is a stall on
# whatever thread it runs on rather than an error anyone sees. See the note in
# `mirror_talk_to_room`.
_MIRROR_LOCK_WAIT_MS = 250


def _default_web_room(config: "Config", user_id: str) -> str | None:
    """The room a bare ``web`` destination lands on. None if the user has none."""
    from istota.transport.web import default_web_room_token

    try:
        return default_web_room_token(config, user_id)
    except Exception:
        return None


def _canonical_room_token(config: "Config", token: str) -> str:
    """The canonical room a Talk token belongs to, or the token unchanged.

    A promoted web room keeps its own token and binds the Talk one to it, so
    the two names for one room only compare equal after this.
    """
    from istota import db

    if not config.db_path:
        return token
    try:
        with db.get_db(config.db_path, busy_timeout_ms=_MIRROR_LOCK_WAIT_MS) as conn:
            return db.resolve_room_token(conn, "talk", token) or token
    except Exception:
        return token


def strip_leading_title(message: str, title: str | None) -> str:
    """Drop a leading copy of ``title`` from a message body.

    :func:`istota.notifications.store._delivery_text` composes the delivered text
    as the title, a blank line, then the body, and it has to: Talk takes no title
    argument, so the first line of the message is the only place a Talk reader
    ever sees the label. Every *other* surface in :func:`_dispatch` takes ``title``
    of its own — an email subject, an ntfy header, the ``messages.title`` column
    the web transcript renders above the body — so the composed string reaches
    them with the label twice, once as a heading and once as the opening line
    (ISSUE-311).

    Anchored on the whole title followed by the blank line, so a body that merely
    opens with similar words is left alone. The message is returned unchanged
    when what is left would be empty or blank — ``_delivery_text`` returns the
    bare title when the body is empty, and an empty notification is worse than a
    repeated label.

    **Two prefix spellings, and deliberately only two.** Producers that compose
    their own delivery text rather than going through ``_delivery_text`` bold the
    label for Talk, which renders markdown — ``heartbeat.send_heartbeat_alert``
    is the one in the tree. Its alert fires on a schedule, so missing it would
    leave the highest-volume producer showing the defect this function exists to
    remove. This is a closed list of exact comparisons, not markdown parsing: if
    a third spelling ever appears, add it here rather than reaching for a regex,
    and prefer changing the producer to compose the plain form.
    """
    if not title or not message:
        return message
    for prefix in (f"{title}\n\n", f"**{title}**\n\n"):
        if message.startswith(prefix):
            remainder = message[len(prefix):]
            return remainder if remainder.strip() else message
    return message


def mirror_talk_to_room(
    config: "Config", token: str, message: str,
    *, title: str | None = None, talk_message_id: int | None = None,
) -> None:
    """Record a Talk-delivered notification in that room's web transcript.

    A Talk room and its web view are one room with one token, so a post made
    only to Talk left the web view of the same conversation blank (ISSUE-242).
    Task turns already cross over (``scheduler._store_room_turn``); this closes
    the same gap for everything that isn't a task turn — alerts, heartbeat
    notices, reminders, and the inbound-email confirmation prompt, where the
    gap is silent mail loss because the task auto-cancels at
    ``confirmation_timeout_minutes`` unanswered.

    ``role='system'`` is what the ``web`` leg already writes, so it renders
    identically, rides the live room stream and counts toward unread — no new
    render path. ``origin_surface='talk'`` is provenance only:
    ``list_system_messages`` filters on ``role`` alone, so the value does not
    gate visibility, but it makes the row's origin legible where ``'web'``
    would not.

    The gate is **room existence**, not surface config — the same rule
    ``_store_room_turn`` uses. A synthetic email-thread token, or a Talk room
    never registered, no-ops rather than minting a room. Best-effort
    throughout: the Talk delivery has already happened, and a failed transcript
    row must not report the notification as undelivered.

    **The short busy timeout is the load-bearing part.** This opens a *second*
    connection to a database a caller may already hold a write transaction on —
    the hazard the ``web`` leg has always had, and which ``_deliver_dmarc_alerts``
    / ``_deliver_confirmation_prompts`` / ``run_cleanup_checks`` are structured
    around. Making the ``talk`` leg a writer too extends that hazard to every
    remaining ``send_notification`` call site, and the ones reached from inside a
    transaction are not all worth restructuring (the sleep cycle holds one write
    transaction for a whole nightly pass and calls this from deep inside it). At
    the default 30s lock wait, such a caller stalls for 30s per notification —
    on the dispatch thread, where six of them trip the loop-stall watchdog. Failing
    fast instead turns the worst case into a *dropped mirror*, which is the right
    trade: the notification itself has already been delivered to Talk, and the
    mirror is a convenience for the web reader. The confirmation prompt, the one
    case where the mirror really matters, is delivered outside any transaction.
    """
    from istota import db

    if not config.db_path:
        return
    try:
        with db.get_db(config.db_path, busy_timeout_ms=_MIRROR_LOCK_WAIT_MS) as conn:
            # A per-surface ref maps to the canonical room: a *promoted* web
            # room's Talk token is not its own token, so writing the raw one
            # would silently find no room and drop the mirror.
            room_token = db.resolve_room_token(conn, "talk", token) or token
            if db.get_room(conn, room_token) is None:
                return
            db.add_message(
                conn, room_token, role="system", body=message,
                origin_surface="talk", title=title,
                external_ids=(
                    {"talk": str(talk_message_id)} if talk_message_id else None
                ),
            )
            conn.commit()
    except Exception:
        logger.warning(
            "Talk→room transcript mirror failed for %r", token, exc_info=True,
        )


def mirror_phone_to_room(
    config: "Config", surface: str, user_id: str, message: str,
    *, title: str | None = None, reference_id: str | None = None,
    reference_kind: str = "notification", in_room: str | None = None,
) -> None:
    """Record a notification pushed to SMS or WhatsApp in the user's phone room.

    The phone counterpart of `mirror_talk_to_room`, and the same rules: the gate
    is room existence (`routing.private_phone_room`, which also refuses a room
    another human reads), a push never mints a room, the row is
    ``role='system'``, and it runs after the send on a connection of its own
    with the short lock wait, so no network call sits under a write lock and a
    caller holding a transaction costs a dropped row rather than a stall.

    Written whatever the send returned: a blocked send (window closed, opt-out,
    budget) leaves the notice readable in web rather than nowhere. A stable
    ``reference_id`` keys the row, so a repeat raise the ledger refuses as a
    duplicate does not write it twice.

    Also the writer for a phone `!command`'s reply (``reference_kind=
    "command-reply"``, keyed on the reply's ledger key). The webhook stored the
    command as a turn in the room it came from, so ``in_room`` names that room
    and the reply is written only when it is the user's own private phone room:
    a WhatsApp group member's command is answered in their private chat, and
    its reply must land in neither the group nor a room that never held it.
    """
    from istota import db
    from istota.transport.routing import is_private_phone_room, private_phone_room

    if not config.db_path or not message:
        return
    delivery_reference = (
        f"{surface}-{reference_kind}:{user_id}:{reference_id}" if reference_id else None
    )
    try:
        with db.get_db(config.db_path, busy_timeout_ms=_MIRROR_LOCK_WAIT_MS) as conn:
            if in_room is not None:
                room_token = (
                    in_room if is_private_phone_room(conn, surface, user_id, in_room)
                    else None
                )
            else:
                room_token = private_phone_room(conn, surface, user_id)
            if room_token is None:
                return
            db.add_message(
                conn, room_token, role="system", body=message,
                origin_surface=surface, title=title,
                delivery_reference=delivery_reference,
            )
            conn.commit()
    except Exception:
        logger.warning(
            "%s→room transcript mirror failed for user %s", surface, user_id,
            exc_info=True,
        )


def mirror_phone_command_reply(
    config: "Config", surface: str, user_id: str, room_token: str | None,
    reply: str, logical_key: str,
) -> None:
    """Record a phone `!command`'s texted reply beside the command's own turn.

    Call after the send, off any open transaction. ``room_token`` is the room
    the webhook recorded the command in; a command recorded in no room has no
    turn for a reply to sit under, so it writes nothing. ``logical_key`` is the
    reply's ledger key, which keys the row, so a redelivered or retried
    command adds no second one.
    """
    if not room_token:
        return
    mirror_phone_to_room(
        config, surface, user_id, reply,
        reference_id=logical_key, reference_kind="command-reply", in_room=room_token,
    )


def is_channel_configured(
    config: "Config",
    user_id: str,
    surface: str,
    *,
    conversation_token: str | None = None,
) -> bool:
    """Probe: does the user have this notification channel set up?

    Distinguishes "user hasn't configured this channel" from "tried to send
    and the network/server failed". Heartbeat uses this to avoid bumping
    ``consecutive_errors`` when a check is misconfigured (e.g. ``channel =
    "ntfy"`` but the user never set their ntfy topic).

    Compound surfaces (``both``, ``all``) are configured if **any** of
    their leaf channels are.
    """
    from istota.transport import parse_output_target

    user_config = config.users.get(user_id)

    def _talk_ok() -> bool:
        # Unlike `_web_ok` below, this one does reach the database since
        # ISSUE-477 — the `default_room` rung is a read, once per user per
        # heartbeat sweep. That is the distinction `_web_ok`'s objection turns
        # on: it refuses a resolver that *writes*, and a probe that reads is
        # only a cost. The rung can also only add a way to answer "configured",
        # never take one away, so the `consecutive_errors` corruption this
        # function's docstring warns about stays out of reach.
        if not config.nextcloud.url:
            return False
        if conversation_token:
            return True
        return resolve_conversation_token(config, user_id) is not None

    def _email_ok() -> bool:
        return bool(
            config.email.enabled
            and user_config
            and user_config.email_addresses
        )

    def _ntfy_ok() -> bool:
        return _ntfy_settings(config, user_id) is not None

    def _web_ok() -> bool:
        # Web chat is always-on: delivery provisions a room for a user who has
        # none, so the question is whether the store is reachable, not whether a
        # room exists today. Deliberately does not call
        # `default_web_room_token` — this is a probe, and that resolver writes
        # (it can mint a `general` or un-hide a handle), on its own connection at
        # the default 30s busy timeout. Answering "no" here would be worse than
        # the write: `heartbeat.check_heartbeats` skips the alert outright when
        # this returns False, so a user whose rooms are all shared would lose the
        # alert that delivery would have provisioned a room for.
        return bool(config.db_path)

    def _sms_ok() -> bool:
        from istota.transport.sms.outbound import is_sms_configured
        return is_sms_configured(config, user_id)

    def _whatsapp_ok() -> bool:
        from istota.transport.whatsapp.outbound import is_whatsapp_configured
        return is_whatsapp_configured(config, user_id)

    probes = {
        "talk": _talk_ok,
        "email": _email_ok,
        "ntfy": _ntfy_ok,
        "web": _web_ok,
        "sms": _sms_ok,
        "whatsapp": _whatsapp_ok,
    }
    dests = parse_output_target(surface)
    if not dests:
        return False
    # Compound surfaces (both/all) are configured if ANY leaf is.
    return any(probes.get(d.surface, lambda: False)() for d in dests)


def _dispatch(
    config: "Config",
    user_id: str,
    message: str,
    dests,
    *,
    conversation_token: str | None = None,
    title: str | None = None,
    priority: int | None = None,
    tags: str | None = None,
    reference_id: str | None = None,
    purpose: str = "notification",
    task_room: str | None = None,
    email_subject: str | None = None,
    email_message_ids: list[str] | None = None,
) -> tuple[bool, int | None]:
    """Deliver ``message`` to every resolved destination.

    Returns ``(sent, talk_message_id)`` — the second value only for callers that
    need to address the posted message later (the confirmation prompt, whose
    Talk id is how a *reply* to it is matched). One loop, shared by
    :func:`send_notification` and :func:`send_confirmation_prompt`, so the two
    cannot disagree about what a destination list means.

    Every purpose here is the user's own, so no leg may post into a room more
    than one human reads (`routing.refuse_shared_rooms`). A bare ``talk`` leg
    is resolved to its room first so the refusal sees where it lands; a bare
    ``web`` leg needs no check, because its resolver never picks a shared room.
    ``task_room`` is the one exemption: a notice about a turn asked in that
    room goes back to it, as a conversational reply would.
    """
    from dataclasses import replace

    from istota import db
    from istota.async_runtime import run_coro
    from istota.transport.routing import minted_room_talk_leaf, refuse_shared_rooms

    dests = refuse_shared_rooms(
        config, user_id,
        [
            replace(d, channel=(
                conversation_token or resolve_conversation_token(config, user_id)
            ))
            if d.surface == "talk" and not d.channel else d
            for d in dests
        ],
        purpose=purpose,
        conversation_token=task_room,
    )
    sent = False
    talk_message_id: int | None = None
    # Rooms a `web` destination will write into anyway — a route naming both
    # legs of one room must not produce two rows for one message. Both sides are
    # resolved to the *canonical* room before comparing, because neither raw
    # token is the room: a bare `web` leaf carries no channel at all and lands
    # on the user's default room, and a promoted room's Talk token differs from
    # its own. Comparing the raw values missed both.
    web_rooms = {
        _canonical_room_token(config, t)
        for t in (
            d.channel or _default_web_room(config, user_id)
            for d in dests if d.surface == "web"
        )
        if t
    }
    # `message` keeps the title prefix for Talk, which has no title field of its
    # own; `body` is the same text for the surfaces that render `title`
    # separately and would otherwise print the label twice (ISSUE-311).
    body = strip_leading_title(message, title)
    for dest in dests:
        if dest.surface == "talk":
            # Resolved here, not left to `_send_talk`, because the mirror needs
            # the token a bare `talk` destination actually lands on.
            token = (
                dest.channel or conversation_token
                or resolve_conversation_token(config, user_id)
            )
            # HEARTBEAT.md is hand-written and can name a room's token (ISSUE-909).
            if db.is_canonical_room_token(token):
                leaf = minted_room_talk_leaf(config, user_id, token)
                if leaf.surface == "web":
                    # The user's own room with no Talk binding: its row is the
                    # delivery, as `_resolve_one` does it (#1098).
                    room = _canonical_room_token(config, leaf.channel)
                    if room in web_rooms:
                        continue
                    web_rooms.add(room)
                    if _send_web(config, user_id, body, leaf.channel, title=title):
                        sent = True
                    continue
                if leaf.surface == "talk":
                    token = leaf.channel
            msg_id = run_coro(_send_talk(config, user_id, message, token))
            if msg_id:
                sent = True
                if talk_message_id is None:
                    talk_message_id = msg_id
                if token and _canonical_room_token(config, token) not in web_rooms:
                    # The mirror writes `title` into its own column, so it takes
                    # the body — even though what it is mirroring is the Talk
                    # message, which kept the prefix.
                    mirror_talk_to_room(
                        config, token, body,
                        title=title, talk_message_id=msg_id,
                    )
        elif dest.surface == "email":
            if _send_email(
                config, user_id, email_subject or title or "Notification", body,
                message_ids=email_message_ids,
            ):
                sent = True
        elif dest.surface == "ntfy":
            if _send_ntfy(config, user_id, body, title=title, priority=priority, tags=tags):
                sent = True
        elif dest.surface == "web":
            # A bare `web` route carries no channel; the explicit conversation_token
            # override only applies to bare `talk`, so pass the descriptor channel.
            if _send_web(config, user_id, body, dest.channel, title=title):
                sent = True
        elif dest.surface == "sms":
            try:
                if _send_sms(config, user_id, message or title or "", reference_id):
                    sent = True
            finally:
                mirror_phone_to_room(
                    config, "sms", user_id, body or title or "",
                    title=title, reference_id=reference_id,
                )
        elif dest.surface == "whatsapp":
            # The one arm with its own guard, and the reason is the surface
            # rather than the route: `deliver_whatsapp` settles a claimed
            # ledger row on every path it can, and re-raises whatever it could
            # not settle so a caller is not told a message went out. An
            # unguarded raise here would escape `send_notification` — which
            # most callers treat as never-raising — and skip every remaining
            # destination in a multi-leg route, so one metered surface being
            # down would take Talk and email with it.
            try:
                if _send_whatsapp(
                    config, user_id, message or title or "", reference_id,
                ):
                    sent = True
            except Exception:
                logger.warning(
                    "WhatsApp notification leg failed (user: %s)", user_id,
                    exc_info=True,
                )
            mirror_phone_to_room(
                config, "whatsapp", user_id, body or title or "",
                title=title, reference_id=reference_id,
            )
        else:
            logger.warning(
                "Unsupported notification surface %r (user: %s)",
                dest.surface, user_id,
            )
    return sent, talk_message_id


def send_notification(
    config: "Config",
    user_id: str,
    message: str,
    *,
    surface: str | None = None,
    purpose: str | None = None,
    conversation_token: str | None = None,
    title: str | None = None,
    priority: int | None = None,
    tags: str | None = None,
    reference_id: str | None = None,
    task_room: str | None = None,
    only_surfaces: tuple[str, ...] | None = None,
    skip_surfaces: tuple[str, ...] = (),
    keeper_title: str | None = None,
) -> bool:
    """Send a notification via an explicit surface or the user's routing table.

    Destination resolution:
      1. ``surface`` if given — an ``output_target`` descriptor ("talk", "email",
         "ntfy", "all", "talk:<token>", or a comma list). An explicit surface
         always wins (e.g. a heartbeat check's own channel).
      2. else ``purpose`` (one of :data:`PURPOSES`) resolved through the user's
         per-user routing table via :func:`resolve_destinations` — this is what
         makes ``routing={"alert": "ntfy"}`` actually route alerts to ntfy.
      3. else bare ``talk``.

    Args:
        conversation_token: Talk room override for any *bare* talk destination
            (``talk`` with no explicit ``:token``); an explicit ``talk:<token>``
            in the descriptor (or a routed channel) keeps its own channel.
        task_room: the room a task this notice is about was asked in. A room
            more than one human reads is refused for every notification except
            this one (`routing.refuse_shared_rooms`).
        only_surfaces: when given, the resolved destinations are cut to these
            surfaces. A list that empties sends nothing and returns False.
        skip_surfaces: surfaces dropped from the resolved destinations, applied
            after ``only_surfaces``; an empty result sends nothing either.
        keeper_title: what a keeper reads in place of ``title`` and ``message``,
            before a fixed pointer to the bell. For a sender whose text can
            quote a mail; the bell row has it in full.

    An account with keepers (`notifications.keepers`) has nobody to read its own
    routes, so an alert or a notification is sent once to each of them, by their
    own routes and under the account's name. The rooms named here are the
    account's and are left out. An explicit ``surface`` is somebody's choice and
    stands.
    """
    from istota.notifications.keepers import PUSH_POINTER
    from istota.transport import parse_output_target

    if surface is None and purpose in (None, "alert", "notification"):
        kept = _keepers_of(config, user_id)
        if kept is not None:
            label, members = kept
            if keeper_title is not None:
                title, message = keeper_title, f"{keeper_title}\n\n{PUSH_POINTER}"
            text = _labelled(message, title, label)
            # The phone ledgers answer a repeated reference with the first
            # send's record, so each member's send has its own.
            return _to_each(user_id, members, lambda member: send_notification(
                config, member, text, purpose=purpose, priority=priority, tags=tags,
                title=f"{label}: {title}" if title else None,
                reference_id=f"{reference_id}:{member}" if reference_id else None,
                only_surfaces=only_surfaces, skip_surfaces=skip_surfaces,
            ))

    if surface is not None:
        dests = parse_output_target(surface)
    elif purpose is not None:
        dests = resolve_destinations(config, user_id, purpose)
    else:
        dests = parse_output_target("talk")
    if only_surfaces is not None:
        dests = [d for d in dests if d.surface in only_surfaces]
        if not dests:
            logger.info("Notification for %s has no room-free destination; not pushed",
                        user_id)
            return False
    if skip_surfaces:
        dests = [d for d in dests if d.surface not in skip_surfaces]
        if not dests:
            logger.info("Notification for %s has no destination left after "
                        "skipping %s; not pushed", user_id, ", ".join(skip_surfaces))
            return False

    sent, _talk_msg_id = _dispatch(
        config, user_id, message, dests,
        conversation_token=conversation_token,
        title=title, priority=priority, tags=tags, reference_id=reference_id,
        purpose=purpose or "notification",
        task_room=task_room,
    )

    if not sent:
        logger.warning(
            "Notification not delivered (user: %s, surface: %s, purpose: %s)",
            user_id, surface, purpose,
        )

    return sent


# ---------------------------------------------------------------------------
# Operator alerts
# ---------------------------------------------------------------------------
# Operator-level alerts go to a single recipient (first admin, else first
# configured user) over the ``alert`` routing purpose. ``send_operator_alert``
# runs the send on a short-lived daemon thread with a join timeout so a wedged
# Talk/Nextcloud can't stall the caller — the scheduler main loop, the sleep
# cycle, shared-block generation, and the backup/loop watchdogs all share this.
# ISSUE-143 class: a degraded brain is exactly when Talk is likely also down.


def operator_alert_user(config: "Config") -> str | None:
    """Pick the user to receive operator-level alerts.

    Prefers the first admin user (sorted for determinism); falls back to the
    first configured user. ``None`` when no users are configured.
    """
    admins = getattr(config, "admin_users", None)
    if admins:
        return sorted(admins)[0]
    users = getattr(config, "users", None)
    if users:
        return sorted(users)[0]
    return None


def send_operator_alert(
    config: "Config", message: str, *, timeout: float = 30.0
) -> None:
    """Send an operator alert without letting a hung delivery stall the caller.

    Picks the recipient via :func:`operator_alert_user` and dispatches through
    :func:`send_notification` (``purpose="alert"``) on a short-lived daemon
    thread, waiting at most ``timeout``. If the send is still running after the
    timeout it is left to finish (or die) in the background — a wedged Talk must
    never block the scheduler main loop or a sleep-cycle pass (ISSUE-143 class).
    """
    user_id = operator_alert_user(config)
    if not user_id:
        logger.warning("operator_alert_no_recipient — message not sent: %s", message)
        return

    def _do() -> None:
        try:
            send_notification(config, user_id, message, purpose="alert")
        except Exception as exc:  # noqa: BLE001
            logger.error("operator_alert_failed err=%s", exc)

    t = threading.Thread(target=_do, name="operator-alert", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        logger.error(
            "operator_alert_timed_out after %ss — send still running in background",
            timeout,
        )
