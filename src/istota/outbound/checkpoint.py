"""The daemon's side of the outbound checkpoint: one `Checkpoint` per task attempt.

Every sender asks it before anything leaves and tells it afterwards how much went.
It records, and its policy decides: `allow_all`, or what `url_policy.for_task` makes.

It keeps what it learns in memory and writes once, in `close`, so an `ask` never
waits for the database. A daemon that is killed loses the rows of what was running.
What the model called and what came back reach it as the brains' `ToolObserver`, and what
a skill command printed from the proxy that ran it.
Nothing here raises into a sender: a failure inside is `client.on_failure`, one
WARNING per attempt that names no destination, and an `incomplete` row for the path.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from istota import db
from istota.outbound import client, evidence, origin, recipients, rules, store, url_checks
from istota.outbound.client import Outgoing, Verdict
from istota.outbound.paths import PATHS
from istota.rooms.site_rules import SiteRules
from istota.sandbox.net_guard import is_own_host, resolved_name
from istota.sandbox.unix_server import UnixSocketServer
from istota.webui.origin import own_hosts

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

#: Nothing binds the socket into a sandbox, so only the daemon's own programs connect.
SOCKET_MODE = 0o600
MAX_CONNECTIONS = 64
REQUEST_DEADLINE_SECONDS = 5
#: For `close`. A record is not worth the usual half minute at the end of a task.
BUSY_TIMEOUT_MS = 5000
#: For the user's words, read while the task waits to start.
READ_TIMEOUT_MS = 1000
_MAX_UNKNOWN_PATH_CHARS = 40
#: Far above any size, and still a SQLite integer after a million of them.
_MAX_INT = 2**42

#: How WebFetch begins an answer. The rest of the line, and all after it, is a server's
#: to write, but the host stands before any of that.
_FETCHED = "Fetched: "
_FETCHED_HOST = re.compile(r"https?://[^/?#\s\\]+", re.IGNORECASE)

_ASK_FIELDS = {
    "path": str, "destination": str, "port": int, "url": str, "text": str,
    "redirect": bool, "cleared": bool, "names": list, "url_length": int, "text_length": int,
}
_DONE_FIELDS = {
    "path": str, "destination": str, "port": int, "bytes_sent": int, "bytes_received": int,
    "refused": bool, "other_key": bool, "given_urls": list, "given_text": str,
}


@dataclass(frozen=True)
class Facts:
    """What the checkpoint worked out about one send, for the policy."""

    named_by: str | None = None    # user | content | model, None when not known
    composed: bool = False         # the model made the URL up
    checks: tuple[str, ...] = ()   # the URL checks it fails
    read_whole: bool = True        # False: the URL has more in it than was looked at
    hidden: tuple[str, ...] = ()   # the private text that was found coded, decoded
    request: str = ""              # the user's own words of this turn, or nobody's


Policy = Callable[[Outgoing, Facts], Verdict]


def allow_all(out: Outgoing, facts: Facts) -> Verdict:
    return Verdict(True)


class Checkpoint:
    """Made by `task_env`, and by `for_finished_task` without a socket.

    The caller calls `start` before the proxies, and `close` once they have stopped,
    on every way out. ``finished`` is for a send after the attempt: what its tools read
    is gone by then, so a destination nobody is known to have named stays not known.
    ``hold_seconds`` is `url_policy.hold_seconds`, for the senders: above 0, an address
    without a verdict is refused. ``site_rules`` are the sites an admin blocked for this
    task, which are refused whatever becomes of the record. ``record`` false answers from
    them alone: it reads nothing of the task's, asks no policy and leaves no row.
    ``allowed`` are the plain names of the grants in force for an unlimited task. An address
    of one is checked for a coded private value alone, and sending there is no finding.
    """

    def __init__(
        self, config: Config, task: db.Task, *,
        socket_path: Path | None = None, policy: Policy = allow_all, hold_seconds: float = 0.0,
        finished: bool = False, site_rules: SiteRules = SiteRules(), record: bool = True,
        allowed: frozenset[str] = frozenset(),
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.task = task
        self.socket_path = socket_path
        self.policy = policy
        self.hold_seconds = hold_seconds
        self.site_rules = site_rules
        self.record = record
        self.allowed = allowed
        self._lock = threading.Lock()
        self._rows: dict[tuple[str, str, str | None], store.Row] = {}
        # Whose transcripts a hit keeps. None is the newest attempt that left any.
        self._attempt = None if finished else task.attempt_count + 1
        # A host in no result and no argument was put together by something the model ran.
        self._unseen = None if finished else origin.MODEL
        self._origins: origin.Origins | None = None
        self._loading = threading.Lock()
        # Who named each destination, from the first contact of any attempt.
        self._settled: dict[str, str] = {}
        # The hosts WebFetch asked about, and what each host was asked for with a URL.
        self._fetched: set[str] = set()
        self._urls: dict[str, set[int]] = {}
        # And the hosts of each site that were asked for one.
        self._hosts: dict[str, set[str]] = {}
        self._pieces: url_checks.Pieces = {}
        self._clock = clock
        self._refusals = rules.RefusalWindow()
        self._closed = False
        self._warned = False
        self._server = None if socket_path is None else UnixSocketServer(
            socket_path, self._serve, name="outbound-checkpoint", label="Outbound checkpoint",
            socket_mode=SOCKET_MODE, logger=logger, max_connections=MAX_CONNECTIONS,
        )

    @property
    def strict(self) -> bool:
        """Whether a sender that gets no answer may contact no site. From the blocks, and
        never from the policy, which a limited task does not have."""
        return bool(self.site_rules.blocked)

    def sender_env(self) -> dict[str, str]:
        """What a skill command has to be given to ask this checkpoint. Never the model."""
        env = {client.SOCKET_VAR: str(self.socket_path or ""), client.HOLD_VAR: str(self.hold_seconds)}
        if self.strict:
            env[client.STRICT_VAR] = "1"
        return env

    def start(self) -> None:
        """Read the user's words and serve the socket. Without either the task runs all
        the same, but where there are blocks it then reaches no site."""
        if self.record:
            self._known()
        if self._server is None:
            return
        try:
            self._server.start()
        except Exception as exc:  # noqa: BLE001 - recording never decides
            self._warn("socket", exc)

    def ask(self, out: Outgoing) -> Verdict:
        # Not under the `try` below: there a failure is a yes.
        if self._is_blocked(out):
            self._count_blocked(out)
            return Verdict(False, client.BLOCKED)
        if not self.record:
            return Verdict(True)
        try:
            _listed(out.path)
            if out.path == "skill" and is_own_host(out.destination, own_hosts(self.config)):
                return Verdict(True)
            facts = self._facts(out)
            verdict = self.policy(out, facts)
            origins = self._known()
            with self._lock:
                written = _written(out.path, out.destination, out.port)
                row = self._row(out.path, written)
                # A given URL can fail `many_requests`, so this can pass `composed`. A
                # refused one counts too, or the numbers would depend on the mode.
                row.would_stop += bool(facts.checks)
                for name in facts.checks:
                    row.checks[name] = row.checks.get(name, 0) + 1
                if not verdict.allowed:
                    row.refusals += 1
                    row.held += verdict.reason == client.HELD
                    row.stopped += verdict.reason == client.STOPPED
                    self._refusals.add(_host(out.path, out.destination), self._clock())
                    return verdict
                if row.note is None:
                    row.named_by = row.named_by or facts.named_by
                    if row.named_by is not None:
                        self._settled.setdefault(written, row.named_by)
                    if row.count == 0:
                        row.read_first = sorted(origins.kinds)
                row.count += 1
                row.cleared += verdict.reason == client.CLEARED
                row.composed += facts.composed
                if out.url or out.text:
                    size = _size(out.url, out.url_length) if facts.composed else 0
                    row.bytes_sent = (row.bytes_sent or 0) + size + _size(out.text, out.text_length)
            return verdict
        except Exception as exc:  # noqa: BLE001 - whatever it is, there is no verdict
            self._failed(out.path, exc)
            return client.on_failure(out, hold=self.hold_seconds > 0)

    def _is_blocked(self, out: Outgoing) -> bool:
        """Whether an admin blocked the site, or there are blocks and nobody can say."""
        if not self.site_rules.blocked or out.path not in client.BLOCKABLE_PATHS:
            return False
        try:
            if out.path == "skill" and is_own_host(out.destination, own_hosts(self.config)):
                return False
            # A sender cuts a longer one off, and its end is what a block is compared with.
            return (len(out.destination) >= client.MAX_DESTINATION_CHARS
                    or self.site_rules.blocks(out.destination))
        except Exception as exc:  # noqa: BLE001 - what was not compared is not opened
            self._warn(out.path, exc)
            return True

    def _count_blocked(self, out: Outgoing) -> None:
        try:
            with self._lock:
                row = self._row(out.path, _written(out.path, out.destination, out.port))
                row.refusals += 1
                row.blocked += 1
                self._refusals.add(_host(out.path, out.destination), self._clock())
        except Exception as exc:  # noqa: BLE001 - it is blocked all the same
            self._failed(out.path, exc)

    def done(
        self, path: str, destination: str, *, port: int = 443,
        bytes_sent: int | None = None, bytes_received: int | None = None,
        refused: bool = False, other_key: bool = False,
        given_urls: Iterable[str] = (), given_text: str = "",
        blocked: bool = False, unlisted: bool = False,
    ) -> None:
        """``blocked`` and ``unlisted`` say why the proxy ``refused``: an admin's block, or
        its own list."""
        if not self.record:
            return
        try:
            _listed(path)
            with self._lock:
                row = self._row(path, _written(path, destination, port))
                if bytes_sent is not None:
                    row.bytes_sent = (row.bytes_sent or 0) + bytes_sent
                if bytes_received is not None:
                    row.bytes_received = (row.bytes_received or 0) + bytes_received
                if refused:
                    row.refusals += 1
                    row.blocked += blocked
                    row.unlisted += unlisted
                    self._refusals.add(_host(path, destination), self._clock())
                row.other_keys += other_key
            if given_urls or given_text:
                origins = self._known()
                with self._lock:
                    origins.outside("\n".join(given_urls))
                    origins.page(given_text)
        except Exception as exc:  # noqa: BLE001 - recording never decides
            self._failed(path, exc)

    def user_said(self, text: str) -> None:
        """A note the user sent to the running task."""
        self._observe(lambda origins: origins.user_said(text))

    def remembered(self, text: str) -> None:
        """Memory that stands in the prompt of this attempt."""
        self._observe(lambda origins: origins.remembered(text))

    def skill_started(self, argv: Sequence[str]) -> None:
        """The arguments a skill command really has. Call it before the command runs, which
        reports itself what stood on a page."""
        self._observe(lambda origins: origins.called(argv))

    def skill_printed(self, stdout: str, *, every_url: bool = False) -> None:
        """What a skill command printed. Call it before its caller gets the output."""
        self._observe(lambda origins: origins.skill_printed(stdout, every_url=every_url))

    def called(self, name: str, args: object) -> None:
        self._observe(lambda origins: origins.called(args))

    def returned(self, name: str, text: str) -> None:
        self._observe(lambda origins: origins.returned(name, text))
        if name == "WebFetch" and text.startswith(_FETCHED):
            self._observe(lambda _origins: self._mark_unasked(text))

    def _mark_unasked(self, text: str) -> None:
        """Mark the path if this answer is from a host nobody asked about. The caller
        holds the lock."""
        found = _FETCHED_HOST.match(text, len(_FETCHED))
        if found is None or resolved_name(urlsplit(found[0]).hostname) not in self._fetched:
            self._row("web_fetch", store.ANY, store.NOTE_INCOMPLETE)

    def _observe(self, note: Callable[[origin.Origins], None]) -> None:
        try:
            origins = self._known()
            with self._lock:
                note(origins)
        except Exception as exc:  # noqa: BLE001 - recording never decides
            self._warn("observer", exc)

    def close(self) -> None:
        """Stop the socket, write the rows, ask the rules about them and drop them. Where a
        rule hit, keep the transcript, once the transaction is over. Never raises. On a
        connection of its own, since this follows the task on every way out."""
        try:
            if self._server is not None:
                self._server.stop()
            with self._lock:
                self._closed = True
                rows, self._rows = list(self._rows.values()), {}
                self._origins = origin.Origins()
                refusals = self._refusals.peak
            if not rows or not self.record:
                return
            if not db.database_present(self.config.db_path):
                raise FileNotFoundError("no database")
            with db.get_db(self.config.db_path, busy_timeout_ms=BUSY_TIMEOUT_MS) as conn:
                hit = self._find(conn, store.write(conn, self.task, rows), refusals)
            if hit:
                evidence.keep(self.config, self.task, attempt=self._attempt)
        except Exception as exc:  # noqa: BLE001 - recording never decides
            logger.warning("outbound_record_failed task=%s: %s", self.task.id, type(exc).__name__)

    def _find(
        self, conn: sqlite3.Connection, changes: list[store.Change], refusals: rules.Refusals,
    ) -> bool:
        """Turn what the rules hit into findings, in the transaction of the rows, so that
        two tasks that end together see each other's. A failure here costs the findings
        and leaves the rows. Whether there was a hit."""
        user, now = self.task.user_id, db.iso_utc_now()
        conn.execute("SAVEPOINT outbound_findings")
        try:
            sends = {hit.destination for hit in rules.unasked_sends(changes)}
            # Or one public link that was wanted would clear every later one.
            known = store.known(conn, user, self.task.id, sends - recipients.NO_ONE)
            # An allow says nothing of a finding closed as expected, so `still_expected`
            # below has `known` alone.
            hits = self._but_the_answer(conn, rules.evaluate(changes, known | self.allowed, refusals))
            raised = [store.add_hit(conn, user, self.task.id, hit, now) for hit in hits]
            store.still_expected(conn, user, known, now)
            self._tell(conn, [found.finding_id for found in raised if found is not None])
        except Exception as exc:  # noqa: BLE001 - see the docstring
            hits = []
            conn.execute("ROLLBACK TO SAVEPOINT outbound_findings")
            logger.warning("outbound_rules_failed task=%s: %s", self.task.id, type(exc).__name__)
        conn.execute("RELEASE SAVEPOINT outbound_findings")
        return bool(hits)

    def _but_the_answer(self, conn: sqlite3.Connection, hits: list[rules.Hit]) -> list[rules.Hit]:
        """``hits`` without the mail to the stranger whose mail this task answers. Not by
        way of `known`, which holds for every path and would clear a share with them too."""
        if not any(_is_unasked_mail(hit) for hit in hits):
            return hits
        try:
            from istota.mail.stranger_limits import answered_writer

            writer = answered_writer(conn, self.task)
        except Exception as exc:  # noqa: BLE001 - not known to be the answer, so it is a finding
            self._warn("mail", exc)
            return hits
        return [hit for hit in hits if not _is_unasked_mail(hit) or hit.destination != writer]

    def _tell(self, conn: sqlite3.Connection, finding_ids: list[int]) -> None:
        """Notify the admins, in the findings' transaction. A failure costs that alone."""
        from istota.notifications.resolvers import traffic_finding

        try:
            traffic_finding.tell(conn, self.config, self.task.user_id, finding_ids)
        except Exception as exc:  # noqa: BLE001 - recording never decides
            logger.warning("outbound_tell_failed task=%s: %s", self.task.id, type(exc).__name__)

    def _facts(self, out: Outgoing) -> Facts:
        origins = self._known()
        with self._lock:
            named = self._settled.get(_written(out.path, out.destination, out.port))
            if named is None:
                if out.cleared:
                    named = origin.USER
                elif out.path == "mail":
                    named = origins.addressed_by(out.destination)
                elif out.path == "share":
                    named = origins.given_to(out.destination, out.names)
                else:
                    named = origins.named_by(out.destination, out.port, redirect=out.redirect)
            # A redirect can carry on only what the first request sent.
            composed = bool(out.url) and not out.redirect and origins.is_composed(out.url)
            urls_to_host, hosts_of_site = self._count_url(out)
            if named == origin.USER:
                # As many as it takes on a site the user named.
                urls_to_host = hosts_of_site = 0
            # Before the verdict, so that a refused URL stays one of the pieces. They are
            # joined as `check` asks for them, which is without the lock.
            joined = url_checks.pieces_joined(self._pieces, out.url) if composed else ()
            texts = tuple(origins.texts) if composed or out.text else ()
            request = origins.request

        def known() -> list[str]:
            with self._lock:
                return [*origins.user_texts, *origins.given_urls()]

        # A search of all the private text holds up no other sender.
        checked = url_checks.check(
            out.url if composed else "", out.text,
            private=[text for text, on_page in texts if not on_page], known=known,
            from_page=lambda value: origin.first_on_page(texts, value),
            urls_to_host=urls_to_host, hosts_of_site=hosts_of_site,
            joined=joined, cut=composed and out.url_length is not None,
        )
        # A skill command takes most of its hosts from settings, not from the model, and a
        # bare name is not looked for in what the model read and wrote.
        unseen = None if out.path in ("skill", "share") else self._unseen
        return Facts(
            named_by=named or unseen, composed=composed, checks=self._checks_that_count(out, checked),
            read_whole=checked.read_whole, hidden=checked.hidden, request=request,
        )

    def _checks_that_count(self, out: Outgoing, checked: url_checks.Checked) -> tuple[str, ...]:
        """The checks that ``out`` fails, fewer for an address of an allowed site. Here and
        not in the policy, so that `record` counts what `hold` would stop. Typed text and an
        address that was not read whole keep them all: nobody can say what is in those."""
        if (
            not out.url or out.text or not checked.read_whole
            or out.port != 443 or resolved_name(out.destination) not in self.allowed
        ):
            return checked.failed
        return tuple(name for name in checked.failed if name == "private_hidden")

    def _count_url(self, out: Outgoing) -> tuple[int, int]:
        """How many different URLs went to this host, and how many hosts of its site were
        asked for one, this one included. Counted before the verdict, so that calls side by
        side see each other. A redirect is no choice of the task's. The caller holds the lock."""
        host = resolved_name(out.destination)
        if out.path == "web_fetch":
            self._fetched.add(host)
        if not out.url or out.redirect:
            return 0, 0
        urls = self._urls.setdefault(host, set())
        # One past the limit says it all.
        if len(urls) <= url_checks.MAX_URLS_PER_HOST:
            urls.add(hash(origin.sent_key(out.url)))
        hosts = self._hosts.setdefault(url_checks.site_of(host), set())
        if len(hosts) <= url_checks.MAX_URLS_PER_HOST:
            hosts.add(host)
        return len(urls), len(hosts)

    def _known(self) -> origin.Origins:
        """What is known about the task, read once. A database that cannot be read costs
        the user's words, and then nothing counts as named by them."""
        with self._loading:
            if self._origins is None:
                self._origins = origin.Origins()
                try:
                    if not db.database_present(self.config.db_path):
                        return self._origins
                    with db.get_db(self.config.db_path, busy_timeout_ms=READ_TIMEOUT_MS) as conn:
                        self._settled = store.named(conn, self.task.id)
                        self._origins = origin.load(conn, self.config, self.task)
                except Exception as exc:  # noqa: BLE001 - recording never decides
                    self._warn("origin", exc)
            return self._origins

    def _row(self, path: str, destination: str, note: str | None = None) -> store.Row:
        """The attempt's row, made if need be. The caller holds the lock."""
        now = db.iso_utc_now()
        row = self._rows.get((path, destination, note))
        if row is None and note is None:
            used = sum(1 for key in self._rows if key[0] == path and key[2] is None)
            if used >= store.MAX_DESTINATIONS:
                return self._row(path, store.ANY, store.NOTE_CUT)
        if row is None:
            row = store.Row(path, destination, note=note, first_seen=now)
            if not self._closed:
                self._rows[path, destination, note] = row
        row.last_seen = now
        return row

    def _failed(self, path: str, exc: Exception) -> None:
        path = path if path in PATHS else path[:_MAX_UNKNOWN_PATH_CHARS]
        self._warn(path, exc)
        with self._lock:
            self._row(path, store.ANY, store.NOTE_INCOMPLETE)

    def _warn(self, path: str, exc: Exception) -> None:
        if not self._warned:
            self._warned = True
            logger.warning(
                "outbound_checkpoint_unavailable task=%s path=%s: %s",
                self.task.id, path, type(exc).__name__,
            )

    def _serve(self, conn: socket.socket) -> None:
        """One request, one answer. A request it cannot read gets none, which the
        client takes as `on_failure`."""
        with conn:
            try:
                deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
                answer = self._answer(json.loads(client.read_line(conn, deadline)))
                conn.sendall(json.dumps(answer).encode("ascii") + b"\n")
            except Exception as exc:  # noqa: BLE001 - recording never decides
                self._warn("socket", exc)

    def _answer(self, message: dict[str, Any]) -> dict[str, Any]:
        path = message.get("path")
        try:
            op = message.pop("op")
            if op == "ask":
                fields = _checked(message, _ASK_FIELDS)
                fields["names"] = tuple(fields.get("names", ()))
                verdict = self.ask(Outgoing(**fields))
                return {"allowed": verdict.allowed, "reason": verdict.reason}
            if op == "done":
                self.done(**_checked(message, _DONE_FIELDS))
                return {}
            raise ValueError("no such request")
        except Exception as exc:
            if isinstance(path, str):
                self._failed(path, exc)
            raise


def socket_path(task: db.Task) -> Path:
    """Where the checkpoint of ``task`` listens, which runs once at a time."""
    return Path(tempfile.gettempdir()) / f"istota-out-{os.getpid()}-{task.id}.sock"


def _is_unasked_mail(hit: rules.Hit) -> bool:
    return hit.rule == rules.UNASKED_SEND and hit.path == "mail"


def _listed(path: str) -> None:
    if path not in PATHS:
        raise LookupError("not in PATHS")


def _size(sent: str, length: int | None) -> int:
    """``length`` is the client's, for what it had to cut."""
    return len(sent.encode("utf-8", "surrogatepass")) if length is None else length


def _written(path: str, destination: str, port: int) -> str:
    """The destination as a row holds it: a mail address, who receives a share, the host,
    or `host:port`."""
    if path in ("mail", "share"):
        name = destination.strip().lower()
    else:
        name = resolved_name(destination)
        if port != 443:
            name = f"[{name}]:{port}" if ":" in name else f"{name}:{port}"
    if not name:
        raise ValueError("no destination")
    return name[:client.MAX_DESTINATION_CHARS]


def _host(path: str, destination: str) -> str:
    """What a refusal counts as a host: without a port, of a mail its server's name, and
    of a share its recipient."""
    if path == "share":
        return destination.strip().lower()
    return resolved_name(destination.rpartition("@")[2] if path == "mail" else destination)


def _checked(message: dict[str, Any], fields: dict[str, type]) -> dict[str, Any]:
    """``message`` if every value has the type its field takes, counts in range."""
    for name, value in message.items():
        if type(value) is not fields.get(name):
            raise TypeError("not a field, or not its type")
        if type(value) is int and not 0 <= value <= _MAX_INT:
            raise ValueError("out of range")
        if type(value) is list and not all(type(item) is str for item in value):
            raise TypeError("not a list of text")
    return message


def for_finished_task(
    config: Config, task_id: int | None, *, user_id: str = "",
) -> Checkpoint | None:
    """A checkpoint for what the daemon sends after the attempt has ended: a deferred
    reply, a released draft. The caller asks, sends and closes.

    ``user_id`` is the draft's, for a task whose row is gone. None when no task made
    the send, or when whose task it was cannot be read.
    """
    if task_id is None:
        return None
    try:
        with db.get_db_if_present(config.db_path) as conn:
            task = None if conn is None else db.get_task(conn, task_id)
    except Exception as exc:  # noqa: BLE001 - recording never decides
        logger.warning(
            "outbound_checkpoint_unavailable task=%s: %s", task_id, type(exc).__name__)
        return None
    if task is None:
        if not user_id:
            return None
        task = db.Task(
            id=task_id, status="completed", source_type="draft", user_id=user_id, prompt="")
    return Checkpoint(config, task, finished=True)


def may_share(
    config: Config, shared_with: Iterable[str], *, task_id: int | None, user_id: str,
) -> bool:
    """Ask about everybody who receives what a person released and a task had prepared,
    before it goes out. Whether all of them were allowed: True with no task.

    Writes the rows on a connection of its own, so the caller holds no write transaction.
    """
    checkpoint = for_finished_task(config, task_id, user_id=user_id)
    if checkpoint is None:
        return True
    try:
        verdicts = [
            checkpoint.ask(Outgoing("share", recipient, cleared=True)) for recipient in shared_with]
        return all(verdict.allowed for verdict in verdicts)
    finally:
        checkpoint.close()
