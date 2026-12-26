"""A scheduled job's declared requests, posted with a one-use approval link (#1336).

When a task in the owner's private Talk room or their own WhatsApp chat writes a
CRON.md change that files declared requests (hosts, `skill:` entries, a raised
reach), `post_pending` posts one notice into that room: the job's name, what it
asks for, and a `job_approval` secret link (`webui.secret_links`). The link opens
the signed-out page, which approves or denies exactly the set it was issued for.
Web never shows the notice (`db.web_shows_row_sql`): it has the card.

The notice copies the held-mail notice (`mail.draft_answers`): a private reply of
kind ``job_approval`` keyed ``private-job_approval:<link id>``, posted only where
`private_replies.draft_review_destination` accepts the room, never SMS, never a
shared room, never the bell. Its text is a ``job_approval.*`` registry template in
the user's language. The job's name is model-writable, so it is flattened, its
undrawn characters spelled out and its length capped, and no log line names it,
an entry, a link or a token.

Called from the CRON.md sync and at task end, so either order posts the notice
once. A live link whose `set_digest` still matches is left alone; a changed set or
text supersedes it with a new link and a new notice. `revoke_for_subject` spends a
live link that no longer matches what the job asks, after a decision made anywhere
else. Both are best effort and never raise.

`decide_by_link` is the page's POST (`webui.app.job_approval_answer`): Approve all or
Deny all through `egress.decide_declared`, only for the set and text the link was
issued for and the page showed. It is a writer of `egress_grants`, which is why this
module is on `tests/test_egress_grants.py`'s short list.
"""

from __future__ import annotations

import functools
import logging

from istota import db

logger = logging.getLogger(__name__)

KIND = "job_approval"
#: How long the notice's push may take. The sync calls `post_pending` on the
#: scheduler's dispatch thread, which must not wait on a room without end.
SEND_TIMEOUT_SECONDS = 30.0


class _LinkSpent(Exception):
    """The link was spent between `live_for_update` and the decision."""
#: How much of a job's name the notice shows, as `draft_answers.NOTICE_SUBJECT_CHARS`
#: does for a subject.
NOTICE_NAME_CHARS = 120
#: How many entries the notice names before "(+N more)".
NOTICE_ENTRIES_SHOWN = 6


def _renderer(conn, language: str):
    """``(template_id, **values) -> str`` in ``language``. Never writes, so it is
    safe inside the caller's write transaction."""
    from istota.i18n import render

    return functools.partial(render.render, conn, language)


def _job_label(name: str) -> str:
    from istota.confirmations import flatten
    from istota.rooms import egress

    return egress.visible_line(flatten(name or ""))[:NOTICE_NAME_CHARS]


def _entry_label(entry: str, r) -> str:
    from istota.rooms import egress

    if entry == "open":
        return r("job_approval.entry.open")
    if entry == "public":
        return r("job_approval.entry.public")
    return egress.visible_line(entry)


def notice_body(name: str, entries: list[str], link: str, until: str, *, conn=None,
                language: str = "en") -> str:
    """The notice for one job's open declared set."""
    r = _renderer(conn, language)
    shown = [_entry_label(entry, r) for entry in entries[:NOTICE_ENTRIES_SHOWN]]
    listed = ", ".join(shown)
    hidden = len(entries) - len(shown)
    if hidden > 0:
        listed = f"{listed} {r('job_approval.entries.more', count=hidden)}"
    return r("job_approval.notice", job=_job_label(name), entries=listed, link=link, until=until)


def _issue_and_record(conn, config, item: dict, dest, *, user_id: str, set_digest: str,
                      entries: list[str], base_url: str, language: str):
    """Issue a link for one job and write its notice under a savepoint. Returns
    ``(delivery, body, link id)``, or None, with the savepoint rolled back, when
    either cannot be written."""
    from istota.rooms import private_replies
    from istota.webui import secret_links

    conn.execute("SAVEPOINT job_approval_link")
    try:
        token, link = secret_links.issue(
            conn, user_id=user_id, intent=KIND,
            params={"subject": item["subject"], "set_digest": set_digest},
            task_id=item["task_id"], room_token=dest.room_token,
            ttl_seconds=config.secret_links.job_link_ttl_seconds,
        )
        url = secret_links.address(base_url, token, language)
        until = secret_links.local_clock(
            config, user_id, secret_links.expiry(link.expires_at), with_date=True,
            language=language,
        )
        body = notice_body(item["name"], entries, url, until, conn=conn, language=language)
        delivery = private_replies.deliver_private(
            conn, config, user_id=user_id, about_token=dest.room_token,
            kind=KIND, reference=str(link.id), body=body, task_id=item["task_id"],
        )
        if delivery.message_id is None:
            raise LookupError("the room no longer takes a job approval notice")
    except Exception as exc:
        conn.execute("ROLLBACK TO job_approval_link")
        conn.execute("RELEASE job_approval_link")
        logger.warning("job_approval_link_failed user=%s: %s", user_id, type(exc).__name__)
        return None
    conn.execute("RELEASE job_approval_link")
    return delivery, body, link.id


def _record_pending(conn, config, user_id: str, base_url: str) -> list[tuple]:
    """Inside the caller's write transaction: a notice and a link for each job whose
    open declared set has no live link issued for it, as ``(delivery, body, link id)``."""
    from istota.i18n.languages import language_for
    from istota.rooms import egress, private_replies
    from istota.webui import secret_links

    items = egress.declared_requests_by_task(
        conn, user_id,
        ceiling=config.security.scheduled_job_max_unapproved,
        user_tz=config.resolve_user_timezone(user_id),
        surfaces=private_replies.DRAFT_REVIEW_SURFACES,
    )
    written = []
    language = None
    seen: set[str] = set()
    # Newest task first, so a job two tasks wrote gets its notice in the later one's room.
    for item in sorted(items, key=lambda i: i["task_id"], reverse=True):
        subject = item["subject"]
        if subject in seen:
            continue
        seen.add(subject)
        dest = private_replies.draft_review_destination(conn, item["room_token"], user_id)
        if dest is None:
            continue
        set_digest = egress.job_approval_digest(conn, user_id, subject)
        entries = egress.open_declared(conn, user_id, subject)
        if set_digest is None or not entries:
            continue
        live = secret_links.live_job_approval(conn, user_id=user_id, subject=subject)
        if live is not None and live.params.get("set_digest") == set_digest:
            continue
        if secret_links.job_approval_sent(conn, user_id=user_id, subject=subject,
                                          set_digest=set_digest):
            continue
        if language is None:
            language = language_for(conn, config, user_id)
        issued = _issue_and_record(
            conn, config, item, dest, user_id=user_id, set_digest=set_digest,
            entries=entries, base_url=base_url, language=language,
        )
        if issued is not None:
            written.append(issued)
    return written


def post_pending(config, conn, user_id: str) -> int:
    """Post a notice for each of ``user_id``'s jobs whose declared requests wait on a
    link, and return how many reached the room. Idempotent: a job whose current set
    and text already have a live link gets nothing.

    The check and the issue are one ``BEGIN IMMEDIATE`` on ``conn``, so a sync and a
    task end racing post one notice; the pushes run after the commit. ``conn`` must
    have no transaction open, or nothing is done. A push that reached nobody spends
    its link ``failed``. Never raises; a failure is logged by type alone.
    """
    from istota.async_runtime import run_coro
    from istota.mail import draft_answers
    from istota.rooms import private_replies
    from istota.webui import secret_links

    base_url = secret_links.link_origin(config)
    if base_url is None:
        return 0
    try:
        if conn.in_transaction:
            raise RuntimeError("post_pending needs a connection with no transaction open")
        conn.execute("BEGIN IMMEDIATE")
        try:
            written = _record_pending(conn, config, user_id, base_url)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    except Exception as exc:  # noqa: BLE001 - a notice never decides the sync or the task
        logger.warning("job_approval_link_failed user=%s: %s", user_id, type(exc).__name__)
        return 0
    reached = 0
    for delivery, body, link_id in written:
        try:
            pushed = run_coro(private_replies.send_private(config, delivery, body=body),
                              timeout=SEND_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("job_approval_link_failed user=%s: %s", user_id, type(exc).__name__)
            pushed = False
        if pushed:
            reached += 1
            logger.info("job_approval_link_posted link=%s", link_id)
        else:
            logger.warning("job_approval_link_unsent link=%s", link_id)
            draft_answers.revoke_links(config, (link_id,))
    return reached


def revoke_for_subject(config, conn, user_id: str, subject: str) -> None:
    """Spend ``user_id``'s live link for the job ``subject`` names when it no longer
    matches what the job asks (`egress.job_approval_digest`): its requests were decided
    elsewhere, or its set or text changed. Inside the caller's transaction, under a
    savepoint. Never raises."""
    from istota.rooms import egress
    from istota.webui import secret_links

    if not isinstance(subject, str) or not subject.startswith("cron:"):
        return
    try:
        conn.execute("SAVEPOINT job_approval_revoke")
    except Exception as exc:  # noqa: BLE001
        logger.warning("job_approval_link_failed user=%s: %s", user_id, type(exc).__name__)
        return
    try:
        live = secret_links.live_job_approval(conn, user_id=user_id, subject=subject)
        if live is not None and (
            live.params.get("set_digest") != egress.job_approval_digest(conn, user_id, subject)
        ):
            if secret_links.spend(conn, live.id, "superseded"):
                logger.info("job_approval_link_revoked link=%s", live.id)
    except Exception as exc:  # noqa: BLE001
        conn.execute("ROLLBACK TO job_approval_revoke")
        conn.execute("RELEASE job_approval_revoke")
        logger.warning("job_approval_link_failed user=%s: %s", user_id, type(exc).__name__)
        return
    conn.execute("RELEASE job_approval_revoke")


def decide_by_link(config, conn, link, *, approve: bool, set_digest: object, skill_index) -> dict:
    """Approve or deny all of the declared set ``link`` was issued for: the link page's POST.

    On the caller's ``BEGIN IMMEDIATE``, with ``link`` read by `secret_links.live_for_update`
    and its account already checked. The decision is `egress.decide_declared` with
    ``decided_via="link"``, the write Settings and the chat card make, so the set must
    still be `open_declared` and a runtime refusal is never in it. Returns
    ``{"result": ...}``, each a fixed state:

    - ``gone``: the job is gone, or its set or text is no longer what the link was
      issued for. A later edit the next notice will supersede. Nothing spent.
    - ``decided``: nothing is left to decide. Nothing spent.
    - ``changed``: the set or text is not what the page showed (``set_digest``).
      Nothing spent.
    - ``refused``, with `decide_declared`'s fixed ``message`` (an endpoint this
      deployment does not allow). Nothing written, nothing spent.
    - ``approved`` or ``denied``: decided, the link spent with that outcome, and the
      bell row closed when nothing is left to ask.
    """
    from istota.notifications.resolvers import egress_refused
    from istota.rooms import egress
    from istota.webui import secret_links

    user_id = link.user_id
    subject = link.params["subject"]
    current = egress.job_approval_digest(conn, user_id, subject)
    if current is None:
        return {"result": "gone"}
    entries = egress.open_declared(conn, user_id, subject)
    if not entries:
        return {"result": "decided"}
    # The page's digest first, so a set that moved under an open page reads `changed`.
    if not isinstance(set_digest, str) or set_digest != current:
        return {"result": "changed"}
    if current != link.params.get("set_digest"):
        return {"result": "gone"}
    row = egress.job_row_by_subject(conn, user_id, subject)
    if row is None:
        return {"result": "gone"}
    outcome = "approved" if approve else "denied"
    conn.execute("SAVEPOINT job_approval_decide")
    try:
        egress.decide_declared(
            conn, user_id, subject, approve, entries, egress.job_digest(row),
            ceiling=config.security.scheduled_job_max_unapproved, decided_via="link",
            skill_index=skill_index, operator=egress.operator_endpoints(conn, config, user_id),
        )
        if not secret_links.spend(conn, link.id, outcome):
            raise _LinkSpent()
        egress_refused.resolve_if_settled(conn, user_id, subject, by="link")
    except (egress.RequestsChanged, egress.StaleJob):
        _roll_back(conn, "job_approval_decide")
        return {"result": "changed"}
    except egress.EntryRefused as exc:
        _roll_back(conn, "job_approval_decide")
        return {"result": "refused", "message": str(exc)}
    except _LinkSpent:
        _roll_back(conn, "job_approval_decide")
        return {"result": "gone"}
    except Exception:
        _roll_back(conn, "job_approval_decide")
        raise
    conn.execute("RELEASE job_approval_decide")
    return {"result": outcome}


def room_still_private(conn, link) -> bool:
    """Whether the room ``link`` was posted in would still be given one: a private Talk
    room or the user's own WhatsApp chat (`private_replies.draft_review_destination`).
    A room that gained a member since has the link in history someone else may read,
    so the page answers dead and the POST spends it ``failed``."""
    from istota.rooms import private_replies

    return private_replies.draft_review_destination(conn, link.room_token, link.user_id) is not None


def _roll_back(conn, savepoint: str) -> None:
    conn.execute(f"ROLLBACK TO {savepoint}")
    conn.execute(f"RELEASE {savepoint}")


def post_pending_for_user(config, user_id: str) -> int:
    """`post_pending` on a connection of its own, for a caller holding none (task end)."""
    try:
        with db.get_db(config.db_path) as conn:
            return post_pending(config, conn, user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("job_approval_link_failed user=%s: %s", user_id, type(exc).__name__)
        return 0
