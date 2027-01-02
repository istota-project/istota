"""The mail log of an account nobody reads, one markdown file a month in its workspace.

Istota writes it. The mail's own turn runs with a correspondent's reach and has
no files, and a log a model keeps holds what the model chose to put there.

An entry is queued as a `mail_log_entries` row in the transaction that decides
what it says, and the scheduler's `mail-log` gate appends it. The row's key is
what stops a repeat. The file is never read to decide anything: it holds text a
sender chose, who could write the mark of a mail that has not come yet. For the
same reason a field is one line, or a quote with every line marked.

The account's own tasks can write in this tree, so the file is opened through
`sandbox.confined` and no name in it is followed.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import stat
import unicodedata
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from istota import db
from istota.lib.timezones import is_valid_timezone
from istota.sandbox.confined import NotRegularFile, open_or_create_dirs

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

LOG_DIR = "mail-log"
KEEP_DAYS = 90

#: Entries one account gets written in one pass.
BATCH = 100

_ADDRESS_CHARS = 320
_SUBJECT_CHARS = 300
_REMARK_CHARS = 4000

_BIDI_CONTROLS = frozenset({"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"})

# Why an account's log cannot be written now, as last reported.
_failing: dict[str, str] = {}


# ---------------------------------------------------------------------------
# Queueing
# ---------------------------------------------------------------------------


def queue(
    conn: sqlite3.Connection, account_id: str, *, entry_key: str, task_id: int | None, outcome: str,
    sender: str = "", recipients: str = "", subject: str = "", remark: str = "", reply: str | None = None,
) -> bool:
    """Owe ``account_id``'s log one entry, in the caller's transaction. False
    when ``entry_key`` was queued before."""
    content = json.dumps({
        "sender": sender, "recipients": recipients, "subject": subject,
        "outcome": outcome, "remark": remark, "reply": reply,
    })
    return conn.execute(
        "INSERT INTO mail_log_entries (account_id, entry_key, task_id, content) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (account_id, entry_key) DO NOTHING",
        (account_id, entry_key, task_id, content),
    ).rowcount == 1


def _queue_if_kept(
    conn: sqlite3.Connection, config: Config | None, account_id: str, write: Callable[[], object],
) -> None:
    """``write`` for an account nobody reads, and nothing for any other. A
    failure is a warning: the mail and its note do not depend on the log."""
    from istota.notifications import keepers

    try:
        if keepers.is_kept(conn, config, account_id):
            write()
    except Exception as exc:
        logger.warning("Could not queue an entry for the mail log of account %s (%s)",
                       account_id, type(exc).__name__)


def queue_turn(
    conn: sqlite3.Connection, config: Config, task: db.Task, *, outcome: str, remark: str = "",
    mailed: str | None = None,
) -> None:
    """Owe the entry for a finished mail turn. ``outcome`` is the note's
    (`private_replies.NOTE_OUTCOMES`) or ``run_failed``, and ``mailed`` the
    reply's text, logged only when it went out."""

    def write() -> None:
        from istota.mail.note_answers import keeper_answer
        from istota.rooms.private_replies import NOTE_OUTCOMES, mail_parties

        # A held reply is logged without its text, which can still be edited or
        # never sent. Its answer is an entry of its own.
        said = {**NOTE_OUTCOMES, "held": "Reply held for approval.",
                "run_failed": "Not answered: the run failed."}
        sender, subject = mail_parties(conn, task)
        answer = keeper_answer(task)
        told = f" {answer.by} said what to answer." if answer else ""
        queue(conn, task.user_id, entry_key=f"mail:{task.id}", task_id=task.id, sender=sender,
              subject=subject, outcome=said[outcome] + told, remark=remark,
              reply=mailed if outcome == "sent" else None)

    _queue_if_kept(conn, config, task.user_id, write)


def queue_passed_on(
    conn: sqlite3.Connection, config: Config, account_id: str, *, mail_key: str, sender: str,
    subject: str, why: str,
) -> None:
    """Owe the entry for a mail left for a person. ``mail_key`` is its place in the
    mailbox, since a ledger number is given out again."""
    _queue_if_kept(conn, config, account_id, lambda: queue(
        conn, account_id, entry_key=f"passed-on:{mail_key}", task_id=None, sender=sender,
        subject=subject, outcome=f"Not answered: passed on, {why}."))


def has_passed_on(conn: sqlite3.Connection, account_id: str, mail_key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM mail_log_entries WHERE account_id = ? AND entry_key = ?",
        (account_id, f"passed-on:{mail_key}"),
    ).fetchone() is not None


def queue_settled_draft(
    conn: sqlite3.Connection, config: Config | None, account_id: str, draft_id: int, *,
    state: Literal["sent", "discarded", "dismissed"], actor: str | None, by: str,
) -> None:
    """Owe the entry for a held reply on a mail thread that was just settled, by
    ``actor`` or, where nobody is named, by the account over the surface ``by``.

    The text is the row's: no edit reaches a draft once its send has begun.
    """

    def write() -> None:
        from istota.mail import drafts
        from istota.notifications.resolvers.outbound_draft import visible_recipients
        from istota.rooms.scopes import is_email_thread_room
        from istota.skills.email import plain_part

        row = conn.execute(
            "SELECT task_id, room_token FROM outbound_drafts WHERE id = ?", (draft_id,),
        ).fetchone()
        if row is None or not is_email_thread_room(conn, row["room_token"]):
            return
        who = actor or ("Istota" if by == "system" else f"{account_id} ({by})")
        outcome = {
            "sent": f"Held reply sent, approved by {who}.",
            "discarded": f"Held reply discarded by {who}. Nothing was sent.",
            "dismissed": f"Held reply closed by {who} after an interrupted send. "
                         "Nobody knows whether it went out.",
        }[state]
        recipients, subject, reply = "unreadable", "", None
        try:
            draft = drafts.get(conn, draft_id)
        except drafts.DraftCorrupt:
            draft = None
        if draft is not None:
            recipients = visible_recipients(draft.to_addrs, draft.cc_addrs, draft.bcc_addrs)
            subject = draft.subject
            if state != "discarded":
                reply = plain_part(draft.body, content_type="html" if draft.html else "plain")
        queue(conn, account_id, entry_key=f"draft:{draft_id}", task_id=row["task_id"],
              recipients=recipients, subject=subject, outcome=outcome, reply=reply)

    _queue_if_kept(conn, config, account_id, write)


# ---------------------------------------------------------------------------
# What an entry looks like
# ---------------------------------------------------------------------------


def _drawn(line: str) -> str:
    """``line`` without what would move the cursor or reorder the text."""
    return "".join(
        " " if unicodedata.category(char) in ("Cc", "Zl", "Zp") else char
        for char in line if unicodedata.bidirectional(char) not in _BIDI_CONTROLS
    )


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(_drawn(text).split())
    return flat if len(flat) <= limit else flat[:limit].rstrip() + "…"


def _plain_line(text: str, limit: int) -> str:
    """One line of somebody else's words, without the characters that make a
    link, a picture or a tag."""
    from istota.notifications.resolvers.task_alert import flatten_body

    return _one_line(flatten_body(text), limit)


def _entry(row: sqlite3.Row, at: datetime) -> str:
    said = json.loads(row["content"])
    heading = f"{at:%Y-%m-%d %H:%M}"
    if row["task_id"] is not None:
        heading += f", task {row['task_id']}"
    fields = (
        ("From", _plain_line(said["sender"], _ADDRESS_CHARS)),
        ("To", _plain_line(said["recipients"], _ADDRESS_CHARS)),
        ("Subject", _plain_line(said["subject"], _SUBJECT_CHARS)),
        ("Outcome", _one_line(said["outcome"], _SUBJECT_CHARS)),
        ("Note", _one_line(said["remark"], _REMARK_CHARS)),
    )
    # A blank line first, so text left without a line end cannot take it in.
    text = f"\n## {heading}\n\n" + "".join(f"- {name}: {value}\n" for name, value in fields if value)
    if said["reply"]:
        text += "\n" + "".join(f"> {_drawn(line)}".rstrip() + "\n" for line in said["reply"].splitlines())
    return text


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _append(dir_fd: int, month: str, entry: str) -> None:
    fd = os.open(
        f"{month}.md",
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        0o644, dir_fd=dir_fd,
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotRegularFile()
        text = entry if info.st_size else f"# Mail log, {month}\n{entry}"
        data = memoryview(text.encode("utf-8", "replace"))
        written = 0
        try:
            while written < len(data):
                written += os.write(fd, data[written:])
        except OSError:
            # The entry is tried again, so half of it must not stay.
            os.ftruncate(fd, info.st_size)
            raise
    finally:
        os.close(fd)


def _write_account(config: Config, account_id: str) -> Iterator[int]:
    """Append what the account is owed, yielding each row's id once it is stamped."""
    with db.get_db(config.db_path) as conn:
        rows = conn.execute(
            "SELECT id, task_id, content, created_at FROM mail_log_entries "
            "WHERE account_id = ? AND written_at IS NULL ORDER BY id LIMIT ?", (account_id, BATCH),
        ).fetchall()
        zone_name = config.resolve_user_timezone(account_id, conn=conn)
    zone = ZoneInfo(zone_name if is_valid_timezone(zone_name) else "UTC")
    root = config.workspace_root(account_id)
    if root is None:
        raise FileNotFoundError(errno.ENOENT, "the account has no workspace")
    # Never made here: it is missing when the mount is away, or when the account
    # has just been removed.
    os.stat(root)
    dir_fd = open_or_create_dirs(root, (config.bot_dir_name, LOG_DIR))
    try:
        for row in rows:
            at = datetime.fromisoformat(row["created_at"]).replace(tzinfo=timezone.utc).astimezone(zone)
            _append(dir_fd, f"{at:%Y-%m}", _entry(row, at))
            with db.get_db(config.db_path) as conn:
                conn.execute(
                    "UPDATE mail_log_entries SET written_at = datetime('now'), content = NULL WHERE id = ?",
                    (row["id"],))
            yield row["id"]
    finally:
        os.close(dir_fd)


def _report(account_id: str, exc: Exception) -> None:
    """One warning while an account's log fails in the same way."""
    code = errno.errorcode.get(exc.errno or 0, "") if isinstance(exc, OSError) else ""
    reason = f"{type(exc).__name__} {code}".strip()
    if _failing.get(account_id) != reason:
        _failing[account_id] = reason
        logger.warning("The mail log of account %s could not be written (%s); its entries wait, "
                       "for %d days at most", account_id, reason, KEEP_DAYS)


def drain(config: Config) -> int:
    """Append what is owed, each account by itself; how many entries were written.

    An entry is stamped after its append, so a crash between the two repeats it
    rather than losing it.
    """
    with db.get_db(config.db_path) as conn:
        waiting = [row[0] for row in conn.execute(
            "SELECT DISTINCT account_id FROM mail_log_entries WHERE written_at IS NULL ORDER BY account_id")]
    written = 0
    for account_id in waiting:
        try:
            for _ in _write_account(config, account_id):
                written += 1
        except Exception as exc:
            _report(account_id, exc)
        else:
            _failing.pop(account_id, None)
    return written


def prune(conn: sqlite3.Connection) -> int:
    """Delete rows ``KEEP_DAYS`` old. An entry that was never written goes too,
    or the queue of an account whose log always fails would only grow."""
    return conn.execute(
        "DELETE FROM mail_log_entries WHERE coalesce(written_at, created_at) < datetime('now', ?)",
        (f"-{KEEP_DAYS} days",),
    ).rowcount
