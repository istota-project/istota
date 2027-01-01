"""Answering a held task, from any surface.

A task parked in ``pending_confirmation`` is a question, and the answer has to
be reachable wherever the user happens to be reading. Three call sites act on
one — the Talk poller's ``handle_confirmation_reply``, the ``!confirm``
command, and the web chat confirm/cancel endpoints — and before ISSUE-241 each
carried its own version of "approve this", which is how the transcript-mirror
restore came to exist in none of them. The verbs live here so the three cannot
drift.

ISSUE-243 moved the last two pieces Talk still kept private in with them: the
word lists a bare "yes" is read against (:func:`parse_answer`) and the
three-path lookup that decides *which* question it answers (:func:`resolve`).
Web had neither, so "yes" typed there started a task whose prompt was the word
"yes" — and, via ``_chat_create_web_task``'s room-scoped cancel, discarded the
very question it was meant to approve. The acks came with them
(:func:`apply_answer`, :func:`ambiguity_listing`): Talk used to say nothing at
all on a plain approve, and one prompt read on two surfaces should not have two
answers.

Nothing in here decides *whether* to ask. That is the gate in
``transport/email/inbound.py``, and it stays there.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from . import db

logger = logging.getLogger("istota.confirmations")

# How much of a task's own prompt may appear in a listing. A gated email's
# prompt is attacker-supplied text wrapped in the untrusted-input guard, so it
# is the *last* resort for describing one — `describe` reaches for the
# bot-composed confirmation prompt and the `processed_emails` metadata first.
_PREVIEW_CHARS = 60

# The `execution_trace` entry a parked attempt ends on: the question it asked.
GATE_TRACE_TYPE = "gate"

# What a gate entry says to anyone but the task's owner, and what it stores when
# the question was asked in private.
PRIVATE_GATE_TEXT = "Approval asked for in private."
#: What a location share's entry says in place of its preview.
LOCATION_GATE_TEXT = "Location sharing awaiting private approval."
#: What the entry of a question about a web address says. The entry outlives the task, and
#: the address must not (`outbound.holds`).
OUTBOUND_GATE_TEXT = "A web address waited for approval."

# How a question closed, on its gate entry and on the wire. Only the first two
# are somebody's decision. ``superseded`` is a newer message in the room;
# ``closed`` is never stored, only read off a cancelled task that says no more.
OUTCOMES = ("approved", "declined", "expired", "superseded", "closed")

# A declared action's cap, the `sensitive_actions ask` verb's own. The reader
# applies it again because a model can write the marker file directly.
ACTION_CHARS = 500
# What a phone prompt keeps of it, so the line cannot crowd out the question.
PHONE_ACTION_CHARS = 200


def _trace_entries(raw: str | None) -> list | None:
    if not raw:
        return []
    try:
        entries = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return entries if isinstance(entries, list) else None


def _without_text(entries: list) -> list:
    """``entries`` less what the model wrote. Before a private question that can
    be the question itself: an answer composed from the last text, or a hold's
    preview, does not repeat it, so the two cannot be told apart by comparing."""
    return [e for e in entries if not (isinstance(e, dict) and e.get("type") == "text")]


def trace_for_others(raw: str | None) -> str | None:
    """A stored trace as anyone but the task's owner may read it.

    A gate entry keeps its place and outcome and loses the question and the
    declared action; the text before it goes, and so do a `!steer` note and the
    label of a private step. The park stores a privately asked question
    this way already (``trace_with_gate``), so this is for the traces stored
    whole: from before that, or in a room only the owner read then. None for a
    trace that cannot be read.
    """
    from .agent.events import PRIVATE_RELAY_TOOL_DESCRIPTION, is_private_command
    from .brain._steering import STEER_TRACE_TYPE

    entries = _trace_entries(raw)
    if entries is None:
        return None
    out: list = []
    run: list = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == GATE_TRACE_TYPE:
            out += _without_text(run)
            run = []
            gate = {"type": GATE_TRACE_TYPE, "text": PRIVATE_GATE_TEXT}
            if "outcome" in entry:
                gate["outcome"] = entry["outcome"]
            out.append(gate)
        elif entry.get("type") == STEER_TRACE_TYPE:
            continue
        elif entry.get("type") == "tool" and is_private_command(str(entry.get("raw") or "")):
            run.append({"type": "tool", "text": PRIVATE_RELAY_TOOL_DESCRIPTION})
        else:
            run.append(entry)
    return json.dumps(out + run)


def trace_with_gate(
    prior_trace: str | None, trace: str | None, *, prompt: str | None = None,
    action: str | None = None, private: bool = False, asked: str | None = None,
    preview: bool = False, keep_answer: bool = False,
) -> str | None:
    """An attempt's trace with the work of the parks before it kept in front.

    ``prior_trace`` is the task row's stored trace. Everything up to and
    including its last gate entry is earlier attempts' work that the user saw
    and answered, so it leads; anything after that gate belongs to an earlier
    attempt of this same run, which ``trace`` supersedes. Cutting at the last
    gate rather than keeping the whole stored trace is what stops a retried or
    re-confirmed run from repeating it.

    With ``prompt`` the attempt parked. Its trailing text entry is the question
    as streamed, so it becomes the gate entry: the rule the live `confirmation`
    event and `_trace_segments`' answer overwrite both follow. Never raises; an
    unreadable ``trace`` is returned as it came (ISSUE-592).

    ``action`` is the one a declared ask named (#1345), kept on the gate entry
    for :func:`declared_action`. The tasks row is its only home: it is model
    content, so it never goes to `task_logs`.

    ``private`` is a question asked away from the room the turn is in
    (`private_replies.park_about`). The room reads this trace, so the entry
    holds :data:`PRIVATE_GATE_TEXT` instead and the attempt keeps its steps
    without the text between them; the question stays in
    ``tasks.confirmation_prompt`` and wherever it was asked. ``asked`` is the
    key of that row (`private_replies.question_key`), which pairs the two.

    ``preview`` marks a prompt that is a hold's preview and not the model's
    answer, for :func:`card_parts`. ``keep_answer`` is for one that asks beside the
    answer, whose text then stays in front of the entry.
    """
    prior = _trace_entries(prior_trace) or []
    cut = 0
    for i, entry in enumerate(prior):
        if isinstance(entry, dict) and entry.get("type") == GATE_TRACE_TYPE:
            cut = i + 1
    prefix = prior[:cut]
    if not prefix and prompt is None:
        return trace
    if prefix:
        # Only an approval re-runs a parked task, so this run is the answer to
        # the last question; say so on the entry rather than leave a reader to
        # infer it from what follows, which a run stopped early never records.
        # It keeps the time `stamp_outcome` wrote.
        prefix[-1] = {**prefix[-1], "outcome": "approved"}
    body = _trace_entries(trace)
    if body is None:
        return trace
    body = list(body)
    if prompt is not None:
        if (not keep_answer and body and isinstance(body[-1], dict)
                and body[-1].get("type") == "text"):
            body.pop()
        if private:
            body = _without_text(body)
        gate = {"type": GATE_TRACE_TYPE, "text": PRIVATE_GATE_TEXT if private else prompt}
        if action:
            gate["action"] = action
        if asked:
            gate["asked"] = asked
        if preview:
            gate["preview"] = True
        body.append(gate)
    return json.dumps(prefix + body)


def normalize_action(action: object) -> str | None:
    """A declared action as every surface shows it: one line, capped, or None.

    Applied at the park as well as on read, because a model can write the
    marker file directly, past the verb's own rules, and a blank line in it
    would end a Talk code span early.
    """
    if not isinstance(action, str):
        return None
    return " ".join(action.split())[:ACTION_CHARS] or None


def declared_action(task: db.Task) -> str | None:
    """The action ``task``'s last park declared with `sensitive_actions ask`,
    or None.

    Read off the last gate entry, so a later park that asked in prose names
    nothing rather than the earlier action, and a confirmed re-run still reads
    the action it was approved for. None for a relay or authorization hold,
    which binds its approval to a preview digest instead. One line, capped.
    """
    if task.whatsapp_confirmation_request_id:
        return None
    gate = None
    for entry in _trace_entries(task.execution_trace) or []:
        if isinstance(entry, dict) and entry.get("type") == GATE_TRACE_TYPE:
            gate = entry
    return normalize_action(gate.get("action") if gate is not None else None)


def gates_of(execution_trace: str | None) -> list[dict]:
    """The questions a stored trace holds, oldest first."""
    return [e for e in _trace_entries(execution_trace) or []
            if isinstance(e, dict) and e.get("type") == GATE_TRACE_TYPE]


def approved_action(task: db.Task) -> str | None:
    """The action a person said yes to in this task, as far as they can have read it, or
    None.

    The daemon keeps it on the task's last gate entry, where the sandbox cannot write it.
    It is what a phone prompt shows, without the word that the cut went through: a name
    past the cut, or the first half of one, is not what that person agreed to.
    """
    if not task.confirmed_at:
        return None
    # An earlier question's yes leaves `confirmed_at` set while a later one is open.
    asked = gates_of(task.execution_trace)
    if not asked or asked[-1].get("outcome") != "approved":
        return None
    action = declared_action(task)
    if action is None:
        return None
    shown = phone_action(action)
    return shown if shown == action else shown.rpartition(" ")[0] or None


def card_parts(text: str, *, action: str | None, preview: bool) -> dict[str, str]:
    """What of ``text`` belongs in the approval card, or ``{}`` for all of it.
    A park stores the whole answer, and only its request is a question.

    ``question`` is the request, ``""`` where the answer asks nothing in words
    and ``action`` says what was asked for. ``sources`` is the source list
    under it, where there is one: ``text`` ends in the two of them, and the
    list is drawn with the answer above the card. A ``preview`` is never cut:
    it holds a message somebody wrote, whose own words must not decide what the
    card shows of it.
    """
    from istota.lib.approval_question import asking_span

    if preview or text == PRIVATE_GATE_TEXT:
        return {}
    span = asking_span(text, action)
    if span is None:
        return {"question": ""} if action else {}
    start, end = span
    question = text[start:end]
    if question.strip() == text.strip():
        return {}
    parts = {"question": question}
    if end < len(text):
        parts["sources"] = text[end:]
    return parts


def gate_record(gate: dict) -> dict:
    """What a gate entry says beside its question, as the web card reads it:
    ``action``, ``outcome`` and ``answered_at``, each only where it is known.
    An entry from before the time was kept, or still open, has less."""
    out: dict = {}
    action = normalize_action(gate.get("action"))
    if action is not None:
        out["action"] = action
    if gate.get("outcome") in OUTCOMES:
        out["outcome"] = gate["outcome"]
        if isinstance(gate.get("answered_at"), str):
            out["answered_at"] = gate["answered_at"]
    return out


def stamp_outcome(conn, task_id: int, outcome: str) -> None:
    """Record how ``task_id``'s open question closed, on its gate entry.

    Written when it closes: afterwards a refusal, an expiry and a question the
    user moved past are all a cancelled task, and the transcript must not say
    that somebody refused what nobody answered. Nothing to do for a park with
    no trace (a mail held at the door), or one already stamped.
    """
    row = conn.execute("SELECT execution_trace FROM tasks WHERE id = ?", (task_id,)).fetchone()
    entries = _trace_entries(row[0] if row else None) or []
    gate = next((e for e in reversed(entries)
                 if isinstance(e, dict) and e.get("type") == GATE_TRACE_TYPE), None)
    if gate is None or "outcome" in gate:
        return
    gate["outcome"] = outcome
    gate["answered_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("UPDATE tasks SET execution_trace = ? WHERE id = ?",
                 (json.dumps(entries), task_id))


def unstamped_outcome(status: str | None) -> str | None:
    """The outcome of a last question whose entry carries none, from the task's
    status: None while it waits. ``closed`` claims only that it was not
    approved, since a cancelled task does not say who cancelled it."""
    if status == "pending_confirmation":
        return None
    return "closed" if status == "cancelled" else "approved"


def settled_gates(execution_trace: str | None, status: str | None) -> list[dict]:
    """The gate entries of a finished task's trace, each with an outcome: its
    own, or for an entry from before they were stored the one its place says.
    Only an approval runs on, so a gate with work after it was approved."""
    out: list[dict] = []
    worked = False
    for entry in reversed(_trace_entries(execution_trace) or []):
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == GATE_TRACE_TYPE:
            outcome = entry.get("outcome")
            if outcome not in OUTCOMES:
                outcome = "approved" if worked else unstamped_outcome(status)
            out.append({**entry, "outcome": outcome})
        worked = worked or entry.get("type") != "cm_boundary"
    return out[::-1]


_CLOSINGS = {
    "approved": "asked for approval; approved by the user",
    "declined": "asked for approval; not approved, the user declined",
    "expired": "asked for approval; not approved, nobody answered in time",
    "superseded": "asked for approval; not approved, the user moved on without answering",
    "waiting": "asked for approval; not approved, still waiting for the user's answer",
}


def closing_note(answer: db.ParkedAnswer, *, last: bool, result: str | None) -> str:
    """How ``answer``'s question closed, for a model or a reader of an export.

    ``last`` and ``result`` are the turn's: with no result after its last
    question, an approved run ended before it answered.
    """
    note = _CLOSINGS.get(answer.outcome, "asked for approval; not approved")
    if answer.outcome == "approved" and last and result is None:
        note += ", but the run after that did not finish"
    return note


def closed_answers(turn: db.ConversationMessage) -> list[tuple[str, str]]:
    """``(text, closing note)`` for each answer of ``turn`` that asked."""
    last = len(turn.parked) - 1
    return [(answer.text, closing_note(answer, last=i == last, result=turn.result))
            for i, answer in enumerate(turn.parked)]


def quoted_answer(parked: Sequence[db.ParkedAnswer], result: str | None, limit: int) -> str:
    """Everything one turn answered, in about ``limit`` characters.

    The result is what the turn came to, so it is cut last, and a note never.
    """
    result = (result or "")[:limit]
    parts: list[str] = []
    room = max(limit - len(result), 0) // max(len(parked), 1)
    for i, answer in enumerate(parked):
        note = closing_note(answer, last=i == len(parked) - 1, result=result or None)
        text = answer.text if len(answer.text) <= room else answer.text[:room] + "...[truncated]"
        parts += [text, f"[{note}]"]
    if result:
        parts.append(result)
    return "\n\n".join(parts)


# Well under the size of an index chunk, so that every chunk holds a note.
_NOTE_EVERY_WORDS = 150


def indexed_answer(parked: Sequence[db.ParkedAnswer], result: str | None) -> str:
    """Everything one turn answered, for the memory index.

    A search returns one chunk of it, so the note is repeated through a long
    answer: a piece without one would read as something the bot did.
    """
    parts: list[str] = []
    for i, answer in enumerate(parked):
        note = f"[{closing_note(answer, last=i == len(parked) - 1, result=result)}]"
        words = [match.group() for match in re.finditer(r"\S+\s*", answer.text)]
        for start in range(0, len(words), _NOTE_EVERY_WORDS):
            parts += ["".join(words[start:start + _NOTE_EVERY_WORDS]).rstrip(), note]
    if result:
        parts.append(result)
    return "\n\n".join(parts)


def settled_record(
    task: db.Task, *, back: int = 0, asked: str | None = None,
) -> dict | None:
    """:func:`gate_record` of one of ``task``'s questions, with an outcome, or
    None while that question waits. Only the last one can.

    ``asked`` names the question by its key, the latest where it was put more
    than once; ``back`` counts from the last, for an entry stored with no key.
    """
    gates = gates_of(task.execution_trace)
    if asked:
        back = next((i for i, gate in enumerate(reversed(gates))
                     if gate.get("asked") == asked), back)
    if back == 0 and task.status == "pending_confirmation":
        return None
    record = gate_record(gates[-1 - back]) if back < len(gates) else {}
    if "outcome" not in record:
        record["outcome"] = "approved" if back else unstamped_outcome(task.status)
    return record


def approval_line(action: str, *, markdown: bool = False) -> str:
    """The line a text surface carries under a question with a declared action.

    It says what the bot asked for, not what a yes guarantees: the action is
    model-written, no more trustworthy than the answer it came with. For a
    surface that renders markdown the action is a code span, which nothing
    inside it can turn into a link or formatting.
    """
    if markdown:
        longest = max((len(run) for run in re.findall(r"`+", action)), default=0)
        fence = "`" * (longest + 1)
        pad = " " if action.startswith("`") or action.endswith("`") else ""
        action = f"{fence}{pad}{action}{pad}{fence}"
    return f"Approval asked for: {action}"


def phone_action(action: str) -> str:
    """``action`` cut to what a phone prompt keeps of it."""
    if len(action) <= PHONE_ACTION_CHARS:
        return action
    return action[:PHONE_ACTION_CHARS - 1].rstrip() + "…"


def pending_for_user(conn, user_id: str) -> list[db.Task]:
    """Every task this user has been asked about, oldest first.

    Oldest first because that is the order the questions arrived in, and a
    listing the user reads top-down should match it. Every caller reads across
    rooms, so an incognito room's question is left out: it is answered in that
    room or from the bell.
    """
    return [t for t in db.list_pending_confirmations_for_user(conn, user_id) if not t.incognito]


# Characters that turn a label into markup once a surface renders it. Talk
# renders markdown, so a subject reading `[click me](http://evil)` would become
# a live link in the user's room — attacker-authored, in a message the bot
# appears to have written. The web client puts the same string in a text node
# and needs no help, but the label has one definition and the stricter consumer
# decides it.
_MARKUP_CHARS = str.maketrans({c: " " for c in "[]()`*_~<>|\r\n"})


def _flatten(text: str) -> str:
    """Strip the markup characters out of a label and collapse the whitespace."""
    return " ".join(text.translate(_MARKUP_CHARS).split())


def flatten(text: str) -> str:
    """Public name for :func:`_flatten`.

    Exported because the notification inbox stores a label that is *delivered*
    into Talk and rendered in the web panel, and it has to flatten the same
    characters this module already decided on. A second definition elsewhere
    would be a second answer to "what is safe to put in a label".
    """
    return _flatten(text)


def describe_email(sender: str | None, subject: str | None) -> str:
    """The label for a gated email, from its sender and subject alone.

    Split out so a producer that has the envelope in hand — the inbound gate
    writes its notification row *before* ``mark_email_processed``, so
    :func:`describe` would have no ``processed_emails`` row to read yet — builds
    the identical string. The stored title and the resolver's title have to
    agree; two spellings of the same label is how one of them goes stale.
    """
    # Both halves are truncated. The subject always was; the sender is newly
    # load-bearing because this string is now stored as `notifications.title`
    # and handed to `send_notification(title=…)`, which reaches ntfy as an HTTP
    # header — an oversized one is refused by the server, and the push is then
    # lost with `last_delivered_at` correctly left null and nothing saying why.
    flat_subject = _flatten(subject or "") or "(no subject)"
    flat_sender = _flatten(sender or "") or "unknown sender"
    return (
        f"email from {flat_sender[:_PREVIEW_CHARS]} — "
        f"{flat_subject[:_PREVIEW_CHARS]}"
    )


def describe_prompt(prompt: str | None) -> str:
    """The label for a non-email held task: the first line of its own question."""
    text = (prompt or "").strip()
    first_line = _flatten(text.splitlines()[0]) if text else ""
    return first_line[:_PREVIEW_CHARS] or "(no description)"


def describe(conn, task: db.Task) -> str:
    """A one-line label for a held task, safe to show before it is approved.

    For an email gate this is the sender and subject off ``processed_emails``,
    never the body: the whole point of the gate is that the body has not been
    approved yet. Both are still attacker-supplied, so the label is truncated
    and flattened — see :data:`_MARKUP_CHARS`.

    An email task with no ``processed_emails`` row gets a fixed label rather
    than falling back to its prompt. That fallback would print the withheld
    body, which is the one thing this function exists not to do; today the first
    line happens to be the bot's own ``<email_metadata>`` wrapper, but that is
    prompt-assembly detail and not something to rest the invariant on.
    """
    if task.whatsapp_confirmation_request_id:
        row = held_request(conn, task)
        if row is not None and row["kind"] == "recovery_fill":
            return "a recovery code awaiting approval"
        if row is not None and row["kind"] == "location_share":
            return "location sharing awaiting approval"
        if row is not None and row["kind"] == "assignment_activation":
            return "an assignment awaiting approval"
        if row is not None and row["kind"] == "purchase":
            return "a purchase awaiting approval"
        if row is not None and row["kind"] == "outbound_url":
            return "a web address awaiting approval"
        if row is not None and row["kind"] == "room_post":
            return "a room post awaiting approval"
        return "a private relay question"
    if task.source_type == "email":
        record = db.get_email_for_task(conn, task.id)
        if record is None:
            return "an inbound email"
        return describe_email(record.sender_email, record.subject)
    return describe_prompt(task.confirmation_prompt)


def held_request(conn, task: db.Task):
    """The relay-hold request row ``task`` is parked on, or None."""
    if not task.whatsapp_confirmation_request_id:
        return None
    return conn.execute(
        "SELECT kind, destination FROM whatsapp_skill_requests WHERE id=?",
        (task.whatsapp_confirmation_request_id,),
    ).fetchone()


def held_destination(row) -> dict:
    """A request row's frozen destination, or ``{}`` when it cannot be read."""
    try:
        value = json.loads(row["destination"] or "{}") if row is not None else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def asked_on_surface(conn, task: db.Task, surface: str) -> bool:
    """Whether ``task`` is a question asked in the user's own private room on
    phone surface ``surface``: its source type is ``surface`` and its
    conversation is that room (`routing.is_private_phone_room`).

    The set `!confirm` lists and counts on a weak surface. Relay-held parks
    are in it, so a legacy one can still be declined there.
    """
    from .transport.routing import is_private_phone_room

    if task.source_type != surface or not task.conversation_token:
        return False
    # A task from before the room was minted carries the hash token, which the
    # room keeps as an alias.
    token = db._canonical_room_token(conn, task.conversation_token, cross_surface=False)
    return is_private_phone_room(conn, surface, task.user_id, token)


def weak_surface_may_approve(conn, task: db.Task, surface: str) -> bool:
    """Whether an answer on weak surface ``surface`` may approve ``task``.

    Only the surface's own model-asked question: `asked_on_surface`, and not
    relay-held (`whatsapp_confirmation_request_id` is None), which excludes
    every authorization kind, relay question and room post.
    """
    if task.whatsapp_confirmation_request_id:
        return False
    return asked_on_surface(conn, task, surface)


def answered_by_text(conn, task: db.Task) -> str | None:
    """The surface whose text answers ``task``'s question, or None when the
    bell and the web may answer it.

    ``"whatsapp"`` for a park in the user's private WhatsApp chat.
    ``"sms"`` for a park in the private SMS chat that SMS may approve
    (`weak_surface_may_approve`). None for everything else: a relay-held or
    authorization park in the SMS chat, which SMS may not approve, and every
    park in the private email room, whose surface is strong and whose
    emailed answer may be refused by the mail path's DMARC verdict.

    Not `routing.phone_transcript_surface`, which asks whether the room is a
    read-only transcript on the web; the two differ for those two cases.
    """
    from .rooms.surfaces import is_weak_surface
    from .transport.routing import phone_transcript_surface

    if not task.conversation_token:
        return None
    surface = phone_transcript_surface(conn, task.conversation_token)
    if surface is None or surface == "email":
        return None
    if is_weak_surface(surface) and not weak_surface_may_approve(conn, task, surface):
        return None
    return surface


def preview_confirm_digest(conn, task: db.Task) -> str | None:
    """The digest an approval of ``task`` carries when no private room shows its
    preview (#633): a relay hold with a preview to show and no
    `private_replies.preview_rooms`. The bell and the chat card both post it to
    `/chat/tasks/{id}/confirm/{digest}`, which refuses it once the preview has
    changed. None for every other task, which the plain route answers.
    """
    from .relay.requests import text_hash
    from .rooms.private_replies import preview_rooms

    if not task.whatsapp_confirmation_request_id:
        return None
    preview = task.confirmation_prompt or ""
    if not preview.strip():
        return None
    if preview_rooms(conn, task):
        return None
    return text_hash(preview)


def question_digest(task: db.Task) -> str:
    """Which of ``task``'s questions is parked now. Several people may answer for
    one account (`notifications.keepers`), and after the first yes the re-run can
    ask again, so an Approve drawn for the earlier question names it by this.
    ``confirmed_at`` tells apart two questions in the same words.
    """
    from .relay.requests import text_hash

    return text_hash(f"{task.confirmed_at or ''}\n{task.confirmation_prompt or ''}")


def describe_title(conn, task: db.Task) -> str:
    """The bell title for a held task, by what it is waiting to send.

    Sentence case, and only for the authenticated web view: the destination's
    label is a room name somebody chose, so the stored title a push carries
    stays the producer's fixed text. A task that is not relay-held gets
    :func:`describe`.
    """
    row = held_request(conn, task)
    if row is None:
        return describe(conn, task)
    if row["kind"] == "recovery_fill":
        from istota.notifications.resolvers.confirmation import RECOVERY_FILL_TITLE
        return RECOVERY_FILL_TITLE
    if row["kind"] == "location_share":
        from istota.notifications.resolvers.confirmation import LOCATION_SHARE_TITLE
        return LOCATION_SHARE_TITLE
    if row["kind"] == "assignment_activation":
        from istota.notifications.resolvers.confirmation import ASSIGNMENT_ACTIVATION_TITLE
        return ASSIGNMENT_ACTIVATION_TITLE
    if row["kind"] == "purchase":
        from istota.notifications.resolvers.confirmation import PURCHASE_TITLE
        return PURCHASE_TITLE
    if row["kind"] == "outbound_url":
        from istota.notifications.resolvers.confirmation import OUTBOUND_URL_TITLE
        return OUTBOUND_URL_TITLE
    if row["kind"] != "room_post":
        return "Relay question waiting for approval"
    destination = held_destination(row)
    label = _flatten(str(destination.get("label") or ""))[:_PREVIEW_CHARS] or "a room"
    # An email destination has no producer since room posts stopped sending
    # mail; a request held across that upgrade can still carry one.
    if destination.get("email_ref"):
        return f"Reply waiting for approval: {label}"
    return f"Post waiting for approval: {label}"


def format_listing(conn, tasks: list[db.Task]) -> str:
    """The "which one?" reply — one addressable line per held task."""
    lines = [f"- `#{t.id}` {describe(conn, t)}" for t in tasks]
    return "\n".join(lines)


def ambiguity_listing(conn, tasks) -> str:
    """The whole "several are open — say which" reply, not just its lines.

    One string rather than three copies of the same sentence: the Talk poller,
    the web composer and ``!confirm`` all reach this state, and a listing that
    names a different command on one surface than another is worse than none.
    """
    tasks = list(tasks)
    return (
        f"{len(tasks)} things are waiting for your confirmation — say which:\n"
        f"{format_listing(conn, tasks)}\n\n"
        "Answer with `!confirm <task-id>` or `!confirm <task-id> no`."
    )


def _close_notification(conn, task: db.Task, by: str) -> None:
    """Close the inbox row for a held task, on the caller's own connection.

    Here rather than at the five call sites for the same reason every other verb
    in this module is: a close that lives on the surfaces would exist on some of
    them. The store never raises, so this needs no guard of its own, and the
    resolver is the backstop if it ever misses — the panel then flips the row to
    `stale` on the next read rather than showing an answered question.
    """
    from istota.notifications.resolvers import confirmation as confirmation_source

    confirmation_source.resolve_for_task(conn, task.user_id, task.id, by=by)


def cancel_for_conversation(
    conn, conversation_token: str, user_id: str, *, by: str = "system",
    cancelled_ids: list[int] | None = None, source_types: tuple[str, ...] | None = None,
) -> int:
    """Discard this room's held questions because the user moved on.
    ``cancelled_ids`` receives the tasks, for a caller that has them on screen.
    ``source_types`` narrows it to the questions of tasks from those sources.

    The fifth close path, and the one that is easiest to miss: a new message in
    a room cancels the questions already open there, and it does so with a bare
    UPDATE rather than through :func:`decline`. Left alone, those rows stayed
    open — and unlike an ordinary miss they were not merely slow to clear. The
    resolver backstop runs inside ``list_open``, i.e. only on a panel *open*,
    while the bell polls ``counts``, which is plain SQL; a user who never opened
    the panel would have carried the count for those rows indefinitely.

    The ids are read before the cancel, on the caller's own connection, because
    ``db.cancel_pending_confirmations`` reports a count rather than the rows it
    touched. Both callers hold a write transaction — the Talk poller wraps its
    whole batch in one — so opening a connection here would deadlock against it.
    """
    from istota.notifications.resolvers import confirmation as confirmation_source

    held = db.held_confirmation_ids(
        conn, conversation_token, user_id, source_types=source_types)
    cancelled = db.cancel_pending_confirmations(
        conn, conversation_token, user_id, source_types=source_types)
    for task_id in held:
        stamp_outcome(conn, task_id, "superseded")
        confirmation_source.resolve_for_task(conn, user_id, task_id, by=by)
    if cancelled_ids is not None:
        cancelled_ids += held
    return cancelled


def supersede_earlier_questions(conn, task: db.Task) -> list[int]:
    """Close the questions earlier turns of ``task``'s chat still have open,
    for a turn about to ask its own in that chat (ISSUE-1633). Returns them.

    Queued turns run while a question is open, so without this one chat could
    hold several, and a bare YES would have more than one to land on. Only the
    chat's own turns, on both sides: a scheduled job or a mail that asks in the
    room was not part of the conversation, and is neither closed nor closes.
    Call it on the park's transaction, before the task itself is parked.
    """
    from istota.rooms.surfaces import room_turn_source_types

    turns = room_turn_source_types()
    if not task.conversation_token or task.source_type not in turns:
        return []
    closed: list[int] = []
    cancel_for_conversation(
        conn, task.conversation_token, task.user_id, by="system",
        cancelled_ids=closed, source_types=turns,
    )
    return closed


#: The answer to a yes or no that was sent before the question it reached.
EARLY_ANSWER_REPLY = (
    "You sent this before my latest question reached you, so nothing was approved or "
    "declined. Read the question and answer it again."
)


#: The answer to a yes or no that quotes a question other than the open one.
OTHER_QUESTION_REPLY = (
    "You replied to a different question, so nothing was approved or declined. My latest "
    "question here is still open. Answer that one."
)


def _stored_instant(value: str | None) -> datetime | None:
    """A stored UTC time as an instant, or None for one that does not parse."""
    try:
        at = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def stored_before(earlier: str | None, later: str | None) -> bool:
    """Whether one stored UTC time is before another. The tables spell them
    two ways, so they do not compare as text. False when either is unknown."""
    first, second = _stored_instant(earlier), _stored_instant(later)
    return first is not None and second is not None and first < second


def answered_before_asked(sent_at: datetime | None, asked_at: str | None) -> bool:
    """Whether an answer was sent before the question it would settle was shown.

    ``asked_at`` is a stored UTC time. Both are compared to the second, the
    finest a phone reports, and the same second counts as after. False when
    either is unknown.
    """
    asked = _stored_instant(asked_at)
    if sent_at is None or asked is None:
        return False
    return int(sent_at.timestamp()) < int(asked.timestamp())


#: The ack for an approval `approve` settled as cancelled because the held
#: mail's room was switched off while it waited (ISSUE-650).
SWITCHED_OFF_ACK = "The room was switched off while this waited, so nothing was run."
CANCELLED_APPROVAL_ACK = "The approval is no longer available. Nothing was authorized."


class RoomSwitchedOff(Exception):
    """`approve` cancelled the task: its held mail's room was switched off.

    Raised after the cancel is written on the caller's connection, so a caller
    that catches it and commits keeps the cancel; one that does not rolls it
    back and the task stays held, which admits nobody either way.
    """


#: What a weak surface is told when it may not approve a question (#1127).
WEAK_APPROVAL_REFUSAL = (
    "This needs approval on the web, in Talk or in WhatsApp. It's in your notifications."
)


class WeakSurfaceRefused(Exception):
    """`approve` refused an answer from a weak surface (#1127).

    Raised before any state changes, when ``by`` is a weak surface and the
    task is not that surface's own model-asked question
    (`weak_surface_may_approve`), or when it asks to trust a sender. The task
    stays parked for a strong surface to answer.
    """


def approve(
    conn, task: db.Task, *, trust_sender: bool = False, config=None,
    by: str = "system", preview_digest: str | None = None,
) -> bool:
    """Release a held task for execution.

    Also undoes the transcript-mirror suppression the gate applied. The gate
    sets ``IncomingMessage.suppress_transcript_mirror`` so an unapproved
    message is not published into a room the user is reading — the mirror
    commits in the task's own transaction, and ``db.cancel_task`` on a decline
    touches only ``tasks``, so mirroring first would leave attacker text there
    permanently. Nothing ever undid it on the *approval* side, so an approved
    email left the room showing the bot's answer with no question above it (the
    ISSUE-136 defect, re-reached through the gate).

    ``trust_sender`` additionally writes the sending address into the runtime
    trusted list, which is what the "yes trust" shortcut means. Only meaningful
    for an email task with a recorded sender; the **return value** says whether
    it actually happened, so a caller does not report having trusted somebody it
    could not name.

    ``config`` is optional and used only to attribute the restored row: it
    supplies the task user's own email addresses, which is what separates "the
    user mailed themselves" from "a stranger wrote in". Pass it whenever one is
    in scope — the DB-only fallback cannot see addresses configured in TOML
    alone, and would label such a self-mail as an external speaker.

    ``by`` names the surface the answer came from, and is recorded on the closed
    notification row. It defaults to ``"system"`` rather than to any one surface
    so a caller that forgets is visibly unattributed instead of quietly filed
    under somebody else's.

    ``preview_digest`` is the digest of the preview the approver was shown, for
    a caller that showed it outside the task's own rooms (the bell, #633): a
    relay-held task whose preview has changed since then is refused with
    ``RequestError`` rather than approved. Without it the current preview is
    taken as the one shown.

    A weak ``by`` (`rooms.surfaces.is_weak_surface`) raises
    :class:`WeakSurfaceRefused` before any state changes unless the task is
    that surface's own model-asked question, and always with
    ``trust_sender``. Every answering path reaches this, so the rule holds
    whatever a caller forgets.
    """
    # Read the association under the writer lock, never trust a stale task
    # object or a confirmed_at timestamp from an earlier action.
    from istota.relay.requests import (
        RequestError, approve_request, text_hash, write_transaction,
    )
    from istota.rooms.surfaces import is_weak_surface

    switched_off = False
    with write_transaction(conn):
        current = db.get_task(conn, task.id)
        if current is None or current.status != "pending_confirmation":
            # Answered, expired or cancelled since the caller read it: nothing
            # to release, and admission or a trust write would act on a task
            # that is not waiting.
            return False
        # Both write_transaction blocks share one outer transaction, so this
        # read holds for the second block too.
        if is_weak_surface(by) and (
            trust_sender or not weak_surface_may_approve(conn, current, by)
        ):
            raise WeakSurfaceRefused(task.id)
        if _held_in_vetoed_room(conn, current, config):
            # The room was switched off while the mail was held: settle it as
            # the veto settles queued work, not as a run nothing can deliver.
            db.cancel_task(conn, task.id)
            db.log_task(conn, task.id, "info",
                        "Cancelled on approval: the room was switched off")
            _close_notification(conn, task, by)
            switched_off = True
    if switched_off:
        raise RoomSwitchedOff(task.id)
    with write_transaction(conn):
        current = db.get_task(conn, task.id)
        proposal = None
        if preview_digest is not None and not (current and current.whatsapp_confirmation_request_id):
            raise RequestError("confirmation_unavailable")
        if current and current.whatsapp_confirmation_request_id:
            request_id = current.whatsapp_confirmation_request_id
            approve_request(conn, task=current, request_id=request_id,
                            preview_digest=preview_digest
                            or text_hash(current.confirmation_prompt or ""), config=config,
                            actor=f"{by}:{task.user_id}")
            if db.get_task(conn, task.id).status == "cancelled":
                _close_notification(conn, task, by)
                return False
            if current.guest_participant_id is not None:
                # Only the proposal the scheduler made of the guest's answer;
                # a room post the task asked for itself re-runs as any does.
                proposal = conn.execute(
                    "SELECT text FROM whatsapp_skill_requests WHERE id = ? "
                    "AND request_key = ?", (request_id, f"guest-reply-{current.id}"),
                ).fetchone()
        if proposal is not None:
            # A guest's proposed answer (multiplayer D4 item 2): approving it
            # releases the post, and there is nothing left to run. A re-run
            # would only compose another answer to propose.
            # The parked trace holds the question, which the stamp is written on.
            db.update_task_status(
                conn, task.id, "completed", result=proposal["text"],
                actions_taken=current.actions_taken, execution_trace=current.execution_trace)
        else:
            db.confirm_task(conn, task.id)
        stamp_outcome(conn, task.id, "approved")
    db.log_task(conn, task.id, "info", "User confirmed task")

    # Keep the parked attempt's work and its question; drop only its `done`
    # (ISSUE-235, ISSUE-592). The work it did before it asked stays, text
    # included: the scheduler no longer prunes `text_delta` on a park. A web
    # client streams a confirmed task from seq 0 — the confirm path after a
    # reload sends no `since_seq`, nor does a reload that picks the task back up
    # — and `chat_task_stream` returns on the first `done` it sends, so a
    # surviving `done` would end the stream before the re-run reached it. The
    # question is relabelled `confirmed` rather than deleted: a replayed
    # `confirmation` would re-arm the answered card, while `confirmed` replays
    # as the approved prompt above the re-run. `done` is the top seq, so the
    # re-run's `EventWriter._resume_seq` takes its number and nothing collides.
    #
    # This lives in the shared verb rather than on the web endpoint because a
    # task confirmed over Talk or by `!confirm` is read back on the web surface
    # too, and a log that depends on which surface answered is exactly the
    # drift this module exists to prevent.
    db.relabel_task_events_kind(conn, task.id, "confirmation", "confirmed")
    db.delete_task_events_by_kind(conn, task.id, "done")

    trusted = False
    if trust_sender and task.source_type == "email":
        record = db.get_email_for_task(conn, task.id)
        if record is not None:
            db.add_trusted_sender(conn, task.user_id, record.sender_email)
            db.log_task(
                conn, task.id, "info", f"Trusted sender: {record.sender_email}",
            )
            trusted = True

    # A held mail is admitted to its room on approval: the user's private
    # email room, or its thread's room, minted here for a stranger's first
    # mail at the plus-address (email on rooms, section 7). Anything else
    # gets its withheld question restored as before.
    admitted = None
    if config is not None and task.source_type == "email":
        from .transport.email.threads import admit_approved_mail
        admitted = admit_approved_mail(conn, config, db.get_task(conn, task.id) or task)
    if admitted is None:
        _restore_transcript_mirror(conn, task, config)
    _close_notification(conn, task, by)
    return trusted


def _held_in_vetoed_room(conn, task: db.Task, config) -> bool:
    if config is None or task.source_type != "email":
        return False
    from .transport.email.threads import held_mail_room_vetoed
    return held_mail_room_vetoed(conn, config, task)


def decline(conn, task: db.Task, *, by: str = "system") -> None:
    """Discard a held task. The withheld transcript mirror stays withheld."""
    from istota.relay.relays import close_task_questions
    close_task_questions(conn, task.id, reason="declined")
    db.cancel_task(conn, task.id)
    stamp_outcome(conn, task.id, "declined")
    db.log_task(conn, task.id, "info", "User cancelled task")
    _close_notification(conn, task, by)


# The words a bare answer may be spelled with. Fixed lists: this runs on every
# inbound message on every surface, and the cost of a false positive is an
# unrelated message being swallowed as an authorization decision. Anything else
# is read by the reply classifier only while a question is offered here
# (`rooms.offers`, #1333).
_TRUST = ("yes trust", "yes, trust", "y trust")
_YES = ("yes", "y", "ok", "okay", "proceed", "confirm", "do it", "go ahead")
_NO = ("no", "n", "cancel", "abort", "stop", "don't", "nevermind")


@dataclass(frozen=True)
class Answer:
    """What a bare "yes" / "no" / "yes trust" says."""

    approve: bool
    trust_sender: bool


def parse_answer(text: str) -> Answer | None:
    """Read a message as an answer to a held task, or None if it isn't one.

    Exact-match against the fixed word lists, not a prefix or substring test: a
    message that merely *starts* with "no" is a message, and swallowing it as
    an answer loses it. None means "not an answer" and the caller must fall
    through to normal task creation — "yes" is also a perfectly ordinary reply
    to a question the bot asked in prose, and only a parked task makes it a
    verb. That is why matching here does not by itself suppress task creation;
    only :func:`resolve` finding a question may.

    Surrounding whitespace is stripped and nothing else. Collapsing *internal*
    whitespace too would make ``"do  it"`` an answer, and every widening here
    widens the set of ordinary messages that can be swallowed as an
    authorization decision — the direction this function is least willing to
    move in.
    """
    t = text.strip().lower()
    if t in _TRUST:
        return Answer(approve=True, trust_sender=True)
    if t in _YES:
        return Answer(approve=True, trust_sender=False)
    if t in _NO:
        return Answer(approve=False, trust_sender=False)
    return None


def request_subject(task_id: int) -> str:
    """The subject a mailed confirmation request goes out under (ISSUE-649).

    It names the task, so a reply to the request is an answer to that task:
    :func:`task_id_from_reply_subject` reads it back.
    """
    return f"Confirm task #{task_id}"


# The reserved KV namespace holding each mailed request's Message-ID, keyed by
# task id. Reserved (`_`), so no task can plant one to make a phishing reply
# count as an answer.
REQUEST_MESSAGE_IDS_NAMESPACE = "_confirmation_requests"


def record_request_message_id(config, user_id: str, task_id: int, message_id: str) -> None:
    """Remember the Message-ID a request was mailed under. Never raises."""
    try:
        with db.get_db(config.db_path) as conn:
            db.kv_set(conn, user_id, REQUEST_MESSAGE_IDS_NAMESPACE, str(task_id),
                      message_id.strip())
    except Exception:
        logger.warning("Could not record the request mail for task %d", task_id,
                       exc_info=True)


def replies_to_request(conn, user_id: str, task_id: int, email) -> bool:
    """Whether ``email`` is a reply to the request mailed for ``task_id``.

    A subject anyone can write, so it is only a hint: a phishing mail titled
    like the request, answered by the user, would otherwise approve the task.
    The reply has to name the Message-ID the request actually went out under.
    """
    row = db.kv_get(conn, user_id, REQUEST_MESSAGE_IDS_NAMESPACE, str(task_id))
    if not row or not row.get("value"):
        return False
    wanted = str(row["value"]).strip()
    named = f"{email.in_reply_to or ''} {email.references or ''}".split()
    return wanted in named


# `Re:` and its common translations, stacked any number of times by clients.
_REPLY_SUBJECT = re.compile(
    r"^\s*(?:(?:re|aw|sv|antw|ref)\s*(?:\[\d+\])?\s*:\s*)+confirm task #(\d+)\s*$",
    re.IGNORECASE,
)


def task_id_from_reply_subject(subject: str | None) -> int | None:
    """The task a reply to a mailed request answers, or None if it is not one."""
    from .commands import parse_task_id  # noqa: PLC0415 - commands imports this module

    match = _REPLY_SUBJECT.match(subject or "")
    return parse_task_id(match.group(1)) if match else None


@dataclass(frozen=True)
class Resolution:
    """Which held task an answer lands on. At most one field is set."""

    task: db.Task | None = None
    ambiguous: tuple[db.Task, ...] = ()


def resolve_parked_here(conn, room_token: str, user_id: str) -> Resolution:
    """What a bare answer in a private room resolves among the questions a
    shared room asked ``user_id`` there: the one, or the ambiguity when
    there are several. The WhatsApp webhook asks this for the private chat,
    where `resolve`'s Path C must not run."""
    from istota.rooms.private_replies import parked_here

    asked_here = parked_here(conn, room_token, user_id)
    if len(asked_here) > 1:
        return Resolution(ambiguous=tuple(asked_here))
    return Resolution(task=asked_here[0] if asked_here else None)


def resolve(
    conn,
    user_id: str,
    *,
    conversation_token: str | None = None,
    talk_response_id: int | None = None,
    any_room: bool = True,
) -> Resolution:
    """The three-path lookup a bare answer is matched through.

    ``any_room=False`` leaves Path C out, for the reply classifier
    (`rooms.offers`): a free-text answer reaches only a question asked here.

    A: an explicit reply to the prompt message, addressed by the Talk id the
    prompt was posted under. B: a question parked in this same conversation.
    C: the user's single open question anywhere — bounded to *one*, because a
    bare "yes" with several open would otherwise approve whichever arrived last
    rather than the one being answered (ISSUE-241). The ambiguity is returned,
    not resolved; the caller asks which.

    The ownership check lives here rather than at the call sites. Path C
    already filters by user, so it only ever mattered for A and B — and both
    are reachable with an id the answerer does not own. A shared room is the
    case it exists for: `db.get_pending_confirmation` looks a question up by
    conversation alone, so in a room two members read, B finds one member's
    held task for the other, and this check is all that stops them answering it.
    """
    task = None
    if talk_response_id:
        task = db.get_pending_confirmation_by_response_id(conn, talk_response_id)
    if task is None and conversation_token:
        from istota.rooms.private_replies import canonical_token, is_shared_room

        room_token = canonical_token(conn, conversation_token)
        # A shared room's questions are asked in its members' private rooms
        # (multiplayer D4, ISSUE-608), so a bare "yes" typed in the room is
        # conversation, never an approval: it would otherwise land on a
        # question the room never saw. `!confirm <id>` and a reply to the
        # prompt still work.
        if room_token and is_shared_room(conn, room_token):
            return Resolution(task=task if task is not None and task.user_id == user_id else None)
        task = db.get_pending_confirmation(conn, conversation_token)
        if task is None and room_token:
            asked_here = resolve_parked_here(conn, room_token, user_id)
            if asked_here.ambiguous:
                return asked_here
            task = asked_here.task
    # Path C would answer another room's question here and record its
    # description in this room: not in an incognito room, nor in a room its
    # group runs, whose history later members read (ISSUE-1248).
    here_only = False
    if conversation_token:
        from istota.rooms.scopes import canonical_token

        here = canonical_token(conn, conversation_token)
        here_only = db.room_is_incognito(conn, conversation_token) or (
            here is not None and db.is_group_run_room(db.get_room(conn, here))
        )
    if task is None and not here_only and any_room:
        open_for_user = pending_for_user(conn, user_id)
        if len(open_for_user) > 1:
            return Resolution(ambiguous=tuple(open_for_user))
        if open_for_user:
            task = open_for_user[0]
    if task is not None and task.user_id != user_id:
        return Resolution()
    return Resolution(task=task)


def apply_answer(
    conn, task: db.Task, answer: Answer, config=None, *, by: str = "system",
    conversation_token: str | None = None,
) -> str:
    """Act on ``answer`` and return the ack every surface posts.

    The ack text is shared deliberately. Talk used to stay silent on a plain
    approve — the only feedback was the task's own result arriving minutes
    later — while the web endpoints and ``!confirm`` each said something else.
    One prompt reaches a user on whichever surface they read, so one answer
    should read the same wherever they give it.

    ``config`` is passed straight through to ``approve`` for attribution only.
    """
    if task.whatsapp_confirmation_request_id and by in ("web", "talk"):
        from istota.relay.relays import private_origin
        from istota.relay.requests import RequestError
        try:
            private_origin(conn, config, actor_user_id=task.user_id,
                           surface=by, conversation_token=conversation_token)
        except RequestError:
            return "Confirm relay questions from a verified private conversation."
    if not answer.approve:
        decline(conn, task, by=by)
        return "Task cancelled."

    from istota.rooms.surfaces import is_weak_surface

    # "yes trust" from a weak surface approves what it may and trusts nobody;
    # `approve` refuses the trust outright.
    trust_sender = answer.trust_sender and not is_weak_surface(by)
    try:
        trusted = approve(
            conn, task, trust_sender=trust_sender, config=config, by=by,
        )
    except RoomSwitchedOff:
        return SWITCHED_OFF_ACK
    except WeakSurfaceRefused:
        return WEAK_APPROVAL_REFUSAL
    if db.get_task(conn, task.id).status == "cancelled":
        return CANCELLED_APPROVAL_ACK
    if trusted:
        record = db.get_email_for_task(conn, task.id)
        if record is not None:
            return (
                f"Trusted {record.sender_email} — future emails will be "
                "processed automatically."
            )
    return "Confirmed."


def answered_data(conn, task_id: int) -> dict:
    """How ``task_id``'s last question closed, for a client that has it on
    screen and settles its card by this rather than by the button pressed: the
    question may have been answered elsewhere, or expired, since it was drawn.
    Empty while it still waits (a refused answer), and for a task that never
    asked."""
    task = db.get_task(conn, task_id)
    if task is None or task.confirmation_prompt is None:
        return {}
    record = settled_record(task)
    if record is None:
        return {}
    return {"task_id": task_id, **{k: record[k] for k in ("outcome", "answered_at") if k in record}}


def record_exchange(
    conn,
    room_token: str | None,
    *,
    answer_text: str,
    ack: str,
    origin_surface: str,
    client_msg_id: str | None = None,
    answered_by: str | None = None,
) -> tuple[int | None, int | None]:
    """Write the answer and its ack into a room's canonical transcript.

    An inline-only exchange matches what a ``!command`` does, and that is the
    wrong precedent here: a confirmation is an authorization decision, and
    "did I approve that untrusted email?" deserves an answer after a refresh.
    Storing both halves also makes an answer given on one surface visible in
    the other's view of the same room, which is the whole point of pairing this
    with the Talk→room mirror.

    ``task_id`` is left NULL, following ``!steer``: the ``(room, role,
    task_id)`` unique index reserves the per-task user slot for the original
    prompt, and LLM-context reconstruction joins on ``task_id`` — so a
    NULL-task_id row is display-only and never re-paired as a phantom turn.

    ``answered_by`` is stamped as the answer row's author. A ``task_id=NULL``
    row has no task to recover an identity from, so without it the transcript
    labels the answer with whoever is *reading* — and in a shared room an
    authorization decision attributed to the wrong member is the one row worth
    getting right. The ack is left unattributed: it is the bot's.

    Existence-only, like every other room write: a synthetic email-thread token
    is not a room and approving mail must not mint one in anyone's sidebar.
    Best-effort — the answer has already been recorded and is what the user
    asked for. Returns the two ``messages.id``s, or ``(None, None)``.
    """
    if not room_token:
        return (None, None)
    try:
        if db.get_room(conn, room_token) is None:
            return (None, None)
        user_msg_id = db.add_message(
            conn, room_token, role="user", body=answer_text,
            origin_surface=origin_surface, client_msg_id=client_msg_id,
            author_user_id=answered_by,
        )
    except Exception:
        logger.warning(
            "Failed to record the confirmation exchange in %r", room_token,
            exc_info=True,
        )
        return (None, None)
    return (user_msg_id, record_ack(
        conn, room_token, ack=ack, origin_surface=origin_surface,
    ))


def record_ack(
    conn, room_token: str | None, *, ack: str, origin_surface: str,
) -> int | None:
    """Write only the ack half of a confirmation exchange.

    For a surface whose inbound path has already stored the answer as an
    ordinary user turn: the SMS and WhatsApp webhooks record every accepted
    turn, a typed answer and a ``!confirm`` included, before anything acts on
    it, so writing the answer again here would put it in the transcript twice.
    Existence-only and best-effort, like :func:`record_exchange`. Returns the
    row's ``messages.id``, or None.
    """
    if not room_token:
        return None
    try:
        if db.get_room(conn, room_token) is None:
            return None
        return db.add_message(
            conn, room_token, role="system", body=ack,
            origin_surface=origin_surface,
        )
    except Exception:
        logger.warning(
            "Failed to record the confirmation ack in %r", room_token,
            exc_info=True,
        )
        return None


def _restore_transcript_mirror(conn, task: db.Task, config=None) -> None:
    """Publish the approved turn's question into its room, if it has one.

    The room comes from the same resolver the inbound path used
    (`transport.routing.transcript_room_for_task`) rather than from
    `task.conversation_token`, which on an email task is a thread hash: reading
    it as a room meant a first-contact approval published the question nowhere,
    and the answer then had nothing to sit under (ISSUE-247). Existence, never
    creation, at every rung, so approving still cannot mint a room in anyone's
    sidebar. The stored body is the task prompt verbatim — wrapper and
    untrusted-input guard included — for the same reason `record_inbound` stores
    it that way: it is re-paired straight back into LLM context, and a
    prettified body would drop the guard.

    Attribution is resolved here rather than inherited, because this row is
    written on a path that never saw the inbound message. With a `config` the
    task user's own addresses are authoritative; without one the resolver falls
    back to what the database can prove, which is weaker — see
    `db.own_addresses_without_config`.

    Without a `config` there is no routing table to consult, so the resolution
    is the token itself — and the existence check below is what keeps that from
    being wrong rather than merely weaker: it is rung 1 of the same ladder, so a
    routed email's thread hash writes nothing instead of minting or mis-filing.
    Every live caller passes a config (`commands.cmd_confirm`, the web confirm
    endpoint, `apply_answer`); the bare form survives for the DB-only
    attribution path `db.author_for_email_task` documents.
    """
    room_token = task.conversation_token
    if config is not None:
        from .transport.routing import transcript_room_for_task
        room_token = transcript_room_for_task(conn, config, task)
    if not room_token:
        return
    try:
        if db.get_room(conn, room_token) is None:
            return
        already = conn.execute(
            "SELECT 1 FROM messages WHERE room_token = ? AND task_id = ? "
            "AND role = 'user' LIMIT 1",
            (room_token, task.id),
        ).fetchone()
        if already:
            return
        from istota.notifications.keepers import is_kept

        own = None
        if config is not None:
            user_config = config.users.get(task.user_id or "")
            if user_config is not None:
                own = list(user_config.email_addresses or [])
        author_user_id, author_label = db.author_for_email_task(
            conn, task.id, task.user_id, own,
            unmonitored=is_kept(conn, config, task.user_id),
        )
        db.add_message(
            conn, room_token, role="user", body=task.prompt,
            origin_surface=task.source_type or "email", task_id=task.id,
            author_user_id=author_user_id, author_label=author_label,
        )
    except Exception:
        # The approval itself has already been recorded and is what the user
        # asked for; a transcript row that failed to write must not undo it.
        logger.warning(
            "Failed to restore the transcript mirror for task %d", task.id,
            exc_info=True,
        )


def check_preview_delivery(conn, config, task, preview):
    """Refuse a phone preview whose rendered approval terms would differ."""
    from istota.relay.requests import RequestError, check_preview_fits
    from istota.rooms import private_replies

    about = private_replies.park_about(conn, task)
    dest = private_replies.private_room_for(conn, config, task.user_id, about) if about else None
    surface = dest.surface if dest else (None if about else task.source_type)
    if surface == "sms":
        body = f"{preview}\n\nTask #{task.id}. Reply YES or NO."
        check_preview_fits(config, {"surface": "sms"}, body)
    elif surface == "whatsapp":
        from istota.scheduler import _whatsapp_confirmation_body
        from istota.transport.whatsapp.outbound import confirmation_body_budget, render_whatsapp

        if about:
            # Private delivery adds a bounded room label before this body.
            header_size = len(private_replies.HEADER_PREFIX) + private_replies._LABEL_MAX + 2
            limit = max(1, confirmation_body_budget(config) - header_size)
            # Which instruction it carries is decided at the send, so both must fit.
            pairs = []
            for bare in (True, False):
                body = private_replies.whatsapp_confirmation_body(preview, task.id, bare=bare)
                pairs.append((body, render_whatsapp(body, limit=limit)))
        else:
            body = f"{preview}\n\nTask #{task.id}. Reply YES or NO."
            pairs = [(body, _whatsapp_confirmation_body(config, preview, task.id))]
        for body, rendered in pairs:
            if not body.startswith(preview) or rendered != body:
                raise RequestError("invalid_preview")
