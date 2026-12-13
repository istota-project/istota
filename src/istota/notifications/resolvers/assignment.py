"""Assignment notices: what an assignment needs the user to see, in the bell.

Six kinds, one source. Four are **object-backed**: a hand-off waiting on the
user (`handoff`), a pause the host set (`paused`), a proposed completion
(`completion`) and a budget past its warning line (`budget_low`). Each stays
open until its condition clears, which `is_open` decides from the assignment's
rows. Two close on being **seen**: a milestone the wake reported (`report`) and
the assignment's completion (`closed`). Routine wakes post nothing.

**Mixed close in one source.** `auto_resolve_on_seen` is per source, so the
source is fire-and-forget and the four object-backed kinds are exempted from
the seen close and the 14-day alert sweep through `kept_until_dismissed`, the
store's existing per-key exemption. What closes them is the producer side:
`settle` runs the same `is_open` predicate the resolver runs and resolves every
row whose condition cleared, from inside the lifecycle transition that cleared
it. The resolver returning `None` is the backstop.

**Keys** are `<kind>:<assignment id>`, plus `:<ref>` for the two kinds with
one row per object: `handoff:<id>:<action id>` and `report:<id>:<event id>`.
A pause, a proposal or a budget warning that comes back after the user cleared
it reopens its row, and a reopen delivers.

**Dismiss is offered on every kind** (`NotificationView.dismissible`,
ISSUE-1297). The three actions are links, so none of them answers a row, and
an object-backed row would otherwise stay in the bell until its condition
cleared, with nothing there to clear it. Dismissing hides the row and changes
nothing on the assignment.

**What a push may carry** (`.claude/rules/notifications.md`, #638). The title
names the assignment, which the user set. The body may carry a wake's words (a
hand-off step, a report, a summary, the evidence for a completion) flattened
and capped at `MODEL_TEXT_CHARS`, and stays in the bell: every push is cut to
its title and `PUSH_POINTER` with `_common.pushing_only`, because the alert
route can be a room.

**The home room's copy.** A notice that delivers (an insert or a reopen) is
also posted, with its full text (`post_texts`: markdown in the row, what the
surface renders in the send), to the assignment's home room
when `private_replies.own_room_destination` still accepts it: recorded by
`write_notices(config=)` on the producer's transaction, sent by
`deliver_notices` after commit. A post that reached the user on Talk, WhatsApp
or SMS is the push; a web home room's row is its delivery there, so the
pointer push goes room-free; no home room, or a post that reached nobody, is
the pointer push as before. The bell row is always written.

Producers: `wakes.finish_wake` (every kind a wake can cause), the pre-wake
budget pause in `wakes.dispatch_due` and the failed-finish pause. A completion
or abandon by the user (`close --completed`, the last `item confirm`,
`abandon`) writes nothing and closes every open row of the assignment, unread
reports included (`settle(ended_by_user=True)`, ISSUE-1302): the user ended it,
so nothing is left to tell them. A last confirmation made during a wake
completes at the wake's end, later, so that `closed` row is the wake's and is
delivered.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from . import _common, egress_refused

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.notifications.store import RaiseResult
    from istota.rooms.private_replies import PrivateDelivery

logger = logging.getLogger(__name__)

SOURCE = "assignment"
OBJECT_TYPE = "assignment"

OBJECT_BACKED_KINDS = ("handoff", "paused", "completion", "budget_low")
SEEN_KINDS = ("report", "closed")
KINDS = OBJECT_BACKED_KINDS + SEEN_KINDS
#: Kinds keyed per object as well as per assignment.
_REF_KINDS = ("handoff", "report")

_TITLE_CHARS = 80
MODEL_TEXT_CHARS = 500
_SUMMARY_CHARS = 160

PUSH_POINTER = "Details are in your notifications."
#: The last line of a home-room post: how to act on it from there.
POST_ACT_STRONG = "Reply here, or open it under Settings > Assignments."
POST_ACT_WEAK = "By SMS you can pause it. Anything else is done on web, Talk or WhatsApp."

_TITLE_SUFFIX = {
    "handoff": "a step for you",
    "paused": "paused",
    "completion": "says it is done",
    "budget_low": "budget running low",
    "report": "progress report",
    "closed": "completed",
}
_SEVERITY = {
    "handoff": "info",
    "paused": "warning",
    "completion": "info",
    "budget_low": "warning",
    "report": "info",
    "closed": "success",
}
#: Each ends with what Dismiss does, since none of the row's actions closes it.
_STATUS_NOTE = {
    "handoff": (
        "Clears when you report the step done, on its page or in chat. "
        "Dismiss only hides it here: the step stays open on the assignment's page."
    ),
    "paused": (
        "Clears when the assignment is resumed, topped up or abandoned. "
        "Dismiss only hides it here: the assignment stays paused."
    ),
    "completion": (
        "Clears when you confirm the completion or say what is missing, on its page or in chat. "
        "Dismiss only hides it here: the assignment keeps waiting for your answer."
    ),
    "budget_low": (
        "Clears when the budget is topped up or the assignment ends. "
        "Dismiss only hides it here."
    ),
}
_PAUSE_TEXT = {
    "budget": "Its budget is spent, or too little is left for another wake. Top it up on its page or in chat to resume it, or close or abandon it.",
    "stalled": "Its last wakes made no progress that could be measured. Resume it, change the charter, or abandon it.",
    "failures": "Its last wakes failed. Resume it once the cause is fixed, or abandon it.",
    "thrash": "It kept failing on the same step. Resume it with a note on another approach, or abandon it.",
    "deadline": "Its deadline has passed. Set a later deadline and resume it, or abandon it.",
}
_TERMINAL_STATES = ("completed", "abandoned")
_SYSTEM_PAUSE_REASONS = tuple(_PAUSE_TEXT)


def dedup_key(assignment_id: int, kind: str, ref: object = None) -> str:
    if kind not in KINDS:
        raise ValueError(f"not an assignment notice kind: {kind!r}")
    key = _common.object_dedup_key(kind, int(assignment_id))
    if kind in _REF_KINDS:
        key = f"{key}:{int(ref)}"
    return key


def parse_key(key: str) -> tuple[str, int | None]:
    """`(kind, ref)` from a stored key; `ref` is None for the per-assignment kinds."""
    parts = (key or "").split(":")
    kind = parts[0] if parts else ""
    ref = None
    if kind in _REF_KINDS and len(parts) == 3:
        try:
            ref = int(parts[2])
        except ValueError:
            ref = None
    return kind, ref


def _flat(text: object, limit: int = MODEL_TEXT_CHARS) -> str:
    from istota.confirmations import flatten

    return flatten(str(text or ""))[:limit]


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _kept(text: object, limit: int = MODEL_TEXT_CHARS) -> str:
    """Somebody else's words as written, for a room post: line breaks kept
    (blank runs collapsed to one), each line trimmed, cut at a word with `…`."""
    raw = _CONTROL.sub(" ", str(text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", " "))
    lines: list[str] = []
    for line in raw.split("\n"):
        line = line.strip()
        if line or (lines and lines[-1]):
            lines.append(line)
    kept = "\n".join(lines).strip()
    if len(kept) <= limit:
        return kept
    cut = kept[:limit]
    space = max(cut.rfind(" "), cut.rfind("\n"))
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip() + "…"


# Inline markup anywhere, plus `&` (entities), `#`, and `:` so no scheme
# (`https:`, `mailto:`) is left for linkify; a backslash before any ASCII
# punctuation is a CommonMark escape on web (markdown-it) and Talk.
_MD_INLINE = re.compile(r"([\\`*_\[\]<>~|#&:])")
_MD_LINE_START = re.compile(r"^([-+=])|^(\d+)([.)])")


def _md_escape(text: str) -> str:
    """`text` inert as markdown: shown as written, with no link, image, list,
    heading or emphasis of its own. Every `:` and each `//` is escaped, since
    linkify takes a scheme or a protocol-relative `//host` as a link."""
    lines = []
    for line in text.split("\n"):
        line = _MD_INLINE.sub(r"\\\1", line).replace("//", "/\\/")
        line = _MD_LINE_START.sub(lambda m: f"\\{m[1]}" if m[1] else f"{m[2]}\\{m[3]}", line)
        lines.append(line)
    return "\n".join(lines)


def _md_words(text: object, limit: int = MODEL_TEXT_CHARS) -> str:
    return _md_escape(_kept(text, limit))


@dataclass(frozen=True)
class _Style:
    """How a body treats somebody else's words, and its labels."""

    words: Callable[..., str]
    label: Callable[[str], str]
    post: bool


_BELL = _Style(words=_flat, label=str, post=False)
_MARKDOWN = _Style(words=_md_words, label=lambda s: f"**{s}**", post=True)
_PLAIN = _Style(words=_kept, label=str, post=True)


def flat_title(assignment_title: str) -> str:
    """The title as a notice names it: one line, at most 80 characters."""
    return _flat(assignment_title, _TITLE_CHARS)


def kind_label(kind: str) -> str:
    """What a notice of this kind says about its assignment, in a few words."""
    return _TITLE_SUFFIX[kind]


def title_for(assignment_title: str, kind: str) -> str:
    name = flat_title(assignment_title)
    label = f"Assignment '{name}'" if name else "Assignment"
    return f"{label}: {_TITLE_SUFFIX[kind]}"


def posted_notification_id(delivery_reference: object) -> int | None:
    """The notification a home-room post was made for, from its
    `messages.delivery_reference` (`private-assignment:<id>:<episode>`, as
    `_post` writes it), or None for any other row."""
    from istota.rooms.private_replies import ASSIGNMENT_NOTICE_REFERENCE_PREFIX

    if not isinstance(delivery_reference, str):
        return None
    if not delivery_reference.startswith(ASSIGNMENT_NOTICE_REFERENCE_PREFIX):
        return None
    raw, _, _episode = delivery_reference[len(ASSIGNMENT_NOTICE_REFERENCE_PREFIX):].partition(":")
    return int(raw) if raw.isdecimal() else None


# ---------------------------------------------------------------------------
# Bodies, from the assignment's rows
# ---------------------------------------------------------------------------


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _action(conn, assignment, ref):
    from istota.assignments import store

    return store.get_action(conn, assignment.id, int(ref)) if ref is not None else None


def _handoff_body(conn, assignment, ref, style: _Style) -> str:
    action = _action(conn, assignment, ref)
    if action is None:
        return "A step was handed to you."
    if style.post:
        # The due date is in the post's header, and how to act in its last line.
        parts = [style.words(action.text)]
        if action.report_spec:
            parts.append(f"{style.label('Report back:')} {style.words(action.report_spec)}")
        return "\n\n".join(parts)
    lines = [f"Step: {_flat(action.text)}"]
    if action.report_spec:
        lines.append(f"Report back: {_flat(action.report_spec)}")
    if action.due_at:
        lines.append(f"Due: {action.due_at[:10]}")
    lines.append("Say so on its page or in chat when it is done.")
    return "\n".join(lines)


def _last_pause(conn, assignment) -> dict:
    row = conn.execute(
        "SELECT payload FROM assignment_events WHERE assignment_id = ? AND kind = 'paused'"
        " ORDER BY id DESC LIMIT 1",
        (assignment.id,),
    ).fetchone()
    if row is None:
        return {}
    try:
        payload = json.loads(row[0] or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _paused_body(conn, assignment, style: _Style) -> str:
    from istota.assignments import store

    reason = assignment.state_reason or ""
    detail = _last_pause(conn, assignment)
    lines = [_PAUSE_TEXT.get(reason, "It was paused.")]
    if reason == "failures":
        if detail.get("finish_failed"):
            lines.append("One of its wakes could not be finished.")
        elif detail.get("error"):
            lines.append(f"{style.label('Last error:')} {style.words(detail['error'])}")
    elif reason == "thrash" and detail.get("target"):
        lines.append(f"{style.label('Step:')} {style.words(detail['target'], 200)}")
    elif reason == "stalled":
        for wake_id in list(detail.get("wake_ids") or [])[:3]:
            try:
                wake = store.get_wake(conn, int(wake_id))
            except (TypeError, ValueError):
                wake = None
            if wake is not None and wake.summary:
                lines.append(
                    f"{style.label(f'Wake {wake.seq}:')} {style.words(wake.summary, _SUMMARY_CHARS)}"
                )
    return ("\n\n" if style.post else "\n").join(lines)


def _completion_body(conn, assignment, style: _Style) -> str:
    from istota.assignments import store

    evidence = store.latest_complete_request(conn, assignment.id)
    lines = ["It reports that its goal is met."]
    if evidence:
        lines.append(f"{style.label('Evidence:')} {style.words(evidence)}")
    lines.append("Confirm it in chat to close the assignment, or say what is missing.")
    return ("\n\n" if style.post else "\n").join(lines)


def _spend_line(conn, assignment) -> str:
    from istota.assignments import budget

    spent = budget.totals(conn, assignment.id)
    max_cost = float(assignment.budget.get("max_cost_usd") or 0.0)
    max_wakes = int(assignment.budget.get("max_wakes") or 0)
    return (
        f"It has spent {_money(spent.cost_usd)} of {_money(max_cost)} "
        f"and {spent.wakes} of {max_wakes} wakes."
    )


def _payload(raw: object) -> dict:
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _report_payload(conn, assignment, event_id: object) -> dict:
    if event_id is None:
        return {}
    row = conn.execute(
        "SELECT payload FROM assignment_events WHERE id = ? AND assignment_id = ? AND kind = 'report'",
        (int(event_id), assignment.id),
    ).fetchone()
    return _payload(row[0]) if row is not None else {}


def _handoff_payload(conn, assignment, action_id: int) -> dict:
    rows = conn.execute(
        "SELECT payload FROM assignment_events WHERE assignment_id = ? AND kind = 'handoff_created'",
        (assignment.id,),
    ).fetchall()
    for row in rows:
        payload = _payload(row[0])
        if payload.get("action_id") == action_id:
            return payload
    return {}


def _report_body(conn, assignment, ref, style: _Style) -> str:
    return style.words(_report_payload(conn, assignment, ref).get("text") or "") or "A progress report."


def _notice_files(conn, assignment, kind: str, ref: object) -> list[str]:
    """The files a hand-off or report names, as the wake checked them; a
    stored name that is not one is left out rather than linked."""
    from istota.assignments import validators

    if ref is None:
        return []
    if kind == "handoff":
        payload = _handoff_payload(conn, assignment, int(ref))
    elif kind == "report":
        payload = _report_payload(conn, assignment, ref)
    else:
        return []
    names = []
    for name in payload.get("files") or []:
        try:
            validators.file_parts(name)
        except validators.InvalidValidator:
            continue
        names.append(name)
    return names


def body_for(
    conn: "sqlite3.Connection", assignment, kind: str, ref: object = None, style: _Style = _BELL,
) -> str:
    if kind == "handoff":
        return _handoff_body(conn, assignment, ref, style)
    if kind == "paused":
        return _paused_body(conn, assignment, style)
    if kind == "completion":
        return _completion_body(conn, assignment, style)
    if kind == "budget_low":
        return _spend_line(conn, assignment) + " Top it up on its page or in chat if it needs more."
    if kind == "report":
        return _report_body(conn, assignment, ref, style)
    if kind == "closed":
        return "The assignment is complete. " + _spend_line(conn, assignment)
    raise ValueError(f"not an assignment notice kind: {kind!r}")


def _heading(assignment) -> str:
    return f"Assignment {assignment.id} · {assignment.slug}"


#: The row's act line ends with how to answer from the room it is in.
_POST_REPLY = {
    "web": "or reply here",
    "talk": "or reply here",
    "whatsapp": "or reply on WhatsApp",
    "sms": "by SMS you can pause it",
}


def _post_header(conn, assignment, kind: str, ref: object, style: _Style) -> str:
    """One line: the title, the kind, and a hand-off's due date."""
    title = _kept(" ".join(str(assignment.title or "").split()), _TITLE_CHARS) or "Assignment"
    if style is _MARKDOWN:
        title = style.label(_md_escape(title))
    parts = [title, kind_label(kind)]
    if kind == "handoff":
        action = _action(conn, assignment, ref)
        if action is not None and action.due_at:
            from datetime import date

            try:
                due = date.fromisoformat(action.due_at[:10])
                parts.append(f"due {due.day} {due:%b %Y}")
            except ValueError:
                pass
    return " · ".join(parts)


def _md_link(label: str, href: str) -> str:
    return f"[{_md_escape(label)}]({href})"


def _markdown_post(
    conn, config, assignment, kind: str, ref: object, *,
    base: str | None, chat_files: bool, reply: str,
) -> str:
    """The post as markdown. `base` is where the web app's links start (None:
    no links); `chat_files` links each named file itself rather than the folder."""
    from urllib.parse import quote

    if base is None:
        act = POST_ACT_STRONG
    else:
        folder = f"{config.bot_dir_name}/{assignment.dir_relpath}"
        links = []
        for name in _notice_files(conn, assignment, kind, ref):
            if chat_files:
                href = f"{base}/api/chat/files?path={quote(f'{folder}/{name}', safe='/')}"
            else:
                href = f"{base}{folder_href(assignment.id)}"
            links.append(_md_link(name, href))
        links.append(_md_link("Open the assignment", f"{base}{assignment_href(assignment.id)}"))
        act = " · ".join([*links, reply])
    return "\n".join((
        _post_header(conn, assignment, kind, ref, _MARKDOWN),
        "",
        body_for(conn, assignment, kind, ref, _MARKDOWN),
        "",
        act,
    ))


def _plain_post(conn, assignment, kind: str, ref: object, *, url: str | None, weak: bool) -> str:
    """The post for a phone chat, which renders no markdown."""
    if weak:
        act = POST_ACT_WEAK
    elif url:
        act = f"Reply here, or open it: {url}{assignment_href(assignment.id)}"
    else:
        act = POST_ACT_STRONG
    return "\n".join((
        _post_header(conn, assignment, kind, ref, _PLAIN),
        "",
        body_for(conn, assignment, kind, ref, _PLAIN),
        "",
        act,
    ))


def post_texts(
    conn: "sqlite3.Connection", config: "Config", assignment, kind: str, ref: object, surface: str,
) -> tuple[str, str]:
    """`(row, sent)` for the home room's copy of a notice.

    The row is what web shows of the room, so it is markdown with the web
    app's own links, whatever the surface. `sent` is what the surface itself
    carries: the row on web, markdown with absolute links on Talk (none when
    the web UI has no public address), plain text on WhatsApp and SMS. The
    wake's words keep their line breaks and are escaped, never stripped, so
    nothing a wake wrote becomes a labelled link, and on web no link at all;
    Talk still autolinks a bare URL (`.claude/rules/assignments.md`).
    """
    from istota.rooms.surfaces import assurance
    from istota.webui.origin import WEB_UI_BASE_PATH, web_ui_url

    reply = _POST_REPLY.get(surface, _POST_REPLY["web"])
    row = _markdown_post(
        conn, config, assignment, kind, ref, base=WEB_UI_BASE_PATH, chat_files=True, reply=reply,
    )
    if surface == "web":
        return row, row
    url = web_ui_url(config)
    if surface == "talk":
        return row, _markdown_post(
            conn, config, assignment, kind, ref, base=url, chat_files=False, reply=reply,
        )
    return row, _plain_post(conn, assignment, kind, ref, url=url, weak=assurance(surface) == "weak")


# ---------------------------------------------------------------------------
# Producer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoticeSend:
    """One notice as written, for `deliver_notices` after the commit."""

    raised: "RaiseResult | None"
    #: The home room's row, or None when nothing was posted.
    post: "PrivateDelivery | None" = None
    #: What the post's surface carries (`post_texts`' second half).
    text: str = ""


def write(
    conn: "sqlite3.Connection", assignment, kind: str, ref: object = None,
) -> "RaiseResult | None":
    """Write the row for one notice on the caller's connection.

    Returns the push-ready result (title and `PUSH_POINTER` only), for the
    caller to hand to `deliver_pending` after its transaction commits.
    """
    from istota.notifications.store import write_notification

    result = write_notification(
        conn, assignment.user_id,
        **_common.row_kwargs(
            source=SOURCE,
            dedup_key=dedup_key(assignment.id, kind, ref),
            title=title_for(assignment.title, kind),
            body=body_for(conn, assignment, kind, ref),
            severity=_SEVERITY[kind],
            actionable=kind in ("handoff", "completion"),
            object_type=OBJECT_TYPE,
            object_id=str(assignment.id),
            params={"kind": kind, "ref": ref},
        ),
    )
    return _common.pushing_only(result, PUSH_POINTER)


def _post(
    conn: "sqlite3.Connection", config: "Config", assignment, kind: str, ref: object,
    result: "RaiseResult",
) -> NoticeSend:
    """Record the home room's copy of one delivering notice, on the caller's
    transaction. A home room `own_room_destination` refuses now is no home
    room for this notice; the column is the user's to clear."""
    from istota.relay.requests import write_transaction
    from istota.rooms import private_replies

    try:
        dest = private_replies.own_room_destination(conn, assignment.home_room, assignment.user_id)
        if dest is None:
            return NoticeSend(result)
        row, text = post_texts(conn, config, assignment, kind, ref, dest.surface)
        # A savepoint, so a failed post leaves the bell row and the caller's work.
        with write_transaction(conn):
            post = private_replies.deliver_private(
                conn, config, user_id=assignment.user_id, about_token=assignment.home_room,
                kind="assignment", reference=f"{result.notification_id}:{result.episode}",
                body=row,
            )
    except Exception as exc:
        logger.warning("assignment %s: could not post its %s notice to the home room (%s)",
                       assignment.id, kind, type(exc).__name__)
        return NoticeSend(result)
    if post.dest is None:
        return NoticeSend(result)
    return NoticeSend(result, post, text)


def write_notices(
    conn: "sqlite3.Connection", assignment_id: int, notices, *, config: "Config | None" = None,
) -> list[NoticeSend]:
    """Write every `(kind, ref)` in `notices` for one assignment. Never raises.

    With `config`, a notice that delivers (an insert or a reopen, never a
    bump) is also recorded in the assignment's home room, for
    `deliver_notices` to send after the caller commits.
    """
    from istota.assignments import store

    sends: list[NoticeSend] = []
    try:
        assignment = store.get_assignment(conn, assignment_id)
        if assignment is None:
            return sends
        for kind, ref in notices:
            result = write(conn, assignment, kind, ref)
            if config is None or result is None or not result.deliver or not assignment.home_room:
                sends.append(NoticeSend(result))
                continue
            sends.append(_post(conn, config, assignment, kind, ref, result))
    except Exception:
        logger.warning("could not write the notices of assignment %s", assignment_id, exc_info=True)
    return sends


def _deliver_one(config: "Config", send: NoticeSend) -> None:
    from dataclasses import replace

    from istota import db
    from istota.async_runtime import run_coro
    from istota.notifications.store import deliver_pending, mark_delivered
    from istota.rooms import private_replies

    raised = send.raised
    if raised is None or not raised.deliver:
        return
    post = send.post
    if post is None or post.dest is None:
        deliver_pending(config, [raised])
        return
    if not post.dest.pushes:
        # The row in the web room is the delivery there; ntfy and email still
        # get the pointer.
        deliver_pending(config, [replace(raised, room_free=True)])
        return
    try:
        delivered = run_coro(private_replies.send_private(config, post, body=send.text))
    except Exception as exc:
        # `send_private` never raises; the runtime can (a timeout, a call on its own loop).
        logger.warning("assignment notice %s: the %s post could not be sent (%s)",
                       raised.notification_id, post.dest.surface, type(exc).__name__)
        delivered = False
    if delivered:
        # The post is the push.
        with db.get_db(config.db_path) as conn:
            mark_delivered(conn, [raised.notification_id])
        return
    logger.warning("assignment notice %s: the %s post did not reach the user; pushing the pointer",
                   raised.notification_id, post.dest.surface)
    if post.dest.whatsapp or post.dest.sms:
        # A ledger never resends an ambiguous send; a pointer on the same leg
        # would be one under a new key (`.claude/rules/notifications.md`).
        raised = replace(raised, skip_surfaces=(*raised.skip_surfaces, post.dest.surface))
    deliver_pending(config, [raised])


def deliver_notices(config: "Config", sends) -> None:
    """Send what `write_notices` recorded, after the caller's commit. Never raises.

    A post that reached the user on Talk, WhatsApp or SMS replaces the push; a
    web home room's push is room-free; anything else is the pointer push.
    """
    for send in sends or []:
        try:
            _deliver_one(config, send)
        except Exception as exc:
            raised = getattr(send, "raised", None)
            logger.warning("assignment notice %s: delivery failed (%s)",
                           getattr(raised, "notification_id", None), type(exc).__name__)


# ---------------------------------------------------------------------------
# The close predicate, shared by the resolver and `settle`
# ---------------------------------------------------------------------------


def is_open(conn: "sqlite3.Connection", assignment, kind: str, ref: int | None) -> bool:
    """Whether the condition behind a notice still holds.

    A report always holds while the assignment exists: the seen close takes
    it, and a `None` here would close a report nobody has read. `closed`
    holds while the assignment is completed.
    """
    if assignment is None:
        return False
    if kind == "closed":
        # A reopened assignment is no longer completed.
        return assignment.state == "completed"
    if kind in SEEN_KINDS:
        return True
    if assignment.state in _TERMINAL_STATES:
        return False
    if kind == "handoff":
        from istota.assignments import store

        action = store.get_action(conn, assignment.id, ref) if ref is not None else None
        return action is not None and action.status == "open"
    if kind == "paused":
        return assignment.state == "paused" and assignment.state_reason in _SYSTEM_PAUSE_REASONS
    if kind == "completion":
        return assignment.state == "waiting" and "completion" in (assignment.waiting_on or [])
    if kind == "budget_low":
        return bool(assignment.budget_low_sent)
    return False


def settle(conn: "sqlite3.Connection", assignment_id: int, *, ended_by_user: bool = False) -> int:
    """Resolve the open rows of one assignment whose condition cleared: the
    object-backed kinds, and `closed` once a reopen has undone the completion.
    Runs on the caller's connection, inside its transaction, so the close
    lands with the transition. Returns the rows closed. Never raises.

    `ended_by_user` is the user completing or abandoning it themselves: every
    open row of the assignment closes, unread reports included, since nothing
    is left for the bell to tell them (ISSUE-1302). A completion at the end of
    a wake does not pass it, so the last wake's report and `closed` stay.
    """
    from istota.assignments import store
    from istota.notifications.store import resolve_notification

    closed = 0
    try:
        assignment = store.get_assignment(conn, assignment_id)
        if assignment is None:
            return 0
        rows = conn.execute(
            "SELECT dedup_key FROM notifications WHERE user_id = ? AND source = ?"
            " AND object_type = ? AND object_id = ? AND state = 'open'",
            (assignment.user_id, SOURCE, OBJECT_TYPE, str(assignment.id)),
        ).fetchall()
        for row in rows:
            kind, ref = parse_key(row[0])
            if kind not in KINDS:
                continue
            if kind == "report" and not ended_by_user:
                continue
            if ended_by_user or not is_open(conn, assignment, kind, ref):
                closed += resolve_notification(
                    conn, assignment.user_id, SOURCE, row[0], by="system",
                )
        if assignment.state in _TERMINAL_STATES:
            closed += egress_refused.close(
                conn, assignment.user_id, f"assignment:{assignment.id}", by="system",
            )
    except Exception:
        logger.warning("could not settle the notices of assignment %s", assignment_id, exc_info=True)
    return closed


# ---------------------------------------------------------------------------
# Where a notice sends the user (#848)
# ---------------------------------------------------------------------------

#: Where Open in chat goes when no room of the user's can be named.
CHAT_FALLBACK_HREF = "/chat"


def folder_href(assignment_id: int) -> str:
    """The web app's redirect to the assignment's folder in Files.

    A path rather than the Files page's own `?place=&path=` form, which the
    URL allowlist refuses; the server looks the folder up from the id.
    """
    return f"/files/assignments/{int(assignment_id)}"


def assignment_href(assignment_id: int) -> str:
    """The web app's redirect to the assignment's page, since a link cannot hold a query."""
    return f"/settings/assignments/open/{int(assignment_id)}"


def room_href(token: str | None) -> str | None:
    """The web app's redirect into a room, or None for a token the allowlist refuses."""
    from istota.notifications.sources import is_safe_path

    if not token:
        return None
    href = f"/chat/r/{token}"
    return href if is_safe_path(href) else None


def chat_href(conn, assignment) -> str:
    """Open in chat: the home room while the user is a member and can still
    open it (not archived, not hidden), else the user's default web room, else
    the chat page. A phone home room opens its transcript in web, which is
    where the notices are."""
    from istota import db

    token = assignment.home_room
    if token and not (
        db.is_room_member(conn, token, assignment.user_id)
        and db.visible_room(conn, assignment.user_id, token) is not None
    ):
        token = None
    if token is None:
        room = db.default_web_room(conn, assignment.user_id)
        token = room.token if room is not None else None
    return room_href(token) or CHAT_FALLBACK_HREF


def _actions(conn, assignment) -> tuple:
    from istota.notifications.sources import NotificationAction

    return (
        NotificationAction(
            id="open-assignment", label="Open assignment", kind="primary", method="LINK",
            href=assignment_href(assignment.id),
        ),
        NotificationAction(
            id="open-chat", label="Open in chat", kind="default", method="LINK",
            href=chat_href(conn, assignment),
        ),
        # A row shows two actions inline.
        NotificationAction(
            id="open-folder", label="Open folder", kind="default", method="LINK",
            href=folder_href(assignment.id), detail_only=True,
        ),
    )


class AssignmentResolver:
    source = SOURCE
    auto_resolve_on_seen = True
    kept_until_dismissed = tuple(f"{kind}:" for kind in OBJECT_BACKED_KINDS)

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota.assignments import store
        from istota.notifications.sources import NotificationView

        assignment_id = _common.coerce_object_id(row, noun="assignment", logger=logger, positive=True)
        if assignment_id is None:
            return None
        assignment = store.get_assignment(conn, assignment_id, user_id=row.user_id)
        kind, ref = parse_key(row.dedup_key)
        if kind not in KINDS or not is_open(conn, assignment, kind, ref):
            return None
        body = _heading(assignment)
        if row.body:
            body += "\n" + row.body
        return NotificationView(
            title=row.title,
            body=body,
            severity=row.severity,
            actions=_actions(conn, assignment),
            status_note=_STATUS_NOTE.get(kind),
            # Every action is a link, so none of them answers the row (ISSUE-1297).
            dismissible=True,
        )


RESOLVER = AssignmentResolver()
