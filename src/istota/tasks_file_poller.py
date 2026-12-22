"""TASKS.md file polling and task creation."""

import contextlib
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo

from . import db
from .config import Config
from .skills.files import list_files, read_text, write_text
from .workspace import text_files
from .workspace.text_files import MemoryMdLocked

logger = logging.getLogger("istota.tasks_file_poller")


# Pattern for TASKS files: TASKS.md (case insensitive)
TASKS_FILE_PATTERN = re.compile(r'^TASKS\.md$', re.IGNORECASE)


@dataclass
class ParsedTask:
    """A parsed task from a TASKS.md file."""
    original_line: str
    text: str  # what the bot is asked, as the user typed it
    normalized_content: str  # for comparing and hashing only
    content_hash: str
    status: str  # 'pending', 'in_progress', 'completed', 'failed'


# One task is one line: `\s` would run past a newline, so an empty checkbox
# took the next line as its text, which `update_task_in_file` never finds (#1173).
# `[^\S\n]` is `\s` without the newline, so a no-break space still separates.
TASK_PATTERN = re.compile(
    r'^([^\S\n]*)-[^\S\n]*\[(.)\][^\S\n]*(\S.*)$',
    re.MULTILINE
)

# Status markers
STATUS_PENDING = ' '
STATUS_IN_PROGRESS = '~'
STATUS_COMPLETED = 'x'
STATUS_FAILED = '!'


@dataclass
class DiscoveredTasksFile:
    """A discovered TASKS.md file with owner info."""
    file_path: str
    owner_id: str  # Nextcloud username of the file owner


def _tasks_file_name(config: Config, user_id: str, file_path: str) -> str | None:
    """The bare TASKS.md name if ``file_path`` is in ``user_id``'s config dir."""
    from .storage import get_user_config_path

    head, _, name = file_path.rpartition("/")
    if head != get_user_config_path(user_id, config.bot_dir_name):
        return None
    if not TASKS_FILE_PATTERN.match(name):
        return None
    return name


def _read_tasks_file(config: Config, file_path: str, *, user_id: str) -> str:
    """Read a user's TASKS.md. Raises on a refusal or a failed read.

    On a local workspace this is ``storage.read_user_config_file``, the
    hardened read every other reader of ``{bot_dir}/config/`` uses (ISSUE-339,
    ISSUE-596): the directory is checked against the user's tree and the leaf
    is opened ``O_NOFOLLOW | O_NONBLOCK``, so a symlink at TASKS.md cannot turn
    another user's file into this user's tasks and a FIFO cannot stall the
    scheduler. A missing file is ``""``.
    """
    if not config.has_workspace:
        return read_text(config, file_path)
    from .storage import read_user_config_file

    name = _tasks_file_name(config, user_id, file_path)
    if name is None:
        raise PermissionError(f"not this user's TASKS.md: {file_path}")
    text = read_user_config_file(config, user_id, name)
    if text is None:
        raise PermissionError(f"refused to read {file_path}")
    return text


def _write_tasks_file(
    config: Config, file_path: str, content: str, *, user_id: str,
) -> None:
    """Write a user's TASKS.md back. Raises on a refusal or a failed write.

    ``write_regular_file`` refuses anything at the name that is not a plain
    file, so a link there is not written through.
    """
    if not config.has_workspace:
        write_text(config, file_path, content)
        return
    from .storage import write_user_config_file

    name = _tasks_file_name(config, user_id, file_path)
    if name is None:
        raise PermissionError(f"not this user's TASKS.md: {file_path}")
    # Through the directory's descriptor: a check of `config/` and then a
    # write by name let a task swap the directory in between (ISSUE-981).
    if not write_user_config_file(config, user_id, name, content):
        raise PermissionError(f"refused to write {file_path}")


def _tasks_file_lock(config: Config, file_path: str, *, user_id: str):
    """The lock every writer of this TASKS.md takes, the web editor included.

    Keyed on the resolved path `_write_tasks_file` writes to. No lock without a
    workspace: nothing else can edit the file then. Raises like the read does
    for a path that is not the user's TASKS.md.
    """
    if not config.has_workspace:
        return contextlib.nullcontext()
    from .storage import resolve_user_config_dir

    name = _tasks_file_name(config, user_id, file_path)
    config_dir = resolve_user_config_dir(config, user_id)
    if name is None or config_dir is None:
        raise PermissionError(f"not this user's TASKS.md: {file_path}")
    return text_files.file_lock(config, user_id, config_dir / name)


def discover_tasks_files(
    config: Config, users: list[str] | None = None,
) -> list[DiscoveredTasksFile]:
    """
    Discover TASKS.md files in users' bot-managed directories.

    Scans /Users/{user_id}/{bot_dir_name}/config/ for TASKS.md files.
    The owner is known from the path structure.

    Args:
        config: Application config
        users: The users to scan, every configured user when None

    Returns:
        List of discovered TASKS files with owner info
    """
    from .storage import get_user_config_path

    discovered = []

    for user_id in (config.users if users is None else users):
        user_path = get_user_config_path(user_id, config.bot_dir_name)

        try:
            files = list_files(config, user_path)
        except Exception:
            # User directory may not exist yet
            continue

        for item in files:
            if item["is_dir"]:
                continue

            filename = item["name"]
            if not TASKS_FILE_PATTERN.match(filename):
                continue

            discovered.append(DiscoveredTasksFile(
                file_path=f"{user_path}/{filename}",
                owner_id=user_id,
            ))

    return discovered


def task_text(content: str) -> str:
    """The task as the user typed it, without what the poller's markers add."""
    # Remove any timestamp prefix (e.g., "2025-01-26 12:34 | ")
    content = re.sub(r'^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s*\|\s*', '', content)
    # Remove any result/error suffix (e.g., " | Result: ..." or " | Error: ...")
    content = re.sub(r'\s*\|\s*(Result|Error):.*$', '', content, flags=re.IGNORECASE)
    # Remove trailing ellipsis (from in-progress tasks)
    return re.sub(r'\.{2,}$', '', content).strip()


def tracked_task_text(row: db.IstotaFileTask) -> str:
    """`task_text` of a stored row, which keeps the line but not the text.

    A row written before #1173 may hold two lines, the first an empty checkbox;
    only its normalized text says what ran.
    """
    match = TASK_PATTERN.match(row.original_line)
    return task_text(match.group(3).strip()) if match else row.normalized_content


def normalize_task_content(content: str) -> str:
    """
    Normalize task content for hashing: its text, lowercased, whitespace collapsed.

    A change here changes the hash, and every line already recorded runs again.
    """
    return ' '.join(task_text(content).lower().split())


def compute_content_hash(content: str) -> str:
    """
    Compute a stable hash for task content.

    Returns first 12 characters of SHA-256 hash.
    """
    normalized = normalize_task_content(content)
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:12]


def parse_tasks_file(content: str) -> list[ParsedTask]:
    """
    Parse a TASKS.md file and extract tasks.

    Returns list of ParsedTask objects for all valid task lines.
    """
    tasks = []

    for match in TASK_PATTERN.finditer(content):
        marker = match.group(2)
        task_content = match.group(3).strip()
        original_line = match.group(0)

        # Determine status from marker
        if marker == STATUS_PENDING:
            status = 'pending'
        elif marker == STATUS_IN_PROGRESS:
            status = 'in_progress'
        elif marker.lower() == STATUS_COMPLETED:
            status = 'completed'
        elif marker == STATUS_FAILED:
            status = 'failed'
        else:
            # Unknown marker, skip
            continue

        normalized = normalize_task_content(task_content)
        if not normalized:
            continue
        content_hash = compute_content_hash(task_content)

        tasks.append(ParsedTask(
            original_line=original_line,
            text=task_text(task_content),
            normalized_content=normalized,
            content_hash=content_hash,
            status=status,
        ))

    return tasks


def update_task_in_file(
    file_content: str,
    content_hash: str,
    new_status: str,
    result_summary: str | None = None,
    error_message: str | None = None,
    timestamp: str | None = None,
    markers: tuple[str, ...] = (STATUS_PENDING, STATUS_IN_PROGRESS),
) -> str:
    """
    Update a task's status in the file content.

    Args:
        file_content: The current file content
        content_hash: Hash of the task to update
        new_status: New status ('in_progress', 'completed', 'failed')
        result_summary: Summary for completed tasks
        error_message: Error message for failed tasks
        timestamp: The marker's ``YYYY-MM-DD HH:MM``, in the user's zone
            (`_user_zone`); the host's clock when not given
        markers: The checkbox markers a line must carry to be rewritten. Only
            open lines by default: a finished line is the record of an
            earlier run of the same text (#1174)

    Returns:
        Updated file content
    """
    lines = file_content.split('\n')
    updated_lines = []

    for line in lines:
        match = TASK_PATTERN.match(line)
        if match and match.group(2) in markers:
            indent = match.group(1)
            task_content = match.group(3).strip()
            line_hash = compute_content_hash(task_content)

            if line_hash == content_hash:
                # This is the task to update
                original_content = task_text(task_content)
                stamp = timestamp or datetime.now().strftime('%Y-%m-%d %H:%M')

                if new_status == 'in_progress':
                    # Mark as in progress
                    new_line = f"{indent}- [~] {original_content}..."
                elif new_status == 'completed':
                    # Mark as completed with timestamp and result
                    result_part = f" | Result: {result_summary}" if result_summary else ""
                    new_line = f"{indent}- [x] {stamp} | {original_content}{result_part}"
                elif new_status == 'failed':
                    # Mark as failed with timestamp and error
                    error_part = f" | Error: {error_message}" if error_message else ""
                    new_line = f"{indent}- [!] {stamp} | {original_content}{error_part}"
                else:
                    new_line = line

                updated_lines.append(new_line)
                continue

        updated_lines.append(line)

    return '\n'.join(updated_lines)


def poll_user_tasks_file(config: Config, user_id: str, file_path: str) -> list[int]:
    """
    Poll a user's TASKS.md file and create tasks for new pending items.

    Args:
        config: Application config
        user_id: User ID to poll for
        file_path: Path to the TASKS.md file

    Returns:
        List of created task IDs

    The read, the task creation and the write back all run under the file's
    lock, so a web save cannot land between the read and the write and be
    overwritten. A lock held past its timeout skips the file for this pass;
    nothing has been created, so the next pass picks the same lines up (the
    tree watcher is told to let it, since nothing changed in Nextcloud).
    """
    try:
        lock = _tasks_file_lock(config, file_path, user_id=user_id)
        with lock:
            return _poll_user_tasks_file_locked(config, user_id, file_path)
    except MemoryMdLocked:
        logger.info("TASKS.md for %s is being written; skipping it this pass", user_id)
        _poll_again(config, user_id)
        return []
    except OSError as e:
        logger.error("Error reading %s for %s: %s", file_path, user_id, e)
        _poll_again(config, user_id)
        return []


def _poll_user_tasks_file_locked(config: Config, user_id: str, file_path: str) -> list[int]:
    # Read the file (mount-aware)
    try:
        file_content = _read_tasks_file(config, file_path, user_id=user_id)
    except Exception as e:
        # File read error - log, and read it again on the next pass
        logger.error("Error reading %s for %s: %s", file_path, user_id, e)
        _poll_again(config, user_id)
        return []

    # Parse tasks from file
    parsed_tasks = parse_tasks_file(file_content)
    created_task_ids = []
    file_updated = False
    updated_content = file_content

    with db.get_db(config.db_path) as conn:
        zone = _user_zone(config, user_id, conn=conn)
        # Markers first: a pending line below may replace the row they read.
        for parsed_task in parsed_tasks:
            if parsed_task.status == 'in_progress':
                updated_content, applied = _apply_finished_marker(
                    conn, updated_content, parsed_task, user_id, file_path, zone,
                )
                file_updated = file_updated or applied

        for parsed_task in parsed_tasks:
            if parsed_task.status != 'pending':
                continue

            tracked = db.get_istota_file_task_by_hash(
                conn, user_id, parsed_task.content_hash,
            )
            if tracked is not None:
                if not _earlier_run_finished(conn, tracked):
                    # The `[~]` this run's poll wrote was lost: write it again,
                    # or a lost completion write would leave the line open
                    # under a finished row, which reads as a new request.
                    remarked = update_task_in_file(
                        updated_content, parsed_task.content_hash, 'in_progress',
                    )
                    file_updated = file_updated or remarked != updated_content
                    updated_content = remarked
                    continue
                # A line added again, or unticked, after its run is a new request.
                db.delete_istota_file_task(conn, tracked.id)
            elif _ran_under_the_old_pattern(conn, user_id, parsed_task):
                continue

            # Create the main task
            task_id = db.create_task(
                conn,
                prompt=parsed_task.text,
                user_id=user_id,
                source_type="istota_file",
                priority=5,
            )

            # Track the task file task
            db.track_istota_file_task(
                conn,
                user_id=user_id,
                content_hash=parsed_task.content_hash,
                original_line=parsed_task.original_line,
                normalized_content=parsed_task.normalized_content,
                file_path=file_path,
                task_id=task_id,
            )

            created_task_ids.append(task_id)

            # Update file to mark task as in progress
            updated_content = update_task_in_file(
                updated_content,
                parsed_task.content_hash,
                'in_progress',
            )
            file_updated = True

    # Write updated file back if any changes
    if file_updated:
        try:
            _write_tasks_file(config, file_path, updated_content, user_id=user_id)
            logger.debug("Updated %s with %d new task(s)", file_path, len(created_task_ids))
        except Exception as e:
            logger.error("Error updating %s for %s: %s", file_path, user_id, e)
            _poll_again(config, user_id)

    return created_task_ids


def _earlier_run_finished(conn, tracked: db.IstotaFileTask) -> bool:
    """Whether the run this row tracks is over, so its text may run again.

    While its task is queued or running the row is what stops a poll whose
    `[~]` write failed from queueing the same line twice. A cancelled task,
    and one the scheduler's reapers failed, post nothing back, so the row
    stays `pending`; a task gone from `tasks` finished long ago.
    """
    if tracked.status in ('completed', 'failed'):
        return True
    if tracked.task_id is None:
        return True
    task = db.get_task(conn, tracked.task_id)
    return task is None or task.status in ('failed', 'cancelled')


def _ran_under_the_old_pattern(conn, user_id: str, parsed_task: ParsedTask) -> bool:
    """Whether this line already ran as the text of an empty checkbox above it.

    Before #1173 an empty `- [ ]` took the next line whole as its task text, so
    that line ran under the hash of `- [ ] <text>` and was never marked. Running
    it again under its own hash would repeat whatever it did.
    """
    legacy_hash = compute_content_hash(parsed_task.original_line.strip())
    return db.is_istota_task_tracked(conn, user_id, legacy_hash)


def _apply_finished_marker(
    conn, content: str, parsed_task: ParsedTask, user_id: str, file_path: str,
    zone: tzinfo,
) -> tuple[str, bool]:
    """Write the completion marker a finished task's file write missed (ISSUE-726).

    `handle_tasks_file_completion` records the outcome in the DB before it
    writes the file, so a write it could not make (the lock held past its
    timeout, a refused write) is still known here, and the poll applies it
    under the lock on its next pass.

    Only while the task itself is still in `tasks`: a row in `istota_file_tasks`
    is deleted only when its text runs again, so without that bound a `[~]`
    typed by hand months later over the same text would be answered with the
    old result.
    """
    row = db.get_istota_file_task_by_hash(conn, user_id, parsed_task.content_hash)
    if row is None or row.file_path != file_path or row.task_id is None:
        return content, False
    if row.status not in ('completed', 'failed'):
        return content, False
    if db.get_task(conn, row.task_id) is None:
        return content, False
    stamp = _local_minute(row.completed_at, zone)
    in_progress = (STATUS_IN_PROGRESS,)
    if row.status == 'completed':
        return update_task_in_file(
            content, row.content_hash, 'completed',
            result_summary=row.result_summary, timestamp=stamp, markers=in_progress,
        ), True
    return update_task_in_file(
        content, row.content_hash, 'failed',
        error_message=row.error_message, timestamp=stamp, markers=in_progress,
    ), True


def _user_zone(config: Config, user_id: str, *, conn=None) -> tzinfo:
    """The user's zone, which every marker's stamp is written in (#1178).

    Lazy: `quick_notes` pulls in modules the poller's import does not need.
    """
    from .workspace.quick_notes import user_zone

    return user_zone(config, user_id, conn=conn)


def _local_minute(utc_text: str | None, zone: tzinfo) -> str | None:
    """SQLite's UTC ``datetime('now')`` as the ``YYYY-MM-DD HH:MM`` a marker shows in ``zone``."""
    if not utc_text:
        return None
    try:
        utc = datetime.strptime(utc_text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return utc.astimezone(zone).strftime('%Y-%m-%d %H:%M')


def poll_all_tasks_files(config: Config) -> list[int]:
    """
    Poll all TASKS.md files and create tasks.

    Auto-discovers TASKS.md files in users' bot-managed directories
    and processes them.

    Args:
        config: Application config

    Returns:
        List of all created task IDs
    """
    from .nextcloud import tree_watch

    all_task_ids = []

    # Only the users whose config/ changed in Nextcloud, where the tree watcher
    # can say (#939); every user otherwise, and every user once an hour.
    due: dict[str, tuple | None] = {}
    for user_id in list(config.users):
        run, snap = tree_watch.should_run(
            f"tasks:{user_id}", [tree_watch.user_config_dir(config, user_id)],
        )
        if run:
            due[user_id] = snap

    discovered_files = discover_tasks_files(config, list(due))
    for user_id, snap in due.items():
        tree_watch.record_run(f"tasks:{user_id}", snap)

    for tasks_file in discovered_files:
        # One user's file must not cost every user after it in the listing.
        # `poll_user_tasks_file` handles its own read errors but nothing stood
        # between a raise inside it and the rest of the sweep — which
        # `db.create_task` made reachable when it started refusing a user id
        # that cannot name a directory (ISSUE-402).
        try:
            task_ids = poll_user_tasks_file(
                config, tasks_file.owner_id, tasks_file.file_path,
            )
        except Exception as e:  # noqa: BLE001 — one owner, not the sweep
            logger.error(
                "Error polling TASKS.md for %s: %s", tasks_file.owner_id, e,
            )
            continue
        all_task_ids.extend(task_ids)

    return all_task_ids


def _poll_again(config: Config, user_id: str) -> None:
    """The poll writes a marker this completion could not (ISSUE-726); with
    the tree watcher in front of it, it has to be told to look."""
    from .nextcloud import tree_watch

    tree_watch.mark_changed(tree_watch.user_config_dir(config, user_id))


def handle_tasks_file_completion(
    config: Config,
    task: db.Task,
    success: bool,
    result: str,
) -> None:
    """
    Handle completion of a TASKS.md file task.

    Updates the TASKS.md file with the result and optionally sends email notification.

    Args:
        config: Application config
        task: The completed task
        success: Whether the task succeeded
        result: Task result or error message
    """
    with db.get_db(config.db_path) as conn:
        istota_task = db.get_istota_file_task_by_task_id(conn, task.id)
        if not istota_task:
            return

        # Truncate result for summary
        result_summary = result[:200] if len(result) > 200 else result
        result_summary = result_summary.replace('\n', ' ').strip()

        # Update task file task status in DB
        if success:
            db.update_istota_file_task_status(
                conn,
                istota_task.id,
                'completed',
                result_summary=result_summary,
            )
        else:
            db.update_istota_file_task_status(
                conn,
                istota_task.id,
                'failed',
                error_message=result_summary,
            )

    stamp = datetime.now(_user_zone(config, task.user_id)).strftime('%Y-%m-%d %H:%M')

    # Update the file (using file_path from DB, mount-aware)
    try:
        with _tasks_file_lock(config, istota_task.file_path, user_id=task.user_id):
            file_content = _read_tasks_file(
                config, istota_task.file_path, user_id=task.user_id,
            )

            updated_content = update_task_in_file(
                file_content,
                istota_task.content_hash,
                'completed' if success else 'failed',
                result_summary=result_summary if success else None,
                error_message=result_summary if not success else None,
                timestamp=stamp,
            )

            _write_tasks_file(
                config, istota_task.file_path, updated_content, user_id=task.user_id,
            )
        logger.debug("Updated %s with task completion", istota_task.file_path)
    except MemoryMdLocked:
        logger.info(
            "TASKS.md for %s is being written; the next poll writes task %d's marker",
            task.user_id, task.id,
        )
        _poll_again(config, task.user_id)
    except Exception as e:
        logger.error("Error updating %s after completion for %s: %s", istota_task.file_path, task.user_id, e)
        _poll_again(config, task.user_id)

    # Send email notification if user has email configured
    user_config = config.get_user(task.user_id)
    if user_config and user_config.email_addresses and config.email.enabled:
        try:
            from istota.mail.send import OutboundMail, bot_sender, deliver
            from istota.mail.support import get_email_config

            to_addr = user_config.email_addresses[0]
            text = ' '.join(tracked_task_text(istota_task).split())  # a header is one line
            task_preview = text[:50]
            if len(text) > 50:
                task_preview += "..."

            if success:
                subject = f"[{config.bot_name}] Task Completed: {task_preview}"
                body = f"""Task completed successfully.

Original task: {istota_task.original_line}

Result:
{result}
"""
            else:
                subject = f"[{config.bot_name}] Task Failed: {task_preview}"
                body = f"""Task failed.

Original task: {istota_task.original_line}

Error:
{result}
"""

            deliver(
                config, user_id=task.user_id, sender=bot_sender(get_email_config(config)),
                mail=OutboundMail(to=(to_addr,), subject=subject, body=body),
                origin="system", limited=False, system_caller="tasks_file",
            )
            logger.debug("Sent email notification for task %d to %s", task.id, to_addr)
        except Exception as e:
            logger.error("Error sending email notification for %s: %s", task.user_id, e)
