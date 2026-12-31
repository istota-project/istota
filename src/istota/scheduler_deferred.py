"""Deferred-op file handlers for the scheduler.

When a task runs under the bubblewrap sandbox the DB is read-only, so
sandboxed Claude / skill CLI invocations write JSON to the always-RW user
temp dir instead of mutating the DB directly. After the task completes
(or before it retries) the scheduler — which runs unsandboxed — drains
those files via the handlers in this module.

File layout: ``{user_temp_dir}/task_{task_id}_{suffix}.json`` where the
suffix names the consumer (``subtasks``, ``kv_ops``, ``kg_ops``, etc.).
``_KNOWN_DEFERRED_SUFFIXES`` is the source of truth used by both
``_purge_deferred_files_for_retry`` (clear the slate before a retry) and
``_warn_unconsumed_deferred_files`` (catch hallucinated filenames that
would otherwise be silently dropped). ``_RETIRED_DEFERRED_SUFFIXES`` is a
subset of it: names the framework used to honour and no longer replays,
kept recognized so neither of those two mechanisms treats a once-real name
as a hallucination.

``_load_deferred_email_output`` lives in ``scheduler.py`` rather than
here — it returns parsed dict content for the email-delivery path, not
an op count, and its lifecycle is owned by the result-delivery code.
"""

import json
import logging
import os
from collections.abc import Collection
from pathlib import Path
from typing import Any

from istota.sandbox import deferred

from . import db
from .config import Config
from .brain import EFFORT_LEVELS, model_namespace_for_kind, resolve_brain_kind
from istota.sandbox.kv_namespaces import is_reserved_namespace
from istota.sandbox.skill_proxy import _owners_own_turn
from istota.notifications.store import deliver_pending
from istota.sandbox.host_paths import (
    open_resolved,
    path_under_roots,
    read_resolved,
    read_resolved_text,
    workspace_roots,
)
from istota.sandbox.user_scope import is_scopable_user_id

# Use the parent scheduler's logger name so log lines remain identical to
# pre-extraction output and any operator-side log routing keeps working.
logger = logging.getLogger("istota.scheduler")


# Recognized deferred-file suffixes — files matching task_{id}_{suffix}.json
# are consumed by their respective `_process_deferred_*` handlers. Anything
# else in the user temp dir that mentions the task id is unrecognized and
# was silently dropped. We log it so misnamed deferred writes (e.g. a
# hallucinated filename from the model) become visible.
_KNOWN_DEFERRED_SUFFIXES = (
    "subtasks",
    "tracked_transactions",
    "sent_emails",
    "mail_grants",
    "kv_ops",
    "kg_ops",
    "user_alerts",
    "sender_flags",
    "email_output",
    "health_ops",
    "garmin_import",
    "istota_events",
    # Not drained: `scheduler.consume_declared_ask` reads it right after the
    # attempt. Named so the retry purge clears a stray one.
    "confirmation_ask",
)

# Suffixes the framework once consumed and no longer does. They stay in
# ``_KNOWN_DEFERRED_SUFFIXES`` above so the two mechanisms that read that
# tuple keep covering them: the retry purge still clears a leftover between
# attempts, and ``_warn_unconsumed_deferred_files`` does not report the name
# as a hallucination — it is a name the framework used to honour. What they
# no longer get is a handler that replays the contents. A file turning up
# under one of these names is logged and discarded by
# ``_process_retired_deferred_files``.
#
# ISSUE-427: ``tracked_transactions`` fed a second copy of the money module's
# transaction dedup, living in the framework DB. That copy predated the money
# module and had no writer — money runs host-side through the skill proxy
# against its own per-user database and emits no deferred ops at all — so
# replaying such a file wrote rows no reader consults, which is worse than
# dropping it because it looks like it worked.
_RETIRED_DEFERRED_SUFFIXES = (
    "tracked_transactions",
)

# Operator-facing recovery artifacts. Written by deferred-op handlers when
# an op fails mid-batch; preserved so an operator can recover the lost rows.
# Recognized by ``_warn_unconsumed_deferred_files`` but NOT purged on retry
# (the operator inspects them after the task settles).
_KNOWN_ARTIFACT_SUFFIXES = (
    "health_op_failures",
)


def _drop_incognito_ops(task: db.Task, path: Path, name: str) -> bool:
    """Whether this op file came from an incognito room, and so was removed
    unapplied. The skill CLIs refuse first; the file is model-written, and the
    sandbox reaches it without them."""
    if not task.incognito:
        return False
    logger.warning("Dropped deferred %s from incognito task %d", name, task.id)
    path.unlink(missing_ok=True)
    return True


def _load_deferred_json(
    user_temp_dir: Path,
    task_id: int,
    suffix: str,
    *,
    expected_type: type = list,
) -> tuple[Path, list | dict] | None:
    """Open ``task_<id>_<suffix>.json`` in ``user_temp_dir`` for a deferred-op handler.

    Returns ``(path, data)`` on success. Returns ``None`` for absent or
    malformed files; malformed files are unlinked and a WARN is logged. The
    path is returned so the caller can ``unlink`` after processing — keeping
    the lifecycle (and any task-specific invariants) explicit at the call-site.

    ``expected_type`` is checked with ``isinstance``; mismatches are treated
    as malformed (warned and unlinked).

    The read names UTF-8 explicitly. The producer is a task subprocess (a skill
    CLI, or the model's own shell heredoc for the subtask idiom) whose env was
    rebuilt from scratch, so it may not share the daemon's locale — and an
    undecodable file must land here as a warning, not as an exception escaping
    into ``_drain_deferred_ops``. That escape used to skip every handler after
    this one; since ISSUE-469 the drain guards each handler and it costs only
    this one's remaining files — but a warning naming the file still beats an
    ERROR with a stack for a case whose whole cause is a locale mismatch.

    ``RecursionError`` is caught for that same reason: the file is
    model-authored, and deeply nested JSON makes ``json.loads`` raise it
    (ISSUE-451). The catch stays enumerated here, unlike the health op loop's,
    because this reads one file and parses it — a small stated set — while
    that loop coerces model-authored values twenty times over.
    """
    path = user_temp_dir / f"task_{task_id}_{suffix}.json"
    try:
        data = deferred.read_json(path, missing=deferred.MISSING)
        if data is deferred.MISSING:
            return None
    except (ValueError, UnicodeDecodeError, OSError, RecursionError) as e:
        logger.warning("Bad deferred %s file for task %d: %s", suffix, task_id, e)
        try:
            deferred.unlink(path)
        except OSError:
            pass
        return None

    if not isinstance(data, expected_type):
        logger.warning(
            "Deferred %s for task %d is not a %s",
            suffix, task_id, expected_type.__name__,
        )
        try:
            deferred.unlink(path)
        except OSError:
            pass
        return None

    return path, data


def _inherited_model(
    task: db.Task, config: Config,
) -> tuple[str | None, tuple[str, str | None, str | None] | None]:
    """The parent's ``model`` for its subtasks, and what was dropped getting there.

    A stored model name is a bare string and its namespace comes from where it
    was written. ``executor._pin_origin_namespace`` reads an unpinned row's
    namespace off that row's own ``source_type``, so copying a parent's name
    onto a ``subtask`` row means the child resolves in the ``subtask`` lane a
    name the parent's lane produced. On a deployment routing the two to kinds
    with different namespaces the id then reaches a wire that never spoke it,
    and ``resolve_model_name`` passes an unknown name straight through, so
    nothing downstream catches it (ISSUE-421).

    Dropping is the direction ``_resolve_crossing_model_effort`` and
    ``commands._clear_pin_across_namespaces`` take for a pin whose portability
    is not established, and it restores what happened before ISSUE-419 — the
    child runs the routed brain's own default. It deliberately does **not**
    mirror that rule's other arm, which re-resolves a *portable* intent in the
    target namespace. The parent's ``model`` is normally a concrete id by the
    time it is stored, so there is usually no intent left to carry; the
    exception is an operator-declared portable alias that the writing brain's
    table had no entry for, which is passed through by name and would be
    re-resolvable here. Carrying it would mean reading the alias table's
    ``portable_names`` here too, and the outcome for the narrow case is the
    child's own default either way, so the deviation is stated rather than
    closed.

    ``effort`` is not namespaced and is inherited unconditionally, matching the
    crossing rule's drop path.

    Two cases return the name unchanged. An empty pin has nothing to disagree
    about, and a parent with ``tasks.brain`` set carries that column down to the
    child, so both rows' namespace is read off the same pinned kind and no lane
    is consulted on either side.

    The second element is the dropped name and the two namespaces, for the
    caller to log at the point a child actually takes the default. Logging here
    would announce a consequence for a file the depth gate, a malformed entry or
    a per-entry ``model`` override may mean never has one.

    The routing read is guarded because a read that raised would cost the rest
    of this handler's own file — the subtasks after the one being resolved.
    (Before ISSUE-469 it cost every later handler in the drain too; that half
    is now the drain's own guard.)
    Its residue is a drop, not a carry: an origin that could not be established
    is exactly what the crossing rule refuses to treat as a match.
    """
    if not (task.model or "").strip():
        return task.model, None
    if (task.brain or "").strip():
        return task.model, None
    try:
        # The recorded fact first, and the lane only for a row that predates the
        # column — the preference `executor._pin_origin_namespace` and
        # `commands._clear_pin_across_namespaces` both apply (ISSUE-420). Without
        # it this is a third reader of the same inference, and it drops a model
        # the column has already established as safe to carry: a room turn whose
        # namespace was recorded, spawning a subtask, would lose the pin here on
        # a lane-routed deployment even though parent and child agree.
        parent_ns = (task.model_namespace or "").strip() or model_namespace_for_kind(
            resolve_brain_kind(task.source_type, config.brain).kind,
        )
        child_ns = model_namespace_for_kind(
            resolve_brain_kind("subtask", config.brain).kind,
        )
    except Exception:  # noqa: BLE001 — a routing read must not break the drain
        return None, (task.model, None, None)
    # `None` is "not established" and must never compare equal, the same
    # reading `_resolve_crossing_model_effort` gives it.
    if parent_ns is not None and parent_ns == child_ns:
        return task.model, None
    return None, (task.model, parent_ns, child_ns)


def _file_model_selection(
    task: db.Task, config: Config, kind: str | None, raw: Any,
) -> tuple[str | None, str | None, str | None] | None:
    """``(model, effort, model_namespace)`` for a subtask file's own ``model``.

    Resolved on the path a ``!model`` prefix takes: ``select_for_person`` in
    the child's brain and the parent's provider, then ``selection_for_task``
    for what the row stores (ISSUE-1140). ``None`` means the file's name is not
    one the child can run, and the caller falls back to the parent's. A
    selection that moves the provider is refused too: the provider is the
    parent's, like the brain, and it decides which key is billed. Patterns are
    off, as for CRON.md: they are for chat commands only (D10).
    """
    from .brain._aliases import split_effort
    from .brain._resolve import (
        DEFAULT_ALIAS,
        ResolveError,
        describe_resolve_error,
        select_for_person,
        selection_for_task,
    )

    # No selection is this long; a longer one is refused before it is resolved.
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 200 or kind is None:
        logger.warning(
            "Task %d deferred subtask model %.80r is not one the child can run, "
            "using the parent's",
            task.id, raw,
        )
        return None
    raw = raw.strip()
    base, suffix_effort = split_effort(raw)
    if base.lower() == DEFAULT_ALIAS:
        return None, suffix_effort, None
    picked = select_for_person(
        raw, config, kind=kind, provider=task.provider,
        is_admin=config.is_admin(task.user_id),
    )
    if isinstance(picked, ResolveError) or picked.provider_changed:
        reason = (
            describe_resolve_error(picked) if isinstance(picked, ResolveError)
            else "it names another provider"
        )
        logger.warning(
            "Task %d deferred subtask model %.80r refused (%.200s), using the parent's",
            task.id, raw, reason,
        )
        return None
    model, selection_effort = selection_for_task(
        config, picked.model, kind=kind, provider=task.provider,
    )
    return (
        model or None,
        picked.effort or selection_effort,
        model_namespace_for_kind(kind) if model else None,
    )


def _file_effort(task: db.Task, raw: Any) -> str | None:
    """A subtask file's own ``effort``, or ``None`` when it is not a level."""
    if isinstance(raw, str) and raw.strip().lower() in EFFORT_LEVELS:
        return raw.strip().lower()
    logger.warning(
        "Task %d deferred subtask effort %.80r is not one of %s, using the parent's",
        task.id, raw, ", ".join(sorted(EFFORT_LEVELS)),
    )
    return None


def _process_deferred_subtasks(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Process deferred subtask creation requests from JSON file.

    Returns count of subtasks created.
    """
    loaded = _load_deferred_json(user_temp_dir, task.id, "subtasks")
    if loaded is None:
        return 0
    path, data = loaded

    # Admin-only: non-admin users cannot create subtasks
    if not config.is_admin(task.user_id):
        logger.warning(
            "Non-admin user %s attempted deferred subtask creation (task %d), ignoring",
            task.user_id, task.id,
        )
        deferred.unlink(path)
        return 0

    # A wake's children would run outside its queue with no assignment_id, so
    # nothing they spend would reach the assignment's budget.
    if task.source_type == "assignment":
        logger.warning(
            "Assignment wake task %d asked for %d deferred subtask(s); "
            "a wake may not spawn subtasks, ignoring",
            task.id, len(data),
        )
        deferred.unlink(path)
        if task.assignment_id is not None:
            from istota.assignments import store as assignment_store
            with db.get_db(config.db_path) as conn:
                assignment_store.insert_event(
                    conn, task.assignment_id, kind="subtasks_refused", actor="system",
                    payload={"task_id": task.id, "count": len(data)},
                )
                conn.commit()
        return 0

    # `task.user_id` is pinned onto every subtask below and does not vary
    # across the loop, so an id `db.create_task` refuses fails all of them
    # identically — and would escape into `_drain_deferred_ops` (ISSUE-402),
    # which since ISSUE-469 contains it but still records an ERROR per task
    # for a condition the row itself already settles. Refused once, here.
    if not is_scopable_user_id(task.user_id):
        logger.warning(
            "Task %d deferred subtasks ignored: user id %r cannot name a "
            "per-user directory",
            task.id, task.user_id,
        )
        deferred.unlink(path)
        return 0

    max_subtasks = config.scheduler.max_subtasks_per_task
    max_depth = config.scheduler.max_subtask_depth
    max_chars = config.scheduler.max_subtask_prompt_chars
    # Resolved once: it depends on the parent row and the config, not on the
    # entry. The drop is reported from the loop instead, at the point a child
    # actually takes the default, and only for the first such child.
    inherited_model, dropped_model = _inherited_model(task, config)
    inherited_namespace = task.model_namespace if inherited_model else None
    try:
        child_kind = resolve_brain_kind(
            "subtask", config.brain, override=task.brain or None,
        ).kind
    except Exception:  # noqa: BLE001 — a routing read must not break the drain
        child_kind = None
    drop_reported = False
    created: list[str] = []
    with db.get_db(config.db_path) as conn:
        # Depth gate: refuse to extend a chain that's already at or past the cap.
        # parent_depth >= max_depth means a new child would land at depth+1 > max.
        # A cap of 0 fails closed and refuses every subtask, and a cap above
        # the depth walk's own limit is that limit, since the walk stops
        # counting there (ISSUE-1246).
        parent_depth = db.get_subtask_depth(conn, task.id)
        if parent_depth >= min(max_depth, db.SUBTASK_DEPTH_HARD_CAP):
            logger.warning(
                "Task %d at subtask depth %d >= max_subtask_depth %d, "
                "refusing %d deferred subtask(s)",
                task.id, parent_depth, max_depth, len(data),
            )
            deferred.unlink(path)
            return 0

        for entry in data:
            if len(created) >= max_subtasks:
                logger.warning(
                    "Task %d hit deferred subtask limit (%d), ignoring remaining entries",
                    task.id, max_subtasks,
                )
                break
            # A malformed entry must never be dropped silently (ISSUE-135): a
            # deferred subtask that goes unexecuted with no log, no retry, and
            # no signal is the worst failure mode. The one documented key is
            # `prompt`; `command` is NOT supported. Warn loudly (naming the keys
            # present) instead of a silent `continue` so the miss is diagnosable.
            if not isinstance(entry, dict):
                logger.warning(
                    "Task %d deferred subtask entry is not an object (%r), skipping",
                    task.id, type(entry).__name__,
                )
                continue
            prompt = entry.get("prompt", "")
            if not isinstance(prompt, str):
                logger.warning(
                    "Task %d deferred subtask 'prompt' is not text (%r), skipping",
                    task.id, type(prompt).__name__,
                )
                continue
            if not prompt:
                keys = sorted(entry.keys())
                hint = ""
                if "command" in entry:
                    hint = (
                        " — 'command' is not a supported deferred-subtask key; "
                        "subtasks take a natural-language 'prompt'"
                    )
                logger.warning(
                    "Task %d deferred subtask entry has no 'prompt' (keys: %s), skipping%s",
                    task.id, keys, hint,
                )
                continue
            if max_chars > 0 and len(prompt) > max_chars:
                logger.warning(
                    "Task %d deferred subtask prompt too long (%d > %d chars), skipping",
                    task.id, len(prompt), max_chars,
                )
                continue
            # The room and the route are the parent's (ISSUE-1140). The file
            # is written from inside the task, so a prompt injection can write
            # it; a target read from it could name another user's room.
            conv_token = task.conversation_token
            output_target = task.output_target
            # "stream" is the parent's own live view; nothing tails the child's.
            if output_target and output_target.strip() == "stream":
                output_target = None
            if not output_target and conv_token:
                output_target = "talk"
            priority = entry.get("priority", 5)
            if (
                isinstance(priority, bool)
                or not isinstance(priority, int)
                or not 1 <= priority <= 10
            ):
                logger.warning(
                    "Task %d deferred subtask priority %r is not an integer "
                    "from 1 to 10, using 5",
                    task.id, priority,
                )
                priority = 5
            # The file's `model` and `effort` are read, validated like a
            # `!model` prefix; what does not validate is the parent's. Unlike
            # a prefix, a file model with no effort keeps the parent's effort,
            # as subtasks always have.
            model, effort, model_namespace = (
                inherited_model, task.effort, inherited_namespace,
            )
            selection_effort = None
            file_model_used = False
            if entry.get("model") is not None:
                selected = _file_model_selection(
                    task, config, child_kind, entry.get("model"),
                )
                if selected is not None:
                    model, selection_effort, model_namespace = selected
                    file_model_used = True
            if entry.get("effort") is not None:
                effort = _file_effort(task, entry.get("effort")) or selection_effort or effort
            elif selection_effort:
                effort = selection_effort
            if dropped_model and not file_model_used and not drop_reported:
                dropped_name, parent_ns, child_ns = dropped_model
                logger.info(
                    "Task %d subtask: not inheriting model %r across a "
                    "namespace change (%s -> %s); the child uses its own "
                    "brain's default",
                    task.id, dropped_name, parent_ns, child_ns,
                )
                drop_reported = True
            db.create_task(
                conn,
                prompt=prompt,
                user_id=task.user_id,
                source_type="subtask",
                parent_task_id=task.id,
                conversation_token=conv_token,
                # Who reads the room travels with the token: the reach gate and
                # the group set read these off the row, and a subtask without
                # them would be answered as a private principal turn.
                is_group_chat=task.is_group_chat,
                audience=task.audience,
                guest_participant_id=task.guest_participant_id,
                priority=priority,
                queue=task.queue,
                output_target=output_target,
                talk_delivery_token=task.talk_delivery_token,
                # The parent's model and effort unless the file named valid
                # ones; see `_inherited_model` for when the parent's model
                # does not travel.
                model=model,
                effort=effort,
                # And the parent's brain, which is not the deferred JSON's to
                # choose. A subtask's source_type is "subtask", so without this
                # it would take `[brain.source_type_overrides]["subtask"]` and
                # could silently run a different brain from the parent that
                # spawned it.
                brain=task.brain,
                # And its provider, like its brain (model-catalogue D22): the
                # inherited model is an id within it.
                provider=task.provider,
                # The recorded namespace travels with the model it describes
                # and only with it (ISSUE-420): the parent's for an inherited
                # model, the child's brain's for one the file named, which was
                # resolved there; nothing for a parent pin `_inherited_model`
                # dropped.
                model_namespace=model_namespace,
            )
            created.append(prompt)

    if created:
        logger.info(
            "Created %d deferred subtasks for task %d (prompts: %s)",
            len(created), task.id,
            ", ".join(repr(p[:80]) for p in created),
        )
    deferred.unlink(path)
    return len(created)


def _process_deferred_istota_events(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Apply the task's queued events on Istota's own calendar (`sharing.events`).

    The calendar skill writes ``istota_event_upsert`` and ``istota_event_cancel``
    entries to ``task_<id>_istota_events.json``. `events.apply_ops` takes the
    user from the task, refuses a UID another user owns and applies at most
    ``[sharing] events_per_task`` entries, counting refused ones, so a file the
    model wrote itself cannot exceed the cap the skill keeps. A task the
    ``calendar`` scope is withheld from applies nothing: guests' and briefing
    research's files never reach here, but a task nobody asked in a shared room
    does.

    Returns the number of entries applied.
    """
    loaded = _load_deferred_json(user_temp_dir, task.id, "istota_events")
    if loaded is None:
        return 0
    path, data = loaded

    from istota.mail.support import own_addresses
    from istota.rooms.scopes import withheld_for_task
    from istota.sharing import events
    from istota.skills._loader import load_skill_index

    skill_index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
    with db.get_db(config.db_path) as conn:
        if "calendar" in withheld_for_task(
            conn, task, skill_index=skill_index,
            own_addresses=own_addresses(config, task.user_id),
        ):
            logger.warning(
                "Task %d: the calendar scope is withheld, %d queued event op(s) dropped",
                task.id, len(data),
            )
            deferred.unlink(path)
            return 0
        report = events.apply_ops(conn, config, task, data)
        conn.commit()
    for index, code in report.refused:
        logger.warning("Task %d istota event op %d refused: %s", task.id, index, code)
    if report.dropped:
        logger.warning(
            "Task %d hit the event limit (%d), %d op(s) dropped",
            task.id, config.sharing.events_per_task, report.dropped,
        )
    if report.applied:
        logger.info("Applied %d istota event op(s) for task %d", report.applied, task.id)
    deferred.unlink(path)
    if report.invitations:
        # After the commit, so no SMTP exchange runs under the write lock.
        from istota.mail.send import task_mail_limits
        from istota.sharing import itip

        itip.deliver_invitations(
            config, task.user_id, report.invitations,
            limits=task_mail_limits(None, config, task), task_id=task.id,
        )
    return report.applied


def _process_retired_deferred_files(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Log and discard deferred files whose handler has been retired.

    ISSUE-427. The names in ``_RETIRED_DEFERRED_SUFFIXES`` stay recognized, so
    neither the retry purge nor the unconsumed-file warning changes behaviour
    for them; what changes is that nothing replays the contents. A model can
    still be prompted into writing one of these files, and the honest outcome
    is a log line saying it was discarded rather than either silence or a
    warning calling a once-real name a hallucination.

    ``config`` is unused and kept so the signature matches every other handler
    ``_drain_deferred_ops`` calls in sequence.

    Returns the number of files removed.
    """

    count = 0
    for suffix in _RETIRED_DEFERRED_SUFFIXES:
        path = user_temp_dir / f"task_{task.id}_{suffix}.json"
        if not deferred.exists(path):
            continue
        try:
            deferred.unlink(path, missing_ok=False)
        except OSError as e:
            # Reachable: the per-user temp dir is writable from the sandbox, so
            # a task can plant a *directory* under this name and `unlink` raises
            # IsADirectoryError. Say so rather than reporting a discard that did
            # not happen — the entry then stays, and because the name is in
            # `_KNOWN_DEFERRED_SUFFIXES` the unconsumed-file pass will not flag
            # it either, so this line is the only trace. `_purge_deferred_files_for_retry`
            # shares the blind spot.
            logger.warning(
                "Could not remove retired deferred %s for task %d: %s",
                suffix, task.id, e,
            )
            continue
        logger.warning(
            "Discarded deferred %s file for task %d: the framework no longer "
            "processes this op (ISSUE-427)",
            suffix, task.id,
        )
        count += 1
    return count


def _process_deferred_sent_emails(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Process deferred sent email records from JSON file.

    The email skill records a send in the database as it makes it, so an entry
    is here for one of two reasons: that write failed, and the send is recorded
    now, or the send named an address to grant. A send already recorded for this
    task is not recorded again.

    An entry naming an ``own_send_address`` (the one address the user named
    for a fresh send) grants it on the thread room the send minted, only when
    `thread_grants.verified_own_send` finds the send seam's own record of that
    send for this task and Message-ID, the room bound to that Message-ID, and
    the same address worked out again from the task row: the file is the
    task's, so its claim is never the authority. A grant that fails is logged
    and costs nothing else.

    Returns count of sent emails recorded.
    """
    from .mail import thread_grants
    from .transport import routing
    from .transport.email import threads as email_threads

    loaded = _load_deferred_json(user_temp_dir, task.id, "sent_emails")
    if loaded is None:
        return 0
    path, data = loaded

    count = 0
    with db.get_db(config.db_path) as conn:
        for entry in data:
            # Same reason as the KV loop's guard: a non-dict entry would raise
            # outside the try below and lose the rest of the drain (ISSUE-451).
            if not isinstance(entry, dict):
                logger.warning(
                    "Skipping non-dict sent-email entry (%s) for task %d",
                    type(entry).__name__, task.id,
                )
                continue
            message_id = entry.get("message_id", "")
            to_addr = entry.get("to_addr", "")
            if not message_id or not to_addr:
                continue
            # Everything but the identity comes off the file, which the task
            # wrote: each field is taken only in the type the skill writes it.
            to = _str_list(entry.get("to")) or [to_addr]
            in_reply_to = _str_or_none(entry.get("in_reply_to"))
            references = _str_or_none(entry.get("references"))
            cc = _str_list(entry.get("cc"))
            try:
                if db.sent_email_recorded(
                    conn, user_id=task.user_id, task_id=task.id, message_id=message_id,
                ):
                    room = email_threads.sent_thread_room(
                        conn, user_id=task.user_id, message_id=message_id,
                    )
                else:
                    db.record_sent_email(
                        conn,
                        user_id=task.user_id,
                        message_id=message_id,
                        to_addr=to_addr,
                        subject=entry.get("subject"),
                        task_id=task.id,
                        in_reply_to=in_reply_to,
                        references=references,
                        conversation_token=task.conversation_token,
                        talk_delivery_token=task.talk_delivery_token,
                        origin_target=routing.origin_descriptor(task, conn),
                    )
                    count += 1
                    room = email_threads.register_sent_thread(
                        conn, config, user_id=task.user_id, message_id=message_id,
                        in_reply_to=in_reply_to, references=references,
                        to=to, cc=cc,
                        subject=_str_or_none(entry.get("subject")),
                        body=_str_or_none(entry.get("body")), task_id=task.id,
                        markdown=entry.get("markdown") is True,
                    )
            except Exception as e:
                logger.warning(
                    "Failed to record sent email for task %d: %s", task.id, e,
                )
                continue
            claimed = entry.get("own_send_address")
            if room is None or claimed is None:
                continue
            try:
                address = thread_grants.verified_own_send(
                    conn, config, task, claimed=claimed, recipients=[*to, *cc],
                    message_id=message_id, in_reply_to=in_reply_to,
                    references=references, room=room,
                )
                if address is not None:
                    thread_grants.grant(
                        conn, user_id=task.user_id, thread_key=room.token,
                        address=address, source="own_send", task_id=task.id,
                    )
            except Exception as e:
                logger.warning(
                    "Task %d: could not write the own_send grant (%s)",
                    task.id, type(e).__name__,
                )

    if count:
        logger.info("Recorded %d deferred sent emails for task %d", count, task.id)
    deferred.unlink(path)
    return count


def _process_deferred_mail_grants(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Grant the address a fresh Gmail send named, on the thread Gmail started.

    The email skill writes one entry per such send (`thread_key`, `address`,
    `source`, `message_id`). The file is the task's, so none of it is the
    authority: `thread_grants.verified_gmail_own_send` requires the send
    seam's own record of this task's send of that Message-ID to that address
    on that Gmail thread, the same address worked out again from the task
    row, and Gmail still connected. Only `own_send` is written here. An entry
    that fails is a WARNING naming the task, and the file is removed.

    Returns the number of grants written.
    """
    from .mail import thread_grants

    loaded = _load_deferred_json(user_temp_dir, task.id, "mail_grants")
    if loaded is None:
        return 0
    path, data = loaded

    count = 0
    with db.get_db(config.db_path) as conn:
        for entry in data:
            if not isinstance(entry, dict) or entry.get("source") != "own_send":
                logger.warning(
                    "Task %d: a deferred mail grant that is not an own_send entry "
                    "was dropped", task.id,
                )
                continue
            thread_key = entry.get("thread_key")
            try:
                address = thread_grants.verified_gmail_own_send(
                    conn, config, task, claimed=entry.get("address"),
                    thread_key=thread_key, message_id=entry.get("message_id"),
                )
                if address is None:
                    continue
                thread_grants.grant(
                    conn, user_id=task.user_id, thread_key=thread_key,
                    address=address, source="own_send", task_id=task.id,
                )
                count += 1
            except Exception as e:
                logger.warning(
                    "Task %d: could not write the Gmail own_send grant (%s)",
                    task.id, type(e).__name__,
                )

    if count:
        logger.info("Granted %d Gmail thread recipients for task %d", count, task.id)
    deferred.unlink(path)
    return count


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


_GROUP_SCOPE_PREFIX = "group:"


def _group_of_scope(scope: object) -> str | None:
    """The group a deferred op's ``scope`` names, or None for anything else.

    Exact prefix and a valid id, nothing looser: the scope is model-written, and
    a scope that is neither absent, ``"shared"`` nor this is refused rather than
    falling through to the task's own store.
    """
    if not isinstance(scope, str) or not scope.startswith(_GROUP_SCOPE_PREFIX):
        return None
    group_id = scope[len(_GROUP_SCOPE_PREFIX):]
    return group_id if db.is_valid_group_id(group_id) else None


def _is_member(conn, group_id: str, user_id: str) -> bool:
    """``db.is_group_member``, with a database error read as a refusal."""
    try:
        return db.is_group_member(conn, group_id, user_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("group membership check failed for %s: %s", group_id, e)
        return False


def _read_only_groups(config, conn, task, group_id: str) -> frozenset[str]:
    from istota.groups.system import task_read_only_groups

    return task_read_only_groups(config, task.user_id, [group_id], conn)


def _task_groups(config, conn, task) -> list[str]:
    """``room_scopes.task_group_ids``, with a database error read as none."""
    from istota.mail.support import own_addresses
    from istota.rooms.scopes import task_group_ids

    try:
        return task_group_ids(
            conn, task, own_addresses=own_addresses(config, task.user_id),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("group resolution failed for task %d: %s", task.id, e)
        return []


def _apply_kv_set_op(op, entry, read, write, task_id, namespace, key) -> bool:
    """Replay one set-op against whichever store ``read``/``write`` address.

    Re-reads the current value at apply time, so ops queued by different tasks
    compose. True when a value was written.
    """
    members = entry.get("members") or []
    keep_newest = entry.get("keep_newest")
    if op == "set-trim":
        # bool is an int subclass, and `keep_newest: true` would otherwise
        # trim to one member.
        if (
            not isinstance(keep_newest, int)
            or isinstance(keep_newest, bool)
            or keep_newest < 0
        ):
            logger.warning(
                "Bad set-trim op for task %d: keep_newest=%r", task_id, keep_newest,
            )
            return False
    elif not isinstance(members, list):
        logger.warning("Bad %s op for task %d: members not a list", op, task_id)
        return False
    row = read()
    if row is None and op == "set-trim":
        return False  # Nothing to trim; don't create the key.
    current: list = []
    if row is not None:
        try:
            parsed = json.loads(row["value"])
        except json.JSONDecodeError:
            logger.warning(
                "Skipping %s for task %d: %s/%s is not valid JSON",
                op, task_id, namespace, key,
            )
            return False
        if not isinstance(parsed, list):
            logger.warning(
                "Skipping %s for task %d: %s/%s is not a JSON array",
                op, task_id, namespace, key,
            )
            return False
        current = parsed
    if op == "set-add":
        seen = set(current)
        new_members = list(current)
        for m in members:
            if m not in seen:
                new_members.append(m)
                seen.add(m)
    elif op == "set-trim":
        # Re-read means the trim composes with set-adds queued earlier in the
        # same task, and lands on the real size. Negative index, not
        # len()-keep: the latter clamps at -len when keep > len and silently
        # drops members.
        new_members = current[-keep_newest:] if keep_newest else []
    else:
        to_remove = set(members)
        new_members = [m for m in current if m not in to_remove]
    write(json.dumps(new_members))
    return True


def _process_deferred_kv_ops(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Process deferred KV store operations from JSON file.

    When Claude runs `istota-skill kv set|delete|set-add|set-remove|set-trim`
    inside the sandbox, the skill CLI writes operations to a deferred file. The
    scheduler processes them here. The set ops re-read the current value from
    the DB before applying their change, so concurrent ops across tasks compose
    correctly.

    An op's ``scope`` picks the store: absent is the task user's own,
    ``"shared"`` is ``shared_kv``, ``"group:<id>"`` is that group's
    ``group_kv`` and is applied only while ``task.user_id`` is a current
    member and the group is in the task's resolved set
    (``room_scopes.task_group_ids``, multiplayer D21), re-derived here from the
    task row because the op file is model-written and cannot carry it. Any
    other scope is refused.

    Returns count of operations processed.
    """
    loaded = _load_deferred_json(user_temp_dir, task.id, "kv_ops")
    if loaded is None:
        return 0
    path, data = loaded
    if _drop_incognito_ops(task, path, "kv_ops"):
        return 0

    count = 0
    task_groups: list[str] | None = None
    with db.get_db(config.db_path) as conn:
        # The set-ops read, then write. Without an explicit write lock the first
        # op's read runs in autocommit, and two workers replaying onto one key
        # (a group key is shared across users) could each lose the other's add.
        conn.execute("BEGIN IMMEDIATE")
        for entry in data:
            # `_load_deferred_json` checks the outer list only, and the file is
            # model-authored, so a bare string in it reaches `.get` and raises
            # an AttributeError from *outside* the per-op guard below — taking
            # the rest of the batch and every later drain handler with it. The
            # health and KG loops already skip a non-dict entry (ISSUE-451).
            # Logged rather than dropped in silence, the rule the subtasks
            # loop states for itself: a KV write the model believes it made
            # and that vanished with no journal line is the sharp version of
            # this failure.
            if not isinstance(entry, dict):
                logger.warning(
                    "Skipping non-dict KV op entry (%s) for task %d",
                    type(entry).__name__, task.id,
                )
                continue
            op = entry.get("op")
            namespace = entry.get("namespace", "")
            key = entry.get("key", "")
            if not namespace or not key:
                continue
            # The sandbox has no database, so a task's `kv set` lands here as
            # JSON rather than as a CLI call — which means the skill's own
            # refusal never ran for it. This is the enforcement point that
            # covers a sandboxed task, and the op file is model-written, so
            # the namespace is checked against the value in the JSON.
            if is_reserved_namespace(namespace):
                logger.warning(
                    "Deferred KV op for task %d names reserved namespace %r; refused",
                    task.id, namespace,
                )
                continue
            # Shared-scope writes are gated on the task's *trusted* identity
            # (task.user_id, never the JSON), fail-closed via is_shared_kv_writer.
            # Set-ops never carry scope:"shared" (rejected at the skill), so the
            # shared branch only handles whole-value set/delete.
            scope = entry.get("scope")
            if scope == "shared":
                if not config.is_shared_kv_writer(task.user_id):
                    logger.warning(
                        "shared KV write denied for task %d user %s (%s %s/%s)",
                        task.id, task.user_id, op, namespace, key,
                    )
                    continue
                # A correspondent's mail on an email thread room runs as the
                # host; the skill's own refusal never ran for a sandboxed task.
                from istota.mail.support import own_addresses

                if not _owners_own_turn(
                    conn, task.id, task.user_id,
                    own_addresses=own_addresses(config, task.user_id),
                ):
                    logger.warning(
                        "shared KV write denied for task %d user %s: not the "
                        "user's own turn (%s %s/%s)",
                        task.id, task.user_id, op, namespace, key,
                    )
                    continue
                try:
                    if op == "set":
                        db.shared_kv_set(
                            conn, namespace, key,
                            entry.get("value", ""), task.user_id,
                        )
                        count += 1
                    elif op == "delete":
                        db.shared_kv_delete(conn, namespace, key)
                        count += 1
                    else:
                        logger.warning(
                            "Unsupported shared KV op %r for task %d", op, task.id,
                        )
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "Failed to process shared KV op for task %d: %s",
                        task.id, e,
                    )
                continue
            if scope is not None:
                group_id = _group_of_scope(scope)
                if task_groups is None:
                    task_groups = _task_groups(config, conn, task)
                if (
                    group_id is None
                    or group_id not in task_groups
                    or not _is_member(conn, group_id, task.user_id)
                    or group_id in _read_only_groups(config, conn, task, group_id)
                ):
                    logger.warning(
                        "group KV write denied for task %d user %s (%s %r %s/%s)",
                        task.id, task.user_id, op, scope, namespace, key,
                    )
                    continue

                def read():
                    return db.group_kv_get(conn, group_id, namespace, key)

                def write(value):
                    db.group_kv_set(conn, group_id, namespace, key, value, task.user_id)

                def delete():
                    db.group_kv_delete(conn, group_id, namespace, key)
            else:
                def read():
                    return db.kv_get(conn, task.user_id, namespace, key)

                def write(value):
                    db.kv_set(conn, task.user_id, namespace, key, value)

                def delete():
                    db.kv_delete(conn, task.user_id, namespace, key)
            try:
                if op == "set":
                    write(entry.get("value", ""))
                    count += 1
                elif op == "delete":
                    delete()
                    count += 1
                elif op in ("set-add", "set-remove", "set-trim"):
                    if _apply_kv_set_op(op, entry, read, write, task.id, namespace, key):
                        count += 1
                else:
                    logger.warning(
                        "Unknown KV op %r in deferred file for task %d", op, task.id,
                    )
            except Exception as e:
                logger.warning(
                    "Failed to process KV op for task %d: %s", task.id, e,
                )

    if count:
        logger.info("Processed %d deferred KV ops for task %d", count, task.id)
    deferred.unlink(path)
    return count


def _process_deferred_sender_flags(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Record that the mail a task answered looks like an injection attempt.

    The file is model-written, and the first dict entry's ``reason`` is all that
    is read from it. The sender and the user come from the task and its
    ``processed_emails`` row (`sender_flags.record_flag`), so a mail telling the
    model to name someone else has nowhere to name them. A database error leaves
    the file for the retry purge and reaches the drain's per-handler guard.

    Returns the number of rows written.
    """
    loaded = _load_deferred_json(user_temp_dir, task.id, "sender_flags")
    if loaded is None:
        return 0
    path, data = loaded

    from istota.mail import sender_flags

    entry = next((item for item in data if isinstance(item, dict)), None)
    if entry is None:
        logger.info("Task %d: sender flag not recorded: no_entry", task.id)
        deferred.unlink(path)
        return 0

    reason = sender_flags.normalize_reason(entry.get("reason"))
    with db.get_db(config.db_path) as conn:
        outcome = sender_flags.record_flag(conn, config, task, reason)
        conn.commit()
    logger.info("Task %d: sender flag %s (reason %s)", task.id, outcome, reason)
    deferred.unlink(path)
    return 1 if outcome == sender_flags.RECORDED else 0


def _process_deferred_user_alerts(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Process deferred user alert requests from JSON file.

    When the agent detects suspicious inbound content (social engineering,
    prompt injection, exfiltration attempts), it writes alerts to a deferred
    file. The scheduler posts them to the user's alerts channel after task
    completion.

    **Collapsed onto one row per (task, alert type), and capped.** The array is
    model-authored and nothing bounds its length, so one durable notification per
    entry would let a single task leave hundreds of rows in the user's bell, each
    firing its own push. The entries a type accumulates become that row's body and
    its ``params``; past ``MAX_DEFERRED_ALERTS_PER_TASK`` they are dropped with a
    warning naming the count, the same shape ``max_subtasks_per_task`` uses.

    Delivery goes through the notification store rather than a bare
    ``send_notification``, so the push and the durable row cannot disagree: this
    used to send and then unlink the file, which meant a user with no alert
    destination configured had the model's security finding deleted with nothing
    anywhere to show for it.

    Returns the number of alert entries accepted.
    """
    loaded = _load_deferred_json(user_temp_dir, task.id, "user_alerts")
    if loaded is None:
        return 0
    path, data = loaded
    if _drop_incognito_ops(task, path, "user_alerts"):
        return 0

    from istota.notifications.resolvers import task_alert

    # Insertion-ordered, so the first type seen leads the log line.
    by_type: dict[str, list[str]] = {}
    count = 0
    dropped = 0
    for entry in data:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("message")
        message = raw.strip() if isinstance(raw, str) else ""
        if not task_alert.flatten_body(message):
            continue
        if count >= task_alert.MAX_DEFERRED_ALERTS_PER_TASK:
            dropped += 1
            continue
        by_type.setdefault(task_alert.normalize_alert_type(entry.get("type")), []).append(
            message
        )
        count += 1

    if dropped:
        logger.warning(
            "Task %d wrote %d deferred user alert(s) over the cap of %d; the "
            "rest were dropped",
            task.id, dropped, task_alert.MAX_DEFERRED_ALERTS_PER_TASK,
        )

    recorded = not by_type
    if by_type:
        # Guarded as a whole. `write_notification` and `deliver_pending` never
        # raise, but `db.get_db` can. The drain's own per-handler guard
        # (ISSUE-469) would catch that too, and containment is not what this
        # one is for: the except below *recovers*, sending the alert directly
        # with no row. Letting it reach the drain instead would contain the
        # exception and lose the alert, which is the outcome the fallback
        # exists to prevent.
        try:
            results = []
            # A connection of this function's own, and that is safe here rather
            # than asserted to be: `_drain_deferred_ops` runs after
            # `process_one_task`'s status-writing transaction has closed, from
            # function-body scope in both of its callers. Nothing holds a write
            # lock on the framework DB.
            with db.get_db(config.db_path) as conn:
                for alert_type, messages in by_type.items():
                    results.append((alert_type, task_alert.write(
                        conn, task.user_id,
                        dedup_key=task_alert.deferred_key(task.id, alert_type),
                        title=_deferred_alert_title(alert_type, task.id),
                        body=_deferred_alert_body(messages),
                        severity=task_alert.severity_for(alert_type),
                        # Actionable by name, for the two grades that are pushed
                        # — an "action needed" notice says so and a security
                        # finding the model raised is something to look at. The
                        # panel renders no button because there is no in-app
                        # object to act on; `status_note` says so. A `note` is
                        # not actionable: nothing is being asked of the reader.
                        actionable=task_alert.delivers(alert_type),
                        params={"messages": messages, "alert_type": alert_type,
                                "task_id": task.id},
                        room_token=task.conversation_token,
                    )))
            # Only the loud grades are handed to the sender. A `note` is a row in
            # the bell and nothing more — the thread it is about is already in
            # the room the user reads, so a push would restate something visible
            # a few lines up (ISSUE-311).
            deliver_pending(config, [
                r for alert_type, r in results if task_alert.delivers(alert_type)
            ])
            # A written row is enough to release the evidence file, whether or
            # not anything was pushed for it. That was already true for a send
            # that reached nobody; a grade that deliberately sends nothing is the
            # same case arrived at on purpose.
            recorded = any(r is not None for _, r in results)
        except Exception:
            logger.warning(
                "Could not record the deferred user alerts for task %d",
                task.id, exc_info=True,
            )
            # Fall back to what this path did before the inbox existed: send
            # directly, with no row. Routing the alert through the database
            # bought durability, and it must not also become a way to lose the
            # alert outright — a locked or unwritable DB would otherwise mean no
            # row, no push, and the file deleted below, which is a strictly
            # worse outcome than the one this whole change set out to fix.
            recorded = _send_deferred_alerts_unrecorded(config, task, by_type)

    if count:
        logger.info(
            "Recorded %d deferred user alert(s) for task %d in %d notification(s)",
            count, task.id, len(by_type),
        )

    if recorded:
        deferred.unlink(path)
    else:
        # Nothing holds this alert now: no row was written and no destination
        # accepted the fallback push. Deleting the file here is exactly the
        # "the model raised an alert and the evidence was deleted" failure the
        # inbox exists to end, so the file stays. The ERROR below is its only
        # report — `_warn_unconsumed_deferred_files` will *not* mention it,
        # because `user_alerts` is a known suffix and the scan skips those by
        # construction. The file is left for a human, not for the scan.
        logger.error(
            "Deferred user alerts for task %d were neither recorded nor "
            "delivered; leaving %s in place",
            task.id, path.name,
        )
    return count


def _deferred_alert_body(messages: list[str]) -> str:
    """What a push carries of the messages, which the bell shows as written."""
    from istota.notifications.resolvers import task_alert

    return task_alert.messages_text([task_alert.flatten_body(m) for m in messages])


def _send_deferred_alerts_unrecorded(
    config: Config, task: db.Task, by_type: dict[str, list[str]],
) -> bool:
    """Push the alerts with no row behind them. Returns whether any got through.

    The pre-inbox behaviour, kept as the fallback for a framework DB that could
    not be opened. It touches no database, which is the property that makes it
    a usable last resort here.

    **A `note` is skipped rather than rescued, and skipping one withholds the
    return value.** This path exists to save a push that would otherwise be lost,
    and the quiet grade has no push to save — sending one here would reintroduce
    the exact interruption it exists to withhold, on the one path where the
    reader cannot dismiss it from the panel, because no row was written.

    But the caller unlinks the evidence file on a True return, and a mixed drain
    would otherwise report True on the strength of the security alert it *did*
    push while the note it skipped was held by nothing at all: no row, no send,
    and then no file. So a skip is reported as "not fully delivered" even when
    another grade got through. The cost is a file left behind next to an alert
    that did reach someone, which the unconsumed-file warning names; the
    alternative is silently discarding the thing the model wrote.
    """
    from istota.notifications.delivery import send_notification
    from istota.notifications.resolvers import task_alert

    delivered = False
    skipped: list[str] = []
    for alert_type, messages in by_type.items():
        if not task_alert.delivers(alert_type):
            # Named in the log, because this is the one path where a note is
            # neither stored nor sent and the file is its only record.
            skipped.append(f"{alert_type} ({len(messages)})")
            continue
        title = _deferred_alert_title(alert_type, task.id)
        text = f"{title}\n\n{_deferred_alert_body(messages)}"
        try:
            if send_notification(config, task.user_id, text, purpose="alert",
                                 title=title):
                delivered = True
        except Exception:
            logger.warning(
                "Fallback delivery of a deferred user alert for task %d failed",
                task.id, exc_info=True,
            )
    if skipped:
        logger.warning(
            "Task %d wrote %s deferred alert(s) of a grade this fallback does "
            "not deliver, and no row was written for them; keeping the "
            "evidence file",
            task.id, ", ".join(skipped),
        )
    return delivered and not skipped


def _deferred_alert_title(alert_type: str, task_id: int) -> str:
    """The bot's own framing around the model's text.

    An em dash rather than parentheses because the title is flattened before it
    is stored and delivered, and `confirmations._MARKUP_CHARS` takes brackets of
    every kind — `Security alert (task #3)` would arrive as `Security alert task
    #3`.
    """
    from istota.notifications.resolvers import task_alert

    if alert_type == task_alert.ALERT_TYPE_ACTION_NEEDED:
        return f"Action needed — task #{task_id}"
    if alert_type == task_alert.ALERT_TYPE_SECURITY:
        return f"Security alert — task #{task_id}"
    # The quiet grade's label has to be quiet too, and it is also the
    # fall-through: `normalize_alert_type` admits nothing else, so this is what
    # an ordinary FYI ends up wearing. "Security alert" over a note about a
    # handed-off email thread is the wrong word in the one place a reader
    # scanning the panel actually reads — which is what the unguarded
    # fall-through used to produce, and what a fourth grade added without a
    # branch here would produce again.
    return f"Note — task #{task_id}"


def _log_unmatched_kg_op(op: str, task: db.Task) -> None:
    # Missing, no longer current, or another user's fact: one answer for all
    # three. The CLI refuses each of those before it queues an op
    # (ISSUE-1080), so reaching here means the fact changed after the model
    # was told the op would apply, and the model has already answered.
    logger.warning(
        "Deferred KG %s for task %d matched no current fact of user %s",
        op, task.id, task.user_id,
    )


def _apply_deferred_add_fact(conn, task: db.Task, entry: dict) -> bool:
    """Store one queued fact. Returns False when nothing was written.

    The CLI checked it against the database as it was then. What changed
    since is logged without the fact's text, and does not lose the statement.
    An op with none of the newer fields is stored beside what it resembles,
    as every fact here is: `keep_both` only records what the CLI was told.
    """
    from .memory.knowledge_graph import get_fact, gives_other_dates, write_fact

    subject = entry.get("subject", "")
    predicate = entry.get("predicate", "")
    object_val = entry.get("object", "")
    if not (subject and predicate and object_val):
        return False
    replaces = entry.get("replaces") or []
    if not isinstance(replaces, list) or not all(type(i) is int for i in replaces):
        raise ValueError("replaces is not a list of fact ids")

    def write(replaced: list[int]):
        return write_fact(
            conn, task.user_id, subject, predicate, object_val,
            valid_from=entry.get("valid_from"), valid_until=entry.get("valid_until"),
            replaces=replaced, source_task_id=task.id,
            source_type=entry.get("source_type", "user_stated"),
        )

    result = write(replaces)
    if result.reason in ("replaces_not_current", "replaces_not_started"):
        logger.warning(
            "Deferred KG add_fact for task %d names a fact it cannot replace (%s); "
            "storing it without ending one", task.id, result.reason,
        )
        result = write([])
    if result.fact_id is None:
        logger.warning(
            "Deferred KG add_fact for task %d was refused: %s", task.id, result.reason,
        )
        return False
    stored = get_fact(conn, result.fact_id) if result.outcome == "confirmed" else None
    if stored and gives_other_dates(stored, entry.get("valid_from"), entry.get("valid_until")):
        logger.warning(
            "Deferred KG add_fact for task %d repeats fact %d with other dates, "
            "which were not stored", task.id, stored.id,
        )
    return True


def _process_deferred_kg_ops(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Process deferred knowledge-graph operations from JSON file.

    `istota-skill memory_search add-fact / invalidate / delete-fact` write
    a JSON op here when the DB is read-only inside the sandbox; we apply
    them post-task with task.user_id always wins over any user_id in the
    file (defense-in-depth).

    Returns count of operations processed.
    """
    loaded = _load_deferred_json(user_temp_dir, task.id, "kg_ops")
    if loaded is None:
        return 0
    path, data = loaded
    if _drop_incognito_ops(task, path, "kg_ops"):
        return 0

    from .memory.knowledge_graph import (
        delete_fact as kg_delete_fact,
        ensure_table as kg_ensure_table,
        invalidate_fact as kg_invalidate_fact,
    )

    count = 0
    with db.get_db(config.db_path) as conn:
        kg_ensure_table(conn)
        for entry in data:
            if not isinstance(entry, dict):
                continue
            op = entry.get("op")
            try:
                if op == "add_fact":
                    if not _apply_deferred_add_fact(conn, task, entry):
                        continue
                    count += 1
                elif op == "invalidate":
                    fact_id = entry.get("fact_id")
                    if fact_id is None:
                        continue
                    if not kg_invalidate_fact(
                        conn, task.user_id, int(fact_id),
                        ended=entry.get("ended"), source_task_id=task.id,
                    ):
                        _log_unmatched_kg_op(op, task)
                        continue
                    count += 1
                elif op == "delete":
                    fact_id = entry.get("fact_id")
                    if fact_id is None:
                        continue
                    if not kg_delete_fact(
                        conn, task.user_id, int(fact_id), source_task_id=task.id,
                    ):
                        _log_unmatched_kg_op(op, task)
                        continue
                    count += 1
                else:
                    logger.warning(
                        "Unknown KG op %r in deferred file for task %d", op, task.id,
                    )
                    continue
                # Per-op commit (ISSUE-074): a failure later in the loop must
                # not roll back ops we've already accepted. `delete` and
                # `invalidate` are not idempotent, so a partial replay would
                # otherwise re-apply work the next time this file was read.
                conn.commit()
            except Exception as e:
                logger.warning(
                    "Failed to process KG op for task %d: %s", task.id, e,
                )

    if count:
        logger.info("Processed %d deferred KG ops for task %d", count, task.id)
    deferred.unlink(path)
    return count


def _health_max_document_bytes(config: Config) -> int:
    """The operator's document cap, for the agent paths."""
    from istota.health.documents import max_document_bytes

    return max_document_bytes(config)


def _resolved_source_path(
    src: Path, user_temp_dir: Path, config: Config, user_id: str,
) -> Path | None:
    """The symlink-resolved path, or ``None`` if it isn't ours to read.

    Callers must read *this* path rather than the original: resolving twice
    leaves a window in which a symlink under the workspace is swapped between
    the check and the read, and the daemon doing the reading is not sandboxed.
    """
    try:
        resolved = src.resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if not _source_path_allowed(resolved, user_temp_dir, config, user_id):
        return None
    return resolved


def _source_path_allowed(
    src: Path, user_temp_dir: Path, config: Config, user_id: str,
) -> bool:
    """Is ``src`` somewhere a sandboxed task legitimately produced a file?

    The deferred op file is written from inside the sandbox, so its
    ``source_path`` is attacker-influenced text. The daemon replaying it is
    *not* sandboxed, so without this an op could name any readable file on
    the host and have its bytes filed into the user's health records.

    Two roots: the task's own deferred dir, and the user's base workspace
    (``{mount}/Users/{uid}``) — not merely the *bot* subdir, because the
    driving case is an email attachment the executor dropped in ``inbox/``.
    Symlinks are resolved here as well as in `_resolved_source_path`, so a
    link inside the workspace pointing out of it is caught either way — this
    predicate is also called directly, and a containment test that assumed a
    resolved argument would be a boundary resting on its caller.

    **No conversation token and no Talk root, and that is the point of
    deriving them here rather than reusing the skill CLIs' set.** The task
    whose environment named a channel is over by the time this runs, and
    these bytes are being filed into a record the user reads later — so the
    roots are the narrow pair, stated at this call site rather than inherited
    from a shared default that would widen them if the default ever moved.
    ``skill_host_paths.workspace_roots`` is the one derivation; the
    ingredients are this caller's.
    """
    roots = workspace_roots(
        mount=getattr(config, "workspace_path", None),
        user_id=user_id,
        deferred_dir=user_temp_dir,
    )
    if not roots:
        return False
    try:
        resolved = src.resolve()
    except OSError:
        return False
    return path_under_roots(resolved, roots)


def _process_deferred_health_ops(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Apply deferred ``health`` skill operations to the user's health DB.

    Resolves the user's :class:`HealthContext` and replays insert / update
    ops written by sandboxed ``istota-skill health`` invocations. The
    user id always comes from the task (defense-in-depth).
    """
    loaded = _load_deferred_json(user_temp_dir, task.id, "health_ops")
    if loaded is None:
        return 0
    path, data = loaded

    try:
        from . import health as _health
        from .health import db as health_db
        from .health.units import finite_float
        # Unused since the op loop stopped enumerating exception types, and
        # kept because importing it is the probe that `health.documents` is
        # available at all — `attach_document` imports the module from inside
        # the loop, where a missing optional dependency would land as one
        # failed op rather than as this handler's "health module unavailable".
        from .health.documents import DocumentError  # noqa: F401
    except ImportError as e:
        logger.warning(
            "Health module unavailable for deferred ops on task %d: %s",
            task.id, e,
        )
        deferred.unlink(path)
        return 0

    try:
        ctx = _health.resolve_for_user(task.user_id, config)
    except _health.UserNotFoundError as e:
        logger.warning(
            "Skipping health ops for task %d: %s", task.id, e,
        )
        deferred.unlink(path)
        return 0

    _health.ensure_initialised(ctx)

    def _finite_or_none(raw):
        return None if raw is None else finite_float(raw)

    count = 0
    failures: list[dict[str, Any]] = []
    # Within-batch ref resolution (ISSUE-092): a deferred `insert_panel` can't
    # return its new id to the sandboxed CLI, so a later `insert_biomarker` in
    # the same batch can't carry a real `panel_id`. Instead the panel op may
    # declare a symbolic `ref` and the biomarker op a `panel_ref`; here we
    # capture each panel's real id under its ref and substitute it in.
    refs: dict[str, int] = {}
    # Same mechanism for encounters, so an `attach_document` op can name an
    # encounter created earlier in the same batch. Kept in its own dict so a
    # panel ref and an encounter ref sharing a name can't cross-resolve.
    encounter_refs: dict[str, int] = {}
    # And for medications (`add-medication --ref`), for the same reason.
    medication_refs: dict[str, int] = {}
    with health_db.connect(ctx.db_path) as conn:
        for entry in data:
            if not isinstance(entry, dict):
                continue
            op = entry.get("op")
            try:
                if op == "insert_stat":
                    health_db.insert_stat(
                        conn,
                        metric=entry["metric"],
                        value=finite_float(entry["value"]),
                        unit=entry["unit"],
                        measured_at=entry.get("measured_at"),
                        source=entry.get("source", "manual"),
                        notes=entry.get("notes"),
                    )
                    count += 1
                elif op == "delete_stat":
                    health_db.delete_stat(conn, int(entry["stat_id"]))
                    count += 1
                elif op == "insert_panel":
                    enc_id = entry.get("encounter_id")
                    pid = health_db.insert_panel(
                        conn,
                        drawn_at=entry["drawn_at"],
                        lab_name=entry.get("lab_name"),
                        panel_type=entry.get("panel_type"),
                        notes=entry.get("notes"),
                        specimen=entry.get("specimen"),
                        encounter_id=(
                            int(enc_id) if enc_id is not None else None
                        ),
                    )
                    ref = entry.get("ref")
                    if ref:
                        refs[str(ref)] = pid
                    count += 1
                elif op == "insert_biomarker":
                    panel_ref = entry.get("panel_ref")
                    if panel_ref is not None:
                        resolved = refs.get(str(panel_ref))
                        if resolved is None:
                            # The named panel wasn't created earlier in this
                            # batch — fail loudly rather than silently mis-file
                            # the biomarker (ISSUE-092).
                            raise KeyError(
                                f"unresolved panel_ref {panel_ref!r} "
                                f"(known refs: {sorted(refs)})"
                            )
                        panel_id = resolved
                    else:
                        panel_id = int(entry["panel_id"])
                    health_db.insert_biomarker(
                        conn,
                        panel_id=panel_id,
                        name=entry["name"],
                        value=finite_float(entry["value"]),
                        unit=entry["unit"],
                        ref_range_low=_finite_or_none(entry.get("ref_range_low")),
                        ref_range_high=_finite_or_none(entry.get("ref_range_high")),
                        flag=entry.get("flag"),
                    )
                    count += 1
                elif op == "register_upload":
                    # Copy the source file into the uploads dir under the
                    # new panel id, then record the panel row.
                    import mimetypes

                    # Same untrusted-path rule as attach_document: the op
                    # file is written inside the sandbox and the daemon
                    # replaying it is not.
                    src = _resolved_source_path(
                        Path(entry["source_path"]), user_temp_dir, config,
                        task.user_id,
                    )
                    if src is None:
                        logger.warning(
                            "register_upload skipped for task %d: source "
                            "missing or outside the user's workspace: %s",
                            task.id, entry.get("source_path"),
                        )
                        continue
                    mime = (
                        mimetypes.guess_type(src.name)[0]
                        or "application/octet-stream"
                    )
                    pid = health_db.insert_panel(
                        conn,
                        drawn_at=entry["drawn_at"],
                        lab_name=entry.get("lab_name"),
                        source_mime=mime,
                        draft=True,
                    )
                    # The uploads tree is in the user's workspace, which
                    # their tasks write: every directory from the workspace
                    # root down and the copy follow no link, and a leftover
                    # name is numbered.
                    from .health.documents import uploads_walk
                    from .workspace.listing import ListingError
                    from .workspace.writes import open_or_create_dirs, write_new_file
                    root, walk = uploads_walk(ctx, str(pid))
                    try:
                        os.close(open_or_create_dirs(root, walk))
                        with os.fdopen(open_resolved(src), "rb") as fh:
                            name = write_new_file(
                                root, walk, f"original{src.suffix}",
                                iter(lambda: fh.read(1024 * 1024), b""),
                                max_bytes=os.fstat(fh.fileno()).st_size,
                            )
                    except (OSError, ValueError, ListingError) as e:
                        logger.warning(
                            "register_upload copy failed for task %d: %s",
                            task.id, getattr(e, "errno", None) or type(e).__name__,
                        )
                        continue
                    rel = f"{pid}/{name}"
                    conn.execute(
                        "UPDATE panels SET source_file = ? WHERE id = ?",
                        (rel, pid),
                    )
                    count += 1
                elif op == "attach_document":
                    from .health import documents as _health_documents

                    # Validate the reference before a single byte is written:
                    # attach_document refuses an unknown type/entity anyway,
                    # and doing it here keeps a bad op from costing disk.
                    entity_type = entry["entity_type"]
                    if entity_type not in health_db.DOCUMENT_ENTITY_TYPES:
                        raise ValueError(
                            f"unknown entity type: {entity_type!r}"
                        )
                    enc_ref = entry.get("encounter_ref")
                    med_ref = entry.get("medication_ref")
                    if enc_ref is not None:
                        if entity_type != "encounter":
                            raise ValueError(
                                f"encounter_ref on a {entity_type} target"
                            )
                        resolved = encounter_refs.get(str(enc_ref))
                        if resolved is None:
                            # Fail loudly rather than mis-file paperwork
                            # against whatever id happens to be around.
                            raise KeyError(
                                f"unresolved encounter_ref {enc_ref!r} "
                                f"(known refs: {sorted(encounter_refs)})"
                            )
                        entity_id = resolved
                    elif med_ref is not None:
                        if entity_type != "medication":
                            raise ValueError(
                                f"medication_ref on a {entity_type} target"
                            )
                        resolved = medication_refs.get(str(med_ref))
                        if resolved is None:
                            raise KeyError(
                                f"unresolved medication_ref {med_ref!r} "
                                f"(known refs: {sorted(medication_refs)})"
                            )
                        entity_id = resolved
                    else:
                        entity_id = int(entry["entity_id"])

                    # The op file is written inside the sandbox, so the path
                    # is untrusted: confine it to the task's own deferred dir
                    # or the user's workspace before the daemon (which is not
                    # sandboxed) reads the bytes. Read the *resolved* path the
                    # guard approved, not the original — re-resolving would
                    # reopen the symlink-swap window the check just closed.
                    src = _resolved_source_path(
                        Path(entry["source_path"]), user_temp_dir, config,
                        task.user_id,
                    )
                    if src is None:
                        logger.warning(
                            "attach_document skipped for task %d: source "
                            "missing or outside the user's workspace: %s",
                            task.id, entry.get("source_path"),
                        )
                        continue
                    _health_documents.attach_document(
                        conn, ctx,
                        raw=read_resolved(src),
                        filename=entry.get("filename") or src.name,
                        mime=None,
                        entity_type=entity_type,
                        entity_id=entity_id,
                        source="agent",
                        notes=entry.get("notes"),
                        max_bytes=_health_max_document_bytes(config),
                    )
                    count += 1
                elif op == "detach_document":
                    health_db.unlink_document(
                        conn,
                        int(entry["document_id"]),
                        entry["entity_type"],
                        int(entry["entity_id"]),
                    )
                    count += 1
                elif op == "import_csv":
                    from .health import csv_io as _csv_io

                    # Same untrusted-path rule as its two neighbours: the op
                    # file is written inside the sandbox and the daemon
                    # replaying it is not, so an unscoped path files any host
                    # file the daemon can read into the user's health records.
                    # Read the *resolved* path the guard approved.
                    src = _resolved_source_path(
                        Path(entry["source_path"]), user_temp_dir, config,
                        task.user_id,
                    )
                    if src is None:
                        logger.warning(
                            "import_csv skipped for task %d: source missing "
                            "or outside the user's workspace: %s",
                            task.id, entry.get("source_path"),
                        )
                        continue
                    csv_text = read_resolved_text(src, encoding="utf-8-sig", errors="replace")
                    summary = _csv_io.import_csv(conn, csv_text)
                    logger.info(
                        "Imported CSV for task %d: created=%d skipped_identical=%d "
                        "needs_review=%d biomarkers=%d",
                        task.id, summary.panels_created,
                        summary.panels_skipped_identical,
                        summary.panels_needs_review,
                        summary.biomarkers_created,
                    )
                    count += 1
                elif op == "insert_encounter":
                    eid = health_db.insert_encounter(
                        conn,
                        encounter_date=entry["encounter_date"],
                        encounter_type=entry["encounter_type"],
                        provider=entry.get("provider"),
                        facility=entry.get("facility"),
                        specialty=entry.get("specialty"),
                        reason=entry.get("reason"),
                        notes=entry.get("notes"),
                        dedup_key=entry.get("dedup_key"),
                    )
                    enc_ref = entry.get("ref")
                    if enc_ref:
                        encounter_refs[str(enc_ref)] = eid
                    count += 1
                elif op == "update_encounter":
                    health_db.update_encounter(
                        conn,
                        int(entry["encounter_id"]),
                        **{
                            k: entry[k] for k in (
                                "encounter_date", "encounter_type", "provider",
                                "facility", "specialty", "reason", "notes",
                            ) if k in entry
                        },
                    )
                    count += 1
                elif op == "delete_encounter":
                    health_db.delete_encounter(
                        conn, int(entry["encounter_id"]),
                    )
                    count += 1
                elif op == "insert_diagnosis":
                    health_db.insert_diagnosis(
                        conn,
                        name=entry["name"],
                        status=entry.get("status", "active"),
                        icd10=entry.get("icd10"),
                        date_diagnosed=entry.get("date_diagnosed"),
                        date_resolved=entry.get("date_resolved"),
                        encounter_id=(
                            int(entry["encounter_id"])
                            if entry.get("encounter_id") is not None else None
                        ),
                        severity=entry.get("severity"),
                        notes=entry.get("notes"),
                        dedup_key=entry.get("dedup_key"),
                        reconcile=True,
                    )
                    count += 1
                elif op == "update_diagnosis":
                    update_kwargs = {
                        k: entry[k] for k in (
                            "name", "icd10", "status", "date_diagnosed",
                            "date_resolved", "encounter_id", "severity", "notes",
                        ) if k in entry
                    }
                    if (
                        "encounter_id" in update_kwargs
                        and update_kwargs["encounter_id"] is not None
                    ):
                        update_kwargs["encounter_id"] = int(
                            update_kwargs["encounter_id"],
                        )
                    health_db.update_diagnosis(
                        conn, int(entry["diagnosis_id"]), **update_kwargs,
                    )
                    count += 1
                elif op == "delete_diagnosis":
                    health_db.delete_diagnosis(
                        conn, int(entry["diagnosis_id"]),
                    )
                    count += 1
                elif op in ("link_diagnosis_encounter", "unlink_diagnosis_encounter"):
                    # A condition is seen at several visits, so these add and
                    # remove one link without disturbing the rest. `@ref`
                    # resolves an encounter created earlier in this same batch,
                    # matching attach_document's grammar.
                    enc_ref = entry.get("encounter_ref")
                    if enc_ref is not None:
                        resolved = encounter_refs.get(str(enc_ref))
                        if resolved is None:
                            raise KeyError(
                                f"unresolved encounter_ref {enc_ref!r} "
                                f"(known refs: {sorted(encounter_refs)})"
                            )
                        eid = resolved
                    else:
                        eid = int(entry["encounter_id"])
                    did = int(entry["diagnosis_id"])
                    if op == "link_diagnosis_encounter":
                        if health_db.get_diagnosis(conn, did) is None:
                            raise ValueError(f"unknown diagnosis: {did}")
                        if health_db.get_encounter(conn, eid) is None:
                            raise ValueError(f"unknown encounter: {eid}")
                        health_db.link_diagnosis_encounter(conn, did, eid)
                    else:
                        health_db.unlink_diagnosis_encounter(conn, did, eid)
                    count += 1
                elif op == "insert_immunization":
                    enc_id = entry.get("encounter_id")
                    health_db.insert_immunization(
                        conn,
                        name=entry["name"],
                        date_given=entry["date_given"],
                        product_name=entry.get("product_name"),
                        manufacturer=entry.get("manufacturer"),
                        dose_label=entry.get("dose_label"),
                        lot_number=entry.get("lot_number"),
                        route=entry.get("route"),
                        site=entry.get("site"),
                        administered_by=entry.get("administered_by"),
                        facility=entry.get("facility"),
                        encounter_id=(
                            int(enc_id) if enc_id is not None else None
                        ),
                        cvx_code=entry.get("cvx_code"),
                        notes=entry.get("notes"),
                        source=entry.get("source", "manual"),
                        dedup_key=entry.get("dedup_key"),
                    )
                    count += 1
                elif op == "update_immunization":
                    update_kwargs = {
                        k: entry[k] for k in (
                            "name", "date_given", "product_name",
                            "manufacturer", "dose_label", "lot_number",
                            "route", "site", "administered_by", "facility",
                            "encounter_id", "cvx_code", "notes",
                        ) if k in entry
                    }
                    if (
                        "encounter_id" in update_kwargs
                        and update_kwargs["encounter_id"] is not None
                    ):
                        update_kwargs["encounter_id"] = int(
                            update_kwargs["encounter_id"],
                        )
                    health_db.update_immunization(
                        conn, int(entry["immunization_id"]),
                        **update_kwargs,
                    )
                    count += 1
                elif op == "delete_immunization":
                    health_db.delete_immunization(
                        conn, int(entry["immunization_id"]),
                    )
                    count += 1
                elif op == "insert_medication":
                    enc_id = entry.get("encounter_id")
                    source = entry.get("source")
                    mid = health_db.insert_medication(
                        conn,
                        name=entry["name"],
                        category=entry.get("category", "prescription"),
                        generic_name=entry.get("generic_name"),
                        dose=entry.get("dose"),
                        dose_unit=entry.get("dose_unit"),
                        frequency=entry.get("frequency"),
                        route=entry.get("route"),
                        prescriber=entry.get("prescriber"),
                        pharmacy=entry.get("pharmacy"),
                        reason=entry.get("reason"),
                        start_date=entry.get("start_date"),
                        end_date=entry.get("end_date"),
                        active=bool(entry.get("active", True)),
                        encounter_id=(
                            int(enc_id) if enc_id is not None else None
                        ),
                        notes=entry.get("notes"),
                        source=(
                            source if source in ("agent", "manual") else "agent"
                        ),
                        dedup_key=entry.get("dedup_key"),
                    )
                    med_ref = entry.get("ref")
                    if med_ref:
                        medication_refs[str(med_ref)] = mid
                    count += 1
                elif op == "update_medication":
                    update_kwargs = {
                        k: entry[k] for k in (
                            "name", "generic_name", "dose", "dose_unit",
                            "frequency", "route", "category", "prescriber",
                            "pharmacy", "reason", "start_date", "end_date",
                            "active", "encounter_id", "notes",
                        ) if k in entry
                    }
                    if update_kwargs.get("encounter_id") is not None:
                        update_kwargs["encounter_id"] = int(
                            update_kwargs["encounter_id"],
                        )
                    health_db.update_medication(
                        conn, int(entry["medication_id"]), **update_kwargs,
                    )
                    count += 1
                elif op == "discontinue_medication":
                    health_db.discontinue_medication(
                        conn, int(entry["medication_id"]),
                        end_date=entry["end_date"],
                    )
                    count += 1
                elif op == "delete_medication":
                    health_db.delete_medication(
                        conn, int(entry["medication_id"]),
                    )
                    count += 1
                elif op == "bulk_insert_immunizations":
                    prefix = entry.get("dedup_key_prefix") or ""
                    for i, r in enumerate(entry.get("rows") or []):
                        if not isinstance(r, dict):
                            continue
                        if not r.get("name") or not r.get("date_given"):
                            continue
                        dk = f"{prefix}:{i}" if prefix else None
                        health_db.insert_immunization(
                            conn,
                            name=r["name"],
                            date_given=r["date_given"],
                            product_name=r.get("product_name"),
                            manufacturer=r.get("manufacturer"),
                            notes=r.get("notes"),
                            source=r.get("source", "import"),
                            dedup_key=dk,
                            reconcile=True,
                        )
                        count += 1
                elif op == "set_setting":
                    key = entry["key"]
                    value = entry.get("value")
                    if key == "display_units_merge":
                        existing = health_db.get_settings(conn).get(
                            "display_units"
                        ) or {}
                        if isinstance(value, dict):
                            existing.update(value)
                            health_db.set_setting(conn, "display_units", existing)
                            count += 1
                    else:
                        if key == "height_cm" and value is not None:
                            value = finite_float(value)
                        health_db.set_setting(conn, key, value)
                        count += 1
                else:
                    logger.warning(
                        "Unknown health op %r in deferred file for task %d",
                        op, task.id,
                    )
                    continue
                conn.commit()
            except Exception as e:  # noqa: BLE001
                # Every field of every op is model-authored JSON and the body
                # above coerces it about twenty times — `Path(...)`,
                # `float(...)`, `int(...)` across twenty-five op arms — so the
                # set of types those coercions can raise is not a set worth
                # enumerating. The tuple this replaces named `KeyError`,
                # `ValueError`, `OSError`, `sqlite3.Error` and `DocumentError`
                # (the last two for the document ops, which touch the
                # filesystem and can refuse a type or a size). It was missing
                # `TypeError` for `Path(123)` and `float([1])`, and adding it
                # still left `OverflowError` for `int(Infinity)`, which
                # `json.loads` accepts by default (ISSUE-451). Anything
                # escaping here costs every later op in this file — and used to
                # cost every later handler as well, until `_drain_deferred_ops`
                # started guarding each of them (ISSUE-469). The half this
                # guard owns is the one the drain's cannot reach: the ops after
                # the failing one, in the batch it is halfway through.
                # The two neighbouring loops, `_process_deferred_kv_ops` and
                # `_process_deferred_kg_ops`, are `except Exception` for the
                # same reason; this one journals a failure far better than
                # either, so nothing is lost by joining them.
                #
                # Discard whatever the failing op wrote before it raised.
                # Without this its partial work is still open on the
                # connection, and the *next* op's commit would sweep it in —
                # so an attach_document that inserted its row and then failed
                # to write the bytes would silently persist a row pointing at
                # a file that never landed. Prior ops are already committed,
                # so this can only ever discard the failed one.
                conn.rollback()
                # Log at ERROR so operators see silent op losses (health
                # records are non-idempotent — "silently lost" is a sharp
                # failure mode). Also persist the failing entry to a
                # sidecar file so the user/operator can recover it.
                logger.error(
                    "Failed to process health op %r for task %d: %s",
                    entry.get("op") if isinstance(entry, dict) else entry,
                    task.id, e,
                )
                failures.append({
                    "op": entry if isinstance(entry, dict) else {"raw": entry},
                    "error": f"{type(e).__name__}: {e}",
                })

    if count:
        logger.info("Processed %d deferred health ops for task %d", count, task.id)
    if failures:
        failure_path = (
            user_temp_dir / f"task_{task.id}_health_op_failures.json"
        )
        try:
            deferred.append_json(failure_path, failures)
        except (OSError, ValueError, RecursionError) as e:
            logger.error(
                "Failed to write health op failure sidecar for task %d: %s",
                task.id, e,
            )
    deferred.unlink(path)
    return count


def garmin_import_failure_text(exc: BaseException) -> str:
    """The notice for a Garmin track import that raised, shared with the nightly job."""
    detail = " ".join(str(exc).split())[:200]
    return f"🗺️ Garmin track import failed: {type(exc).__name__}: {detail}"


def _process_deferred_garmin_import(
    config: Config, task: db.Task, user_temp_dir: Path,
) -> int:
    """Run a delegated Garmin GPS-track import into the user's location.db.

    A sandboxed ``istota-skill location import-garmin-tracks`` call can't
    decrypt the Garmin token blob (the master key is stripped in the
    sandbox), so it writes ``task_<id>_garmin_import.json`` and the
    scheduler runs the import here, in the daemon process where
    ``ISTOTA_SECRET_KEY`` is in scope. The result is pushed back to the user
    on the ``alert`` route, which is where every other daemon-raised notice
    goes and the only one the settings page can point at a room. A
    scheduled run sends only its failures (ISSUE-832). User id always comes
    from the task.
    """
    loaded = _load_deferred_json(
        user_temp_dir, task.id, "garmin_import", expected_type=dict,
    )
    if loaded is None:
        return 0
    path, data = loaded

    if not config.is_module_enabled(task.user_id, "location"):
        logger.info(
            "Skipping deferred garmin import for task %d: location module disabled",
            task.id,
        )
        deferred.unlink(path)
        return 0

    try:
        days_back = max(1, min(365, int(data.get("days_back", 7) or 7)))
    except (TypeError, ValueError):
        days_back = 7

    from istota.notifications.delivery import send_notification

    try:
        from istota.health import garmin as gm
        from istota.location.garmin_import import ImportOptions, import_tracks
    except ImportError as e:
        logger.warning("Garmin import unavailable for task %d: %s", task.id, e)
        deferred.unlink(path)
        return 0

    try:
        result = import_tracks(
            task.user_id, framework_db_path=config.db_path, config=config,
            options=ImportOptions(days_back=days_back),
        )
    except gm.GarminAuthError:
        send_notification(
            config, task.user_id,
            "🗺️ Garmin track import couldn't run — Garmin isn't connected. "
            "Connect it in Settings → Connections.",
            purpose="alert",
        )
        deferred.unlink(path)
        return 0
    except gm.GarminRateLimited:
        send_notification(
            config, task.user_id,
            "🗺️ Garmin track import was rate-limited by Garmin — try again later.",
            purpose="alert",
        )
        deferred.unlink(path)
        return 0
    except Exception as e:  # noqa: BLE001 — a bad import must not wedge the drain
        logger.warning("Deferred garmin import failed for task %d: %s", task.id, e)
        send_notification(
            config, task.user_id, garmin_import_failure_text(e), purpose="alert",
        )
        deferred.unlink(path)
        return 0

    logger.info(
        "Deferred garmin import task %d: inserted=%d activities=%d",
        task.id, result.inserted_total, result.activities,
    )
    deferred.unlink(path)
    # A scheduled import is quiet on success, as `silent_unless_action` is for
    # a prompt job; that flag cannot reach this notice, sent after the task.
    if task.source_type == "scheduled":
        return result.inserted_total

    if result.activities:
        msg = (
            f"🗺️ Garmin track import: added {result.inserted_total} GPS points "
            f"from {result.activities} activit"
            f"{'y' if result.activities == 1 else 'ies'} to your location "
            "history (last %d days)." % days_back
        )
    else:
        msg = (
            "🗺️ Garmin track import: no new GPS activities found in the last "
            f"{days_back} days."
        )
    send_notification(config, task.user_id, msg, purpose="alert")
    return result.inserted_total


def _purge_deferred_files_for_retry(
    task: db.Task, user_temp_dir: Path, *, keep: Collection[str] = (),
) -> None:
    """Delete the task's accumulated deferred-op files before a retry.

    ``keep`` names suffixes to leave on disk, for the one caller that is not a
    retry: the drain on a correspondent's turn, whose reply is sent after it.

    ISSUE-074: producers like ``_defer_kg_op`` *append* to ``task_{id}_*.json``;
    on retry the same task.id is reused, so a previously-failed attempt's ops
    would replay alongside the new attempt's. Non-idempotent ops (``invalidate``,
    ``delete`` for KG; subtask creation; outbound emails; user alerts) make
    replays harmful, not just redundant. Clear the slate on every retry.

    The result file is left in place — it's scoped per-task, not per-attempt,
    and the model overwrites it. It is also the only such file still in this
    directory: both prompt halves moved to the task control directory
    (``{temp_dir}/.control/{user_id}/task_{id}``), which this function has
    never walked.
    """
    purged: list[str] = []
    for suffix in _KNOWN_DEFERRED_SUFFIXES:
        if suffix in keep:
            continue
        path = user_temp_dir / f"task_{task.id}_{suffix}.json"
        if deferred.exists(path):
            try:
                deferred.unlink(path, missing_ok=False)
                purged.append(suffix)
            except OSError as e:
                logger.warning(
                    "Could not purge deferred %s for task %d: %s",
                    suffix, task.id, e,
                )
    if purged:
        logger.info(
            "Purged deferred files for task %d: %s",
            task.id, ", ".join(purged),
        )


def _warn_unconsumed_deferred_files(task: db.Task, user_temp_dir: Path) -> None:
    """Log a WARN for any task-scoped file in user_temp_dir that doesn't
    match a recognized deferred-file name.

    Catches three failure shapes:
    - Hallucinated names that drop the ``task_`` prefix (e.g.
      ``{id}_skip_log.json``) — would never match the consumers' exact
      filename lookup.
    - Canonical ``task_{id}_<unknown>.json`` shapes for handlers that don't
      exist — also silently ignored by the dispatch.
    - A descriptive name with the id as a *suffix* (e.g.
      ``cleanup_stray_files_{id}.json``, the shape that triggered ISSUE-135) —
      the id is delimited by ``_`` so it can't collide with another task's id
      as a substring.
    """
    known_filenames = {
        f"task_{task.id}_{suffix}.json" for suffix in _KNOWN_DEFERRED_SUFFIXES
    }
    known_filenames.update(
        f"task_{task.id}_{suffix}.json" for suffix in _KNOWN_ARTIFACT_SUFFIXES
    )
    # The one static task-scoped file the framework still puts in this
    # directory: the model writes `task_{id}_result.txt` from inside the
    # sandbox and the daemon reads it back, so a writable per-user directory
    # is where it belongs.
    #
    # The two prompt halves used to be named here as well. They live in the
    # task control directory now (`{temp_dir}/.control/{user_id}/task_{id}`),
    # which nothing sandboxed can write, so a `task_{id}_prompt.txt` or
    # `task_{id}_system_prompt.txt` appearing *here* is by definition not
    # ours — exactly the case worth seeing, and the reason the names are gone
    # rather than kept as harmless. `briefing_meta.json` moved with them and
    # is deliberately not listed either: it was never in this set, so before
    # the move it warned on every briefing task, and adding it now would
    # silence a name the framework no longer writes here.
    known_filenames.add(f"task_{task.id}_result.txt")

    suspicious: list[Path] = []
    seen: set[Path] = set()

    def _flag(path: Path) -> None:
        if path not in seen:
            seen.add(path)
            suspicious.append(path)

    for name in deferred.names(user_temp_dir):
        if name in known_filenames:
            continue
        if (name.startswith(f"{task.id}_")
                or name.startswith(f"task_{task.id}_")
                or name.endswith(f"_{task.id}.json")):
            _flag(user_temp_dir / name)

    # The hint names what a caller should write, so a retired suffix is left
    # out of it — recognized enough not to be called a hallucination above,
    # not offered back as a name to use.
    expected = "|".join(
        s for s in _KNOWN_DEFERRED_SUFFIXES if s not in _RETIRED_DEFERRED_SUFFIXES
    )
    for path in suspicious:
        logger.warning(
            "Unrecognized deferred file for task %d: %s "
            "(expected name: task_%d_<%s>.json)",
            task.id, path.name, task.id, expected,
        )
