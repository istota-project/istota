"""Group mutations own one immediate transaction, including policy and events.

Callers supply a trusted actor and authority, never values from a request body.
Connections must have no open transaction. File seeding happens after commit.
A membership change reconciles the group's group-owned rooms before commit and
stops a removed member's tasks in every room the group runs; an archive stops
all tasks there. The workers of running tasks are signalled after the commit,
so no lock is held while a process stops.
"""
import json
import logging
import sqlite3
from contextlib import contextmanager

from istota import db, storage
from istota.groups import rooms as group_rooms
from istota.groups.policy import GroupError, group_capabilities, require_group_member

logger = logging.getLogger(__name__)


@contextmanager
def _transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _revision(group, expected_revision):
    if type(expected_revision) is not int or expected_revision < 0:
        raise GroupError(422, "invalid_revision", "A nonnegative group revision is required")
    if group["revision"] != expected_revision:
        raise GroupError(409, "revision_conflict", "Group changed; reload before saving",
                         revision=group["revision"])


def _managed_group(conn, group_id, actor_id, is_admin, is_operator):
    group = db.get_group(conn, group_id)
    if not group:
        raise GroupError(404, "group_not_found", "Group not found")
    if not (is_admin or is_operator):
        require_group_member(conn, group_id, actor_id)
        if not group_capabilities(conn, group_id, actor_id, is_admin=False)["manage"]:
            raise GroupError(403, "group_forbidden", "Group owner required")
    return group


def is_enabled_user(conn, config, user_id) -> bool:
    """Who may be made a member, an owner or a replacement owner. The pickers
    read this too, so they offer only what `_enabled_user` will accept."""
    # Config includes the profile overlay. Native identities carry the only
    # account-disable flag; OAuth users need not have a native identity row.
    if not isinstance(user_id, str) or user_id not in config.users:
        return False
    row = conn.execute("SELECT disabled FROM web_auth_identities WHERE user_id = ?", (user_id,)).fetchone()
    return not (row and row["disabled"])


def _enabled_user(conn, config, user_id):
    if not is_enabled_user(conn, config, user_id):
        raise GroupError(422, "invalid_user", "An existing enabled user is required")


def _metadata(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise GroupError(422, "invalid_metadata", f"{field} must contain 1–200 characters")
    return value


def _event(conn, group_id, actor_id, event_type, *, subject=None, details=None):
    conn.execute(
        "INSERT INTO group_events (group_id, actor_id, event_type, subject_user_id, details_json) VALUES (?, ?, ?, ?, ?)",
        (group_id, actor_id, event_type, subject, json.dumps(details or {})),
    )


def _finish(conn, group_id):
    conn.execute("UPDATE groups SET revision = revision + 1 WHERE group_id = ?", (group_id,))
    return db.get_group(conn, group_id, include_archived=True)


def history_disclosure(group_id: str, conn=None) -> dict:
    """What joining discloses. ``rooms`` names the group-owned rooms, whose whole
    history a new member reads; it needs ``conn`` and is empty without one."""
    rooms = []
    if conn is not None:
        rooms = [db.get_room(conn, token).name or token
                 for token in group_rooms.group_owned_room_tokens(conn, group_id)]
    return {"memory": f"Groups/{group_id}/GROUP.md", "rooms": rooms,
            "briefings": ["All retained group briefing editions, including those published before joining"],
            "files": f"Groups/{group_id}/: every member can add, change and delete these files"}


def reconcile_rooms(conn, group_id: str, config=None) -> list[int]:
    """`group_rooms.reconcile_group_room_members` inside a membership mutation,
    naming added members from ``config`` when it is given.

    A database failure becomes a retryable 503, and the caller's transaction
    rolls the membership change back with it: a partial roster never commits.
    Returns the worker pids of a removed member's running tasks, for
    `group_rooms.signal_stopped_tasks` once the caller has committed.
    """
    try:
        changes = group_rooms.reconcile_group_room_members(
            conn, group_id,
            display_name=group_rooms.display_names(config) if config is not None else None,
        )
    except sqlite3.Error as exc:
        logger.warning("Group room reconciliation failed: group=%s error=%s",
                       group_id, type(exc).__name__)
        raise GroupError(503, "rooms_unavailable",
                         "Group rooms could not be updated; try again",
                         retryable=True) from exc
    return [pid for change in changes for pid in change["pids"]]


def needs_owner(conn, group) -> bool:
    """Whether a live ordinary group has no owner who can manage it (#1191)."""
    if group["archived_at"] or group["system_key"]:
        return False
    return not db.live_group_owners(conn, group["group_id"])


def _end_membership(conn, group_id, user_id, *, actor_id, old_role, reason=None) -> list[int]:
    """End it, and stop the member's tasks in the rooms the group runs. Returns
    the worker pids to signal after the commit."""
    db.end_group_membership(conn, group_id, user_id, ended_by=actor_id)
    details = {"old_role": old_role}
    if reason:
        details["reason"] = reason
    _event(conn, group_id, actor_id, "member_removed", subject=user_id, details=details)
    return group_rooms.stop_member_tasks(conn, group_id, user_id)


def end_memberships_of_removed_account(conn, user_id: str) -> list[int]:
    """End every ordinary group membership of a removed account (#1250).

    Inside the removal's own transaction, archived groups included. The
    last-owner guard is not asked: an operator's removal is never refused for
    a membership, and a group it leaves without an owner is flagged
    (`needs_owner`) and the admins are told. Returns the worker pids of the
    account's stopped tasks in group rooms, to signal after the commit.
    """
    rows = conn.execute(
        "SELECT gm.group_id, gm.role FROM group_members gm "
        "JOIN groups g ON g.group_id = gm.group_id "
        "WHERE gm.user_id = ? AND gm.ended_at IS NULL AND g.system_key IS NULL "
        "ORDER BY gm.group_id",
        (user_id,),
    ).fetchall()
    pids: list[int] = []
    owned = []
    for row in rows:
        group_id = row["group_id"]
        pids.extend(_end_membership(conn, group_id, user_id, actor_id="__system__",
                                    old_role=row["role"], reason="account_removed"))
        for change in group_rooms.reconcile_group_room_members(conn, group_id):
            pids.extend(change["pids"])
        _finish(conn, group_id)
        if row["role"] == "owner":
            owned.append(group_id)
    alert_ownerless_groups(conn, owned, user_id=user_id, cause="was removed")
    return pids


def alert_if_disable_left_ownerless(conn, user_id: str) -> None:
    """After ``user_id``'s login was disabled, in the same transaction: tell
    the admins about each group they owned that now has no enabled owner.
    The disable itself is never refused for it (#1191), and it ends no
    membership, so re-enabling the login restores the ownership."""
    rows = conn.execute(
        "SELECT DISTINCT group_id FROM group_members "
        "WHERE user_id = ? AND ended_at IS NULL AND role = 'owner' ORDER BY group_id",
        (user_id,),
    ).fetchall()
    alert_ownerless_groups(conn, [row["group_id"] for row in rows],
                           user_id=user_id, cause="was disabled")


def alert_ownerless_groups(conn, group_ids, *, user_id: str, cause: str) -> None:
    """A bell row for each admin about each of ``group_ids`` that `needs_owner`.

    Written on the caller's connection and not pushed: the callers run in the
    CLI and the web process, inside their own write transaction. The readers
    are the admins file's users with a profile row, and nobody else even with
    no such admin: the body names a group and a person, so it never takes
    `task_alert.admin_readers`' everyone fallback. The Admin, Groups flag
    stands either way.
    """
    from istota.config import load_admin_users
    from istota.notifications.resolvers import task_alert

    ownerless = []
    for group_id in group_ids:
        group = db.get_group(conn, group_id)
        if group is not None and needs_owner(conn, group):
            ownerless.append(group)
    if not ownerless:
        return
    try:
        admins = load_admin_users()
    except Exception:
        logger.warning("group_needs_owner.admins_unreadable", exc_info=True)
        admins = set()
    profiles = {row["user_id"] for row in conn.execute("SELECT user_id FROM user_profiles")}
    readers = sorted(admin for admin in admins & profiles if admin != user_id)
    if not readers:
        logger.warning("group_needs_owner.no_admin groups=%s",
                       ",".join(group["group_id"] for group in ownerless))
        return
    for group in ownerless:
        body = (f"{group['display_name']} ({group['group_id']}) has no enabled owner since "
                f"{user_id} {cause}. Nobody can manage it, and its shared rooms may stop "
                "answering, until an administrator appoints an owner under Admin, Groups.")
        for reader in readers:
            task_alert.write(conn, reader, dedup_key=task_alert.group_needs_owner_key(group["group_id"]),
                             title="A group needs an owner", body=body)


def create_group(conn, config, group_id: str, *, actor_id: str, expected_revision: int,
                 owners: list[str], display_name: str, kind: str = "group",
                 is_admin: bool = False, is_operator: bool = False) -> dict:
    with _transaction(conn):
        if not (is_admin or is_operator):
            raise GroupError(403, "group_forbidden", "Administrator required")
        _revision({"revision": 0}, expected_revision)
        if not isinstance(owners, list) or not owners:
            raise GroupError(422, "owner_required", "At least one owner is required")
        for owner in owners:
            _enabled_user(conn, config, owner)
        _metadata(display_name, "Display name")
        _metadata(kind, "Kind")
        try:
            db.create_group(conn, group_id, kind=kind, display_name=display_name, created_by=actor_id)
        except ValueError as exc:
            raise GroupError(409 if db.is_valid_group_id(group_id) else 422, "invalid_group", str(exc)) from exc
        for owner in sorted(set(owners)):
            db.add_group_member(conn, group_id, owner, role="owner", added_by=actor_id)
        _event(conn, group_id, actor_id, "created", details={"owners": sorted(set(owners))})
        result = _finish(conn, group_id)
    try:
        result["storage_available"] = storage.ensure_group_directories(config, group_id, display_name=display_name)
    except OSError:
        logger.warning("Group storage unavailable: group=%s actor=%s", group_id, actor_id)
        result["storage_available"] = False
    return result


def update_group(conn, group_id: str, *, actor_id: str, expected_revision: int,
                 display_name: str | None = None, kind: str | None = None,
                 is_admin: bool = False, is_operator: bool = False) -> dict:
    with _transaction(conn):
        group = _managed_group(conn, group_id, actor_id, is_admin, is_operator)
        if group["system_key"]:
            raise GroupError(403, "system_group", "System group details are fixed")
        _revision(group, expected_revision)
        changes = {}
        for field, value in (("display_name", display_name), ("kind", kind)):
            if value is not None:
                _metadata(value, field)
                if value != group[field]:
                    changes[field] = {"old": group[field], "new": value}
                    conn.execute(f"UPDATE groups SET {field} = ? WHERE group_id = ?", (value, group_id))
        if not changes:
            return group
        _event(conn, group_id, actor_id, "updated", details=changes)
        return _finish(conn, group_id)


def change_membership(conn, config, group_id: str, user_id: str, *, actor_id: str,
                      expected_revision: int, role: str | None,
                      acknowledge_history: bool = False, replacement_owner: str | None = None,
                      is_admin: bool = False, is_operator: bool = False) -> dict:
    pids: list[int] = []
    with _transaction(conn):
        if user_id == actor_id and role is None and not (is_admin or is_operator):
            require_group_member(conn, group_id, actor_id)
            group = db.get_group(conn, group_id)
        else:
            group = _managed_group(conn, group_id, actor_id, is_admin, is_operator)
        if group["system_key"]:
            raise GroupError(403, "automatic_membership", "System group membership is automatic")
        _revision(group, expected_revision)
        if role is not None and role not in db.GROUP_ROLES:
            raise GroupError(422, "invalid_role", "Unknown group role")
        members = {h["user_id"]: h for h in db.group_membership_history(conn, group_id) if h["ended_at"] is None}
        current = members.get(user_id)
        if role is None and current is None:
            raise GroupError(404, "member_not_found", "Current member not found")
        if role is not None:
            _enabled_user(conn, config, user_id)
        if current is None and acknowledge_history is not True:
            raise GroupError(409, "history_acknowledgement_required", "Acknowledge access to existing group history",
                             disclosure=history_disclosure(group_id, conn))
        if replacement_owner is not None:
            _managed_group(conn, group_id, actor_id, is_admin, is_operator)
            if replacement_owner == user_id or replacement_owner not in members:
                raise GroupError(422, "invalid_replacement", "Replacement owner must be another current member")
            _enabled_user(conn, config, replacement_owner)
        live_owners = db.live_group_owners(conn, group_id)
        losing_owner = bool(current and role != "owner" and user_id in live_owners)
        if losing_owner:
            # Counted with the live rule (#1191): a disabled owner manages
            # nothing, and a disabled member is nobody left to manage, nor
            # one who could be appointed in their place. Taking out an owner
            # who is already disabled lowers no count and is never refused.
            other_owners = [uid for uid in live_owners if uid != user_id]
            others = [uid for uid in members if uid != user_id and db.is_group_member(conn, group_id, uid)]
            if others and not other_owners and replacement_owner is None:
                raise GroupError(409, "last_owner", "Appoint a replacement before removing the last owner")
        changed = False
        if replacement_owner is not None and members[replacement_owner]["role"] != "owner":
            conn.execute("UPDATE group_members SET role = 'owner' WHERE group_id = ? AND user_id = ? AND ended_at IS NULL", (group_id, replacement_owner))
            _event(conn, group_id, actor_id, "role_changed", subject=replacement_owner,
                   details={"old_role": members[replacement_owner]["role"], "new_role": "owner"})
            changed = True
        if current is None:
            db.add_group_member(conn, group_id, user_id, role=role, added_by=actor_id)
            _event(conn, group_id, actor_id, "member_added", subject=user_id,
                   details={"role": role, "acknowledge_history": True, "disclosure": history_disclosure(group_id, conn)})
            changed = True
        elif role is None:
            pids = _end_membership(conn, group_id, user_id, actor_id=actor_id, old_role=current["role"])
            changed = True
        elif role != current["role"]:
            conn.execute("UPDATE group_members SET role = ? WHERE group_id = ? AND user_id = ? AND ended_at IS NULL", (role, group_id, user_id))
            _event(conn, group_id, actor_id, "role_changed", subject=user_id,
                   details={"old_role": current["role"], "new_role": role})
            changed = True
        if changed:
            pids += reconcile_rooms(conn, group_id, config)
        if losing_owner:
            # Reached only with no enabled member left to appoint.
            alert_ownerless_groups(conn, [group_id], user_id=user_id,
                                   cause="left the group" if role is None else "stopped owning it")
        result = _finish(conn, group_id) if changed else group
    group_rooms.signal_stopped_tasks(pids)
    return {**result, "changed": changed}


def archive_group(conn, group_id: str, *, actor_id: str, expected_revision: int,
                  confirm: bool = False, is_admin: bool = False, is_operator: bool = False) -> dict:
    with _transaction(conn):
        group = _managed_group(conn, group_id, actor_id, is_admin, is_operator)
        if not (is_admin or is_operator):
            raise GroupError(403, "group_forbidden", "Administrator required")
        if group["system_key"]:
            raise GroupError(403, "system_group", "System groups cannot be archived")
        _revision(group, expected_revision)
        if confirm is not True:
            raise GroupError(409, "confirmation_required", "Confirm archiving the group")
        db.archive_group(conn, group_id)
        pids = group_rooms.suspend_group_rooms(conn, group_id)
        _event(conn, group_id, actor_id, "archived")
        result = _finish(conn, group_id)
    group_rooms.signal_stopped_tasks(pids)
    return result
