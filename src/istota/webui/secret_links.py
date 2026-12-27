"""Secret links: short-lived, single-use capability tokens for one action.

A link lets a user enter a secret or connect Google from a chat without a web
session: opening it is the authentication. This module is the token store and
the one issuing path, with no HTTP. It follows `webui/auth.py`'s token
discipline: a SHA-256 digest is the only thing stored, a token is spent by an
``UPDATE ... WHERE used_at IS NULL`` whose rowcount decides who won, and a peek
writes nothing, because link previews fetch the page.

``issue``, ``live_for_update``, ``spend``, ``finish_consent`` and ``record_failure`` take the
caller's connection, and the caller owns the transaction. ``peek`` and
``prune`` open their own.

Issuing from a task (``turn_refusal``, ``origin_refusal``, ``issue_and_queue``)
is shared by the skill proxy's ``vault_link_request`` and the host-side
``google_workspace connect-link``, ``relics link`` and ``relics share`` verbs, so
all of them pass the same gates and reach the user by the same private-room delivery. A
``relic_device`` link lets the browser it is opened in open one relic from then on.
A ``relic_share`` link lets the user share one version of a relic, named by its ``digest``:
with the members and groups in ``readers``, a list of ``[kind, name]``, or by a public link
when it has no such field.
The owner's own click in Files > Relics makes one too (`relics/owner_routes.py`),
with ``issue`` directly and ``NO_TASK``: the page shows it, and no room gets it.

A ``draft_review`` link is the daemon's own: it shows one held outbound draft
and sends or discards it once. It is issued with ``issue`` directly, never
through ``issue_and_queue``, carries no caution, and is outside the live cap,
since a user can hold more drafts than the cap and no task asked for it. A
``job_approval`` link is the same kind: it shows one scheduled job's declared
requests and approves or denies them all once, bound to the set it was issued
for by ``set_digest`` (`rooms.egress.job_approval_digest`).
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from istota.db import get_db
from istota.webui.auth import _timestamp

INTENTS = ("credential", "google_connect", "draft_review", "job_approval", "relic_device", "relic_share")
# A Google link is spent `consent_started` when the browser leaves for Google,
# and becomes `connected` only once the callback has stored the token. A
# `draft_review` link is spent `sent` or `discarded`, a `job_approval` link
# `approved` or `denied`, a `relic_device` link `allowed`, a `relic_share` link `shared`.
OUTCOMES = ("stored", "cancelled", "failed", "superseded", "consent_started", "connected",
            "sent", "discarded", "approved", "denied", "allowed", "shared")
# Intents counted toward, and limited by, `MAX_LIVE_PER_USER`.
_CAPPED_INTENTS = ("credential", "google_connect", "relic_device", "relic_share")
# Intents the daemon issues on its own, which no tool call of a task asked for.
_DAEMON_INTENTS = ("draft_review", "job_approval")
MAX_LIVE_PER_USER = 5
# The `task_id` of a link its owner made in the web UI. Task ids start at 1.
NO_TASK = 0
_SET_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_RELIC_ID_RE = re.compile(r"[0-9a-f]{16}")
MAX_FAILURES = 5
PRUNE_AFTER_DAYS = 7
# The caution's second sentence by intent, as registry templates. The Google one
# is usually shown: connect-link mostly follows a Google command that failed for
# want of a token, so the user asked for something else and this is the
# question that matters.
_CAUTION_ASK = {
    "credential": "link.caution.credential",
    "google_connect": "link.caution.google_connect",
    "relic_device": "link.caution.relic_device",
    "relic_share": "link.caution.relic_share",
}


class SecretLinkError(ValueError):
    """A refusal with a fixed ``reason``: ``invalid`` or ``too_many_links``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class SecretLink:
    id: int
    user_id: str
    intent: str
    params: dict
    task_id: int
    room_token: str
    expires_at: str


def link_host(url) -> str | None:
    """The one host a credential link's credential is bound to, or None for a URL that is not a site.

    The rule the credential store applies on create (`local._site_shaped` and
    `parse_binding`), so a link is never issued for a URL its form could not save.
    """
    from istota.credentials import local
    from istota.credentials.broker.bindings import parse_binding

    if not isinstance(url, str) or not url or url != url.strip() or not local._site_shaped(url):
        return None
    hosts = parse_binding(url, {}, [], source=local.SOURCE)["hosts"]
    return hosts[0] if len(hosts) == 1 else None


def address(origin: str, token: str, language: str = "en") -> str:
    """A secret link's address under ``origin``, the one place either kind is built.

    A language other than English rides as ``lang``, the hint the signed-out
    page words its own states in before any user is known; an English link is
    the bare address it always was, so every English message stays the same.
    """
    from urllib.parse import quote

    url = f"{origin}/istota/secret?token={token}"
    if language and language != "en":
        url += f"&lang={quote(language, safe='-')}"
    return url


def expiry(stored: str) -> datetime:
    """A link's ``expires_at``, which is UTC, as an aware datetime."""
    return datetime.strptime(stored, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)


def local_clock(config, user_id: str, when: datetime, *, with_date: bool = False,
                language: str = "en") -> str:
    """``when`` as the user's wall-clock time, or UTC said as such when they chose no zone.

    The delivered message and the form both say the expiry this way, so the
    two never disagree. ``with_date`` adds the day, for a link that outlives
    the day it was sent ("Sat 19 Dec, 10:59"), with the day and month names
    in ``language`` (`i18n.dates.clock`).
    """
    from istota.i18n import dates

    zone_name = config.resolve_user_timezone(user_id, default="")
    return dates.clock(when, zone_name, language=language, with_date=with_date)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _plausible(token: object) -> bool:
    return isinstance(token, str) and 0 < len(token) <= 256 and token.isascii()


def _link(row: sqlite3.Row) -> SecretLink:
    return SecretLink(
        id=row["id"],
        user_id=row["user_id"],
        intent=row["intent"],
        params=json.loads(row["params"]),
        task_id=row["task_id"],
        room_token=row["room_token"],
        expires_at=row["expires_at"],
    )


def _live_row(conn: sqlite3.Connection, token: object) -> sqlite3.Row | None:
    if not _plausible(token):
        return None
    return conn.execute(
        "SELECT * FROM secret_links WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
        (_digest(token), _timestamp()),
    ).fetchone()


def _check_request(user_id, intent, params, task_id, room_token, ttl_seconds) -> None:
    if not isinstance(user_id, str) or not user_id:
        raise SecretLinkError("invalid")
    if intent not in INTENTS or not isinstance(params, dict):
        raise SecretLinkError("invalid")
    if intent == "credential":
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise SecretLinkError("invalid")
    if intent == "draft_review":
        draft_id = params.get("draft_id")
        if type(draft_id) is not int or draft_id <= 0:
            raise SecretLinkError("invalid")
    if intent == "job_approval":
        subject = params.get("subject")
        set_digest = params.get("set_digest")
        if not isinstance(subject, str) or not subject.startswith("cron:") or subject == "cron:":
            raise SecretLinkError("invalid")
        if not isinstance(set_digest, str) or not _SET_DIGEST_RE.fullmatch(set_digest):
            raise SecretLinkError("invalid")
    if intent in ("relic_device", "relic_share"):
        relic_id = params.get("relic_id")
        if not isinstance(relic_id, str) or not _RELIC_ID_RE.fullmatch(relic_id):
            raise SecretLinkError("invalid")
    if intent == "relic_share":
        digest = params.get("digest")
        if not isinstance(digest, str) or not _SET_DIGEST_RE.fullmatch(digest):
            raise SecretLinkError("invalid")
        if "readers" in params and not _is_reader_list(params["readers"]):
            raise SecretLinkError("invalid")
    if type(task_id) is not int or not isinstance(room_token, str):
        raise SecretLinkError("invalid")
    if type(ttl_seconds) is not int or ttl_seconds <= 0:
        raise SecretLinkError("invalid")


def _is_reader_list(readers: object) -> bool:
    """A non-empty list of ``[kind, name]``: an empty one would share like a link that names nobody."""
    from istota.relics.store import MAX_READERS

    return (
        isinstance(readers, list) and 0 < len(readers) <= MAX_READERS
        and all(isinstance(entry, list) and len(entry) == 2 and entry[0] in ("user", "group")
                and isinstance(entry[1], str) and entry[1] for entry in readers)
    )


def issue(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    intent: str,
    params: dict,
    task_id: int,
    room_token: str,
    ttl_seconds: int,
) -> tuple[str, SecretLink]:
    """Store a new link and return its raw token, which is never stored.

    A ``credential`` link supersedes the user's live link for the same name,
    a ``google_connect`` link the user's live ``google_connect`` link, a
    ``draft_review`` link the user's live link for the same draft, a
    ``job_approval`` link the user's live link for the same job, and a
    ``relic_device`` or ``relic_share`` link the user's live link of that kind for the same relic.
    The cap of ``MAX_LIVE_PER_USER`` is counted without the link being
    superseded, and checked before anything is written. It neither counts nor
    limits ``draft_review`` or ``job_approval`` links.
    """
    _check_request(user_id, intent, params, task_id, room_token, ttl_seconds)
    try:
        params_json = json.dumps(params, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        raise SecretLinkError("invalid") from None
    now = _timestamp()
    superseded: list[int] = []
    if intent == "credential":
        superseded = [r[0] for r in conn.execute(
            "SELECT id FROM secret_links WHERE user_id = ? AND intent = 'credential' "
            "AND json_extract(params, '$.name') = ? AND used_at IS NULL AND expires_at > ?",
            (user_id, params["name"], now),
        )]
    elif intent == "google_connect":
        superseded = [r[0] for r in conn.execute(
            "SELECT id FROM secret_links WHERE user_id = ? AND intent = 'google_connect' "
            "AND used_at IS NULL AND expires_at > ?",
            (user_id, now),
        )]
    elif intent == "draft_review":
        superseded = [r[0] for r in conn.execute(
            "SELECT id FROM secret_links WHERE user_id = ? AND intent = 'draft_review' "
            "AND json_extract(params, '$.draft_id') = ? AND used_at IS NULL AND expires_at > ?",
            (user_id, params["draft_id"], now),
        )]
    elif intent == "job_approval":
        superseded = [r[0] for r in conn.execute(
            "SELECT id FROM secret_links WHERE user_id = ? AND intent = 'job_approval' "
            "AND json_extract(params, '$.subject') = ? AND used_at IS NULL AND expires_at > ?",
            (user_id, params["subject"], now),
        )]
    elif intent in ("relic_device", "relic_share"):
        superseded = [r[0] for r in conn.execute(
            "SELECT id FROM secret_links WHERE user_id = ? AND intent = ? "
            "AND json_extract(params, '$.relic_id') = ? AND used_at IS NULL AND expires_at > ?",
            (user_id, intent, params["relic_id"], now),
        )]
    if intent in _CAPPED_INTENTS:
        placeholders = ", ".join("?" for _ in _CAPPED_INTENTS)
        live = conn.execute(
            "SELECT count(*) FROM secret_links WHERE user_id = ? AND used_at IS NULL AND expires_at > ? "
            f"AND intent IN ({placeholders})",
            (user_id, now, *_CAPPED_INTENTS),
        ).fetchone()[0]
        if live - len(superseded) >= MAX_LIVE_PER_USER:
            raise SecretLinkError("too_many_links")
    for link_id in superseded:
        spend(conn, link_id, "superseded")
    token = secrets.token_urlsafe(32)
    expires_at = _timestamp(ttl_seconds)
    cursor = conn.execute(
        "INSERT INTO secret_links (token_hash, user_id, intent, params, task_id, room_token, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (_digest(token), user_id, intent, params_json, task_id, room_token, expires_at),
    )
    link = SecretLink(
        id=cursor.lastrowid,
        user_id=user_id,
        intent=intent,
        params=json.loads(params_json),
        task_id=task_id,
        room_token=room_token,
        expires_at=expires_at,
    )
    return token, link


def peek(db_path: Path, token: object) -> SecretLink | None:
    """The live link for ``token``, or None. Writes nothing."""
    if not _plausible(token):
        return None
    with get_db(db_path) as conn:
        row = _live_row(conn, token)
        return _link(row) if row is not None else None


def peek_allowed(db_path: Path, token: object) -> SecretLink | None:
    """The unexpired ``relic_device`` link ``token`` names that let a browser in, or None. Writes nothing.

    Its page says it was used, and in the browser it let in goes on to the relic.
    """
    if not _plausible(token):
        return None
    with get_db(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM secret_links WHERE token_hash = ? AND intent = 'relic_device' "
            "AND outcome = 'allowed' AND expires_at > ?",
            (_digest(token), _timestamp()),
        ).fetchone()
    return _link(row) if row is not None else None


def _preview_mac(token_hash: str) -> str:
    made = hmac.new(token_hash.encode("ascii"), b"istota relic preview", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(made).rstrip(b"=").decode("ascii")


def preview_key(link: SecretLink, token: str) -> str:
    """What opens the preview of the relic a ``relic_share`` link would share.

    The previewed page is untrusted and can read this in its own address, so it
    is made one way from the token, which would let the page share itself.
    """
    return f"{link.id}-{_preview_mac(_digest(token))}"


def link_for_preview(db_path: Path, key: str) -> SecretLink | None:
    """The live ``relic_share`` link `preview_key` made ``key`` from, or None. Writes nothing."""
    number, _, mac = key.partition("-")
    if not (key.isascii() and number.isdigit() and len(number) <= 18):
        return None
    with get_db(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM secret_links WHERE id = ? AND intent = 'relic_share' "
            "AND used_at IS NULL AND expires_at > ?", (int(number), _timestamp()),
        ).fetchone()
    if row is None or not hmac.compare_digest(mac, _preview_mac(row["token_hash"])):
        return None
    return _link(row)


def is_live(conn: sqlite3.Connection, link_id: object, user_id: str) -> bool:
    """Whether ``user_id``'s link ``link_id`` is unspent and unexpired, by id.

    For the delivery of a link's message, which knows the id and never the token.
    """
    if type(link_id) is not int:
        return False
    return conn.execute(
        "SELECT 1 FROM secret_links WHERE id = ? AND user_id = ? AND used_at IS NULL AND expires_at > ?",
        (link_id, user_id, _timestamp()),
    ).fetchone() is not None


def live_draft_review(conn: sqlite3.Connection, *, user_id: str, draft_id: int,
                      room_token: str) -> SecretLink | None:
    """``user_id``'s live ``draft_review`` link for ``draft_id``, issued into
    ``room_token``, or None. One live link per draft, so this is the newest."""
    row = conn.execute(
        "SELECT * FROM secret_links WHERE user_id = ? AND intent = 'draft_review' "
        "AND json_extract(params, '$.draft_id') = ? AND room_token = ? "
        "AND used_at IS NULL AND expires_at > ? ORDER BY id DESC LIMIT 1",
        (user_id, draft_id, room_token, _timestamp()),
    ).fetchone()
    return _link(row) if row is not None else None


def live_job_approval(conn: sqlite3.Connection, *, user_id: str, subject: str) -> SecretLink | None:
    """``user_id``'s live ``job_approval`` link for the job ``subject`` names, or
    None. One live link per job, so this is the newest."""
    row = conn.execute(
        "SELECT * FROM secret_links WHERE user_id = ? AND intent = 'job_approval' "
        "AND json_extract(params, '$.subject') = ? "
        "AND used_at IS NULL AND expires_at > ? ORDER BY id DESC LIMIT 1",
        (user_id, subject, _timestamp()),
    ).fetchone()
    return _link(row) if row is not None else None


def job_approval_sent(conn: sqlite3.Connection, *, user_id: str, subject: str,
                      set_digest: str) -> bool:
    """Whether a ``job_approval`` link for exactly this set already reached the user:
    one that expired, was answered or was revoked. A link spent ``failed`` (a push that
    reached nobody, an account refused) does not count, so the next call tries again.
    One notice per set and text, so a request the owner leaves waiting is not posted
    again on every later sync or task."""
    row = conn.execute(
        "SELECT 1 FROM secret_links WHERE user_id = ? AND intent = 'job_approval' "
        "AND json_extract(params, '$.subject') = ? "
        "AND json_extract(params, '$.set_digest') = ? "
        "AND (outcome IS NULL OR outcome != 'failed') LIMIT 1",
        (user_id, subject, set_digest),
    ).fetchone()
    return row is not None


def spent_link(conn: sqlite3.Connection, link_id: object) -> tuple[SecretLink | None, str | None]:
    """``(link, outcome)`` for a spent link, by id; ``(None, None)`` for an unknown or unspent one.

    For the Google callback, which holds the id of the link its flow spent.
    """
    if type(link_id) is not int:
        return None, None
    row = conn.execute(
        "SELECT * FROM secret_links WHERE id = ? AND used_at IS NOT NULL", (link_id,),
    ).fetchone()
    return (_link(row), row["outcome"]) if row is not None else (None, None)


def live_for_update(conn: sqlite3.Connection, token: object) -> SecretLink | None:
    """The live link for ``token``, read inside the caller's ``BEGIN IMMEDIATE``."""
    row = _live_row(conn, token)
    return _link(row) if row is not None else None


def spend(conn: sqlite3.Connection, link_id: int, outcome: str) -> bool:
    """Mark the link used. True only when this call is the one that spent it."""
    if outcome not in OUTCOMES:
        raise ValueError("Unknown secret link outcome")
    cursor = conn.execute(
        "UPDATE secret_links SET used_at = ?, outcome = ? WHERE id = ? AND used_at IS NULL",
        (_timestamp(), outcome, link_id),
    )
    return cursor.rowcount == 1


def finish_consent(conn: sqlite3.Connection, link_id: int) -> bool:
    """Move a ``consent_started`` link to ``connected``. True only for the call that moved it."""
    cursor = conn.execute(
        "UPDATE secret_links SET outcome = 'connected' WHERE id = ? AND outcome = 'consent_started'",
        (link_id,),
    )
    return cursor.rowcount == 1


def record_failure(conn: sqlite3.Connection, link_id: int) -> int:
    """Count one failed submit and return the new count.

    The ``MAX_FAILURES``th spends the link with ``outcome = 'failed'`` in the
    same statement. A link that is already spent counts nothing and returns 0.
    """
    row = conn.execute(
        "UPDATE secret_links SET failures = failures + 1, "
        "used_at = CASE WHEN failures + 1 >= ? THEN ? ELSE used_at END, "
        "outcome = CASE WHEN failures + 1 >= ? THEN 'failed' ELSE outcome END "
        "WHERE id = ? AND used_at IS NULL RETURNING failures",
        (MAX_FAILURES, _timestamp(), MAX_FAILURES, link_id),
    ).fetchone()
    return row[0] if row is not None else 0


def prune(db_path: Path, *, older_than_days: int = PRUNE_AFTER_DAYS) -> int:
    """Delete links that expired more than ``older_than_days`` ago.

    A spent link is spent before it expires, so its expiry bounds both.
    """
    if type(older_than_days) is not int or older_than_days < 0:
        raise ValueError("Invalid prune window")
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return conn.execute(
            "DELETE FROM secret_links WHERE expires_at <= ?",
            (_timestamp(-older_than_days * 86400),),
        ).rowcount


# Issuing from a task. The gates are numbered as in the secret-entry-links spec
# ("Gates at issue time"); each caller runs the ones its intent needs, in order.


class LinkRefused(Exception):
    """A link refused at issue time: a fixed ``reason`` and a message for the model."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(reason, message)
        self.reason = reason
        self.message = message


def turn_refusal(config, user_id: str, task_id: int) -> LinkRefused | None:
    """Gates 2 to 4: the user's own turn, not a scheduled run, not an incognito room.

    Only the user, answering a turn they wrote just now, can cause a link.
    A read error raises; the caller refuses on it.
    """
    from istota.credentials.broker.grants import _task_context
    from istota.mail.support import own_addresses
    from istota.sandbox.skill_proxy import _owners_own_turn

    with get_db(config.db_path) as conn:
        if not _owners_own_turn(conn, task_id, user_id, own_addresses=own_addresses(config, user_id)):
            return LinkRefused("not_owner_turn", "Only your own turn can ask for a link")
        task_row, scheduled = _task_context(conn, task_id, user_id)
    if scheduled:
        return LinkRefused("scheduled_turn", "A scheduled run cannot send a link")
    if task_row["incognito"]:
        return LinkRefused("incognito", "No link is sent from an incognito room")
    return None


def link_origin(config) -> str | None:
    """The origin a daemon-issued link points at, or None when none may be issued:
    the web UI off, or no external origin. `draft_review` and `job_approval` links,
    and the one Files > Relics makes."""
    from istota.webui.origin import external_origin

    if not config.web.enabled:
        return None
    try:
        host, scheme = external_origin(config)
    except ValueError:
        return None
    return f"{scheme}://{host}"


def origin_refusal(config) -> LinkRefused | None:
    """Gate 6: the deployment has a web address of its own to link to."""
    from istota.webui.origin import external_origin

    try:
        external_origin(config)
    except ValueError:
        return LinkRefused("no_external_origin", "This deployment has no web address to link to")
    return None


def issue_and_queue(config, *, user_id: str, task_id: int, intent: str, params: dict,
                    compose, check=None) -> tuple[SecretLink, str]:
    """Gates 8 and 9, then the link and its message, in one ``BEGIN IMMEDIATE``.

    ``check(conn)`` runs first inside the transaction and refuses by raising
    ``LinkRefused``. ``compose(address, expires, r)`` writes the message from
    the link's address and its expiry in the user's clock; the address goes
    into the queued message and nowhere else. ``r`` renders a registry
    template in the user's language, ``(template_id, **values) -> str``, on
    this transaction's connection (`i18n.render.render`, which never writes).
    Whether the link was asked for cleanly is stored in its ``params`` as
    ``clean`` and, when it was not, the message ends with `caution`'s line in
    the same language. Returns ``(link, delivered_to)``. A refusal or any
    other error rolls back, leaving neither a link nor a message.
    """
    from istota import db
    from istota.i18n import render
    from istota.i18n.languages import language_for
    from istota.relay.requests import RequestError
    from istota.rooms import private_replies
    from istota.webui.origin import external_origin

    try:
        origin_host, scheme = external_origin(config)
    except ValueError:
        raise LinkRefused("no_external_origin", "This deployment has no web address to link to") from None
    with get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if check is not None:
            check(conn)
        task = db.get_task(conn, task_id)
        about, dest = private_replies.secret_link_room(conn, config, task)
        if dest is None:
            raise LinkRefused("no_private_room", "You have no private chat to send the link to")
        params = {**params, "clean": asked_cleanly(conn, task)}
        try:
            token, link = issue(conn, user_id=user_id, intent=intent, params=params,
                                task_id=task_id, room_token=about,
                                ttl_seconds=config.secret_links.ttl_seconds)
        except SecretLinkError as exc:
            if exc.reason == "too_many_links":
                raise LinkRefused("too_many_links", "Too many unused links; use or let one expire") from None
            raise
        language = language_for(conn, config, user_id)
        r = functools.partial(render.render, conn, language)
        text = compose(address(f"{scheme}://{origin_host}", token, language),
                       local_clock(config, user_id, expiry(link.expires_at), language=language), r)
        notice = caution(link, r=r)
        if notice:
            text = f"{text}\n{notice}"
        try:
            queued = private_replies.enqueue_secret_link(
                conn, config, actor_user_id=user_id, task_id=task_id, link_id=link.id, text=text,
            )
        except RequestError as exc:
            raise LinkRefused(str(exc), "The link could not be queued") from None
    return link, queued["delivered_to"]


def asked_cleanly(conn: sqlite3.Connection, task) -> bool:
    """Whether the link verb running now was the attempt's first tool call, as one plain command.

    The executor counts each call as it reads it (`TaskStreamAdapter`), so an
    uncounted call, a caller with no event writer and a lost write all read as
    not clean, which only adds the caution. A confirmed re-run is never clean:
    its prompt carries the previous attempt's output. Nor is a task's second
    link, whose own count and those before it may not have landed yet, which
    would leave the row reading the first link's ``(1, True)``. A link the
    daemon issued itself (``_DAEMON_INTENTS``) is not the task's.
    """
    from istota import db

    if task is None or task.confirmed_at or (task.confirmation_prompt or "").strip():
        return False
    placeholders = ", ".join("?" for _ in _DAEMON_INTENTS)
    if conn.execute(f"SELECT 1 FROM secret_links WHERE task_id = ? AND intent NOT IN ({placeholders}) LIMIT 1",
                    (task.id, *_DAEMON_INTENTS)).fetchone():
        return False
    calls, first_is_link = db.get_attempt_first_tool_link(conn, task.id)
    return calls == 1 and first_is_link


def caution(link: SecretLink, *, r=None) -> str | None:
    """The line a link not asked for cleanly carries in its message and on its page.

    A link with no record says it too, since nothing vouches for it. A
    ``draft_review`` or ``job_approval`` link has none: no task asked for it. ``r`` renders a
    registry template in the reader's language, ``(template_id, **values) ->
    str``; None is English.
    """
    if link.intent not in _CAUTION_ASK or link.params.get("clean") is True:
        return None
    if r is None:
        from istota.i18n import render

        r = functools.partial(render.render, None, "en")
    return f"{r('link.caution.lead')} {r(_CAUTION_ASK[link.intent])}"


def iso_expiry(link: SecretLink) -> str:
    """The link's expiry as the ISO UTC string a reply to the model carries."""
    return expiry(link.expires_at).isoformat(timespec="seconds").replace("+00:00", "Z")
