"""What strangers' mail may cost an account that answers it (#1643).

Applies to an account that answers unknown senders
(`correspondence.answers_unknown_senders`) and to no other. There is nobody in
front of its runs, so each rule here ends in one of two ways when it stops one:
the mail is **filed**, when nobody has to see it at once, or **passed on**, when a
person has to (`mail.filed_mail` tells them and lets them have it answered).

A stranger's *first* mail is checked for a spam verdict and for bulk mail, then
for proof of who sent it, then against the hourly and daily limits. *Later* mail on
a thread a stranger opened needs the same proof and has a daily limit of its own, so
that a flood of first mails does not cut off the people already writing with the
account, and a thread has a limit on answers in a row with no person stepping in, which is what ends a
conversation between two programs. A sender on the trust list has higher limits,
and only for mail that passes the same proof, since a trusted address can be forged.

The poll asks (`transport.email.inbound`) and records what it decided on the
mail's `processed_emails` row, which every count here is read back from.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from email.utils import parseaddr
from typing import TYPE_CHECKING

from istota import db
from istota.mail import stranger_triage

if TYPE_CHECKING:
    from istota.config import Config
    from istota.mail.marks import MessageMarks

#: `processed_emails.routing_method` of a mail that started no run.
PASSED_ON = "passed_on"
THROTTLED = "throttled"
SPAM = "spam"
BULK = "bulk"
NOT_ANSWERED = "not_answered"

#: `processed_emails.stranger_run`: the daily limit a run counts toward.
FIRST = "first"
THREAD = "thread"

HOUR = 3600
DAY = 86400

#: `no_run_reason` of first mail over a limit for all strangers, with its window.
OVER_LIMIT = {"hourly": HOUR, "daily": DAY}

_SPAM_WORDS = frozenset({"yes", "true", "spam"})


@dataclass(frozen=True)
class Stop:
    """Why a mail starts no run, and what becomes of it."""

    route: str
    reason: str


def called_spam(config: Config, marks: MessageMarks) -> bool:
    """Whether the mail server's own verdict on this mail is spam.

    Only lines above the topmost ``Received`` are read, so neither the sender nor
    a server the mail was forwarded through can supply one.
    """
    wanted = (config.email.spam_header or "").strip().lower()
    for name, value in marks.server_headers if wanted else ():
        if name == wanted:
            word = re.match(r"\s*([A-Za-z]+)", value)
            return word is not None and word.group(1).lower() in _SPAM_WORDS
    return False


def _unproven(refusal: str) -> Stop:
    """Mail whose sender is not proved. ``dkim_only`` is the one refusal a setting
    lifts, so it has a reason of its own that can be counted beforehand."""
    return Stop(PASSED_ON, {
        "dkim_only": "sender_dkim_only", "unavailable": "sender_unchecked",
    }.get(refusal, "sender_unproven"))


def _runs(conn: sqlite3.Connection, user_id: str, kind: str, seconds: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM processed_emails WHERE user_id = ? AND stranger_run = ? "
        "AND task_id IS NOT NULL AND processed_at > datetime('now', ?)",
        (user_id, kind, f"-{seconds} seconds"),
    ).fetchone()[0]


def _sender_over(conn: sqlite3.Connection, user_id: str, sender: str, limit: int) -> bool:
    return limit > 0 and db.count_recent_email_tasks_from_sender(conn, user_id, sender, DAY) >= limit


def first_mail_stop(
    conn: sqlite3.Connection, config: Config, *, user_id: str, sender: str,
    marks: MessageMarks, refusal: str | None,
) -> Stop | None:
    """What stops a stranger's first mail before any model sees it, or None.

    ``refusal`` is why the sender is not proved (`inbound.stranger_refusal`).
    """
    if called_spam(config, marks):
        return Stop(SPAM, "spam")
    if marks.bulk:
        return Stop(BULK, "bulk")
    if refusal is not None:
        return _unproven(refusal)
    return _first_mail_over(conn, config, user_id, sender)


def pattern_mail_stop(
    conn: sqlite3.Connection, config: Config, *, user_id: str, sender: str, marks: MessageMarks,
) -> Stop | None:
    """What stops mail off any thread from a sender who is not proved and whom only
    a pattern on the trust list lets in, or None.

    A forger of ``*@partner.example`` can use a new address for each mail, so no
    limit for one sender stops them. The pattern still answers for the sender and
    for bulk mail, which a user may want read.
    """
    if called_spam(config, marks):
        return Stop(SPAM, "spam")
    return _first_mail_over(conn, config, user_id, sender)


def _first_mail_over(
    conn: sqlite3.Connection, config: Config, user_id: str, sender: str,
) -> Stop | None:
    sched = config.scheduler
    for reason, limit in (("hourly", sched.email_stranger_hourly_limit),
                          ("daily", sched.email_stranger_daily_limit)):
        if limit > 0 and _runs(conn, user_id, FIRST, OVER_LIMIT[reason]) >= limit:
            return Stop(THROTTLED, reason)
    if _sender_over(conn, user_id, sender, sched.email_stranger_sender_daily_limit):
        return Stop(THROTTLED, "sender_daily")
    return None


def is_strangers_thread(
    conn: sqlite3.Connection, room_token: str | None, *, trusted: bool, proven: bool,
) -> bool:
    """Whether later mail counts toward the strangers' daily limit."""
    return bool(room_token) and not (trusted and proven) and db.room_answered_unknown(conn, room_token)


def later_mail_stop(
    conn: sqlite3.Connection, config: Config, *, user_id: str, sender: str,
    room_token: str | None, trusted: bool, refusal: str | None,
) -> Stop | None:
    """What stops mail the account would answer without asking, other than a
    stranger's first, or None. ``room_token`` is the thread's room, if it has one.

    A trusted sender who is not proved gets a stranger's limits for a thread and
    for one sender, and is not stopped for that alone, since the user's own list
    lets that address in. One let in by a pattern alone, off any thread, is
    `pattern_mail_stop`'s.

    A thread nobody let in by themselves (one the account or its user started, with
    an untrusted correspondent) has no limit here.
    """
    sched = config.scheduler
    proven = refusal is None
    strangers = is_strangers_thread(conn, room_token, trusted=trusted, proven=proven)
    if not strangers and not trusted:
        return None
    if refusal is not None and not trusted:
        return _unproven(refusal)
    verified = trusted and proven
    if strangers and 0 < sched.email_stranger_thread_daily_limit <= _runs(conn, user_id, THREAD, DAY):
        return Stop(PASSED_ON, "thread_daily")
    answers = sched.email_trusted_thread_answers if verified else sched.email_stranger_thread_answers
    if room_token and 0 < answers <= db.answers_since_person(conn, room_token):
        return Stop(PASSED_ON, "thread_answers")
    limit = (sched.email_trusted_sender_daily_limit if verified
             else sched.email_stranger_sender_daily_limit)
    if _sender_over(conn, user_id, sender, limit):
        return Stop(PASSED_ON, "sender_daily")
    return None


def answered_writer(conn: sqlite3.Connection, task: db.Task) -> str | None:
    """Who wrote the stranger's mail that ``task`` answers, or None when it answers none.

    The From address on the mail's own row, never Reply-To or the text. The row has to
    say that the account answered a stranger, or that a person had the mail answered: the
    poll also lets an unproved sender through on a thread the account started, and a
    forged From could name anybody there. A `!retry` copy and a keeper's answer have no
    row and take the original's. A subtask has neither, and answers nobody.
    """
    from istota.transport.email.threads import retried_tasks

    if task.source_type != "email":
        return None
    for task_id in retried_tasks(conn, task.id):
        row = conn.execute(
            "SELECT sender_email, stranger_run, released_by FROM processed_emails "
            "WHERE task_id = ? ORDER BY id LIMIT 1", (task_id,),
        ).fetchone()
        if row is not None:
            if row["stranger_run"] is None and row["released_by"] is None:
                return None
            return parseaddr(row["sender_email"] or "")[1].strip().lower() or None
    return None


def classifier_calls_left(conn: sqlite3.Connection, config: Config, user_id: str) -> bool:
    limit = config.scheduler.email_stranger_classifier_daily_limit
    return limit <= 0 or conn.execute(
        "SELECT COUNT(*) FROM processed_emails WHERE user_id = ? AND classifier_answer IS NOT NULL "
        "AND processed_at > datetime('now', ?)", (user_id, f"-{DAY} seconds"),
    ).fetchone()[0] < limit


def sorted_stop(answer: str, *, unmonitored: bool) -> Stop | None:
    """What the first-mail classifier's ``answer`` does. Only a clear ``file``
    leaves nobody told.

    Mail a person should decide about starts a run on an account nobody reads: its
    instructions say what to do, and its people get a note either way. Elsewhere
    the user has the mail in front of them, and it is left alone.
    """
    if answer == stranger_triage.ANSWER or (unmonitored and answer == stranger_triage.PERSON):
        return None
    if answer == stranger_triage.FILE:
        return Stop(NOT_ANSWERED, "file")
    return Stop(PASSED_ON, "person" if answer == stranger_triage.PERSON else "classifier_failed")
