"""A user's permissions, as the whole list: a name the plan leaves out is taken away."""

from contextlib import closing, contextmanager
import sqlite3

from istota import db, permissions
from istota.lib.sqlite_util import connect_read_only
from istota.settings_plan.engine import ExecutionError, Operation, Unit, state_digest


def snapshot_permissions(conn, user):
    return permissions.held(conn, "user", user)


def plan_permissions(plan, user, context, options):
    config = context.config
    try:
        with closing(connect_read_only(config.db_path)) as conn:
            before = snapshot_permissions(conn, user)
    except (sqlite3.Error, OSError):
        raise ExecutionError("framework_store_unavailable_run_istota_init",
                             ["users", user, "permissions"]) from None
    wanted = plan.users[user].sections["permissions"]
    expected = state_digest(before)
    operations = [
        Operation("permissions", name, "create" if name in wanted else "delete", user=user, expected_state=expected)
        for name in permissions.PERMISSIONS if (name in wanted) != (name in before)
    ]
    if not operations:
        return
    pids = []

    @contextmanager
    def transaction():
        from istota.groups import rooms as group_rooms

        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
        group_rooms.signal_stopped_tasks(pids)

    def write(conn, operations):
        change = permissions.set_for_user(
            conn, config, user, {op.identity: op.action == "create" for op in operations},
            by=options.actor or "plan")
        pids.extend(change.pids)

    context.units.append(Unit("permissions", user, operations, transaction,
                              lambda conn: state_digest(snapshot_permissions(conn, user)), write,
                              expected_state=expected))
