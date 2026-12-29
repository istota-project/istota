"""User grants and immutable task admission snapshots. No values are returned.

Callers own commit/rollback. Snapshot admission runs under BEGIN IMMEDIATE, or
inside a write transaction the caller already holds; other writes share it. Live checks must run in the
same transaction as the caller's credential lookup before substitution.
"""

import json

from istota import db
from istota.sandbox.developer_scope import may_develop, may_use_operator_account
from .bindings import (
    FORGE_CREDENTIALS, credential_groups, credential_name, forge_bindings, get_binding, get_entry_binding, grantable,
)

NAMESPACE = "_credential_grants"

#: The snapshot revision of a name held by an approval on the job's or the assignment's
#: page (`rooms.egress`) and not by a grant to rooms. `put_grant` counts from 1.
APPROVAL_REVISION = 0

AUTO_GRANT_PREFIX = "auto:"
AUTO_GRANT_DONE = "granted"
AUTO_GRANT_PENDING = "pending"
AUTO_GRANT_DECLINED = "declined"
AUTO_GRANT_PREEXISTING = "preexisting"
AUTO_GRANT_BASELINE = "auto_baseline"

GRANTED_EXISTING = "granted_existing"
GRANTED_READABLE = "granted_readable"


def get_grant(conn, user_id, name):
    name = credential_name(conn, user_id, name)
    row = conn.execute("SELECT * FROM credential_grants WHERE user_id=? AND name=?",
                       (user_id, name)).fetchone()
    if row is None:
        return None
    grant = dict(row)
    option = db.kv_get(conn, user_id, NAMESPACE, "allow_http:" + name)
    grant["allow_http"] = bool(option and option["value"] == "true")
    # Keep the legacy column on disk, but grants no longer restrict methods.
    grant.pop("methods")
    grant["allow_scheduled"] = bool(grant["allow_scheduled"])
    grant["rooms"] = [r[0] for r in conn.execute(
        "SELECT conversation_token FROM credential_grant_rooms "
        "WHERE user_id=? AND name=? ORDER BY conversation_token", (user_id, name))]
    return grant


def put_grant(conn, user_id, name, *, scope_mode="all",
              allow_scheduled=False, rooms=(), allow_http=False):
    name = credential_name(conn, user_id, name)
    if (scope_mode not in ("all", "rooms") or type(allow_scheduled) is not bool or type(allow_http) is not bool
            or not isinstance(rooms, (list, tuple))
            or any(not isinstance(r, str) or not r for r in rooms)):
        raise ValueError("invalid credential grant policy")
    if scope_mode == "all" and rooms:
        raise ValueError("all-room grants cannot name individual rooms")
    if not grantable(get_entry_binding(conn, user_id, name)):
        raise ValueError("a credential needs a site, or tasks have to be allowed to read it, before it can be granted")
    # Start the write lock before reading the revision. The reserved KV tombstone
    # survives grant deletion and task retention, so revisions never repeat.
    conn.execute("INSERT OR IGNORE INTO istota_kv (user_id, namespace, key, value) "
                 "VALUES (?, ?, ?, '0')", (user_id, NAMESPACE, "revision:" + name))
    stored = db.kv_get(conn, user_id, NAMESPACE, "revision:" + name)
    if stored is None:
        raise RuntimeError("the credential grant revision was not stored")
    revision = int(stored["value"]) + 1
    db.kv_set(conn, user_id, NAMESPACE, "revision:" + name, str(revision))
    conn.execute("""
        INSERT INTO credential_grants
            (user_id, name, scope_mode, methods, allow_scheduled, policy_revision)
        VALUES (?, ?, ?, '[]', ?, ?)
        ON CONFLICT(user_id, name) DO UPDATE SET scope_mode=excluded.scope_mode,
            methods=excluded.methods, allow_scheduled=excluded.allow_scheduled,
            policy_revision=excluded.policy_revision, updated_at=datetime('now')
    """, (user_id, name, scope_mode, int(allow_scheduled), revision))
    conn.execute("DELETE FROM credential_grant_rooms WHERE user_id=? AND name=?", (user_id, name))
    conn.executemany("INSERT INTO credential_grant_rooms VALUES (?, ?, ?)",
                     [(user_id, name, room) for room in sorted(set(rooms))])
    db.kv_set(conn, user_id, NAMESPACE, "allow_http:" + name, json.dumps(allow_http))
    _settle_auto_grant(conn, user_id, name)
    return get_grant(conn, user_id, name)


def delete_grant(conn, user_id, name):
    name = credential_name(conn, user_id, name)
    db.kv_delete(conn, user_id, NAMESPACE, "allow_http:" + name)
    conn.execute("DELETE FROM credential_grant_rooms WHERE user_id=? AND name=?", (user_id, name))
    conn.execute("DELETE FROM credential_grants WHERE user_id=? AND name=?", (user_id, name))


def revoke_grant(conn, user_id, name):
    """The user's revoke: delete the grant and record the decision.

    ``delete_grant`` alone leaves the auto-grant marker as it was, which is
    right for the system's own deletes but lets a ``pending`` marker from an
    older release grant the entry again on the next scoped import
    (ISSUE-1198). Revoking an entry that has no grant changes nothing.
    """
    if get_grant(conn, user_id, name) is None:
        return
    delete_grant(conn, user_id, name)
    _settle_auto_grant(conn, user_id, credential_name(conn, user_id, name))


def _settle_auto_grant(conn, user_id, owner):
    # A grant or revoke is a decision the import must not make again
    # (ISSUE-1198). ``declined`` stays: the export's nogrant tag and doctor read it.
    if auto_grant_marker(conn, user_id, owner) != AUTO_GRANT_DECLINED:
        db.kv_set(conn, user_id, NAMESPACE, AUTO_GRANT_PREFIX + owner, AUTO_GRANT_DONE)


def _claim_once(conn, user_id, key):
    # INSERT first locks writers and makes the one-time action race-safe.
    return conn.execute("INSERT OR IGNORE INTO istota_kv (user_id, namespace, key, value) "
                        "VALUES (?, ?, ?, '1')", (user_id, NAMESPACE, key)).rowcount > 0


def _grant_ungranted(conn, user_id, wanted, *, only=None):
    """Grant what has no grant, except where that was decided: declined, or revoked since.
    ``only`` is the one credential to look at."""
    owners = {credential_name(conn, user_id, row["name"]) for row in conn.execute(
        "SELECT name FROM credential_bindings WHERE user_id=?", (user_id,))}
    if only is not None:
        owners &= {only}
    groups = credential_groups(conn, user_id)
    count = 0
    for owner in sorted(owners):
        binding = get_entry_binding(conn, user_id, owner, groups)
        if (grantable(binding) and wanted(binding) and get_grant(conn, user_id, owner) is None
                and auto_grant_marker(conn, user_id, owner) not in (AUTO_GRANT_DECLINED, AUTO_GRANT_DONE)):
            put_grant(conn, user_id, owner, allow_scheduled=True)
            count += 1
    return count


def grant_what_exists(conn, user_id):
    if not _claim_once(conn, user_id, GRANTED_EXISTING):
        return 0
    # It covers what `grant_readable_existing` would, which must not undo a revoke made since.
    _claim_once(conn, user_id, GRANTED_READABLE)
    return _grant_ungranted(conn, user_id, lambda binding: True)


def grant_if_undecided(conn, user_id, name):
    """Give a credential just connected to every room and scheduled work, unless access to it
    was decided before. With the broker off too: turning it on may find the one-time grant
    of ``grant_what_exists`` already spent."""
    return _grant_ungranted(conn, user_id, lambda binding: True, only=name) > 0


def readable_grant_due(conn, user_id):
    return db.kv_get(conn, user_id, NAMESPACE, GRANTED_READABLE) is None


def grant_readable_existing(conn, user_id):
    """Give each readable credential without a site the access it had in effect: every room
    read it, and none could be chosen. Once per user, so a later revoke holds. Caller owns
    the transaction."""
    if not _claim_once(conn, user_id, GRANTED_READABLE):
        return 0
    return _grant_ungranted(conn, user_id, lambda binding: not binding["hosts"])


def auto_grant_marker(conn, user_id, owner):
    row = db.kv_get(conn, user_id, NAMESPACE, AUTO_GRANT_PREFIX + owner)
    return row["value"] if row else None


def baseline_auto_grants(conn, user_id, stored_owners):
    """Mark the entries stored before auto-grant existed, once per user.

    Without it, the first pass after an upgrade would grant every entry the
    user had left ungranted. Caller owns the transaction.
    """
    inserted = conn.execute("INSERT OR IGNORE INTO istota_kv (user_id, namespace, key, value) "
                            "VALUES (?, ?, ?, '1')", (user_id, NAMESPACE, AUTO_GRANT_BASELINE))
    if not inserted.rowcount:
        return
    for owner in stored_owners:
        conn.execute("INSERT OR IGNORE INTO istota_kv (user_id, namespace, key, value) "
                     "VALUES (?, ?, ?, ?)",
                     (user_id, NAMESPACE, AUTO_GRANT_PREFIX + owner, AUTO_GRANT_PREEXISTING))


def import_grants(conn, user_id, owner, *, new, declined, scoped, usable):
    """Whether importing ``owner`` gives it access. The preview shows this answer
    and ``auto_grant_vault_entries`` is handed it.

    An entry that is stored and has no marker was made in Istota, and having no
    grant is what the user chose for it (ISSUE-1359). Only an entry the import
    creates, or one an earlier import left undecided, is granted.
    """
    marker = auto_grant_marker(conn, user_id, owner)
    if marker in (AUTO_GRANT_DONE, AUTO_GRANT_PREEXISTING) or (marker is None and not new):
        return False
    return bool(scoped and usable and not declined) and get_grant(conn, user_id, owner) is None


def auto_grant_vault_entries(conn, user_id, owners, *, new, declined, granting):
    """Grant vault entries the import sees for the first time (ISSUE-590).

    ``owners`` are the entry names the file produced this pass, ``new`` the
    ones that were not stored before it, ``declined`` the ones tagged
    ``istota:nogrant`` or created by a task under ``generated/``, and
    ``granting`` the ones ``import_grants`` said yes to. The marker is the whole record of "first time" and is
    never cleared, like the ``revision:`` tombstone: deleting an entry and
    restoring it, which a task can do to the file, must not turn a grant the
    user narrowed or revoked back into a wide one. ``granted`` and
    ``preexisting`` are final; ``pending`` (nothing to grant yet, or an unscoped read)
    and ``declined`` are decided again on every pass. Every grant
    (``put_grant``) and the user's revoke (``revoke_grant``) set any marker
    but ``declined`` to ``granted`` (ISSUE-1198). Nothing is granted from
    an unscoped read, where the whole file stands in for the ``istota`` group.
    A stored entry with no marker gets neither a grant nor a marker, or the
    next import would act on it. Caller owns the transaction. Returns the
    names that were granted.
    """
    granted = []
    for owner in sorted(owners):
        marker = auto_grant_marker(conn, user_id, owner)
        if marker in (AUTO_GRANT_DONE, AUTO_GRANT_PREEXISTING):
            continue
        ungranted = get_grant(conn, user_id, owner) is None
        if ungranted and marker is None and owner not in new:
            continue
        key = AUTO_GRANT_PREFIX + owner
        if owner in declined:
            if marker != AUTO_GRANT_DECLINED:
                db.kv_set(conn, user_id, NAMESPACE, key, AUTO_GRANT_DECLINED)
            continue
        if ungranted:
            if owner not in granting:
                if marker != AUTO_GRANT_PENDING:
                    db.kv_set(conn, user_id, NAMESPACE, key, AUTO_GRANT_PENDING)
                continue
            put_grant(conn, user_id, owner, allow_scheduled=True)
            granted.append(owner)
        db.kv_set(conn, user_id, NAMESPACE, key, AUTO_GRANT_DONE)
    return granted


def grant_created_entry(conn, user_id, owner, task_id, *, extend_snapshot=True):
    """Grant an entry a task just created to that task's conversation (ISSUE-684).

    Rooms scope, scheduled use off, no HTTP: later turns in the conversation
    that made the account can sign in with it, and widening it is the user's.
    The marker is set to ``granted`` so the sync's ``generated/`` decline
    never touches it again, and a grant the user narrows or revokes stays so.
    The creating task's own snapshot gains the grant when it is in scope, so a
    retry of an interrupted signup can still use the entry it made. With
    ``extend_snapshot=False`` it does not: a credential the user typed into a
    secret link is for their next turn, not for the task that asked (#1001).
    No conversation, nothing to grant (an apply that failed, or no URL) or a
    grant already present: nothing changes. Returns ``(room, scheduled)``,
    where ``scheduled`` says the creator itself is outside the grant, or None.
    Caller owns commit.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    if conn.execute("SELECT 1 FROM tasks WHERE id=? AND user_id=?", (task_id, user_id)).fetchone() is None:
        return None
    task, scheduled = _task_context(conn, task_id, user_id)
    room = task["conversation_token"]
    if not room:
        return None
    binding = get_entry_binding(conn, user_id, owner)
    if not grantable(binding) or get_grant(conn, user_id, owner) is not None:
        return None
    grant = put_grant(conn, user_id, owner, scope_mode="rooms", rooms=[room], allow_scheduled=False)
    db.kv_set(conn, user_id, NAMESPACE, AUTO_GRANT_PREFIX + grant["name"], AUTO_GRANT_DONE)
    if extend_snapshot and _in_scope(grant, task, scheduled):
        conn.execute("INSERT OR REPLACE INTO credential_task_grants VALUES (?, ?, ?, ?)",
                     (task_id, user_id, grant["name"], grant["policy_revision"]))
    return room, scheduled


def _task_context(conn, task_id, user_id):
    row = conn.execute("SELECT * FROM tasks WHERE id=? AND user_id=?", (task_id, user_id)).fetchone()
    if row is None:
        raise ValueError("credential task owner mismatch")
    scheduled = False
    ancestor = row
    seen = set()
    while ancestor is not None:
        if ancestor["id"] in seen:
            raise ValueError("credential task ancestry cycle")
        seen.add(ancestor["id"])
        scheduled |= ancestor["source_type"] in ("scheduled", "briefing", "heartbeat")
        scheduled |= ancestor["scheduled_job_id"] is not None
        parent = ancestor["parent_task_id"]
        if parent is None:
            break
        ancestor = conn.execute("SELECT * FROM tasks WHERE id=? AND user_id=?", (parent, user_id)).fetchone()
        if ancestor is None:
            # A pruned or foreign parent cannot prove interactive provenance.
            scheduled = True
    return row, scheduled


def _in_scope(grant, task, scheduled):
    return bool(task["conversation_token"] and (not scheduled or grant["allow_scheduled"])
                and (grant["scope_mode"] == "all" or task["conversation_token"] in grant["rooms"]))


def _lineage_has(conn, task_id, user_id, condition):
    """Whether this task or one of its ancestors matches, walked as
    `_link_saved_for_lineage` does."""
    return conn.execute(
        f"""WITH RECURSIVE lineage(id, parent, depth) AS (
               SELECT id, parent_task_id, 0 FROM tasks WHERE id = ? AND user_id = ?
               UNION ALL
               SELECT t.id, t.parent_task_id, l.depth + 1 FROM tasks t
               JOIN lineage l ON t.id = l.parent WHERE l.depth < 64
           )
           SELECT 1 FROM tasks WHERE id IN (SELECT id FROM lineage) AND ({condition}) LIMIT 1""",
        (task_id, user_id),
    ).fetchone() is not None


_OF_AN_ASSIGNMENT = "source_type = 'assignment' OR assignment_id IS NOT NULL"


def needs_approval(conn, task_id, user_id):
    """Whether this task holds a credential only by approval of its own subject (#1391):
    an assignment's wake, a job with no room, and whatever descends from either."""
    if _lineage_has(conn, task_id, user_id, _OF_AN_ASSIGNMENT):
        return True
    row = conn.execute("SELECT conversation_token FROM tasks WHERE id=? AND user_id=?",
                       (task_id, user_id)).fetchone()
    return (row is not None and not row[0]
            and _lineage_has(conn, task_id, user_id, "scheduled_job_id IS NOT NULL"))


def _approved(conn, task_id):
    from istota.rooms import egress
    task = db.get_task(conn, task_id)
    return egress.task_credentials(conn, task) if task is not None else frozenset()


def _withheld(binding, withheld_scopes):
    # A guest's turn withholds every scope, which keeps the host's credentials
    # out of the task (multiplayer D2): a vault entry whenever anything is withheld,
    # as the skill proxy's vault map is emptied, and a deployment forge token
    # when the developer skill that declares it is.
    if not withheld_scopes:
        return False
    if binding["source"] == "config":
        return "developer" in withheld_scopes
    return True


def _link_saved_for_lineage(conn, task_id, user_id, name):
    """Whether ``name`` was saved through a secret link this task or one of its ancestors asked for.

    Such a credential is for the user's next turn (#1001), so a subtask the
    asking task deferred, which may start after the save, does not get it
    either. The walk is bounded, as `_task_context`'s is by its cycle check.
    """
    return conn.execute(
        """WITH RECURSIVE lineage(id, parent, depth) AS (
               SELECT id, parent_task_id, 0 FROM tasks WHERE id = ? AND user_id = ?
               UNION ALL
               SELECT t.id, t.parent_task_id, l.depth + 1 FROM tasks t
               JOIN lineage l ON t.id = l.parent WHERE l.depth < 64
           )
           SELECT 1 FROM secret_links
           WHERE user_id = ? AND intent = 'credential' AND outcome = 'stored'
             AND json_extract(params, '$.name') = ?
             AND task_id IN (SELECT id FROM lineage) LIMIT 1""",
        (task_id, user_id, user_id, name),
    ).fetchone() is not None


def ensure_credential_grants(conn, task_id, user_id, *, withheld_scopes=frozenset()):
    """Freeze the maximum set once, even when it is empty. Caller commits.

    A task id with no row (a direct caller that never inserted one) freezes
    nothing and is granted nothing; a row owned by another user still raises.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    if conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone() is None:
        return {}
    task, scheduled = _task_context(conn, task_id, user_id)
    if not task["credential_grants_initialized"]:
        # What a grant to rooms covers never includes an assignment, room or no room.
        by_room = not _lineage_has(conn, task_id, user_id, _OF_AN_ASSIGNMENT)
        for row in conn.execute("SELECT name FROM credential_grants WHERE user_id=?", (user_id,)):
            name = row["name"]
            grant = get_grant(conn, user_id, name)
            binding = get_entry_binding(conn, user_id, name)
            if (by_room and grantable(binding) and _in_scope(grant, task, scheduled)
                    and not _withheld(binding, withheld_scopes)
                    and not _link_saved_for_lineage(conn, task_id, user_id, name)):
                conn.execute("INSERT OR IGNORE INTO credential_task_grants VALUES (?, ?, ?, ?)",
                             (task_id, user_id, name, grant["policy_revision"]))
        for name in sorted(_approved(conn, task_id)):
            binding = get_entry_binding(conn, user_id, name)
            if (grantable(binding) and not _withheld(binding, withheld_scopes)
                    and not _link_saved_for_lineage(conn, task_id, user_id, name)):
                conn.execute("INSERT OR IGNORE INTO credential_task_grants VALUES (?, ?, ?, ?)",
                             (task_id, user_id, name, APPROVAL_REVISION))
        conn.execute("UPDATE tasks SET credential_grants_initialized=1 WHERE id=? AND user_id=?",
                     (task_id, user_id))
    return {row["name"]: row["policy_revision"] for row in conn.execute(
        "SELECT name, policy_revision FROM credential_task_grants WHERE task_id=? AND user_id=?",
        (task_id, user_id))}


def check_credential_use(conn, task_id, user_id, name):
    """The grant half of a live check: snapshot, revision and scope, no host. A name held
    by approval has no revision: the approval must still be there.

    Reading a value asks only this. The host a skill hands the value to is the
    skill's own check (the browser fill's origin), and a public read has none.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN")
    task, scheduled = _task_context(conn, task_id, user_id)
    policy_name = credential_name(conn, user_id, name)
    snapshot = conn.execute("SELECT policy_revision FROM credential_task_grants "
                            "WHERE task_id=? AND user_id=? AND name=?", (task_id, user_id, policy_name)).fetchone()
    if snapshot is not None and snapshot[0] == APPROVAL_REVISION:
        return None if policy_name in _approved(conn, task_id) else "credential_not_granted"
    grant = get_grant(conn, user_id, name)
    if snapshot is None or grant is None:
        return "credential_not_granted"
    if snapshot[0] != grant["policy_revision"]:
        return "credential_changed"
    if not _in_scope(grant, task, scheduled):
        return "credential_not_granted"
    return None


def check_credential_grant(conn, task_id, user_id, name, host, header, *, config=None,
                           own_accounts=False):
    """Return a refusal reason, or None. Read live policy and binding on every use.

    ``own_accounts`` says that ``config.developer`` holds the Git accounts the task started
    with, not the operator's. Their hosts come from there: the stored binding goes with a
    disconnected account, and the refusal is then that it changed.
    """
    reason = check_credential_use(conn, task_id, user_id, name)
    if reason:
        return reason
    grant = get_grant(conn, user_id, name)
    binding = get_binding(conn, user_id, name)
    if own_accounts and name in FORGE_CREDENTIALS:
        if config is None or not may_develop(config, conn, user_id):
            return "credential_not_granted"
        binding = forge_bindings(config.developer).get(name)
        if binding is None:
            return "credential_changed"
    elif binding and binding["source"] == "config":
        if config is None or not may_use_operator_account(config, conn, user_id):
            return "credential_not_granted"
        binding = forge_bindings(config.developer).get(name)
    elif binding and not conn.execute(
            "SELECT 1 FROM secrets WHERE user_id=? AND service='vault_entries' AND key=?",
            (user_id, name)).fetchone():
        binding = None
    if binding is None or host not in binding["hosts"]:
        return "credential_not_bound"
    if host.startswith("http://") and not (grant and grant["allow_http"]):
        return "credential_https_required"
    if header.lower() not in binding["headers"]:
        return "credential_header_not_allowed"
    return None
