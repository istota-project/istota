"""What a question asked and how it was answered, kept past its task.

A turn's approval card is read from the task's gate entries
(`confirmations.gates_of`), and `db.cleanup_old_tasks` deletes the task. Before
it does, `keep` writes the record into `messages.approval`, on the one row each
question already has:

- the answer, where the turn has one;
- the user's own message, where the question closed with no answer, since such
  a turn has no assistant row and storing one would add an unread message, a
  history turn and a search hit nobody wrote;
- the private row a question was previewed on (`private_replies.PARK_PREFIXES`),
  one record per row.

The value is JSON: ``user_id``, whose question it was; ``trace``, the gate
entries alone, each with an outcome; and, on a user's message, the ``status``
and closing ``text`` of the turn. Whoever reads one applies the rules the live
trace has: only ``user_id`` reads the question
(`confirmations.trace_for_others`), and a member who joined later reads no
trace at all (`webui.app._traces_hidden`).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from istota import confirmations, db

_PRIVATE_ROWS = (
    "SELECT id, delivery_reference FROM messages "
    "WHERE delivery_reference >= ? AND delivery_reference < ? ORDER BY id"
)
# The rooms whose transcript draws an unanswered turn from its task
# (`db.TASK_ROOM_SCOPE_SQL`, asked from the message's side).
_UNANSWERED_ROWS = (
    "SELECT m.id FROM messages m WHERE m.task_id = ? AND m.role = 'user' "
    "AND (? = 'email' OR (? IN ('web', 'talk') AND m.room_token = ?)) "
    "AND NOT EXISTS (SELECT 1 FROM messages a WHERE a.task_id = m.task_id "
    "AND a.room_token = m.room_token AND a.role = 'assistant')"
)


def keep(conn: sqlite3.Connection, task_ids: Iterable[int]) -> None:
    """Record the questions of tasks about to be deleted, in their transaction."""
    for task_id in task_ids:
        task = db.get_task(conn, task_id)
        if task is None or task.confirmation_prompt is None:
            continue
        _keep_private_rows(conn, task)
        gates = confirmations.settled_gates(task.execution_trace, task.status)
        if not gates:
            continue
        record = {"user_id": task.user_id, "trace": gates}
        conn.execute(
            "UPDATE messages SET approval = ? WHERE task_id = ? AND role = 'assistant'",
            (json.dumps(record), task_id),
        )
        answer_deleted = conn.execute(
            "SELECT answer_deleted FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
        if task.status not in ("failed", "cancelled") or answer_deleted:
            continue
        unanswered = json.dumps({
            **record, "status": task.status, "text": task.result or task.error or ""})
        rows = conn.execute(_UNANSWERED_ROWS, (
            task_id, task.source_type, task.source_type, task.conversation_token)).fetchall()
        for row in rows:
            conn.execute("UPDATE messages SET approval = ? WHERE id = ?", (unanswered, row[0]))


def _keep_private_rows(conn: sqlite3.Connection, task: db.Task) -> None:
    from istota.rooms.private_replies import PARK_PREFIXES, settled_park_for_reference

    for prefix in PARK_PREFIXES:
        rows = conn.execute(
            _PRIVATE_ROWS, (f"{prefix}{task.id}:", f"{prefix}{task.id};")).fetchall()
        for row in rows:
            settled = settled_park_for_reference(
                conn, row["delivery_reference"], row["id"], task.user_id)
            if settled is not None:
                gate = {"type": confirmations.GATE_TRACE_TYPE, **settled}
                conn.execute(
                    "UPDATE messages SET approval = ? WHERE id = ?",
                    (json.dumps({"user_id": task.user_id, "trace": [gate]}), row["id"]),
                )


def parse(raw: object) -> dict | None:
    """A stored record, or None for a row with none or an unreadable one."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("user_id"), str):
        return None
    return record if isinstance(record.get("trace"), list) else None


def for_message(conn: sqlite3.Connection, msg_id: int, user_id: str) -> dict | None:
    """`confirmations.settled_record` as a private row kept it for its owner."""
    row = conn.execute("SELECT approval FROM messages WHERE id = ?", (msg_id,)).fetchone()
    record = parse(row[0]) if row else None
    if record is None or record["user_id"] != user_id:
        return None
    gates = confirmations.gates_of(json.dumps(record["trace"]))
    return confirmations.gate_record(gates[-1]) if gates else None


def unanswered_room(conn: sqlite3.Connection, task_id: int, user_id: str) -> str | None:
    """The room holding ``user_id``'s unanswered question of a deleted task."""
    for row in conn.execute(
        "SELECT room_token, approval FROM messages WHERE task_id = ? AND role = 'user' "
        "AND approval IS NOT NULL ORDER BY id", (task_id,),
    ).fetchall():
        record = parse(row["approval"])
        if record is not None and record["user_id"] == user_id:
            return row["room_token"]
    return None


def forget_unanswered(conn: sqlite3.Connection, task_id: int, room_token: str) -> None:
    """Take an unanswered question out of a room, leaving the user's message."""
    conn.execute(
        "UPDATE messages SET approval = NULL "
        "WHERE task_id = ? AND room_token = ? AND role = 'user'", (task_id, room_token),
    )


def disown(conn: sqlite3.Connection, user_id: str) -> None:
    """Leave a removed account's questions to nobody. A room others are in keeps
    the message and that something was asked; an account made later under the id
    reads neither the question nor the action."""
    conn.execute(
        "UPDATE messages SET approval = json_set(approval, '$.user_id', ?) "
        "WHERE approval IS NOT NULL AND json_valid(approval) "
        "AND json_extract(approval, '$.user_id') = ?", (db.REMOVED_USER, user_id),
    )
