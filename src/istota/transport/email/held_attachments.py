"""A held mail's attachments stay in the mailbox until it is approved.

A mail held for confirmation leaves no files: the poll names its attachments
in the prompt (`held_prompt_block`), marks its `processed_emails` row
`attachments_held`, and writes nothing to disk or to the user's inbox. When the
approved task first runs, `fetch_held_attachments` fetches them under the same
caps, saves them to the inbox, and rewrites the prompt and the task's
attachment list. The scheduler calls it outside every write lock, since it
crosses the network.

The prompt lines for saved and skipped attachments are built here, for the
poll and the fetch alike.
"""

import json
import logging
import uuid
from dataclasses import replace

from istota import db
from istota.mail.support import flatten_prompt_header, get_email_config
from istota.skills.email import (
    HeldMailGone, attachment_count_cap, attachments_not_saved, download_held_attachments,
)
from istota.storage import ensure_user_directories_v2, upload_file_to_inbox_v2
from istota.transport.email.mail_card import MAIL_META_LIST_CAP

logger = logging.getLogger(__name__)

# Attachment names the prompt lists one by one; the rest are counted.
NAMES_LISTED = 20

HELD_HEADER = "Attachments (still in the mailbox; saved to your inbox once this mail is approved):"
GONE_HEADER = "Attachments (could not be retrieved: the mail is no longer in the mailbox):"
UNREACHABLE_HEADER = "Attachments (could not be retrieved: the mailbox could not be reached):"

# How far up `parent_task_id` a `!retry` copy looks for its original's mark.
_PARENT_DEPTH = 10


def _name_lines(names: list[str], count: int) -> str:
    listed = names[:NAMES_LISTED]
    lines = [f"  - {flatten_prompt_header(n)}" for n in listed]
    unlisted = count - len(listed)
    if unlisted > 0:
        lines.append(f"  - and {unlisted} more" if listed else f"  - {unlisted} attachments")
    return "\n".join(lines)


def held_prompt_block(declared: list[str]) -> str:
    """The prompt's attachment lines for a mail held before anything is saved."""
    return f"\n{HELD_HEADER}\n" + _name_lines(declared, len(declared))


def saved_prompt_block(paths: list[str], skipped: list[str], skipped_count: int) -> str:
    """The prompt's attachment lines once attachments were fetched.

    One entry per line, each name flattened: a filename is chosen by the
    sender and lands inside `<email_metadata>`, where one carrying a newline
    would write its own lines into that block (ISSUE-274).
    """
    text = ""
    if paths:
        text = "\nAttachments (saved to your inbox):\n" + "\n".join(
            f"  - {flatten_prompt_header(p)}" for p in paths
        )
    if skipped_count:
        # Not only the budget since ISSUE-447: a name that would climb out of
        # the destination, one carrying a NUL, one with a link standing at it
        # and one whose open fails are all skipped here too, and naming a
        # single cause would tell the model something false.
        text += (
            "\nAttachments not retrieved (over the size or count budget, or the "
            "name was refused; still in the mailbox):\n"
            + _name_lines(skipped, skipped_count)
        )
    return text


def _replace_held_block(prompt: str, block: str) -> str | None:
    """``prompt`` with its held-attachments lines replaced by ``block``.

    The held block is a header line and the `  - ` lines under it, all written
    by `held_prompt_block` with every name flattened to one line, so the block
    ends at the first line that is not an entry. None if no block is found.
    """
    start = prompt.find(f"\n{HELD_HEADER}\n")
    if start < 0:
        return None
    lines = prompt[start + 1:].split("\n")
    end = 1
    while end < len(lines) and lines[end].startswith("  - "):
        end += 1
    rest = "\n".join(lines[end:])
    return prompt[:start] + block + ("\n" + rest if end < len(lines) else "")


def _with_paths(meta_json: str | None, stored: dict[str, str]) -> str | None:
    """The stored card metadata with inbox paths filled in for saved attachments."""
    if not meta_json or not stored:
        return meta_json
    try:
        meta = json.loads(meta_json)
    except ValueError:
        return meta_json
    from istota.skills.email import attachment_leaf_name

    attachments = meta.get("attachments") if isinstance(meta, dict) else None
    if not isinstance(attachments, list):
        return meta_json
    for entry in attachments[:MAIL_META_LIST_CAP]:
        if isinstance(entry, dict) and isinstance(entry.get("filename"), str):
            path = stored.get(attachment_leaf_name(entry["filename"]))
            if path:
                entry["path"] = path
    return json.dumps(meta)


def _held_row(conn, task: db.Task):
    """The marked `processed_emails` row for ``task``, or for the task it is a
    `!retry` copy of: a retry is a new task, and the mark stays on the row of
    the mail, which names the original."""
    task_id, depth = task.id, 0
    while task_id is not None and depth <= _PARENT_DEPTH:
        row = conn.execute(
            "SELECT id, email_id, uidvalidity, mail_meta FROM processed_emails "
            "WHERE task_id = ? AND attachments_held = 1 ORDER BY id LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is not None:
            return row
        parent = conn.execute(
            "SELECT parent_task_id FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        task_id = parent["parent_task_id"] if parent is not None else None
        depth += 1
    return None


def give_up_held_attachments(config, task: db.Task) -> db.Task:
    """Settle ``task``'s held attachments as unreachable, so it runs without them.

    For the last attempt, when the mailbox could not be reached on any: an
    approved mail left unanswered tells nobody in a thread room, so the task
    runs and says why its attachments are missing.
    """
    with db.get_db(config.db_path) as conn:
        row = _held_row(conn, task)
    if row is None:
        return task
    block = f"\n{UNREACHABLE_HEADER}\n" + _held_names(task.prompt)
    return _settle(config, task, row, block, paths=[], stored={})


def fetch_held_attachments(config, task: db.Task) -> db.Task:
    """Fetch the attachments of ``task``'s held mail, once, and return the task.

    A task with no held attachments comes back as it was. A mail no longer
    in the mailbox, or a folder recreated since it was held, is recorded as
    such in the prompt and the task runs without them. A failure to reach the
    mailbox raises and leaves the mark, so the next attempt tries again.

    The uploads land before the transaction that clears the mark, so a crash
    in between leaves those copies in the inbox and the next attempt uploads
    them again under a new prefix. Accepted: it needs a crash at that point.
    """
    with db.get_db(config.db_path) as conn:
        row = _held_row(conn, task)
    if row is None:
        return task

    sched = config.scheduler
    message_cap = sched.email_max_attachment_bytes
    target = config.temp_dir / f"attachments_{uuid.uuid4().hex[:8]}"
    stored: dict[str, str] = {}
    paths: list[str] = []
    try:
        result = download_held_attachments(
            row["email_id"], uidvalidity=row["uidvalidity"], target_dir=target,
            folder=config.email.poll_folder, config=get_email_config(config),
            max_total_bytes=message_cap if message_cap > 0 else None,
            max_count=attachment_count_cap(sched.email_max_attachments),
        )
    except HeldMailGone as e:
        logger.warning("Held attachments of task %s not fetched: %s", task.id, e)
        block = f"\n{GONE_HEADER}\n" + _held_names(task.prompt)
    else:
        if result.saved:
            ensure_user_directories_v2(config, task.user_id)
        prefix = uuid.uuid4().hex[:8]
        for local in result.saved:
            remote = upload_file_to_inbox_v2(config, task.user_id, local, f"{prefix}_{local.name}")
            if remote:
                paths.append(remote)
                stored[local.name] = remote
            else:
                paths.append(str(local))
        skipped, skipped_count = attachments_not_saved(result.declared, result.saved)
        block = saved_prompt_block(paths, skipped, skipped_count)
    return _settle(config, task, row, block, paths=paths, stored=stored)


def _settle(config, task: db.Task, row, block: str, *, paths: list[str],
            stored: dict[str, str]) -> db.Task:
    """Write the outcome: the prompt's held block replaced by ``block``, the
    attachments added, the room rows of this mail rewritten the same way, the
    card's inbox paths filled in, and the mark cleared, in one transaction."""
    prompt = _replace_held_block(task.prompt, block)
    if prompt is None:
        logger.warning("Held attachments of task %s: no held block in the prompt", task.id)
        prompt = task.prompt
    attachments = list(task.attachments or []) + paths
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "UPDATE tasks SET prompt = ?, attachments = ? WHERE id = ?",
            (prompt, json.dumps(attachments) if attachments else None, task.id),
        )
        conn.execute(
            "UPDATE processed_emails SET attachments_held = 0, mail_meta = ? WHERE id = ?",
            (_with_paths(row["mail_meta"], stored), row["id"]),
        )
        # The room's copy of the mail was stored from the held prompt at
        # approval; later turns read it as history.
        for message in conn.execute(
            "SELECT id, body, received_mail FROM messages WHERE task_id = ?", (task.id,),
        ).fetchall():
            body = _replace_held_block(message["body"] or "", block)
            conn.execute(
                "UPDATE messages SET body = COALESCE(?, body), received_mail = ? WHERE id = ?",
                (body, _with_paths(message["received_mail"], stored), message["id"]),
            )
    return replace(task, prompt=prompt, attachments=attachments or None)


def _held_names(prompt: str) -> str:
    """The entry lines of the held block, carried over when nothing was fetched."""
    start = prompt.find(f"\n{HELD_HEADER}\n")
    if start < 0:
        return ""
    lines = prompt[start + 1:].split("\n")[1:]
    entries = []
    for line in lines:
        if not line.startswith("  - "):
            break
        entries.append(line)
    return "\n".join(entries)
