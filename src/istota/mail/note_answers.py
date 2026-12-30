"""Answering a mail note in words: "tell them Friday is fine".

An account nobody reads (`notifications.keepers`) tells its keepers about each
mail with a note in their room. A keeper who writes there what to answer has it
passed on: their own assistant, on their own turn, names the note
(`istota-skill email answer-note`), and a turn of the account writes the reply
on that mail's thread.

What crosses from the keeper to the account is the keeper's own message, read
from the transcript. The assistant chooses which note and never the words, so
nothing it knows about the keeper can end up in a stranger's mail. The words
are kept in ``tasks.keeper_answer``, never in the prompt beside the mail: a
sender can write "the owner says" too, and the executor puts only the column's
text in the system half (`executor._keeper_answer_line`).

The new task is a copy of the mail's own, so it has a correspondent's reach and
replies to the people on that mail. The keeper's words are the approval for
that one reply (`releases`); any other mail it sends is gated as usual.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from istota import db

if TYPE_CHECKING:
    from istota.config import Config

#: The surfaces a keeper's words are taken from. Not SMS, whose sender can be forged.
SOURCES = ("web", "talk", "whatsapp")
MAX_WORDS_CHARS = 4000
NOTE_DAYS = 7
NOTES_SHOWN = 5
_SUBJECT_CHARS = 120
_CHAIN_DEPTH = 20


class NoteAnswerRefused(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class KeeperAnswer:
    by: str
    #: The keeper's task that asked, so that one turn answers a mail once.
    task_id: int
    words: str


@dataclass(frozen=True)
class MailNote:
    task_id: int  # the task the note reports on, and what a keeper's turn names
    message_id: int
    written_at: str
    account_id: str
    mail: db.Task  # the turn that answered the mail itself


def keeper_answer(task) -> KeeperAnswer | None:
    """What a keeper said to answer, for a task that passes it on. A value that
    does not read raises: the reply must not go out without the words."""
    raw = getattr(task, "keeper_answer", None)
    if not raw:
        return None
    data = json.loads(raw)
    return KeeperAnswer(by=str(data["by"]), task_id=int(data["task"]), words=str(data["words"]))


def mail_task(conn: sqlite3.Connection, task):
    """The turn whose mail ``task`` is about: itself, or for a keeper's answer
    the one it was copied from."""
    current = task
    for _ in range(_CHAIN_DEPTH):
        if not getattr(current, "keeper_answer", None) or not current.parent_task_id:
            return current
        parent = db.get_task(conn, current.parent_task_id)
        if parent is None:
            return current
        current = parent
    return current


def notes_in(conn: sqlite3.Connection, config: Config, actor_id: str, room_token: str) -> list[MailNote]:
    """The notes in ``room_token`` that ``actor_id`` may answer now, newest first."""
    from istota.notifications.keepers import may_answer_for
    from istota.rooms.private_replies import NOTE_PREFIX
    from istota.rooms.scopes import canonical_token, is_email_thread_room

    room = canonical_token(conn, room_token)
    if room is None:
        return []
    rows = conn.execute(
        "SELECT id, delivery_reference, created_at FROM messages WHERE room_token = ? "
        "AND role = 'system' AND delivery_reference LIKE ? AND email_note IS NOT NULL "
        "AND julianday(created_at) > julianday('now', ?) ORDER BY id DESC",
        (room, f"{NOTE_PREFIX}%", f"-{NOTE_DAYS} days"),
    ).fetchall()
    notes = []
    for row in rows:
        task_id = row["delivery_reference"][len(NOTE_PREFIX):].partition(":")[0]
        task = db.get_task(conn, int(task_id)) if task_id.isdecimal() else None
        if (task is None or task.user_id == actor_id
                or not may_answer_for(conn, config, actor_id, task.user_id)
                or not is_email_thread_room(conn, task.conversation_token)):
            continue
        notes.append(MailNote(task_id=task.id, message_id=row["id"], written_at=row["created_at"],
                              account_id=task.user_id, mail=mail_task(conn, task)))
    return notes


def prompt_section(conn: sqlite3.Connection, config: Config, task) -> str:
    """The user half's list of notes a keeper's message here may be about, or "".

    A note itself stays out of the conversation history, because it quotes a
    stranger's mail. This gives the sender and the subject, fenced.
    """
    from istota.lib.untrusted import frame_untrusted
    from istota.notifications.keepers import account_label
    from istota.rooms.private_replies import mail_parties

    if (task.source_type not in SOURCES or task.guest_participant_id is not None
            or not task.conversation_token):
        return ""
    lines: list[str] = []
    seen: set[int] = set()
    for note in notes_in(conn, config, task.user_id, task.conversation_token):
        if note.mail.id in seen:
            continue
        if len(seen) == NOTES_SHOWN:
            break
        seen.add(note.mail.id)
        sender, subject = (" ".join(part.split()) for part in mail_parties(conn, note.mail))
        state = "you have passed on an answer" if _answers(conn, note.mail.id) else "no answer from you yet"
        quoted = ", the note this message replies to" if task.reply_to_message_id == note.message_id else ""
        label = " ".join(account_label(config, note.account_id).split())
        lines.append(f"- #{note.task_id}, mail to {label}, note written {note.written_at} UTC, {state}{quoted}\n"
                     + frame_untrusted(f"From: {sender}\nSubject: {subject[:_SUBJECT_CHARS]}", "mail sender"))
    if not lines:
        return ""
    return (
        "## Mail notes in this room\n\n"
        "Newest first. Each is a mail to an account the user answers for, with a note about it "
        "shown in this room. When the user's message says what to tell one of these people, run "
        "`istota-skill email answer-note <number>`. It sends the user's message, word for word, to "
        "the assistant of that account, which writes the reply and sends it at once, and the sent "
        "text is then posted here. Do not write that mail yourself and do not use `email send` for "
        "it. If the message does not clearly answer one of these mails, or it could be about more "
        "than one, ask which. Files cannot be passed on this way.\n\n" + "\n".join(lines)
    )


def _answers(conn: sqlite3.Connection, mail_task_id: int) -> list[tuple[int, int]]:
    """The answers passed on for one mail, as (task, the keeper's task)."""
    return [(row[0], row[1]) for row in conn.execute(
        "SELECT id, json_extract(keeper_answer, '$.task') FROM tasks "
        "WHERE parent_task_id = ? AND keeper_answer IS NOT NULL ORDER BY id", (mail_task_id,),
    )]


def _words(conn: sqlite3.Connection, task: db.Task, note: MailNote, *, with_previous: bool) -> str:
    """The keeper's message that started ``task``, and with ``with_previous`` the
    one they wrote before it, when that came after the note."""
    row = conn.execute(
        "SELECT id, room_token, body FROM messages WHERE task_id = ? AND role = 'user' "
        "AND author_user_id = ? ORDER BY id LIMIT 1", (task.id, task.user_id),
    ).fetchone()
    if row is None:
        raise NoteAnswerRefused("no_message", "This turn was not started by a message the user wrote.")
    texts = [row["body"]]
    if with_previous:
        before = conn.execute(
            "SELECT body FROM messages WHERE room_token = ? AND role = 'user' AND author_user_id = ? "
            "AND id < ? AND id > ? ORDER BY id DESC LIMIT 1",
            (row["room_token"], task.user_id, row["id"], note.message_id),
        ).fetchone()
        if before is None:
            raise NoteAnswerRefused(
                "no_previous_message", "The user wrote no other message in this room since the note.")
        texts.insert(0, before["body"])
    words = "\n".join(text.strip() for text in texts if text and text.strip())
    if not words:
        raise NoteAnswerRefused("no_message", "The user's message has no text to pass on.")
    if len(words) > MAX_WORDS_CHARS:
        raise NoteAnswerRefused(
            "message_too_long", f"Only {MAX_WORDS_CHARS} characters can be passed on. Ask for a shorter answer.")
    return words


def pass_on(
    conn: sqlite3.Connection, config: Config, *, actor_id: str, calling_task_id: int,
    note_id: int, with_previous: bool = False,
) -> dict:
    """Queue the reply to the mail behind note ``note_id``, in one transaction.

    The caller has proved that the turn is ``actor_id``'s own. The same turn
    asking twice for one mail gets the first task back.
    """
    from istota.commands import _create_retry_task
    from istota.mail import draft_answers
    from istota.notifications import keepers
    from istota.rooms.veto import is_vetoed
    from istota.transport.email import threads

    conn.execute("BEGIN IMMEDIATE")
    task = db.get_task(conn, calling_task_id)
    if task is None or task.user_id != actor_id or task.source_type not in SOURCES or not task.conversation_token:
        raise NoteAnswerRefused(
            "not_available_here", "A mail note can be answered from the web, Talk or WhatsApp only.")
    note = next((n for n in notes_in(conn, config, actor_id, task.conversation_token)
                 if n.task_id == note_id), None)
    if note is None:
        raise NoteAnswerRefused("note_not_found", "No mail note with this number can be answered from this room.")
    thread = note.mail.conversation_token
    if is_vetoed(conn, thread):
        raise NoteAnswerRefused("room_switched_off", "The bot is switched off on this mail's thread.")
    plan = threads.reply_all(conn, config, thread, task_id=note.mail.id)
    if plan is None:
        raise NoteAnswerRefused("nobody_to_answer", "This mail has nobody to reply to.")
    words = _words(conn, task, note, with_previous=with_previous)
    held = draft_answers.has_pending_for_task(conn, note.account_id, note.task_id)
    queued = next((mine for mine, asked_by in _answers(conn, note.mail.id) if asked_by == task.id), None)
    if queued is None:
        queued = _create_retry_task(
            conn, note.mail, note.mail.prompt,
            keeper_answer=json.dumps({"by": actor_id, "task": task.id, "words": words}),
        )
        keepers.record_answer(conn, queued, actor_id, note.account_id)
    result = {"status": "ok", "queued": True, "task_id": queued, "to": plan.to, "cc": list(plan.cc),
              "passed_on": words,
              "next": "The reply is being written. The sent text is posted in this room."}
    if held:
        result["held_reply"] = ("An earlier reply to this mail still waits for approval. "
                                "Tell the user to discard it, or the sender gets both.")
    return result


def releases(conn: sqlite3.Connection, config: Config, room_token: str | None, task, plan) -> bool:
    """Whether a keeper's words approve ``task``'s reply on its thread: their
    author still answers for the account, and ``plan`` goes to the people of
    the mail they read about."""
    from istota.notifications.keepers import may_answer_for
    from istota.transport.email import threads

    answer = keeper_answer(task)
    if answer is None or not room_token or answer.by == task.user_id:
        return False
    if (threads.find_host(conn, room_token) != task.user_id
            or not may_answer_for(conn, config, answer.by, task.user_id)):
        return False
    return threads.reply_all(conn, config, room_token, task_id=mail_task(conn, task).id) == plan
