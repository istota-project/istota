"""Mail an account that answers strangers got and did not answer: who hears of it,
the daily list, and having one answered after all (#1643).

`mail.stranger_limits` decides, and the poll writes the mail's `processed_emails`
row with a reason. Everything here reads those rows. Two notices come of them, both
in the bell of the account, and so of the people it answers to
(`notifications.keepers`):

- **Passed on** (`note_passed_on`): one row for an account, however many mails, kept
  until it is dismissed. It is pushed when it opens and not for each further mail.
- **The daily list** (`write_digests`): what was passed on and what was filed.

On an account nobody reads, each passed-on mail is also a note in its people's room
with an alert of its own, like the note of a mail that had a run (`tell_passed_on`,
#1651). `[scheduler] email_passed_on_hourly_limit` bounds those, counted in the row.

Neither is the confirmation hold, which is cancelled after two hours and asks once
for each mail. A sender and a subject are a stranger's words, so they are in the row
and never in a push.

**"Answer it"** (`request_answer`) marks the row with who asked. The next poll reads
that mail from the mailbox again and runs it past every check (`requested`), and the
row it writes replaces this one. So it works as long as the mailbox has the mail.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from istota import db
from istota.mail import account_log, correspondence, stranger_limits
from istota.notifications.resolvers import _common, task_alert

if TYPE_CHECKING:
    from istota.config import Config
    from istota.notifications.store import RaiseResult
    from istota.rooms.private_replies import PrivateDelivery

logger = logging.getLogger(__name__)

PASSED_ON_KEY = task_alert.MAIL_PASSED_ON
DIGEST_KEY = task_alert.MAIL_DIGEST

PASSED_ON_PUSH = (
    "It was not answered. Ask me which mail was not answered, or open your notifications "
    "in the web app."
)
OVER_LIMIT_BODY = (
    "First mail from people who have not written before is over its {window} limit."
)
OVER_LIMIT_NEXT = (
    "New first mail is answered again once there is room. What came before that is kept, and "
    "answered only if you ask for it: the next daily list names it. Mail on threads that "
    "already exist goes on."
)

#: The push in place of one for each mail, once their notes are at the limit.
MORE_TITLE = "More mail was passed on to you"

#: The mailbox no longer had a mail somebody asked to have answered.
GONE = "gone"

_REASONS = {
    "sender_unproven": "the mail server did not confirm the sender",
    "sender_unchecked": "the mail server's sender check is not set up",
    "sender_dkim_only": "the sender's domain has no DMARC policy",
    "hourly": "over the hourly limit for first mail",
    "daily": "over the daily limit for first mail",
    "sender_hourly": "over the hourly limit for one sender",
    "sender_daily": "over the daily limit for one sender",
    "account_hourly": "over the account's hourly limit",
    "thread_daily": "over the daily limit for later mail on strangers' threads",
    "thread_answers": "the thread has had its limit of answers without a person",
    "person": "a person should decide",
    "classifier_failed": "it could not be sorted",
    "classifier_limit": "over the daily limit for sorting mail",
}
_SECTIONS = (
    (stranger_limits.PASSED_ON, "Passed on to you"),
    (stranger_limits.THROTTLED, "Over a limit"),
    (stranger_limits.NOT_ANSWERED, "Sorted as needing no answer"),
    (stranger_limits.BULK, "Newsletters and lists"),
    (stranger_limits.SPAM, "Marked as spam by the mail server"),
)
_SENDER_CHARS = 120
_SUBJECT_CHARS = 120
_SHOWN = 10
LIST_MAX = 50
# How far back to look where the mailbox keeps its mail for good.
_LOOK_BACK_DAYS = 30


class AnswerRefused(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class FiledMail:
    """One unanswered mail. ``number`` is its ledger row, which people name it by."""

    number: int
    account_id: str
    sender: str
    subject: str
    route: str
    reason: str
    received_at: str


@dataclass(frozen=True)
class Request:
    """A mail somebody asked to have answered."""

    number: int
    account_id: str
    email_id: str
    by: str


_OPEN = (
    "task_id IS NULL AND released_by IS NULL AND no_run_reason IS NOT NULL "
    f"AND no_run_reason <> '{GONE}'"
)


def _days_kept(config: Config) -> int:
    return config.scheduler.email_retention_days


def unanswered(
    conn: sqlite3.Connection, config: Config, account_id: str, *,
    route: str | None = None, from_id: int = 0, until: str | None = None,
    limit: int = LIST_MAX,
) -> tuple[list[FiledMail], int]:
    """The account's unanswered mail that can still be answered, newest first, and
    how many there are in all: a mail bomb is counted and not read."""
    where = (
        f"FROM processed_emails WHERE user_id = ? AND {_OPEN} AND id >= ? "
        "AND processed_at > datetime('now', ?) AND (? IS NULL OR routing_method = ?) "
        "AND (? IS NULL OR processed_at <= ?)"
    )
    values = (account_id, from_id, f"-{_days_kept(config) or _LOOK_BACK_DAYS} days",
              route, route, until, until)
    total = conn.execute(f"SELECT COUNT(*) {where}", values).fetchone()[0]
    rows = conn.execute(
        "SELECT id, sender_email, subject, routing_method, no_run_reason, processed_at "
        f"{where} ORDER BY id DESC LIMIT ?", (*values, limit),
    ).fetchall()
    return [
        FiledMail(
            number=row["id"], account_id=account_id,
            sender=_line(row["sender_email"], _SENDER_CHARS),
            subject=_line(row["subject"], _SUBJECT_CHARS),
            route=row["routing_method"] or "", reason=row["no_run_reason"],
            received_at=row["processed_at"],
        )
        for row in rows
    ], total


def _line(text: str | None, limit: int) -> str:
    """A sender or a subject on one line of bounded length."""
    from istota.mail.support import flatten_prompt_header

    return _common.shortened(flatten_prompt_header(text), limit)


def reason_text(mail: FiledMail) -> str:
    return _REASONS.get(mail.reason, "")


def _lines(mails: list[FiledMail], total: int) -> str:
    """A bounded markdown list, its words shown as they were written."""
    lines = []
    for mail in mails:
        why = f" ({reason_text(mail)})" if reason_text(mail) else ""
        lines.append(
            f"- **{mail.number}** {_common.md_literal(mail.sender) or 'unknown sender'}: "
            f"{_common.md_literal(mail.subject) or 'no subject'}{why}")
    if total > len(mails):
        lines.append(f"- and {total - len(mails)} more")
    return "\n".join(lines)


def _bot(config: Config) -> str:
    return " ".join(str(config.bot_name).split())


def _how_to_answer(config: Config) -> str:
    """What to say to have one answered, and for how long that works."""
    until = (f" That works until a mail is deleted from the mailbox, {_days_kept(config)} days "
             "after it came." if _days_kept(config) > 0 else "")
    return (f"To have one answered, tell {_common.md_literal(_bot(config))} its number, for example "
            f"“answer mail 123”.{until}")


def _row(conn: sqlite3.Connection, account_id: str, key: str) -> tuple[str, dict] | None:
    row = conn.execute(
        "SELECT state, params FROM notifications WHERE user_id = ? AND source = ? AND dedup_key = ?",
        (account_id, task_alert.SOURCE, key),
    ).fetchone()
    return (row["state"], _params(row["params"])) if row is not None else None


def _params(stored: str | None) -> dict:
    try:
        value = json.loads(stored or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def note_passed_on(
    conn: sqlite3.Connection, config: Config, account_id: str, *, number: int | None = None,
    told: dict | None = None,
) -> RaiseResult | None:
    """Put the account's passed-on mail in its one row, in the caller's transaction.

    ``number`` is a mail that was just passed on. Without one the open row is only
    brought up to date, and closed when every mail in it was dealt with. A row
    opened again after it was dismissed lists the mail since then. ``told`` is what
    `tell_passed_on` counts, which the row keeps through every write. With it the row
    owes no push.
    """
    from istota.notifications.store import STATE_OPEN, resolve_notification

    stored = _row(conn, account_id, PASSED_ON_KEY)
    first = number
    if stored is not None and stored[0] == STATE_OPEN:
        kept = stored[1].get("first_id")
        first = kept if type(kept) is int else number
    if first is None:
        return None
    mails, total = unanswered(
        conn, config, account_id, route=stranger_limits.PASSED_ON, from_id=first, limit=_SHOWN)
    if not mails:
        resolve_notification(conn, account_id, task_alert.SOURCE, PASSED_ON_KEY, by="system")
        return None
    return _common.pushing_only(task_alert.write(
        conn, account_id, dedup_key=PASSED_ON_KEY, title="Mail was passed on to you",
        body=f"{total} not answered.\n\n{_lines(mails, total)}\n\n{_how_to_answer(config)}",
        params={"alert_type": "mail_passed_on", "first_id": first,
                **(told if told is not None else _told(stored))},
        push=told is None,
    ), PASSED_ON_PUSH)


def _told(stored: tuple[str, dict] | None) -> dict:
    """What the row counts of the notes written: when each was, and when one last
    said that more were waiting."""
    params = stored[1] if stored is not None else {}
    return {key: params[key] for key in ("notes_at", "more_at") if key in params}


def _within(at: object, window: int, now: float) -> bool:
    return isinstance(at, (int, float)) and 0 <= now - at < window


def tell_passed_on(
    conn: sqlite3.Connection, config: Config, account_id: str, *, number: int, mail_key: str,
    sender: str, subject: str, text: str, reason: str,
) -> tuple[PrivateDelivery, str] | None:
    """`note_passed_on` for an account nobody reads: the note for its people, the
    alert and the log entry as well. For `private_replies.send_private`.

    ``mail_key`` is the mail's UIDVALIDITY and UID. ``number`` is only what people
    call it: the ledger gives it out again once it is empty.
    """
    from istota.notifications import keepers
    from istota.rooms import private_replies

    why = _REASONS[reason]
    stored = _row(conn, account_id, PASSED_ON_KEY)
    if account_log.has_passed_on(conn, account_id, mail_key):
        # The same mail read again, after the ledger lost it.
        note_passed_on(conn, config, account_id, number=number, told=_told(stored))
        return None
    account_log.queue_passed_on(
        conn, config, account_id, mail_key=mail_key, sender=sender, subject=subject, why=why)
    reference = f"{private_replies.NOTE_PREFIX}mail:{mail_key}"
    now = time.time()
    told = _told(stored)
    limit = config.scheduler.email_passed_on_hourly_limit
    written = [at for at in told.get("notes_at") or () if _within(at, stranger_limits.HOUR, now)]
    title = None
    if limit <= 0 or len(written) < limit:
        told["notes_at"] = [*written, int(now)] if limit > 0 else []
        delivery, body = private_replies.post_unanswered(
            conn, config, account_id, reference=reference, sender=_line(sender, _SENDER_CHARS),
            subject=_line(subject, _SUBJECT_CHARS), why=why, text=text,
            next_step=lambda shown: f"To have it answered, tell {shown(_bot(config))} “answer mail {number}”.")
    elif not _within(told.get("more_at"), stranger_limits.HOUR, now):
        told["more_at"] = int(now)
        title = MORE_TITLE
        delivery, body = private_replies.post_to_keepers(
            conn, config, account_id, reference=f"{reference}:more",
            write=lambda shown: (
                f"**More mail to {shown(keepers.account_label(config, account_id))} was not answered.**\n\n"
                f"There is a limit of {limit} of these notes in an hour. The rest are in your "
                f"notifications and in the daily list, or ask {shown(_bot(config))} which mail was not "
                "answered."))
    else:
        note_passed_on(conn, config, account_id, number=number, told=told)
        return None
    result = note_passed_on(conn, config, account_id, number=number, told=told)
    return private_replies.with_alert(conn, delivery, result, title=title), body


def note_over_limit(
    conn: sqlite3.Connection, account_id: str, reason: str, *, push: bool = True,
) -> RaiseResult | None:
    """Tell the account once per window that first mail is over its limit. The row
    itself says when it was written, so a restart does not tell it again."""
    window = stranger_limits.OVER_LIMIT[reason]
    key = task_alert.throttle_key(f"strangers-{reason}")
    stored = _row(conn, account_id, key)
    at = stored[1].get("at") if stored is not None else None
    if isinstance(at, (int, float)) and time.time() - at < window:
        return None
    return task_alert.write(
        conn, account_id, dedup_key=key, title="First mail is over its limit",
        body=f"{OVER_LIMIT_BODY.format(window=reason)} {OVER_LIMIT_NEXT}",
        params={"alert_type": "throttle", "at": int(time.time())}, push=push,
    )


def tell_over_limit(
    conn: sqlite3.Connection, config: Config, account_id: str, *, reason: str, mail_key: str,
) -> tuple[PrivateDelivery, str] | None:
    """`note_over_limit` for an account nobody reads, in its people's room as well."""
    from istota.notifications import keepers
    from istota.rooms import private_replies

    result = note_over_limit(conn, account_id, reason, push=False)
    if result is None:
        return None
    _, total = unanswered(conn, config, account_id, route=stranger_limits.THROTTLED, limit=1)
    delivery, body = private_replies.post_to_keepers(
        conn, config, account_id, reference=f"{private_replies.NOTE_PREFIX}mail:{mail_key}:over-limit",
        write=lambda shown: (
            f"**Not answered:** first mail to {shown(keepers.account_label(config, account_id))} from "
            f"people who have not written before is over its {reason} limit.\n\n{OVER_LIMIT_NEXT}\n\n"
            f"Mail over a limit with no answer so far: {total}."))
    return private_replies.with_alert(conn, delivery, result), body


def _zone(config: Config, account_id: str, conn: sqlite3.Connection) -> ZoneInfo:
    from istota.lib.timezones import is_valid_timezone

    name = config.resolve_user_timezone(account_id, conn=conn)
    return ZoneInfo(name if is_valid_timezone(name) else "UTC")


def write_digest(
    conn: sqlite3.Connection, config: Config, account_id: str, now: datetime,
) -> RaiseResult | None:
    """The account's list for today, once its hour has come and there is something
    to list. Each mail is listed on one day only."""
    local = now.astimezone(_zone(config, account_id, conn))
    due = local.replace(hour=config.email.filed_mail_digest_hour, minute=0, second=0, microsecond=0)
    key = f"{DIGEST_KEY}{local.date().isoformat()}"
    if local < due or _row(conn, account_id, key) is not None:
        return None
    last = conn.execute(
        "SELECT params FROM notifications WHERE user_id = ? AND source = ? "
        "AND substr(dedup_key, 1, ?) = ? ORDER BY id DESC LIMIT 1",
        (account_id, task_alert.SOURCE, len(DIGEST_KEY), DIGEST_KEY),
    ).fetchone()
    last_id = _params(last["params"]).get("last_id") if last is not None else None
    sections, newest, passed, total = [], 0, 0, 0
    for route, heading in _SECTIONS:
        mails, count = unanswered(
            conn, config, account_id, route=route, limit=_SHOWN,
            from_id=last_id + 1 if type(last_id) is int else 0,
            until=due.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
        if not mails:
            continue
        sections.append(f"**{heading}: {count}**\n\n{_lines(mails, count)}")
        newest = max(newest, mails[0].number)
        total += count
        passed += count if route == stranger_limits.PASSED_ON else 0
    if not sections:
        return None
    return _common.pushing_only(task_alert.write(
        conn, account_id, dedup_key=key, title="Mail that was not answered", severity="info",
        body="\n\n".join([*sections, _how_to_answer(config)]),
        params={"alert_type": "mail_digest", "last_id": newest},
    ), f"{passed} passed on to you, {total - passed} filed. Ask me to list them, or open "
       "your notifications in the web app.")


def write_digests(config: Config, now: datetime | None = None) -> None:
    """Every due daily list, each account in a transaction of its own. Never raises."""
    from istota.notifications.store import deliver_pending

    now = now or datetime.now(timezone.utc)
    for account_id in list(config.users):
        try:
            if not correspondence.answers_unknown_senders(config, account_id):
                continue
            with db.get_db(config.db_path) as conn:
                result = write_digest(conn, config, account_id, now)
            if result is not None:
                deliver_pending(config, [result])
        except Exception as exc:  # noqa: BLE001 — one account does not cost the rest
            logger.warning("No daily mail list for %s: %s", account_id, type(exc).__name__)


def listing(
    conn: sqlite3.Connection, config: Config, actor_id: str,
) -> tuple[list[FiledMail], int]:
    """What ``actor_id`` can have answered, and how many there are: their own
    account's mail and that of the accounts that answer to them."""
    from istota.notifications import keepers

    accounts = [actor_id, *keepers.accounts_kept_by(conn, config, actor_id)]
    mails: list[FiledMail] = []
    total = 0
    for account in accounts:
        newest, count = unanswered(conn, config, account)
        mails.extend(newest)
        total += count
    return mails, total


def request_answer(
    conn: sqlite3.Connection, config: Config, *, actor_id: str, number: int,
) -> dict:
    """Have mail ``number`` answered on the next poll, in one transaction. The
    caller has proved that the turn is ``actor_id``'s own."""
    from istota.notifications import keepers
    from istota.rooms.veto import is_vetoed

    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        "SELECT user_id, task_id, released_by, no_run_reason, thread_id, uidvalidity, sender_email, "
        "processed_at FROM processed_emails WHERE id = ?", (number,),
    ).fetchone()
    if row is None or not keepers.permits(conn, config, actor_id, row["user_id"] or ""):
        raise AnswerRefused("mail_not_found", "No unanswered mail has this number.")
    if row["released_by"]:
        raise AnswerRefused("already_asked", "Somebody already asked to have this mail answered.")
    if row["no_run_reason"] is None:
        raise AnswerRefused("mail_not_found", "No unanswered mail has this number.")
    received = datetime.fromisoformat(row["processed_at"]).replace(tzinfo=timezone.utc)
    kept = _days_kept(config)
    cursor = db.get_email_poll_cursor(conn, config.email.poll_folder)
    if (row["no_run_reason"] == GONE or (cursor is not None and cursor[0] != row["uidvalidity"])
            or (kept > 0 and datetime.now(timezone.utc) - received >= timedelta(days=kept))):
        raise AnswerRefused("mail_deleted", "This mail is no longer in the mailbox.")
    if row["thread_id"] and is_vetoed(conn, row["thread_id"]):
        raise AnswerRefused("room_switched_off", "The bot is switched off on this mail's thread.")
    conn.execute("UPDATE processed_emails SET released_by = ? WHERE id = ?", (actor_id, number))
    note_passed_on(conn, config, row["user_id"])
    logger.info("Mail %d of %s is to be answered, asked by %s", number, row["user_id"], actor_id)
    return {"status": "ok", "queued": True, "number": number,
            "next": "The mail is read again within a few minutes and then answered. Say that it is "
                    "going to be answered, not that it was."}


def requested(conn: sqlite3.Connection, uidvalidity: int) -> dict[str, Request]:
    """The mails somebody asked to have answered, by UID."""
    return {
        str(row["email_id"]): Request(
            number=row["id"], account_id=row["user_id"], email_id=str(row["email_id"]),
            by=row["released_by"],
        )
        for row in conn.execute(
            "SELECT id, email_id, user_id, released_by FROM processed_emails "
            "WHERE uidvalidity = ? AND released_by IS NOT NULL AND task_id IS NULL "
            "AND user_id IS NOT NULL ORDER BY id LIMIT ?", (uidvalidity, LIST_MAX),
        )
    }


def settle_requests(
    conn: sqlite3.Connection, requests: list[Request], uidvalidity: int, found: set[str],
) -> list[RaiseResult | None]:
    """Close each of this poll's requests that ended with no run, and tell the
    account. ``found`` are the UIDs the mailbox still had. One that failed and is
    to be tried again keeps its row and is left alone. A request for a mail of an
    earlier UIDVALIDITY is closed as well, since its UID names nothing any more."""
    told = []
    earlier = conn.execute(
        "SELECT id, user_id FROM processed_emails WHERE uidvalidity <> ? "
        "AND released_by IS NOT NULL AND task_id IS NULL AND user_id IS NOT NULL",
        (uidvalidity,),
    ).fetchall() if uidvalidity else ()
    for row in earlier:
        told.append(_close_request(conn, row["id"], row["user_id"], row["id"]))
    for request in requests:
        row = conn.execute(
            "SELECT id, task_id, released_by FROM processed_emails "
            "WHERE uidvalidity = ? AND email_id = ?", (uidvalidity, request.email_id),
        ).fetchone()
        if row is not None and (row["task_id"] is not None or (
                row["released_by"] and request.email_id in found)):
            continue
        told.append(_close_request(
            conn, request.number, request.account_id,
            row["id"] if row is not None and row["released_by"] else None))
    return told


def _close_request(
    conn: sqlite3.Connection, number: int, account_id: str, row_id: int | None,
) -> RaiseResult | None:
    if row_id is not None:
        conn.execute(
            "UPDATE processed_emails SET released_by = NULL, no_run_reason = ? WHERE id = ?",
            (GONE, row_id))
    return task_alert.write(
        conn, account_id, dedup_key=f"mail-not-answered:{number}",
        title=f"Mail {number} could not be answered",
        body="It is no longer in the mailbox, or it could not be read there.",
        params={"alert_type": "mail_not_answered"},
    )
