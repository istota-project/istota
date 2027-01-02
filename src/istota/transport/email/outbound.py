"""Email send body — the EmailTransport outbound half.

Owns turning a task result into an outbound email: structured-output parsing
(deferred file preferred over inline JSON), thread-reply vs fresh-send routing,
and recording the sent message for emissary thread matching.
``EmailTransport.deliver`` calls ``deliver_email_result``; the scheduler's
``post_result_to_email`` is a thin shim over the transport, mirroring
``post_result_to_talk`` / ``TalkTransport.deliver``.
"""

from __future__ import annotations

import json
import logging
import re
from email.utils import getaddresses
from typing import TYPE_CHECKING

from istota.sandbox import deferred
from istota import db
from istota.rooms import veto as room_veto
from istota.mail.support import get_email_config, own_addresses
from istota.lib.llm_json import find_fenced_block
from istota.session.result import is_blank_result
from istota.notifications.resolvers import outbound_draft as draft_source
from istota.notifications.store import RaiseResult, deliver_pending
from istota.mail import note_answers
from istota.mail import send as mail_send
from istota.mail.send import Held, OutboundMail, Refused, Sent
from ...skills.email import text_part_is_markdown, plain_part, reply_subject
from . import threads as email_threads

# NOTE: the briefing skill's body helpers (``strip_markdown`` /
# ``render_briefing_html``) are imported function-locally
# inside ``_briefing_email_bodies``, not here. A transport must not structurally
# depend on a sibling feature-skill at import time — keeping it lazy stops
# ``import istota.transport`` from eagerly dragging in ``skills.briefing`` and
# averts a latent import cycle (the email client + storage imports above are the
# transport's own surface, analogous to talk/inbound.py importing TalkClient).

if TYPE_CHECKING:
    from ...config import Config

logger = logging.getLogger("istota.transport.email.outbound")


def _parse_email_output(message: str) -> dict | None:
    """
    Parse Claude Code's email output as JSON.

    Expected format:
        {"subject": "...", "body": "...", "format": "plain"|"html"}

    Handles common Claude quirks:
    - Markdown code fences (```json ... ```)
    - Preamble text before the JSON object
    - Trailing text after the JSON object

    Returns None if no structured email JSON is found — this prevents
    double-sending when Claude already sent the email via `email send`.
    """
    def _try_parse(text: str) -> dict | None:
        try:
            data = json.loads(text)
            if isinstance(data, dict) and "body" in data and "format" in data:
                fmt = data["format"]
                if fmt not in ("plain", "html"):
                    fmt = "plain"
                return {
                    "subject": data.get("subject"),
                    "body": data["body"],
                    "format": fmt,
                }
        except (json.JSONDecodeError, TypeError, KeyError):
            return None

    text = message.strip()

    # Try 1: parse as-is
    result = _try_parse(text)
    if result:
        return result

    # Try 2: strip markdown code fences
    fenced = find_fenced_block(text)
    if fenced:
        result = _try_parse(fenced)
        if result:
            return result

    # Try 3: find outermost { ... } in the message
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidate = text[first_brace:last_brace + 1]
        result = _try_parse(candidate)
        if result:
            return result

    # Try 4: normalize Unicode smart quotes to ASCII and retry.
    # Models sometimes silently replace ASCII quotes with smart quotes
    # (U+201C/U+201D/U+2018/U+2019) when echoing JSON, which breaks parsing.
    _SMART_QUOTE_MAP = {
        "“": '"',  # left double
        "”": '"',  # right double
        "‘": "'",  # left single
        "’": "'",  # right single
    }
    if first_brace != -1 and last_brace > first_brace:
        candidate = text[first_brace:last_brace + 1]
        for smart, ascii_char in _SMART_QUOTE_MAP.items():
            candidate = candidate.replace(smart, ascii_char)
        result = _try_parse(candidate)
        if result:
            logger.warning("Email JSON required smart-quote normalization to parse")
            return result

    # No structured email JSON found.  Log a warning if it looks like broken
    # JSON — helps diagnose transcription corruption.  Return None so the
    # caller knows there is no structured output (prevents double-send when
    # Claude already sent the email directly via `email send`).
    if first_brace != -1 and '"format"' in text:
        logger.warning(
            "Email output looks like malformed JSON but could not be parsed"
        )
    return None


def _load_deferred_email_output(
    config: "Config", task: db.Task, *, consume: bool = True,
) -> dict | None:
    """Load email output from a deferred JSON file written by the email output tool.

    Returns parsed dict with subject/body/format keys, or None if no file exists.

    ``consume=False`` peeks without deleting, for a reader that must not race the
    send: the file is the only copy of the composed body, so it is dropped by
    `_consume_deferred_email_output` once the message has gone out or been
    recorded as a draft, never at load time.
    """
    from ...executor import task_deferred_dir
    path = task_deferred_dir(config, task) / f"task_{task.id}_email_output.json"
    try:
        data = deferred.read_json(path, missing=deferred.MISSING)
        if data is deferred.MISSING:
            return None
        if consume:
            deferred.unlink(path)
    except (ValueError, UnicodeDecodeError, OSError, RecursionError) as e:
        # Same encoding contract as scheduler_deferred._load_deferred_json: the
        # producer (skills/email cmd_output) dumps with ensure_ascii=False, so
        # this is the one deferred file that reliably holds multi-byte UTF-8,
        # and UnicodeDecodeError is neither a JSONDecodeError nor an OSError.
        logger.warning("Bad deferred email output file for task %d: %s", task.id, e)
        if consume:
            try:
                deferred.unlink(path)
            except OSError:
                pass
        return None

    if not isinstance(data, dict) or "body" not in data or "format" not in data:
        logger.warning("Deferred email output file for task %d missing required fields", task.id)
        return None

    fmt = data["format"]
    if fmt not in ("plain", "html"):
        fmt = "plain"

    return {
        "subject": data.get("subject"),
        "body": data["body"],
        "format": fmt,
    }


def _consume_deferred_email_output(config: "Config", task: db.Task) -> None:
    """Drop the deferred output file once its message is accounted for.

    Called after the send has been attempted, or after a hold has stored the
    body in ``outbound_drafts`` — never on the path where the approval check
    itself failed, because there the file is the only surviving copy.
    """
    from ...executor import task_deferred_dir
    path = task_deferred_dir(config, task) / f"task_{task.id}_email_output.json"
    try:
        deferred.unlink(path)
    except OSError as e:
        # Losing the delete costs a stale file and a warning from
        # `_warn_unconsumed_deferred_files`, never a resend: nothing re-reads it
        # for a task that has already been delivered.
        logger.warning(
            "Could not remove deferred email output for task %d: %s", task.id, e,
        )


def _send_task_mail(
    config: "Config",
    task: db.Task,
    mail: OutboundMail,
    *,
    approved: bool = False,
    room_token: str | None = None,
    thread_key: str | None = None,
) -> Sent | Held | Refused:
    """One task's mail from the bot box, through the send seam.

    Origin ``user``, at the task's own reach (`mail.send.task_mail_limits`), so
    a limited job's mail follows ``all`` here as it does in the CLI, unless its
    job is approved to send under the user's setting. With
    ``approved`` (the host's own question on the thread, ISSUE-607) the mail
    goes out as ``approved`` and nothing gates it. ``room_token`` names the
    room a held draft shows in when it is not the task's own (an approved post
    into an email thread room). ``thread_key`` is the thread room the mail is
    sent on, whose grants the seam reads and refreshes. The mail leaves from
    the bot's address, or an unread account's own where an admin set that; the
    task's words never name another. A hold is announced
    before this returns; a backend's exception propagates.

    **Why the gate runs here as well as in the CLI verbs.** ``send``,
    ``reply`` and ``reply-all`` reach the seam themselves, but those are the
    verbs the model rarely reaches for on this path. It replies with ``email
    output``, which writes a deferred file and returns; the mail leaves later,
    from here, through a branch that once consulted no policy at all
    (ISSUE-246). Clearing the *inbound* gate is no grant: a plain ``yes`` at
    an inbound prompt authorizes one message and writes no trust row, and a
    reply on a thread from one of its people clears the inbound gate on the
    strength of that alone (ISSUE-234). So this covers ``email output``, a
    hand-written deferred file, the scheduler's gap-case delivery, and any
    future path that sends through the transport.

    A hold must not fail the task, since by the time delivery runs the task
    has already reported success: callers report it as delivered. A
    ``Refused`` is different: nothing was sent and nothing was held, so the
    caller reports a genuine delivery failure. Refusing rather than sending is
    the point; a gate that fails open on a busy database is not a gate.
    """
    from istota.mail.outbound_policy import effective_policy
    from ...transport import routing

    sender = mail_send.bot_sender(get_email_config(config))
    if approved:
        return mail_send.deliver(
            config, user_id=task.user_id, sender=sender, mail=mail,
            origin="approved", limited=False, task_id=task.id, thread_key=thread_key,
        )

    limits = mail_send.MailLimits(limited=False, forced_all=False)
    origin = room = None
    try:
        limits = mail_send.task_mail_limits(None, config, task)
        # The room and origin a draft is filed under are read only when the
        # policy can hold, so `off` reads nothing more.
        if effective_policy(config, task.user_id, limited=limits.forced_all) != "off":
            if config.users.get(task.user_id) is None:
                # Every authorization source hangs off the user's config, so
                # an unhydrated user holds all their mail. Said here because
                # the symptom, an approval queue filling up, reads as a policy
                # decision rather than as the config problem it is.
                logger.warning(
                    "Outbound gate: user %s has no config entry, so no address "
                    "can be trusted and every message will be held", task.user_id,
                )
            with db.get_db(config.db_path) as conn:
                origin = routing.origin_descriptor(task, conn)
            room = room_token or (
                origin[len("room:"):] if origin and origin.startswith("room:") else None
            )
    except Exception as e:  # noqa: BLE001 — see the docstring: never fall through
        logger.error(
            "Outbound gate: the approval check could not run for task %d (%s); "
            "refusing to send", task.id, type(e).__name__,
        )
        return Refused(mail_send.GATE_UNAVAILABLE, f"the approval check could not run ({e})")

    result = mail_send.deliver(
        config, user_id=task.user_id, sender=sender, mail=mail, origin="user",
        limited=limits.limited, forced_all=limits.forced_all,
        task_id=task.id, room_token=room, origin_target=origin,
        thread_key=thread_key,
    )
    if isinstance(result, Refused):
        # A draft that could not be stored is in here too: the composed body
        # is left in the task's deferred dir for that reason. The message is
        # not logged, since it can quote an address.
        logger.error(
            "Outbound gate: task %d's mail was refused (%s); nothing was sent",
            task.id, result.reason,
        )
    elif isinstance(result, Held):
        _announce_held(config, task, result, mail)
    return result


def _announce_held(
    config: "Config", task: db.Task, held: Held, mail: OutboundMail,
) -> None:
    """What the delivery leg owes the user once the seam has held a mail."""
    from istota.mail import draft_answers

    logger.info(
        "Outbound gate: held task %d's mail as draft %d (%s)",
        task.id, held.draft_id, held.reason,
    )
    _announce_hold(
        config, task, to_addr=mail.to[0] if mail.to else "", subject=mail.subject,
        draft_id=held.draft_id, notification=held.notification, from_line=held.from_line,
    )
    # After the alert, as its own note: the alert's body is copied into the
    # bell, its mirrors and ntfy, so it never carries the link.
    draft_answers.post_link_note(config, held.draft_id, origin="alert")


def _announce_hold(
    config: "Config", task: db.Task, *,
    to_addr: str, subject: str, draft_id: int,
    notification: "RaiseResult | None" = None,
    from_line: str | None = None,
) -> None:
    """Tell the user their reply is waiting, at the moment it is held.

    A hold in the CLI verbs returns a `held` envelope the model reads and
    reports in its own answer. This one has no such channel: delivery runs after
    the task finished, so the model has already told the user it replied, and
    that answer has already been posted to the room. Without an explicit notice
    the only remaining surfaces are `!drafts`, an inline card in a room the
    thread may not have, and the 24-hour stale-draft nag — so a reply held on
    the path ISSUE-246 was filed about would sit silent for a day behind an
    answer claiming it had been sent.

    Sent outside the gate's own transaction: a notification routed to the web
    surface opens a second connection to this database and would otherwise
    block on the write lock we were still holding. Best-effort — the draft is
    stored either way, and failing the hold because the notice failed would be
    the worse outcome.

    **This is the inbox row's delivery, not a second notice beside it.** The
    row was written inside the gate's transaction and says the same thing to the
    same routing table; sending both would put two messages in the user's alerts
    channel for one held reply. `deliver_pending` also stamps
    `last_delivered_at`, which a hand-rolled `send_notification` here could not.
    The old direct send survives as the fallback for a row that failed to write
    — the notice predates the inbox (ISSUE-246) and must not be lost with it.
    """
    from istota.notifications.delivery import send_notification
    from istota.notifications.keepers import push_title

    if notification is not None:
        deliver_pending(config, [notification])
        return

    # Built from the same helpers as the row above, not hand-rolled: the
    # subject on this leg comes from an inbound header, delivery renders
    # markdown, and two branches of one function disagreeing about whether to
    # flatten is how the unflattened one survives.
    try:
        send_notification(
            config, task.user_id,
            draft_source.title_for(to_addr) + ". " + draft_source.delivery_body_for(
                subject, draft_id, draft_source.visible_recipients([to_addr]),
                config=config, from_line=from_line,
            ),
            purpose="alert", keeper_title=push_title(draft_source.SOURCE, ""),
        )
    except Exception as e:  # noqa: BLE001 — the draft is already safely stored
        logger.warning(
            "Held draft %d for task %d but could not notify %s: %s",
            draft_id, task.id, task.user_id, e,
        )


def email_transcript_body(message: str) -> str:
    """What an email task's answer should look like in a room transcript.

    Unwraps a result that *is* the ``{"subject": …, "body": …, "format": …}``
    envelope — mirroring that verbatim would put a JSON blob in the room and
    re-pair it into LLM history as the assistant's answer. Anything else is
    returned unchanged.

    It used to prefer the **deferred output file** over the result whenever both
    existed, and that is what made Talk and web disagree about what the bot had
    said (ISSUE-247): the two are different objects. `task.result` is the bot's
    answer to its user; the deferred file holds the bytes it mailed to a third
    party. On the reported task the result was a 1168-character explanation and
    the file held a four-line note to the contact, so Talk showed the
    explanation and the room showed the note. The room's job is to carry the
    conversation the user is reading, so the result wins whenever there is one,
    and the mailed body is no longer substituted for it.
    """
    parsed = _parse_email_output(message)
    if parsed and parsed.get("body"):
        return parsed["body"]
    return message


def _record_sent_email(
    config: "Config",
    task: db.Task,
    message_id: str,
    to_addr: str,
    subject: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    *,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    body: str | None = None,
    markdown: bool = False,
) -> None:
    """Record an outbound email for thread matching, and put it in its
    thread's room (non-critical). ``to`` and ``cc`` are the recipients
    ``to_addr`` joins (``to`` defaults to ``to_addr`` itself); ``body`` is
    what was mailed, and ``markdown`` whether it is converted from an HTML part."""
    from .. import routing

    try:
        with db.get_db(config.db_path) as conn:
            db.record_sent_email(
                conn,
                user_id=task.user_id,
                message_id=message_id,
                to_addr=to_addr,
                subject=subject,
                task_id=task.id,
                in_reply_to=in_reply_to,
                references=references,
                conversation_token=task.conversation_token,
                talk_delivery_token=task.talk_delivery_token,
                origin_target=routing.origin_descriptor(task, conn),
            )
            email_threads.register_sent_thread(
                conn, config, user_id=task.user_id, message_id=message_id,
                in_reply_to=in_reply_to, references=references,
                to=to if to is not None else [to_addr], cc=cc or [],
                subject=subject, body=body, task_id=task.id, markdown=markdown,
            )
    except Exception as e:
        logger.warning("Failed to record sent email for task %d: %s", task.id, e)


def composed_mail_body(config: "Config", task: db.Task, result: str) -> str | None:
    """The body of the mail an email task composed, or None when it composed none.

    The deferred file first, then an envelope in the result, as
    `deliver_email_result` reads them; the file is peeked, never consumed.
    An HTML body is returned as the text part it is mailed with (ISSUE-770).
    """
    parsed = (
        _load_deferred_email_output(config, task, consume=False)
        or _parse_email_output(result)
    )
    if parsed and parsed.get("body"):
        return plain_part(parsed["body"], content_type=parsed.get("format") or "plain")
    return None


_FENCE_RE = re.compile(r"^```[^\n]*\n.*?^```[ \t]*$", re.S | re.M)


def without_email_envelope(result: str) -> str:
    """``result`` with the ``{"subject","body","format"}`` envelope cut out, so
    what is left is the model's words beside the mail; unchanged when it
    carries none, and empty when it is nothing but the envelope."""
    if _parse_email_output(result) is None:
        return result
    text = result.strip()
    for fence in _FENCE_RE.finditer(text):
        if _parse_email_output(fence.group(0)) is not None:
            return (text[:fence.start()] + text[fence.end():]).strip()
    first, last = text.find("{"), text.rfind("}")
    if first != -1 and last > first:
        return (text[:first] + text[last + 1:]).strip()
    return ""


def composed_email_body(config: "Config", task: db.Task, result: str) -> str:
    """The body of the mail an email task composed, or ``result`` with none."""
    body = composed_mail_body(config, task, result)
    return result if body is None else body


#: Display cap on a recorded subject: it comes from an inbound header.
_MAIL_SUBJECT_MAX_CHARS = 200


def _stamp_thread_mail(
    config: "Config", message_id: int | None, plan: "email_threads.ReplyAll", *,
    subject: str, body: str, state: str, draft_id: int | None = None,
    markdown: bool = False, person_step_in: str | None = None,
) -> None:
    """Record on the room's row what became of the mail it sent (ISSUE-612).

    Best-effort: the card is a view of the send, and failing the send because
    the view could not be written would be the worse outcome.
    """
    if message_id is None:
        return
    mail = {"to": [plan.to], "cc": list(plan.cc),
            "subject": (subject or "")[:_MAIL_SUBJECT_MAX_CHARS], "state": state}
    if draft_id is not None:
        mail["draft_id"] = draft_id
    if markdown:
        mail["markdown"] = True
    try:
        with db.get_db(config.db_path) as conn:
            row = conn.execute("SELECT body FROM messages WHERE id = ?",
                               (message_id,)).fetchone()
            if row is None:
                return
            if db.mailed_body_differs(row["body"], body):
                mail["body"] = body
            db.set_outgoing_mail(conn, message_id, mail)
            if person_step_in:
                db.note_person_step(conn, person_step_in)
    except Exception as e:  # noqa: BLE001 — see the docstring
        logger.warning("Could not record the thread mail on message %s: %s", message_id, e)


def _thread_key(config: "Config", user_id: str, room_token: str | None) -> str | None:
    """``room_token`` when it is an email thread room ``user_id`` hosts, else None.

    The user's private email room is no thread (`thread_binding`). A failed
    read answers None, so only trust clears the reply: that fails toward a
    hold.
    """
    if not room_token:
        return None
    try:
        with db.get_db(config.db_path) as conn:
            binding = email_threads.thread_binding(conn, room_token)
            host = email_threads.find_host(conn, room_token) if binding is not None else None
    except Exception as e:  # noqa: BLE001 — see the docstring
        logger.warning("Could not read whether room %s is a thread: %s", room_token, e)
        return None
    return room_token if host == user_id else None


async def _send_thread_reply(
    config: "Config", task: db.Task, plan: "email_threads.ReplyAll", *,
    subject: str, body: str, content_type: str = "plain",
    html_body: str | None = None, room_token: str | None = None,
    approved: bool = False, message_id: int | None = None,
    person_step: bool = False,
) -> bool:
    """Reply-all on an email thread room's thread, or the reply to the user in
    their private email room, through the outbound gate.

    True when the mail went out or was held as a draft; False when the gate
    could not run or the send failed. The task's deferred email output is
    dropped once accounted for. ``approved`` is the host's own authenticated
    question on the thread (ISSUE-607), which the gate does not hold.
    ``message_id`` is the room's row for this mail, stamped with its
    recipients and outcome so web chat shows it as a sent mail.
    ``person_step`` is that a person wrote or let go this answer
    (`db.note_person_step`).

    The operator's disclosure footer, when turned on, goes on here so every
    mail into the thread carries it, a held draft included (ISSUE-605).
    """
    mailed = plain_part(body, content_type=content_type, html_body=html_body)
    markdown = text_part_is_markdown(body, content_type=content_type, html_body=html_body)
    if content_type == "plain":
        try:
            with db.get_db(config.db_path) as conn:
                thread_room = room_token or email_threads.thread_room_for_task(conn, task)
                body = room_veto.with_email_footer(conn, config, thread_room, body)
        except Exception as e:  # noqa: BLE001 — the footer is a disclosure, not a gate
            logger.warning("Could not add the thread's disclosure footer: %s", e)
    subject = reply_subject(subject)
    mail = OutboundMail(
        to=(plan.to,), cc=tuple(plan.cc), subject=subject, body=body,
        html=content_type == "html", html_body=html_body,
        in_reply_to=plan.in_reply_to, references=plan.references,
    )

    def stamp(state: str, draft: int | None = None) -> None:
        _stamp_thread_mail(config, message_id, plan, subject=subject,
                           body=mailed, state=state, draft_id=draft,
                           markdown=markdown,
                           person_step_in=room_token if person_step and state == "sent" else None)

    try:
        result = _send_task_mail(
            config, task, mail, approved=approved, room_token=room_token,
            thread_key=_thread_key(config, task.user_id, room_token),
        )
    except Exception as e:
        logger.error("Failed to send the thread reply-all (task %s): %s", task.id, e)
        _consume_deferred_email_output(config, task)
        stamp("failed")
        return False
    if isinstance(result, Refused):
        stamp("failed")
        return False
    _consume_deferred_email_output(config, task)
    if isinstance(result, Held):
        stamp("held", result.draft_id)
        return True
    stamp("sent")
    # Every recipient, so a Cc'd correspondent's reply reads as one the bot
    # wrote to (`thread_reply_from_correspondent` parses this as an address list).
    _record_sent_email(
        config, task, result.message_id, to_addr=", ".join([plan.to, *plan.cc]),
        subject=subject, in_reply_to=plan.in_reply_to, references=plan.references,
        to=[plan.to], cc=list(plan.cc), body=mailed, markdown=markdown,
    )
    return True


def _legacy_briefing_subject(task: db.Task) -> str:
    """Derive a briefing subject from the built prompt's opening line.

    Only reached when no caller-supplied title is available (a direct
    ``deliver_email_result`` call, or a task whose briefing config vanished).
    Keyed on the clock-derived ``morning``/``evening`` wording that
    ``briefings.generate`` writes, so it can disagree with a briefing's real
    name — which is precisely why the title is now computed upstream.
    """
    match = re.search(r"Generate a (\w+) briefing", task.prompt or "")
    briefing_type = match.group(1).title() if match else ""
    return f"{briefing_type} Briefing".strip()


def _briefing_email_bodies(
    config: "Config", task: db.Task, body: str, fmt: str, *,
    briefing_document: dict | None = None,
) -> tuple[str, str | None, str]:
    """Resolve plain and optional HTML alternatives at the one mail-body seam.

    A validated edition supplies complete ordered sections in both formats.
    Body-only briefings flatten Markdown with link destinations kept, and
    render HTML from it when wanted. HTML opt-out or an empty render sends only plain text; other task types pass
    through unchanged.
    """
    from ...skills.briefing import (
        render_briefing_html,
        render_briefing_document_html,
        render_briefing_document_plain,
        strip_markdown,
    )

    if task.source_type != "briefing":
        return body, None, fmt

    want_html = config.briefing_email_html_for(task.user_id)

    if briefing_document is not None:
        plain = render_briefing_document_plain(briefing_document)
        rich = render_briefing_document_html(briefing_document) if want_html else None
        return plain, rich or None, "plain"

    if fmt == "html":
        # Rare hand-authored path: the model already produced HTML. Pass it
        # through as the rich part, with the text part every HTML send gets.
        if not want_html:
            return body, None, "html"
        return plain_part(body, content_type="html"), body, "plain"

    # Keep each URL, as the document path does: for a member with HTML off,
    # or a plain-only client, the plain part is the whole message.
    plain = strip_markdown(body, preserve_links=True)
    if not want_html:
        return plain, None, "plain"
    return plain, render_briefing_html(body) or None, "plain"


def _job_mail(
    config: "Config", task: db.Task, message: str, composed: dict | None,
) -> dict | None:
    """The mail a scheduled job's answer goes out as, or None for none
    (ISSUE-1632, ISSUE-1646).

    With none composed the answer itself is the message, unless it is blank or
    the job has already mailed its user from the bot's address. A quiet job's
    composed mail is held to a marker it starts with, since the model may write
    one there; further in, the same word is the mail's own text.
    """
    if composed is not None:
        if not task.heartbeat_silent:
            return composed
        body = str(composed["body"]).lstrip()
        if not body.startswith(("ACTION:", "NO_ACTION:")):
            return composed
        kept = db.scheduled_assistant_body(True, body)
        if kept:
            return {**composed, "body": kept}
        with db.get_db(config.db_path) as conn:
            db.log_task(conn, task.id, "info",
                        "Silent scheduled job: the composed mail says there is "
                        "nothing to send, so it was not sent")
        return None
    if is_blank_result(message):
        logger.info("Task %d has nothing to say; no mail is sent", task.id)
        return None
    own = own_addresses(config, task.user_id)
    with db.get_db(config.db_path) as conn:
        sent_to = conn.execute(
            "SELECT to_addr FROM sent_emails WHERE task_id = ? AND user_id = ?",
            (task.id, task.user_id),
        ).fetchall()
    if any(address.lower() in own for _, address in getaddresses([r[0] for r in sent_to])):
        logger.info("Task %d mailed its user itself; its answer is not mailed again", task.id)
        return None
    return {"subject": None, "body": message, "format": "plain"}


def job_mail_obstacle(config: "Config", task: db.Task) -> str | None:
    """Why a scheduled job's answer cannot be mailed to its user, or None.

    Asked here because the delivery plan keeps an email leg whatever the
    config says, unlike one for a phone.
    """
    if not config.email.enabled:
        return "email is off"
    user = config.users.get(task.user_id)
    if not user or not user.email_addresses:
        return "the user has no address in their profile"
    return None


async def deliver_email_result(
    config: "Config", task: db.Task, message: str, *, subject: str | None = None,
    briefing_document: dict | None = None,
) -> bool:
    """Send task result as email reply, or fresh email for scheduled/briefing jobs.

    ``subject`` is the subject line of a fresh send whose mail names none. A
    command job supplies its name, having no prompt to take one from. The
    briefing path supplies its deterministic title (``scheduler.briefing_title_for_task``) so
    the inbox and the web archive name the same run identically; without one the
    briefing branch derives a subject from the prompt, as it always did.

    Returns True on success, False on failure.
    """
    # Prefer deferred email output file (tool-based, no transcription risk)
    # over inline JSON parsing (legacy, subject to smart-quote corruption).
    # If neither source provides structured output, fall back to legacy briefing
    # path (raw model output stripped of markdown) for briefing tasks, to the
    # answer itself for a scheduled job (`_job_mail`), or skip sending for other
    # tasks (Claude likely sent directly via `email send`).
    #
    # **Peeked, not consumed.** The file is the only copy of the composed body —
    # `task.result` holds the model's prose, not this envelope — so deleting it
    # before the outcome is known turns a transient fault into permanent message
    # loss. It is dropped by `_consume_deferred_email_output` once the message
    # has either gone out or been safely recorded as a draft, and deliberately
    # left on disk when the approval check could not run, which is the one
    # outcome with nothing else to recover from.
    parsed = (
        _load_deferred_email_output(config, task, consume=False)
        or _parse_email_output(message)
    )

    if task.source_type == "scheduled":
        parsed = _job_mail(config, task, message, parsed)
        if parsed is None:
            _consume_deferred_email_output(config, task)
            return True
        obstacle = job_mail_obstacle(config, task)
        if obstacle:
            logger.warning("The answer of task %d is not mailed: %s", task.id, obstacle)
            return False

    if parsed is None and task.source_type == "briefing":
        # Legacy path: model output is Talk-formatted text, send directly
        user_config = config.users.get(task.user_id)
        if not user_config or not user_config.email_addresses:
            logger.warning("No email address for user %s (task %d)", task.user_id, task.id)
            return False
        plain, html_body, content_type = _briefing_email_bodies(
            config, task, message, "plain", briefing_document=briefing_document,
        )
        legacy_subject = subject or (
            briefing_document["title"] if briefing_document is not None
            else _legacy_briefing_subject(task)
        )
        mail = OutboundMail(
            to=(user_config.email_addresses[0],), subject=legacy_subject, body=plain,
            html=content_type == "html", html_body=html_body,
        )
        try:
            result = _send_task_mail(config, task, mail)
        except Exception as e:
            logger.error("Failed to send briefing email (task %s): %s", task.id, e)
            return False
        # Held is not a failure; a refusal is.
        return not isinstance(result, Refused)
    if parsed is None:
        logger.info(
            "No structured email output for task %d; skipping scheduler delivery "
            "(email was likely sent directly during execution)",
            task.id,
        )
        return True

    # Briefing bodies are chat markdown: flatten for the plain part and, when
    # the user's preference allows it, render an HTML alternative alongside.
    # Non-briefing tasks come back untouched (html_body None).
    body_text, html_body, content_type = _briefing_email_bodies(
        config, task, parsed["body"], parsed["format"], briefing_document=briefing_document,
    )

    with db.get_db(config.db_path) as conn:
        processed_email = db.get_email_for_task(conn, task.id)
        thread_room = email_threads.thread_room_for_task(conn, task)
        thread_reply = (
            email_threads.reply_all(
                conn, config, thread_room, task_id=task.id)
            if thread_room else None
        )
        unanswerable = (
            thread_room is not None and thread_reply is None
            and email_threads.only_own_address_to_answer(
                conn, config, thread_room, task_id=task.id)
        )
        if thread_reply is None and processed_email is not None:
            # The user's private email room: a reply to the message, with the
            # user's own address as the only recipient.
            room_token = email_threads.private_room_for_task(conn, task)
            if room_token is not None:
                thread_room = room_token
                thread_reply = email_threads.reply_to_sender(processed_email)
        # The host asked this, in front of everyone on the thread, from a mail
        # that authenticated: that is their consent for the answer to reach
        # those people, so the outbound gate does not hold it (ISSUE-607).
        # A keeper's own words about the mail are the same consent.
        host_asked = thread_reply is not None and (
            email_threads.host_asked(conn, config, thread_room, task, thread_reply)
            or note_answers.releases(conn, config, thread_room, task, thread_reply)
        )
        # Whether somebody let this answer go, which starts the thread's count
        # of answers nobody saw again (`stranger_limits`).
        person_step = host_asked or bool(task.confirmed_at) or conn.execute(
            "SELECT 1 FROM processed_emails WHERE task_id = ? AND released_by IS NOT NULL",
            (task.id,),
        ).fetchone() is not None
        # The answer the scheduler already stored in the room, which the mail
        # is recorded on.
        answer_row = conn.execute(
            "SELECT id FROM messages WHERE room_token = ? AND task_id = ? "
            "AND role = 'assistant'", (thread_room, task.id),
        ).fetchone() if thread_reply is not None else None

    if thread_reply is not None:
        # A reply-all to the people of the mail this task answers, on an email
        # thread room (multiplayer D6), or a reply to the user in their private
        # email room, through the same gate, every recipient checked.
        subject = parsed["subject"] or thread_reply.subject
        return await _send_thread_reply(
            config, task, thread_reply, subject=subject, body=body_text,
            content_type=content_type, html_body=html_body, approved=host_asked,
            # The room, so a held draft is filed where its card is.
            room_token=thread_room,
            message_id=answer_row["id"] if answer_row is not None else None,
            person_step=person_step,
        )

    if unanswerable:
        # The keepers' note says so (`scheduler._thread_reply_outcome`).
        logger.info("Task %d: its mail has nobody to reply to", task.id)
        _consume_deferred_email_output(config, task)
        return True

    if processed_email:
        # Every admitted inbound mail is a turn in a room. One with none was
        # held and never admitted, so there is no one this may be sent to.
        logger.warning(
            "Email task %d has no room to answer in; the reply was not sent", task.id,
        )
        return False

    # No original email — send fresh email to user (e.g., scheduled job)
    user_config = config.users.get(task.user_id)
    if not user_config or not user_config.email_addresses:
        logger.warning("No email address for user %s (task %d)", task.user_id, task.id)
        return False

    if task.source_type == "briefing" and briefing_document is not None:
        subject = subject or briefing_document["title"]
    else:
        subject = parsed["subject"] or subject or f"[{config.bot_name}] {' '.join(task.prompt.split())[:80]}"

    # Addressed to the user's own address, so every policy clears it: checked
    # anyway, because "this branch only ever mails the user" is an invariant
    # of today's callers rather than of this function, and a limited task's
    # mail to the bot's own address is refused here.
    address = user_config.email_addresses[0]
    mail = OutboundMail(
        to=(address,), subject=subject, body=body_text,
        html=content_type == "html", html_body=html_body,
    )
    try:
        result = _send_task_mail(config, task, mail)
    except Exception as e:
        logger.error("Failed to send email (task %s): %s", task.id, e)
        _consume_deferred_email_output(config, task)
        return False
    if isinstance(result, Refused):
        return False
    _consume_deferred_email_output(config, task)
    if isinstance(result, Held):
        return True
    _record_sent_email(
        config, task, result.message_id,
        to_addr=address,
        subject=subject,
        to=[address],
        body=plain_part(body_text, content_type=content_type, html_body=html_body),
        markdown=text_part_is_markdown(body_text, content_type=content_type,
                                       html_body=html_body),
    )
    return True
