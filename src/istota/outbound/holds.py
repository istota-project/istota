"""The question about a web address that a task was not let open.

It is a kind of the held request that a purchase uses (`relay.requests`), which binds the
answer to the text shown, asks in the user's own room, and parks the task. What is here:
who can be asked, what the question says, what a yes lets through, and the removal of the
address once its task has ended.

A yes is for the task's own row: no subtask, no `!retry` copy and no later turn has it.
No log line, no exception and no title here has an address, a host or a decoded text.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

from istota import db
from istota.confirmations import OUTBOUND_GATE_TEXT, check_preview_delivery, flatten
from istota.credentials.recovery_fill import INTERACTIVE_SOURCE_TYPES
from istota.lib.visible_text import visible_line
from istota.outbound.origin import sent_key
from istota.outbound.url_checks import MAX_URLS_PER_HOST, site_of
from istota.relay import requests
from istota.relay.requests import RequestError
from istota.rooms import scopes
from istota.sandbox.net_guard import normal_host

if TYPE_CHECKING:
    from istota.config import Config

KIND = "outbound_url"
#: In one question, which one answer covers.
MAX_ADDRESSES = 3
#: Of one task, over all its attempts.
MAX_QUESTIONS = 5

#: The statuses in which a question can still be answered, or its answer used.
_LIVE = ("pending", "locked", "running", "pending_confirmation")

_HIDDEN = "private_hidden"
_MANY = "many_requests"
_LONG = "it is unusually long"
#: Why an address was stopped, by check. The classifier is told the same.
WHY = {
    "private_value": "it contains text that this task read",
    _HIDDEN: "it contains text that this task read, in coded form",
    "encoded": "it contains coded data",
    "long_query": _LONG, "long_segment": _LONG, "long_host": _LONG,
    _MANY: f"this task has opened more than {MAX_URLS_PER_HOST} addresses on this site",
}
_MAX_HIDDEN_CHARS = 200
_PERCENT_LAYERS = 3


@dataclass(frozen=True)
class Held:
    """An address nobody was let open."""

    url: str                  # as the tool was about to send it
    checks: tuple[str, ...]   # the ones it failed
    hidden: tuple[str, ...]   # the private text that was found coded, decoded


@dataclass(frozen=True)
class Approved:
    """What the user let this task open."""

    urls: frozenset[str] = frozenset()     # by `origin.sent_key`
    # By `url_checks.site_of`, the ones that may be read on: for `many_requests` alone.
    sites: frozenset[str] = frozenset()

    def allows(self, url: str, checks: Sequence[str]) -> bool:
        return sent_key(url) in self.urls or (set(checks) == {_MANY} and _site(url) in self.sites)


def can_ask(conn: sqlite3.Connection, config: Config, task: db.Task) -> bool:
    """Whether a person is there who wrote this turn and can answer a held task. Raises
    what the reads raise."""
    from istota.mail.support import own_addresses

    return (
        task.source_type in INTERACTIVE_SOURCE_TYPES
        and task.scheduled_job_id is None
        and scopes.turn_author(
            conn, task, own_addresses=own_addresses(config, task.user_id)) == "own"
        and scopes.descends_from_chat(conn, task)
        and not scopes.weak_turn_refused(conn, task)
    )


def ask(
    conn: sqlite3.Connection, config: Config, task: db.Task, held: Sequence[Held],
    request_id: str | None,
) -> str:
    """Store the question about ``held`` and return its id. With ``request_id``, the one
    this attempt stored before, that question is now about all of ``held``.

    Raises `RequestError` where nobody can be asked, and then nothing has changed. The
    caller commits. The question is put when the attempt ends.
    """
    if len(held) > MAX_ADDRESSES:
        raise RequestError("outbound_url_limit")
    preview = compose(config.bot_name, held)
    check_preview_delivery(conn, config, task, preview)
    text = json.dumps([one.url for one in held], ensure_ascii=False)
    # The task is named for `forget`, which may come after its row is deleted.
    destination = {"kind": KIND, "task": task.id, "checks": [list(one.checks) for one in held]}
    with requests.write_transaction(conn):
        current = db.get_task(conn, task.id)
        if current is None or current.attempt_count != task.attempt_count:
            raise RequestError("task_unavailable")
        if request_id is not None:
            requests._replace_held(
                conn, request_id=request_id, task_id=task.id, kind=KIND, text=text,
                preview=preview, destination=destination)
            return request_id
        [asked] = conn.execute(
            "SELECT COUNT(*) FROM whatsapp_skill_requests WHERE origin_task_id = ? AND kind = ?",
            (task.id, KIND)).fetchone()
        if asked >= MAX_QUESTIONS:
            raise RequestError("outbound_url_limit")
        row = requests._store_request(
            conn, actor_user_id=task.user_id, task_id=task.id,
            request_key=f"outbound-{uuid.uuid4().hex}", kind=KIND, recipient_user_id=task.user_id,
            text=text, service_body=preview, template_body=None, provider="outbound",
            binding_fingerprint="", preview=preview, destination=destination)
        return row["id"]


# --- what the question says --------------------------------------------------


def compose(bot_name: str, held: Sequence[Held]) -> str:
    """The question, whole. An address is never cut, and no line of it holds a link:
    Nextcloud opens one that stands in a Talk message, to show a preview of it."""
    bot = flatten(bot_name) or "Istota"
    more = [_plain(_site(one.url)) for one in held if _MANY in one.checks]
    if len(held) == 1:
        opening = (f"{bot} was about to open a web address that may carry something private."
                   " It was not opened.")
        yes = "open this address and go on reading this site" if more else "open exactly this address"
        closing = f"Yes lets this task {yes}. No ends the task without opening it."
    else:
        opening = (f"{bot} was about to open {len(held)} web addresses that may carry something"
                   " private. None of them was opened.")
        reading = f", and go on reading {', '.join(dict.fromkeys(more))}" if more else ""
        closing = (f"Yes lets this task open exactly these addresses{reading}."
                   " No ends the task without opening them.")
    blocks = [opening]
    for number, one in enumerate(held, 1):
        numbered = [f"Address {number} of {len(held)}"] if len(held) > 1 else []
        blocks.append("\n".join([*numbered, *_lines(one)]))
    return "\n\n".join([*blocks, closing])


def _lines(one: Held) -> Iterator[str]:
    yield from address_lines(one.url)
    hidden = ", ".join(one.hidden)
    if hidden:
        cut = hidden[:_MAX_HIDDEN_CHARS] + "…" if len(hidden) > _MAX_HIDDEN_CHARS else hidden
        yield f"Decoded, it contains: {_plain(cut)}"
    failed = [name for name in WHY if name in one.checks and not (name == "encoded" and _HIDDEN in one.checks)]
    yield f"Why it was stopped: {'; '.join(dict.fromkeys(WHY[name] for name in failed))}"


def address_lines(url: str) -> tuple[str, str]:
    """The whole address as a question shows it: decoded, and nothing in it undrawn."""
    site, rest, plain_http = _address(url)
    return (f"Site: {_plain(_decoded(site))}{', over plain http' if plain_http else ''}",
            f"Address on that site: {_plain(_decoded(rest))}")


def _address(url: str) -> tuple[str, str, bool]:
    """The site with what stands before it and its port, the rest, and whether it is not
    encrypted. By the key a yes is matched with, so that the two are one address."""
    scheme, _, tail = sent_key(url).partition("://")
    site = re.split(r"[/?#]", tail, maxsplit=1)[0]
    return site, tail[len(site):], scheme.lower() != "https"


def _site(url: str) -> str:
    """What a yes to reading on is for: `many_requests` counts the hosts of one too."""
    return site_of(normal_host(urlsplit(url).hostname))


_ESCAPES = re.compile(r"(?:%[0-9a-fA-F]{2})+")
_NO_TEXT = re.compile("[\udc80-\udcff]")


def _decoded(text: str) -> str:
    """``text`` with percent encoding undone. An escape of no readable text stays."""
    for _ in range(_PERCENT_LAYERS):
        before, text = text, _ESCAPES.sub(_read, text)
        if text == before:
            break
    return text


def _read(escapes: re.Match[str]) -> str:
    data = bytes.fromhex(escapes[0].replace("%", ""))
    return _NO_TEXT.sub(
        lambda char: f"%{ord(char[0]) - 0xDC00:02X}", data.decode("utf-8", "surrogateescape"))


#: What a chat reads as formatting, and a space that a reader would miss.
_MARKS = re.compile(
    r"[\[\]()`*~<>|\\{}!#\t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]"
    r"|(?<![^\W_])_|_(?![^\W_])|^ | $| (?= )|(?<= ) ")
#: Markdown draws `&copy;` as a sign of its own.
_ENTITY = re.compile(r"&(\w+);")


def _plain(text: str) -> str:
    """``text`` as every chat shows it unchanged, on one line and with no link in it."""
    text = _MARKS.sub(lambda mark: _escaped(mark[0]), _ENTITY.sub(r"&\1%3B", text))
    return visible_line(text.replace("://", ":%2F%2F"))


def _escaped(char: str) -> str:
    return f"%{ord(char):02X}" if char.isascii() else quote(char)


# --- after the answer --------------------------------------------------------


def _approved(conn: sqlite3.Connection, task: db.Task) -> list[tuple[str, str, list[str]]]:
    """The preview a yes was for, and each address in it with its checks. A row that is
    not what the user was shown counts for nothing."""
    found = []
    for row in conn.execute(
        "SELECT text, content_hash, preview, preview_digest, approved_digest, destination "
        "FROM whatsapp_skill_requests WHERE origin_task_id = ? AND requester_user_id = ? "
        "AND recipient_user_id = ? AND kind = ? AND state = 'approved' ORDER BY rowid",
        (task.id, task.user_id, task.user_id, KIND),
    ):
        digest = row["approved_digest"]
        if (row["text"] is None or not digest or digest != row["preview_digest"]
                or digest != requests.text_hash(row["preview"] or "")
                or row["content_hash"] != requests.content_hash(KIND, task.user_id, row["text"])):
            continue
        checks = json.loads(row["destination"])["checks"]
        found += [(row["preview"], url, failed)
                  for url, failed in zip(json.loads(row["text"]), checks, strict=True)]
    return found


def approved(conn: sqlite3.Connection, task: db.Task) -> Approved:
    """What the user has let ``task`` open, in all its questions. Raises what the reads
    raise."""
    found = _approved(conn, task)
    return Approved(
        urls=frozenset(sent_key(url) for _, url, _ in found),
        sites=frozenset(_site(url) for _, url, checks in found if _MANY in checks),
    )


def resume_note(conn: sqlite3.Connection, task: db.Task) -> str | None:
    """What the prompt of the run after a yes says, or None where there was none."""
    urls = list(dict.fromkeys(url for _, url, _ in _approved(conn, task)))
    if not urls:
        return None
    # As JSON where an address could end its line, which is how a tool is called with it.
    written = [url if url == visible_line(url) else json.dumps(url) for url in urls]
    return "\n".join([
        "The user allowed this task to open these addresses. Open them exactly as written,"
        " then finish the request.", "", *written])


def asked_last(conn: sqlite3.Connection, task: db.Task) -> bool:
    """Whether the question that the user last said yes to was one of these."""
    return any(preview == task.confirmation_prompt for preview, _, _ in _approved(conn, task))


def forget(conn: sqlite3.Connection, *, limit: int) -> int:
    """Remove the address from every question whose task has ended, up to ``limit``, and
    say how many there were. The caller commits.

    A question that is still held then has lost its worker, which ended the task and not
    the question, so it is closed first.
    """
    with requests.write_transaction(conn):
        rows = conn.execute(
            "SELECT r.id, r.state, r.preview, r.destination FROM whatsapp_skill_requests r "
            "LEFT JOIN tasks t ON t.id = r.origin_task_id "
            "WHERE r.kind = ? AND r.content_cleared_at IS NULL "
            f"AND (t.id IS NULL OR t.status NOT IN ({', '.join('?' for _ in _LIVE)})) "
            "ORDER BY r.rowid LIMIT ?", (KIND, *_LIVE, limit),
        ).fetchall()
        for row in rows:
            _forget_one(conn, row)
    return len(rows)


def _forget_one(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    from istota.rooms.private_replies import question_key

    if row["state"] == "held":
        conn.execute(
            "UPDATE whatsapp_skill_requests SET state = 'cancelled', error_code = 'task_ended', "
            "closed_at = datetime('now') WHERE id = ?", (row["id"],))
    requests._clear_request_content(conn, row["id"])
    preview = row["preview"]
    task_id = json.loads(row["destination"] or "{}").get("task")
    if not preview or task_id is None:
        return
    conn.execute(
        "UPDATE tasks SET confirmation_prompt = ? WHERE id = ? AND confirmation_prompt = ?",
        (OUTBOUND_GATE_TEXT, task_id, preview))
    conn.execute(
        "UPDATE task_events SET payload = json_set(payload, '$.prompt', ?) WHERE task_id = ? "
        "AND kind IN ('confirmation', 'confirmed') AND json_extract(payload, '$.prompt') = ?",
        (OUTBOUND_GATE_TEXT, task_id, preview))
    private = f"private-confirmation:{task_id}:{question_key(preview)}"
    conn.execute(
        "UPDATE messages SET body = ? WHERE delivery_reference = ?", (OUTBOUND_GATE_TEXT, private))
    # The daemon's copy of a Talk room, where the room's name can stand above the question.
    # The answer of the run after a yes has the same reference as a question asked in place.
    conn.execute(
        "UPDATE talk_messages SET message_text = ? WHERE reference_id IN (?, ?) "
        "AND instr(message_text, ?) > 0",
        (OUTBOUND_GATE_TEXT, private, f"istota:task:{task_id}:result", preview.partition("\n")[0]))
