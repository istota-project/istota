"""The installation audience, using the same intervals as ordinary groups."""
import logging
from uuid import uuid4

from istota import db, storage
from istota.groups import rooms as group_rooms
from istota.groups.service import _event, _finish, _transaction

logger = logging.getLogger(__name__)

ALL_USERS = "all_users"


def task_read_only_groups(config, user_id: str, group_ids, conn=None) -> frozenset[str]:
    """Which of ``group_ids`` a task of ``user_id`` may read and not write.

    All users, unless the user is an admin: its folder, notebook and stored
    values reach every user's tasks, and everybody is a member. Asked by every
    seam that lets a task write a group's store. A database that cannot answer
    leaves a non-admin every group read-only.
    """
    group_ids = frozenset(group_ids or ())
    if not group_ids or config.is_admin(user_id):
        return frozenset()
    try:
        with db.get_db_if_present(config.db_path, conn) as opened:
            if opened is None:
                return group_ids
            rows = opened.execute("SELECT group_id FROM groups WHERE system_key = ?", (ALL_USERS,)).fetchall()
    except Exception:  # noqa: BLE001
        logger.warning("could not read which groups are read-only for a task")
        return group_ids
    return group_ids & {row["group_id"] for row in rows}


def sync_account_membership(conn, user_id: str, *, enabled: bool = True) -> None:
    """Apply an account lifecycle change inside its caller's write transaction."""
    disabled = conn.execute("SELECT disabled FROM web_auth_identities WHERE user_id = ?", (user_id,)).fetchone()
    enabled = enabled and not user_id.startswith("__") and not (disabled and disabled["disabled"])
    if not enabled:
        from istota.briefings.source_grants import revoke_owner_grants
        revoke_owner_grants(conn, user_id)
    row = conn.execute("SELECT group_id FROM groups WHERE system_key = ?", (ALL_USERS,)).fetchone()
    if row is None:
        return
    group_id = row["group_id"]
    current = conn.execute(
        "SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ? AND ended_at IS NULL",
        (group_id, user_id),
    ).fetchone()
    if enabled and not current:
        db.add_group_member(conn, group_id, user_id, added_by="__system__")
        _event(conn, group_id, "__system__", "member_added", subject=user_id)
    elif not enabled and current:
        db.end_group_membership(conn, group_id, user_id, ended_by="__system__")
        _event(conn, group_id, "__system__", "member_removed", subject=user_id)
    else:
        return
    # The system group has no owner to create a room, so this finds none
    # today; it is here so no membership mutation skips its rooms.
    group_rooms.reconcile_group_room_members(conn, group_id)
    _finish(conn, group_id)


def eligible_user_ids(conn, config) -> set[str]:
    """`account_ids` without those whose sign-in is disabled."""
    disabled = {row["user_id"] for row in conn.execute("SELECT user_id FROM web_auth_identities WHERE disabled = 1")}
    return account_ids(conn, config) - disabled


def account_ids(conn, config) -> set[str]:
    """The accounts on the installation: a profile row or a config.toml entry.

    `config.users` can hold more: a deleted profile until the next refresh, and
    the owner of a resource or briefing row with no account, whom only a full
    load adds. Counting those made processes disagree, so one opened the
    membership the other had ended (ISSUE-1532).
    """
    users = set(config.users)
    if config._configured_user_ids is not None:
        users &= config._configured_user_ids
    users |= {row["user_id"] for row in conn.execute("SELECT user_id FROM user_profiles")}
    return {user for user in users if not user.startswith("__")}


def _membership_changes(conn, config, group_id: str, *, registry_complete: bool) -> tuple[list[str], list[str]]:
    """Who joins and who leaves. Nobody leaves on an incomplete registry."""
    members = set(db.list_group_members(conn, group_id))
    eligible = eligible_user_ids(conn, config)
    leaving = members - eligible if registry_complete else set()
    return sorted(eligible - members), sorted(leaving)


def _reconciliation_pending(conn, config, group_id: str) -> bool:
    """Whether `reconcile_all_users` would change anything, from the reads it uses."""
    complete = config._user_registry_complete
    from istota.briefings.source_grants import lapsed_source_grants
    if any(lapsed_source_grants(conn, config, registry_complete=complete)):
        return True
    return any(_membership_changes(conn, config, group_id, registry_complete=complete))


def reconcile_all_users(conn, config, *, registry_complete: bool | None = None) -> dict:
    """Reconcile before taking an audience snapshot; never remove on a failed load."""
    with _transaction(conn):
        return reconcile_all_users_in_transaction(conn, config, registry_complete=registry_complete)


def reconcile_all_users_in_transaction(conn, config, *, registry_complete: bool | None = None) -> dict:
    """Let an edition and its current audience commit together."""
    complete = config._user_registry_complete if registry_complete is None else registry_complete
    from istota.briefings.source_grants import reconcile_source_grants
    reconcile_source_grants(conn, config, registry_complete=complete)
    row = conn.execute("SELECT group_id FROM groups WHERE system_key = ?", (ALL_USERS,)).fetchone()
    if row is None:
        # Neither a display-name nor an id collision transfers old history.
        group_id = "all-users"
        while db.get_group(conn, group_id, include_archived=True) is not None:
            group_id = "all-users-" + uuid4().hex[:12]
        db.create_group(conn, group_id, kind="group", display_name="All users", created_by="__system__")
        conn.execute("UPDATE groups SET system_key = ? WHERE group_id = ?", (ALL_USERS, group_id))
        _event(conn, group_id, "__system__", "created", details={"system_key": ALL_USERS})
    else:
        group_id = row["group_id"]
    joining, leaving = _membership_changes(conn, config, group_id, registry_complete=complete)
    for user_id in joining:
        sync_account_membership(conn, user_id)
    for user_id in leaving:
        sync_account_membership(conn, user_id, enabled=False)
    return db.get_group(conn, group_id)


def ensure_all_users_group(conn, config) -> dict:
    return reconcile_all_users(conn, config)


def refresh_all_users(config, *, provision: bool = False, busy_timeout_ms: int | None = None) -> None:
    """Refresh existing installations after registry loads; provision at startup.

    Takes the write lock only when there is something to change: this runs on
    every config load (ISSUE-1532).
    """
    if not config.db_path or not config.db_path.exists():
        return
    with db.get_db(config.db_path, busy_timeout_ms=busy_timeout_ms) as conn:
        row = conn.execute("SELECT group_id FROM groups WHERE system_key = ?", (ALL_USERS,)).fetchone()
        if row is None and not provision:
            return
        if row is None or _reconciliation_pending(conn, config, row["group_id"]):
            group_id = reconcile_all_users(conn, config)["group_id"]
        else:
            group_id = row["group_id"]
    if provision:
        try:
            storage.ensure_group_directories(config, group_id, display_name="All users")
        except OSError:
            logger.warning("All users storage is unavailable")
