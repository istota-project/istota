"""Bot-managed Nextcloud storage operations."""

import logging
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from istota.lib.atomic_write import replace_at
from istota.lib.filenames import MAX_NAME_BYTES, safe_filename
from istota.lib.workspace_marker import mount_problem
from istota.sandbox.host_paths import owner_path_parts
from istota.sandbox.user_scope import is_scopable_user_id

if TYPE_CHECKING:
    import sqlite3

    from .config import Config

logger = logging.getLogger("istota.storage")

BOT_USER_BASE = "/Users"
CHANNEL_BASE = "/Channels"
GROUP_BASE = "/Groups"

#: The directories provisioned inside a user's bot directory, in one place.
#:
#: Provisioning resolves ``config/`` through its own containment check before
#: it touches anything (ISSUE-339); this supplies the names, never the rule.
BOT_SUBDIRS = ("config", "exports", "scripts", "notes")

#: The one folder a user's vault file may be chosen from.
VAULT_DIR_NAME = "vault"

WORKSPACE_README = """\
# Istota

This is a shared collaboration folder — both you and Istota have \
read/write access. Everything you interact with lives here.

## Files

Configuration files live in the `config/` subfolder:

- **config/USER.md** — Persistent memory
- **config/TASKS.md** — Task queue (`- [ ] do something`)
- **config/HEARTBEAT.md** — Health monitoring configuration
- **config/CRON.md** — Scheduled recurring jobs

See `examples/` for detailed documentation and configuration reference.
"""

WORKSPACE_README_EXAMPLE = """\
# Istota

This is a shared collaboration folder — both you and Istota have \
read/write access. Everything you interact with lives here.

## Files

Configuration files live in the `config/` subfolder:

- **config/USER.md** — Persistent memory. Istota reads this at the start of every \
task and appends to it when you ask it to remember something.
- **config/skills/<skill>.md** — (Optional) Per-skill additions to a skill's \
instructions, read only when that skill loads. A development workflow for coding \
tasks usually goes in `config/skills/developer.md` — see `examples/WORKFLOW.md`.
- **config/TASKS.md** — Task queue. Write `- [ ] do something` and Istota picks \
it up automatically. Status updates are written back to the file.
- **config/HEARTBEAT.md** — (Optional) Health monitoring configuration. \
Set up periodic checks that alert you when something needs attention.
- **config/CRON.md** — (Optional) Scheduled recurring jobs. \
Configure tasks that run on a cron schedule with results delivered to Talk or email.

## Other content

Istota saves drafts, summaries, research, and anything else you ask it to \
produce in this folder. You can also drop files here for Istota to read \
in future conversations.
"""

# The closing sentence of `examples/README.md`, by storage mode. Under the
# mount the user can share their own Nextcloud folders with the bot; on a local
# workspace there is nothing to share into, and uploads arrive through the web.
_README_EXAMPLE_NEXTCLOUD = (
    "\nYou can also share any of your own Nextcloud folders with Istota "
    "for direct access to your files.\n"
)
_README_EXAMPLE_LOCAL = "\nFiles you upload in the web UI land in `inbox/`.\n"


def workspace_readme_example(config: "Config") -> str:
    """`examples/README.md` for this install's storage mode."""
    if config.storage_is_nextcloud:
        return WORKSPACE_README_EXAMPLE + _README_EXAMPLE_NEXTCLOUD
    return WORKSPACE_README_EXAMPLE + _README_EXAMPLE_LOCAL

# Examples we have stopped shipping, swept out of `examples/` on the next
# refresh. `BRIEFINGS.md` was a tombstone: the retirement left it in place to
# say the file was inert and could be deleted, and that message has been on
# every workspace since. It now lives in the briefings docs and the
# `briefings_config` skill body, so the example goes rather than sitting in a
# bot-managed directory for ever describing a file nothing reads.
RETIRED_EXAMPLES = ("BRIEFINGS.md",)


# Template for initial HEARTBEAT.md file
HEARTBEAT_TEMPLATE = """\
# Heartbeat Monitoring

See `examples/HEARTBEAT.md` for all check types and options.

```toml
# [settings]
# conversation_token = "{conversation_token}"  # Talk room for alerts
# quiet_hours = ["22:00-07:00"]                # Suppress alerts during these hours
# default_cooldown_minutes = 60                # Time between repeat alerts

# [[checks]]
# name = "backup-fresh"
# type = "file-watch"
# path = "/Users/{user_id}/backups/latest.log"
# max_age_hours = 25
```
"""

HEARTBEAT_EXAMPLE = """\
# Heartbeat Monitoring

Configure periodic health checks that alert you when something needs attention.
HEARTBEAT.md is for monitoring — checking conditions and alerting on failures.
For running tasks on a schedule (including AI-powered checks), use CRON.md instead.

The scheduler evaluates these checks automatically — changes take effect within ~60 seconds.

## Example

```toml
[settings]
conversation_token = "abc123"          # Talk room for alerts
quiet_hours = ["22:00-07:00"]          # Suppress alerts during these hours
default_cooldown_minutes = 60          # Time between repeat alerts

[[checks]]
name = "backup-fresh"
type = "file-watch"
path = "/Users/alice/backups/latest.log"
max_age_hours = 25
cooldown_minutes = 120                 # Override default cooldown
interval_minutes = 15                  # Run every 15 min (default: every cycle)

[[checks]]
name = "disk-space"
type = "shell-command"
command = "df -h \\"$NEXTCLOUD_MOUNT_PATH/Users/$ISTOTA_USER_ID\\" | tail -1 | awk '{print $5}' | tr -d '%'"
condition = "< 90"
message = "Disk usage at {value}%"

[[checks]]
name = "api-health"
type = "url-health"
url = "https://api.example.com/health"
expected_status = 200
timeout = 10

[[checks]]
name = "schedule-conflicts"
type = "calendar-conflicts"
lookahead_hours = 24

[[checks]]
name = "overdue-tasks"
type = "task-deadline"
path = "/Users/alice/notes/todo.md"         # Never TASKS.md: the bot runs every open line there
warn_hours_before = 24

[[checks]]
name = "system-health"
type = "self-check"
interval_minutes = 30                  # Run every 30 min (expensive: spawns Claude)
cooldown_minutes = 60
execution_test = true                  # Test actual Claude CLI invocation
```

## Check Types

- **file-watch** — Check file age or existence (`path` inside `/Users/<your id>/`, `max_age_hours`)
- **shell-command** — Run command, evaluate condition (`command`, `condition`, `message`, `timeout`)
- **url-health** — HTTP health check, admin-only, to a host with a `heartbeat` grant in the operator's `[private_hosts]` (`url`, `expected_status`, `timeout`)
- **calendar-conflicts** — Find overlapping events (`lookahead_hours`)
- **task-deadline** — Overdue or soon-due `- [ ]` items in a file of yours (`path` inside `/Users/<your id>/`, never TASKS.md; `warn_hours_before`)
- **self-check** — System health diagnostics: Claude binary, bwrap, DB, failure rate, execution test (`execution_test`)

## Per-Check Fields

- `cooldown_minutes` — Override `default_cooldown_minutes` for this check
- `interval_minutes` — Run this check every N minutes instead of every cycle (~60s). Useful for expensive checks like `self-check`. Omit to run every cycle.

## Conditions (shell-command)

- `< N` / `> N` — Numeric comparison
- `== value` — Exact string match
- `contains:text` — Substring match
- `not-contains:text` — Negative substring match

## Quiet Hours

Time ranges like `22:00-07:00` suppress alert delivery, but checks still run.
Cross-midnight ranges are supported. When quiet hours end, the next failure triggers an alert.

## Cooldown

After an alert, no repeat alerts are sent until the cooldown expires.
Set `cooldown_minutes` per-check to override `default_cooldown_minutes`.
"""


def _build_heartbeat_seed(config: "Config", user_id: str) -> str:
    """Build seed HEARTBEAT.md content, filling conversation_token and user_id."""
    token = ""
    user_config = config.users.get(user_id)
    if user_config:
        for b in user_config.briefings:
            if b.conversation_token:
                token = b.conversation_token
                break
    return HEARTBEAT_TEMPLATE.format(conversation_token=token, user_id=user_id)


# Template for initial TASKS.md file
TASKS_FILE_TEMPLATE = """\
# Tasks
"""

TASKS_FILE_EXAMPLE = """\
# Tasks

Write a task as `- [ ] do something` and Istota picks it up automatically.
Status updates are written back to this file.

## Status Markers

- `[ ]` — Pending (Istota will pick this up)
- `[~]` — In progress (Istota is working on it)
- `[x]` — Completed
- `[!]` — Failed

## Examples

```markdown
- [ ] summarize my inbox
- [ ] check the weather forecast for this weekend
- [ ] draft a reply to the last email from Alice
```

Tasks are identified by content hash, so you can reorder freely.
Completed/failed tasks can be deleted or kept for reference.
"""

# Template for initial memory file.
#
# The HTML comment at the top is read by Claude when USER.md is loaded
# into the prompt. It's a hint, not enforcement — the structural fix
# is the runtime classification gate in the memory skill — but it
# survives parser round-trips (preamble) and can nudge the model when
# it's unsure where a memory belongs.
MEMORY_TEMPLATE = """<!-- agents: This file holds behavioral instructions and stable context only. Temporal events (purchases, decisions, status changes — anything you'd date-stamp) and stable factual claims (allergies, family, biography) belong in the knowledge graph via `istota-skill memory_search add-fact`. Append behavioral instructions only via `istota-skill memory append --heading "<existing heading>"`. Never use `echo >>` on this file. -->
# User Memory

This file contains remembered information about the user.
The bot can append to this file to remember things for future conversations.

## Notes

"""


def get_user_base_path(user_id: str) -> str:
    """Get the base path for a user's bot-managed directory."""
    return f"{BOT_USER_BASE}/{user_id}"


def get_user_memory_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's memory file (USER.md in bot dir config/)."""
    return f"{get_user_config_path(user_id, bot_dir)}/USER.md"


def get_user_memories_path(user_id: str) -> str:
    """Get the path to a user's dated memories directory."""
    return f"{get_user_base_path(user_id)}/memories"


def get_user_bot_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's bot directory (e.g. /Users/{uid}/istota/)."""
    return f"{get_user_base_path(user_id)}/{bot_dir}"


def get_user_config_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's bot config/ directory."""
    return f"{get_user_bot_path(user_id, bot_dir)}/config"


def get_user_tasks_file_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's TASKS.md file."""
    return f"{get_user_config_path(user_id, bot_dir)}/TASKS.md"


def get_user_shared_path(user_id: str) -> str:
    """Get the path to a user's shared folder (for auto-organized shared files)."""
    return f"{get_user_base_path(user_id)}/shared"


def get_user_scripts_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's scripts directory (inside bot dir)."""
    return f"{get_user_base_path(user_id)}/{bot_dir}/scripts"


def get_user_playbooks_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's learned-playbooks directory (inside bot dir)."""
    return f"{get_user_base_path(user_id)}/{bot_dir}/playbooks"


def get_user_briefings_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's retired ``BRIEFINGS.md``.

    Nothing reads the file as config any more. The one caller left is
    ``user_briefings.import_from_workspace_files``, which carries what it
    holds into ``briefing_configs`` once.
    """
    return f"{get_user_config_path(user_id, bot_dir)}/BRIEFINGS.md"


def get_user_heartbeat_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's HEARTBEAT.md file."""
    return f"{get_user_config_path(user_id, bot_dir)}/HEARTBEAT.md"


def get_user_cron_path(user_id: str, bot_dir: str) -> str:
    """Get the path to a user's CRON.md file."""
    return f"{get_user_config_path(user_id, bot_dir)}/CRON.md"


def get_user_skill_overlays_path(user_id: str, bot_dir: str) -> str:
    """Directory of per-skill user overlay files.

    One flat ``<skill-name>.md`` per skill, appended to that skill's bundled
    body whenever the skill is loaded. Distinct from the *operator* override at
    ``config/skills/<name>/skill.md``, which replaces the body outright — an
    overlay is additive, so upstream skill edits keep flowing under it.
    """
    return f"{get_user_config_path(user_id, bot_dir)}/skills"


def resolve_user_skill_overlays_dir(config: "Config", user_id: str) -> Path | None:
    """The on-disk overlay directory for a user, or None where there is none.

    Both load paths — the eager one in ``executor`` and ``skills show`` — call
    this rather than joining the mount themselves. That is the same argument as
    injecting inside ``load_skills``, one level up: two call sites deriving one
    path independently is a wrong ``bot_dir`` or a missing ``lstrip`` away from
    leaving one path silently inert while both test suites stay green.

    None without a workspace.

    None as well when the directory leads outside the user's own tree.
    ``config`` and ``skills`` are ordinary entries under a root bound
    read-write into that user's sandbox, so either can be replaced with a
    symlink; the loader's ``O_NOFOLLOW`` covers only the overlay file itself,
    and the files at the far end of a redirected directory are ordinary
    regular files that pass every leaf-level guard. Returning None degrades to
    exactly the prompt the skill would have had with no overlay at all, which
    is what every other overlay failure path already does.

    The **resolved** path is what comes back, so a caller cannot re-walk by the
    unresolved name after the check.
    """
    if not config.has_workspace:
        return None
    from .skills._loader import contained_overlay_dir  # noqa: PLC0415 - import cycle

    overlay_dir = _get_mount_path(
        config, get_user_skill_overlays_path(user_id, config.bot_dir_name)
    )
    user_root = _get_mount_path(config, f"Users/{user_id}")
    return contained_overlay_dir(overlay_dir, user_root)


def _contained_channel_dir(
    config: "Config", conversation_token: str
) -> Path | None:
    """``{mount}/Channels/{token}`` resolved, or None if it leads outside.

    The channel counterpart to ``resolve_user_config_dir``. That directory is
    bound read-write into the sandbox of every task in the room, so the token
    passing ``validate_conversation_token`` says nothing about where the
    directory it names actually resolves to.

    **Equality, not "under the root"**, which is where this differs from the
    user-tree rule. The looser rule there exists so a user who reorganised their
    own workspace still works, and it is safe because everything under their
    root is theirs. ``Channels/`` is bot-managed and holds every room, so "under
    the root" would let a link at ``Channels/{token}`` resolve into *another
    room's* directory and put that room's CHANNEL.md into this room's prompt.
    Nobody has a reason to reorganise this tree.
    """
    from .skills._loader import contained_overlay_dir  # noqa: PLC0415 - import cycle

    channels = _get_mount_path(config, "Channels")
    resolved = contained_overlay_dir(
        _get_mount_path(config, get_channel_base_path(conversation_token)),
        channels,
    )
    if resolved is None:
        return None
    try:
        expected = Path(os.path.realpath(channels)) / conversation_token
    except OSError:
        return None
    return resolved if resolved == expected else None


def _contained_under_user_root(
    config: "Config", user_id: str, path: Path
) -> Path | None:
    """``path`` resolved, or None if it leads outside ``{mount}/Users/{uid}``.

    The generic form of ``resolve_user_config_dir``, for the seeding path, which
    has to check several directories under one root. Same rule, same function
    behind it; a missing directory resolves fine and is the caller's to create.
    """
    from .skills._loader import contained_overlay_dir  # noqa: PLC0415 - import cycle

    return contained_overlay_dir(path, _get_mount_path(config, f"Users/{user_id}"))


def resolve_user_scripts_dir(config: "Config", user_id: str) -> Path | None:
    """Resolve scripts beneath the user root, refusing symlinked components.

    Missing directories are allowed. Readers still need the no-follow walk
    when opening files, since a resolved path does not pin a directory.
    """
    if not config.has_workspace:
        return None
    user_root = config.workspace_root(user_id)
    if user_root is None:
        return None
    # Only the configured user root is trusted to follow links. Never let a
    # resolved descendant become the anchor of a later no-follow walk.
    scripts = user_root.resolve() / config.bot_dir_name / "scripts"
    for directory in (scripts.parent, scripts):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning("scripts_dir_refused user=%s reason=unreadable", user_id)
            return None
        if stat.S_ISLNK(info.st_mode):
            logger.warning("scripts_dir_refused user=%s reason=symlink", user_id)
            return None
    resolved = _contained_under_user_root(config, user_id, scripts)
    if resolved != scripts:
        logger.warning("scripts_dir_refused user=%s reason=outside_user_tree", user_id)
        return None
    return scripts


def resolve_user_config_dir(config: "Config", user_id: str) -> Path | None:
    """The user's ``{bot_dir}/config`` directory, resolved, or None.

    One level up from ``resolve_user_skill_overlays_dir`` and for the same
    reason (ISSUE-339). ``config/`` holds USER.md and the seeded
    TASKS/CRON/HEARTBEAT files, and it is an ordinary entry under
    ``{mount}/Users/{user_id}``, which ``build_bwrap_cmd`` binds **read-write**
    into that user's own sandbox — so ``mv config config.real && ln -s
    /anywhere config`` is two commands from inside it. The daemon then reads
    those files host-side, in a filesystem view that includes its own home,
    ``/etc/istota/`` and other users' trees, and what it reads becomes prompt
    text on the next task.

    Containment is the same equality-under-a-known-root rule
    ``contained_overlay_dir`` states, and it is that function rather than a
    fifth copy of it. A link that stays *inside* the user's own tree passes:
    it leads nowhere they could not already reach, and refusing it would break
    someone who reorganised their own workspace.

    The **resolved** path comes back and callers must use it, since the check
    and the reads that follow are separated by at least one ``open(2)``.

    None without a workspace.
    """
    if not config.has_workspace:
        return None
    return _contained_under_user_root(
        config,
        user_id,
        _get_mount_path(config, get_user_config_path(user_id, config.bot_dir_name)),
    )


#: Why a read of ``{bot_dir}/config`` was refused before any file was opened:
#: the directory could not be walked to without following a link.
USER_CONFIG_DIR_REFUSED = "config_dir_not_openable"


def _walk_user_config_dir(
    config: "Config", user_id: str, *, create: bool = False, below: tuple[str, ...] = (),
) -> tuple[int | None, bool]:
    """``(fd, absent)`` for ``{bot_dir}/config`` (or ``below`` it), walked from
    the user's root.

    Every component below ``Config.workspace_root(user_id)`` is opened
    ``O_NOFOLLOW | O_DIRECTORY`` (``sandbox.confined``), so a link at the bot
    dir or at ``config`` is refused, wherever it points (ISSUE-981). ``absent``
    is True only when a component does not exist, which reads as "no file"
    rather than as a refusal. With ``create`` the missing levels are made.
    """
    from .sandbox.confined import open_dir, open_or_create_dirs  # noqa: PLC0415

    if not config.has_workspace:
        return None, False
    root = config.workspace_root(user_id)
    if root is None:
        return None, False
    parts = (config.bot_dir_name, "config", *below)
    try:
        if create:
            return open_or_create_dirs(root, parts), False
        return open_dir(root, *parts, raise_errors=True), False
    except FileNotFoundError:
        return None, True
    except (OSError, ValueError):
        return None, False


def open_user_config_dir(
    config: "Config", user_id: str, *, create: bool = False,
) -> tuple[Path | None, int | None]:
    """The user's ``{bot_dir}/config`` and an open descriptor on it.

    ``open_user_skill_overlays`` one level up, with the same two answers:
    ``(path, fd)``, where ``path`` is ``resolve_user_config_dir``'s spelling
    for messages and lock keys and never for opening, and **the caller closes
    the fd**; or ``(None, None)``. Every read and write of a file in this
    directory goes through the descriptor: the directory is bound read-write
    into the user's own sandbox, and a path checked and then opened by name
    let a task swap ``config`` for a link to another user's in between.
    """
    path = resolve_user_config_dir(config, user_id)
    if path is None:
        return None, None
    fd, _absent = _walk_user_config_dir(config, user_id, create=create)
    if fd is None:
        return None, None
    return path, fd


def read_user_config_text(
    config: "Config", user_id: str, filename: str, *,
    max_bytes: int | None = None,
) -> tuple[str | None, str | None]:
    """``read_regular_file`` for ``{bot_dir}/config/{filename}``, through the
    directory's descriptor: ``(text, refusal_reason)``, ``("", None)`` when the
    file or the directory is not there."""
    fd, absent = _walk_user_config_dir(config, user_id)
    if fd is None:
        return ("", None) if absent else (None, USER_CONFIG_DIR_REFUSED)
    try:
        cap = USER_CONFIG_READ_CAP_BYTES if max_bytes is None else max_bytes
        return read_regular_file(Path(filename), max_bytes=cap, dir_fd=fd)
    finally:
        os.close(fd)


def write_user_config_file(
    config: "Config", user_id: str, filename: str, text: str | bytes, *,
    keep_mode: bool = False, conn: "sqlite3.Connection | None" = None,
) -> bool:
    """``write_regular_file`` for ``{bot_dir}/config/{filename}``, creating the
    directory, through its descriptor. False on a refusal or a failed write.
    ``conn`` is `note_cron_md_write`'s."""
    fd, _absent = _walk_user_config_dir(config, user_id, create=True)
    if fd is None:
        logger.warning("user_config_write_refused user=%s file=%s", user_id, filename)
        return False
    try:
        written = write_regular_file(Path(filename), text, dir_fd=fd, keep_mode=keep_mode)
    finally:
        os.close(fd)
    if written and filename == "CRON.md":
        note_cron_md_write(config, user_id, conn)
    return written


def note_cron_md_write(
    config: "Config", user_id: str, conn: "sqlite3.Connection | None" = None,
) -> None:
    """Stamp a CRON.md write made by Istota itself, for the chat card's provenance
    (#1336, `db.note_config_write`). Never raises: a stamp that fails costs a card.

    ``conn`` is the caller's connection, used only while it holds a transaction: a
    second one would wait out its busy timeout on the caller's own lock. Otherwise the
    stamp commits on a connection of its own, so the caller is not left holding a lock.
    """
    from . import db  # noqa: PLC0415 - import cycle

    try:
        held = conn if conn is not None and conn.in_transaction else None
        with db.get_db_if_present(config.db_path, held) as stamping:
            if stamping is not None:
                db.note_config_write(stamping, user_id, "CRON.md")
    except Exception as exc:  # noqa: BLE001 — provenance never decides a write
        logger.warning("config_write_stamp_failed user=%s: %s", user_id, type(exc).__name__)


def user_config_file_lexists(config: "Config", user_id: str, filename: str) -> bool | None:
    """Whether anything stands at ``{bot_dir}/config/{filename}``, a link
    included; None when the directory cannot be opened without following one."""
    fd, absent = _walk_user_config_dir(config, user_id)
    if fd is None:
        return False if absent else None
    try:
        os.stat(filename, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    finally:
        os.close(fd)
    return True


@dataclass(frozen=True)
class VaultLocation:
    """Where a user's KDBX vault is, and the directory it was reached through.

    ``path`` is for display, for log lines and for ``path.name`` — never for
    opening. On the relative form its leading components are realpath'd and its
    trailing ones are the operator's own spelling, so under a concurrent swap it
    and ``dir_fd`` can name different inodes; the read goes through the
    descriptor, which is what makes that harmless. The precedent is
    ``open_user_skill_overlays``, whose returned path carries the same rule.

    ``dir_fd`` is an open descriptor on the leaf's **parent**, and **the caller
    closes it**. It is ``None`` for exactly one case, the absolute form, and
    that is a property of the form rather than an omission: an absolute
    ``vault_path`` is refused if it resolves under any tree the sandbox binds
    read-write, so there is no model-writable ancestor there would be any point
    holding open. ``open_user_skill_overlays`` bans its own ``(path, None)``
    answer because there the path *was* under a model-writable tree and a caller
    holding one had no choice but to walk it again; here the absence of a
    descriptor is the conclusion of the containment check rather than a failure
    to perform one.

    **Read that claim as exactly as large as the check below.** It is the list
    in :func:`_sandbox_writable_roots` and nothing wider — not "no writable
    ancestor of any kind" — and a bind added to ``sandbox_plan`` without a row
    there makes this sentence false without making anything fail.
    """

    path: Path
    dir_fd: int | None


@dataclass(frozen=True)
class VaultResolution:
    """The answer :func:`resolve_user_vault_path` gives, refusal included.

    Three states, and the third is the one this type exists for:

    - ``location`` set, ``refusal`` None — open this file.
    - both None — the feature is off for this user, which is every user by
      default. Not a failure and nothing reports it.
    - ``location`` None, ``refusal`` set — a *configured* path this may not
      reach, carrying one of the ``VAULT_PATH_*`` ids below.

    **The third used to be a bare ``None`` and the reason reached the daemon log
    and nothing else.** That is the invisible-failure class §8 was written
    against, in the one place in this design that is about an attack rather than
    a mistake: the cross-user typo — ``[users.alice]`` naming
    ``{mount}/Users/bob/config/vault.kdbx`` — is refused here and the operator
    had no surface that said so. the retirement reader turns the id into
    its own outcome class so a notification can carry it.

    The id is a **stable word, not a sentence**: it is grepped in the log, keyed
    on by a report, and rendered into a panel row.
    """

    location: "VaultLocation | None"
    refusal: str | None


#: Why a configured ``vault_path`` was refused. Stable ids, in the log line the
#: refusal writes: the condition persists across every sync cycle, so an
#: operator grepping for one wants a word rather than a sentence.
VAULT_PATH_NO_WORKSPACE = "no_workspace_for_a_relative_path"
VAULT_PATH_BAD_USER = "user_id_does_not_name_a_child"
VAULT_PATH_NOT_A_FILENAME = "path_names_no_plain_file"
VAULT_PATH_BAD_COMPONENT = "path_component_is_not_a_plain_name"
VAULT_PATH_INSIDE_WORKSPACE = "absolute_path_resolves_inside_a_sandbox_writable_tree"
VAULT_PATH_UNRESOLVABLE = "path_could_not_be_resolved"
VAULT_PATH_OUTSIDE_USER_TREE = "directory_component_is_not_reachable_in_the_tree"
VAULT_PATH_NO_SUCH_DIRECTORY = "no_directory_at_the_configured_path"


def resolve_user_vault_path(
    config: "Config", user_id: str, *, candidate: str | None = None
) -> VaultResolution:
    """Which KDBX file this user's vault sync may open, and why not where not.

    The daemon holds the passphrase and the model does not, so this decides
    what gets decrypted and written into the secrets table. A
    :class:`VaultResolution` with no ``location`` means there is nothing to
    open, and its ``refusal`` is what separates "the feature is off for this
    user" from "the configured path is one this may not reach". Every refusal is
    also logged, because a configured path that resolves to nothing must not be
    silence.

    **Two forms, two mechanisms, because their exposure differs.**

    A **relative** ``vault_path`` resolves under ``{workspace}/Users/{user_id}``,
    which ``build_bwrap_cmd`` binds read-write into that user's own sandbox — so
    every directory component above the leaf is model-writable and ``mv config
    config.real && ln -s /anywhere config`` is two commands from inside it.
    ``read_overlay_bytes``' ``O_NOFOLLOW`` covers the *last* component and
    nothing above it, so containment here is ``open_overlay_dir``'s walk: each
    component opened ``O_NOFOLLOW | O_DIRECTORY`` relative to the one above, and
    the caller left holding a descriptor pinned to an inode rather than a name
    to walk again. That is **stricter than §1's stated rule**, which named
    ``_contained_under_user_root`` and would accept a symlink landing back
    inside the user's own tree: refusing is the only answer that survives the
    path being rewritten underneath it, which is the same reversal ISSUE-344
    made for skill overlays. The cost is a user who deliberately linked a
    directory inside their own workspace, and they get a refusal with a reason
    rather than a vault that quietly reads something else.

    An **absolute** ``vault_path`` is taken as a host path — the form for an
    operator who wants the bytes out of the sandbox entirely — and is refused
    if it resolves under any tree a sandbox binds read-write. "Operator config, so
    trust it" is the rule this replaces and it is wrong: the sync reads the file
    *in the daemon*, with the daemon's whole filesystem view, so an
    unconstrained absolute path makes this feature read the first
    ``VAULT_READ_CAP_BYTES`` of any daemon-readable file the config names. The
    case that matters is not a wild path but a plausible typo —
    ``vault_path = "{mount}/Users/bob/config/vault.kdbx"`` under
    ``[users.alice]`` reads **bob's** vault, and since an operator provisioning
    two users is liable to generate one passphrase and paste it twice, it then
    parses and writes bob's credentials onto alice's rows, with no error on any
    surface. That is the only cross-user route in the design. Refusing anything
    under the workspace costs nothing, because the stated purpose of this form
    is a file the sandbox cannot reach and everything under ``workspace_path``
    is reachable by construction.

    **§1 scoped that refusal to ``workspace_path`` and the workspace is not the
    only tree a sandbox binds read-write.** ``sandbox_plan`` binds
    ``{temp_dir}/{user_id}`` into *every* task's namespace and
    ``{developer.repos_dir}/{user_id}`` into an admin developer task's, and both
    sit outside the workspace — so an operator moving the vault off the mount,
    which is precisely what this form is for, could land it in a directory the
    model writes. The absolute branch holds no descriptor, so the leaf-only
    ``O_NOFOLLOW`` would be the whole of the containment. :func:`_sandbox_writable_roots`
    is the list, and refusal is the only remedy available here: there is no
    per-user root to walk for a path the operator wrote whole.

    ``workspace_path`` and not ``workspace_mount_path``: the sandbox binds and
    every workspace path this module builds are derived from the former, and on
    a deployment where the two differ a vault on the mount but outside the
    workspace is both phone-editable and sandbox-unreachable, which is the best
    placement this form has rather than one to refuse. ``db_path.parent`` is
    likewise absent by decision — §10 makes an absolute ``vault_path`` there a
    ``doctor`` warning, since the framework database is not a KDBX and comes
    back ``VaultCorrupt``, and it is masked out of every sandbox besides.

    **The refusal is by resolved path on both branches**, so a symlink from
    outside the workspace *into* it is followed first and then refused. Both
    sides are resolved, because the mount is reached through a symlink on some
    hosts and comparing a resolved path against an unresolved root reads every
    path as outside — which here would admit the cross-user case above.

    **A symlink at the leaf is not this function's refusal**, on either branch,
    and that is deliberate rather than a gap. On the relative branch the walk
    covers directories only, and the leaf is refused one layer down by
    ``read_vault_bytes``' ``O_NOFOLLOW`` as ``VaultUnreadable``. On the absolute
    branch ``realpath`` has already resolved it, so the containment test above
    is applied to the file it really names.

    Never raises: both branches touch the filesystem, and both callers — a
    background sync gate and a ``doctor`` check — need a refusal rather than an
    exception. ``ValueError`` is caught beside ``OSError`` at every touch, since
    a NUL is expressible in a TOML string and ``os.open`` and ``realpath``
    answer one with ``ValueError``.
    """
    from .skills._loader import open_overlay_dir  # noqa: PLC0415 - import cycle

    # `candidate` asks the same question of a value nobody has stored yet, which
    # is what the settings endpoint needs: a path is validated *before* it is
    # written, so a refusal is a 400 the user can act on rather than a
    # `vault_path_refused` line in the daemon log five minutes later. One
    # implementation rather than a validator beside it — a second copy of a
    # containment rule is the thing this resolver's own docstring is longest
    # about. `None` and `""` are distinct: `None` means "read the configured
    # value", `""` is a candidate that resolves to nothing and is refused.
    raw = (
        config.vault_path_for(user_id) if candidate is None else candidate
    )
    if not isinstance(raw, str) or not raw:
        # The feature is off for this user, which is every user by default, so
        # this one answer is the silent one — and the one state where *neither*
        # field is set, which is how a caller tells "not configured" from
        # "configured and refused" without a second predicate.
        return VaultResolution(location=None, refusal=None)
    if not raw.strip():
        # Blank but *present* is a configured value that resolves to nothing,
        # which the contract above says must not be silence.
        return _refuse_vault_path(user_id, raw, VAULT_PATH_NOT_A_FILENAME)

    written = Path(raw)
    if written.is_absolute():
        return _absolute_vault_location(config, user_id, written)

    if not config.has_workspace:
        return _refuse_vault_path(user_id, raw, VAULT_PATH_NO_WORKSPACE)
    # `{root}/{user_id}` is a join, and a join is not the check it reads as: an
    # empty id collapses to `{workspace}/Users`, the parent of every user's
    # directory. `is_scopable_user_id` is asked *first* rather than left to
    # `workspace_root`, because that method reads a falsy `user_id` as "no user
    # given" and returns the bare workspace root — correct for its other
    # callers, and here it would resolve a relative `vault_path` against the
    # whole shared tree.
    if not is_scopable_user_id(user_id):
        return _refuse_vault_path(user_id, raw, VAULT_PATH_BAD_USER)
    user_root = config.workspace_root(user_id)
    if user_root is None:
        return _refuse_vault_path(user_id, raw, VAULT_PATH_BAD_USER)

    parts = written.parts
    if not parts or not _is_plain_component(parts[-1]):
        # `Path(".").parts` is empty, so there is no leaf to take, and
        # `Path("a/..").name` is `..`, which climbs rather than descending.
        # A trailing separator and a `.` component are *not* in this set:
        # pathlib erases both, so `"config/"` is `Path("config")` and refusing
        # it would refuse an ordinary, if wrong, leaf name. That one is the
        # read's to answer, as `not a regular file`.
        return _refuse_vault_path(user_id, raw, VAULT_PATH_NOT_A_FILENAME)

    if not all(_is_plain_component(part) for part in parts[:-1]):
        # `open_overlay_dir` applies this same rule in its own pre-loop check
        # and answers None, which would arrive below as a containment refusal —
        # so a NUL or an interior `..` would be reported as though the tree had
        # refused it. Asked here so the reason names what is actually wrong.
        return _refuse_vault_path(user_id, raw, VAULT_PATH_BAD_COMPONENT)

    fd = open_overlay_dir(user_root, *parts[:-1])
    if fd is None:
        # What is left after the component check above is still four causes at
        # once — a missing directory, a symlinked component, a non-directory
        # component, a permission failure — and the commonest by far is a typo'd
        # directory that simply is not there. Reported as a containment refusal
        # it sends an operator hunting a boundary that is working. This
        # `lexists` is **diagnosis after the refusal**, never a second
        # resolution the answer depends on: nothing is opened on it, the walk
        # has already declined, and the worst a wrong answer can do is print the
        # wrong reason id.
        try:
            absent = not os.path.lexists(user_root.joinpath(*parts[:-1]))
        except (OSError, ValueError):  # pragma: no cover - the components are plain
            absent = False
        return _refuse_vault_path(
            user_id, raw,
            VAULT_PATH_NO_SUCH_DIRECTORY if absent else VAULT_PATH_OUTSIDE_USER_TREE,
        )
    try:
        # Defence in depth rather than a case with a test behind it: `user_root`
        # is composed by the daemon from `workspace_path` and a `user_id` that
        # has already passed `is_scopable_user_id`, which refuses a NUL, so
        # neither arm is reachable from a configured deployment today.
        root = Path(os.path.realpath(user_root))
    except (OSError, ValueError):
        os.close(fd)
        return _refuse_vault_path(user_id, raw, VAULT_PATH_UNRESOLVABLE)
    # The *root* is realpath'd and the components the operator wrote are not.
    # `read_overlay_bytes` opens `path.name` relative to the descriptor, so
    # resolving the whole join would hand it a symlinked leaf's **target** name
    # and the read would open a different file from the one the walk contained
    # — silently, and only when the leaf happens to be a link.
    return VaultResolution(
        location=VaultLocation(path=root.joinpath(*parts), dir_fd=fd), refusal=None
    )


def _absolute_vault_location(
    config: "Config", user_id: str, written: Path
) -> VaultResolution:
    """The absolute branch: resolved, and refused if it lands in a written tree."""
    try:
        resolved = Path(os.path.realpath(written))
    except (OSError, ValueError):
        return _refuse_vault_path(user_id, str(written), VAULT_PATH_UNRESOLVABLE)
    for root in _sandbox_writable_roots(config):
        if resolved == root or root in resolved.parents:
            return _refuse_vault_path(
                user_id, str(written), VAULT_PATH_INSIDE_WORKSPACE
            )
    return VaultResolution(
        location=VaultLocation(path=resolved, dir_fd=None), refusal=None
    )


def _sandbox_writable_roots(config: "Config") -> list[Path]:
    """Resolved roots of every tree ``sandbox_plan`` binds read-write.

    An absolute ``vault_path`` under any of these is refused, because the
    absolute form holds no directory descriptor and its only containment would
    then be the leaf's own ``O_NOFOLLOW`` — against a parent directory a
    prompt-injected task can replace.

    Four entries, each a per-user subtree of the root named here:
    ``{workspace}/Users/{user_id}`` (§1's own rule), ``{temp_dir}/{user_id}``,
    bound into **every** task's namespace, ``{developer.repos_dir}/{user_id}``,
    bound into an admin developer task's, and
    ``{security.sandbox_cache_dir}/{user_id}``, the package cache
    ``sandbox_plan`` emits as ``_rw(cache_dir, "package_cache")``. The roots
    rather than the subtrees, because the operator wrote one path and this has
    no user to scope it by — refusing a sibling user's subtree too costs
    nothing, since no vault belongs anywhere under any of them.

    **The authoritative bind list is ``sandbox_plan``, and this is a deliberate
    second copy with a narrower question.** ``sandbox_plan.config_sandbox_bound_roots``
    answers "would a configured path land in *any* bind", read-only ones
    included, and is held in step with the real planner by a coverage walk
    (``tests/test_whatsapp_pairing_web.py``) that drives ``build_mount_plan``
    and requires every mount it emits to be covered. This one answers the
    narrower "would a task be able to *swap* the parent directory", so it takes
    the read-write binds alone — and it cannot simply defer to that function,
    which deliberately excludes ``workspace_path`` whole and admits a direct
    child of ``temp_dir``, both of which this must refuse. Widening is the safe
    direction here too: an entry wider than the real bind refuses a path that
    would have been fine, a missing one admits a path that is bound. The
    package-cache entry was missing until the two lists were read side by side;
    if a further read-write bind appears in ``sandbox_plan``, it belongs here.

    Deliberately **not** the whole of what the daemon can read: this is the
    written set, and §1's argument is about a file a task can swap rather than
    one it can see. ``db_path.parent`` is out by §10's decision. Both sides are
    resolved, because the mount is reached through a symlink on some hosts and
    comparing a resolved path against an unresolved root reads every path as
    outside — which is the cross-user case admitted.

    An unset root contributes nothing: ``developer.repos_dir`` is ``""`` on
    every deployment without the developer skill, and an empty root must not
    read as "every path is inside it".
    """
    cache_dir = (config.security.sandbox_cache_dir or "").strip()
    candidates: list[Path | None] = [
        config.workspace_path if config.has_workspace else None,
        config.temp_dir,
        Path(config.developer.repos_dir) if config.developer.repos_dir else None,
        Path(cache_dir) if cache_dir else None,
    ]
    roots: list[Path] = []
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            roots.append(Path(os.path.realpath(candidate)))
        except (OSError, ValueError):
            # A root this cannot resolve is one this cannot clear a path
            # against, so it is dropped rather than skipped silently — the
            # refusal below is by comparison, and a missing comparison is a
            # permission rather than a refusal.
            logger.warning(
                "vault_path root %s could not be resolved; an absolute "
                "vault_path is not checked against it",
                _bounded_for_log(candidate),
            )
    return roots


def _is_plain_component(name: str) -> bool:
    """One ordinary filename, the same rule ``open_overlay_dir`` applies."""
    if not name or name in (".", ".."):
        return False
    return "/" not in name and "\0" not in name


#: How much of a refused ``vault_path`` a log line may carry (see below).
_VAULT_PATH_LOG_MAX_CHARS = 200


def _refuse_vault_path(
    user_id: object, vault_path: str, reason: str
) -> VaultResolution:
    """One line per refused cycle, naming what an operator has to change.

    **It returns the refusal rather than only logging it**, and every refusal
    site in this module is ``return _refuse_vault_path(...)``. That is the whole
    of the drift guard: a refusal added later cannot produce a reason-less
    ``None``, because the only way to build the refusing ``VaultResolution`` is
    to come through here and name an id.

    Not deduplicated. The condition persists, so a misconfigured user costs one
    line per sync interval — which is the cost of a *configured* path that is
    actively refused, and is the direction to be wrong in for a value deciding
    which file the daemon decrypts with a key it holds. The **notification** side
    is deduplicated instead, by the retirement reader's transition rule:
    the log is the sequence and the panel row is the state.

    Both interpolated values are bounded and flattened. Self-inflicted rather
    than attacker-reachable, since a ``config.toml`` is the operator's — but a
    TOML string can carry a newline and has no length limit, and an unflattened
    one forges a whole record in the daemon's own log. Same rule as
    ``transport``'s ``_slug`` and ``secrets_vault``'s ``_label``: bound every
    axis that came from outside.
    """
    logger.warning(
        "vault_path_refused user=%s reason=%s path=%s",
        _bounded_for_log(user_id), reason, _bounded_for_log(vault_path),
    )
    return VaultResolution(location=None, refusal=reason)


def _bounded_for_log(value: object) -> str:
    """Flatten and cap, slicing *first* so the work is bounded too.

    A third copy of ``secrets_vault._label``'s rule, and the authoritative one
    is that: ``_label`` bounds the names out of the vault file and this bounds
    the path out of ``config.toml``. Not shared, because importing
    ``secrets_vault`` here at module scope would pull ``secret_schema`` and
    ``secrets_store`` into a module ``config`` imports — the same cost
    every vault-touching path in ``config`` function-scopes its own import to
    avoid. What
    holds them in step is that neither has any reason to change: both are "make
    it one line and bound it". ``transport``'s ``_slug`` is a *different* rule
    (an alphabet for a dedup key) and is correctly not what either reuses.

    The slice is before the join rather than after it because a TOML string has
    no length limit, so flattening the whole value first makes a multi-megabyte
    ``vault_path`` cost a per-character loop and a full copy once per user per
    sync cycle, to print 200 characters.
    """
    raw = str(value)
    head = "".join(
        ch if ch.isprintable() else " " for ch in raw[:_VAULT_PATH_LOG_MAX_CHARS]
    )
    return head + ("…" if len(raw) > _VAULT_PATH_LOG_MAX_CHARS else "")


#: Why the vault *folder* settled on no file. Two ids, both of them states the
#: user fixes and neither of them a failure: the folder is empty, or it holds
#: several and none of them has been chosen. They sit in the same
#: ``VaultResolution.refusal`` field as the ``VAULT_PATH_*`` ids above and are
#: stable words for the same reason.
VAULT_DIR_EMPTY = "no_vault_file_in_the_folder"
VAULT_DIR_UNCHOSEN = "several_vault_files_and_none_chosen"

#: Case-insensitive suffix a candidate must carry. Only the suffix is matched;
#: whether the bytes are really a KeePass database is the parse's question.
VAULT_FILE_SUFFIX = ".kdbx"

#: How many names a listing may carry. A folder holding more than this is a
#: user who has put something else there, and the card cannot render a
#: thousand-entry dropdown usefully either. Applied **after** sorting, so which
#: names survive is a property of the names rather than of directory order —
#: capping first let a `.kdbx` a task created push the user's own file out of
#: both the listing and the membership test the stored choice is checked by.
VAULT_DIR_MAX_FILES = 50

#: How many directory entries the scan will look at, matching or not.
#:
#: A separate ceiling because the one above bounds the *result*: a folder
#: holding a million files that are not `.kdbx` matches nothing and was walked
#: in full, on a FUSE mount, on every settings load and every sync tick. The
#: folder is bound read-write into that user's own sandbox, so its entry count
#: is not theirs alone to decide.
VAULT_DIR_MAX_SCAN = 5000

#: Where the chosen filename is remembered. A reserved per-user KV namespace,
#: beside ``_vault_sync``: the value selects which file the daemon decrypts, so
#: a task writing it would choose that file — which is exactly what the
#: reserved prefix stops (`kv_namespaces`).
VAULT_FILE_NAMESPACE = "_vault_file"
VAULT_FILE_KEY = "name"


def _open_vault_dir(config: "Config", user_id: str) -> int | None:
    """A descriptor on ``{bot_dir}/vault/``, or None where there is not one.

    ``open_overlay_dir``'s walk, so a symlinked component anywhere above the
    folder is refused exactly as ``resolve_user_vault_path`` refuses one — and
    the caller ends up holding a descriptor rather than a name, which is what
    makes the listing and the later read see the same directory.

    **The caller closes it.** Never raises: every cause — no workspace, a user
    id that does not scope, a missing folder, a permission failure — is None.
    """
    if not config.has_workspace:
        return None
    if not is_scopable_user_id(user_id):
        return None
    user_root = config.workspace_root(user_id)
    if user_root is None:
        return None
    from .skills._loader import open_overlay_dir  # noqa: PLC0415 - import cycle

    return open_overlay_dir(user_root, config.bot_dir_name, VAULT_DIR_NAME)


def list_vault_files(config: "Config", user_id: str) -> list[str]:
    """The ``.kdbx`` files in this user's vault folder, sorted.

    One ``os.scandir`` on the descriptor above: regular files only,
    ``follow_symlinks=False`` at every test, no recursion, capped.

    **Symlinks are skipped rather than resolved**, and that is the same rule
    the leaf of ``resolve_user_vault_path`` is subject to one layer down: the
    folder is inside the tree bound read-write into this user's own sandbox, so
    a name in it is model-writable, and a link there names a file the folder's
    own containment says nothing about. Skipping is what keeps "a file in this
    folder" and "a file the user put in this folder" the same set.

    **Never raises**, per the resolver above it: a missing folder, a
    ``PermissionError``, a user id that will not scope and an ``OSError``
    mid-scan are all an empty list. An unreadable folder and an empty one are
    therefore the same answer, which is accepted — both mean "put a file where
    I can see it".
    """
    fd = _open_vault_dir(config, user_id)
    if fd is None:
        return []
    names: list[str] = []
    scanned = 0
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                scanned += 1
                if scanned > VAULT_DIR_MAX_SCAN:
                    logger.warning(
                        "vault folder scan for %s stopped at %d entries",
                        _bounded_for_log(user_id), VAULT_DIR_MAX_SCAN,
                    )
                    break
                try:
                    if not entry.name.lower().endswith(VAULT_FILE_SUFFIX):
                        continue
                    # A name `os.scandir` decoded with surrogates is skipped
                    # here rather than carried: it rides the settings payload,
                    # and `json.dumps(..., ensure_ascii=False).encode("utf-8")`
                    # — what starlette renders with — raises on a lone
                    # surrogate. The folder is model-writable, so one
                    # `touch $'\xff.kdbx'` would otherwise 500 the card.
                    entry.name.encode("utf-8")
                    # One test, and `follow_symlinks=False` is what makes it
                    # two rules: a symlink to a real file in the same folder
                    # answers True to a *following* `is_file` and must not be a
                    # candidate, and a directory or a FIFO named `x.kdbx` is
                    # not one either. Deliberately not paired with a separate
                    # `entry.is_symlink()` — a second guard covering the same
                    # case would make flipping this flag a change nothing goes
                    # red for, which is the one property the skip has to keep.
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except (OSError, UnicodeEncodeError):
                    # A stat that raced a delete, or a name that will not
                    # travel. Both are one entry's problem, not the listing's.
                    continue
                names.append(entry.name)
    except (OSError, ValueError):
        logger.debug("vault folder could not be listed for %r", user_id)
        return []
    finally:
        os.close(fd)
    # Sorted **before** the cap: which names survive has to be a property of
    # the names, not of the order the filesystem happened to hand them over.
    names.sort()
    if len(names) > VAULT_DIR_MAX_FILES:
        logger.warning(
            "vault folder listing for %s carries %d of %d files",
            _bounded_for_log(user_id), VAULT_DIR_MAX_FILES, len(names),
        )
    return names[:VAULT_DIR_MAX_FILES]


def stored_vault_file(config: "Config", user_id: str) -> str:
    """The filename this user chose, or ``""``. Never raises.

    A *value*, never a path: the only thing done with it is a membership test
    against the listing, which is why a stored ``../../etc/passwd`` resolves to
    nothing rather than to a file.
    """
    if config.db_path is None:
        return ""
    from . import db  # noqa: PLC0415 - `db` imports `config`, which imports this

    try:
        with db.get_db(config.db_path) as conn:
            row = db.kv_get(conn, user_id, VAULT_FILE_NAMESPACE, VAULT_FILE_KEY)
    except Exception:  # noqa: BLE001 - a selection, never the work
        logger.debug("vault file selection could not be read for %r", user_id)
        return ""
    value = (row or {}).get("value")
    return value if isinstance(value, str) else ""


def vault_location_for(config: "Config", user_id: str) -> VaultResolution:
    """Which KDBX file this user's vault is, by the folder convention.

    The order, and each rule earns its place ahead of the next:

    1. A configured ``vault_path``. Operator-set, still the route for the
       absolute form that keeps the file out of every sandbox, and it wins —
       which is why a stored filename under it is refused by the endpoint
       rather than silently ignored here.
    2. The stored filename, **if it is still one of the names the folder
       holds**. Consulted, never trusted: the value is matched against a
       listing taken now, so a file that has been deleted or renamed falls
       through to rule 3 or 4 and a stored value that never named a file in the
       folder is inert rather than an error.
    3. The only file in the folder. The ordinary case, and the reason a user
       with one vault stores nothing at all.
    4. Otherwise a refusal — ``VAULT_DIR_EMPTY`` or ``VAULT_DIR_UNCHOSEN``.
       Neither is a failure; they are the two things the settings card asks the
       user to fix.

    Returns the same :class:`VaultResolution` the path resolver returns, with
    ``location.dir_fd`` open on the **folder** and the caller closing it.
    Never raises, for its callers' sake: a background sync gate and a settings
    endpoint both need an answer rather than an exception.
    """
    configured = resolve_user_vault_path(config, user_id)
    if configured.location is not None or configured.refusal is not None:
        return configured

    names = list_vault_files(config, user_id)
    if not names:
        return VaultResolution(location=None, refusal=VAULT_DIR_EMPTY)

    # Rule 2 before rule 3, in that order, because that is the order the rules
    # are written in. The two answer alike in every case a folder can be in —
    # a stored name that is still there wins either way, and one that is gone
    # falls through — so the ordering is about the code reading as the rule
    # rather than about behaviour.
    stored = stored_vault_file(config, user_id)
    chosen = stored if stored in names else ""
    if not chosen and len(names) == 1:
        chosen = names[0]
    if not chosen:
        return VaultResolution(location=None, refusal=VAULT_DIR_UNCHOSEN)

    # A second walk rather than one held across the listing: the listing is a
    # question and this is the answer, and holding a descriptor open across a
    # database read for the stored name would pin a directory on a FUSE mount
    # for the length of it. The name came out of a listing of this same folder,
    # so the worst a swap in between can do is turn the read into
    # `VaultMissing`.
    fd = _open_vault_dir(config, user_id)
    if fd is None:
        return VaultResolution(location=None, refusal=VAULT_DIR_EMPTY)
    user_root = config.workspace_root(user_id)
    try:
        root = Path(os.path.realpath(user_root)) if user_root else Path()
    except (OSError, ValueError):  # pragma: no cover - the components are plain
        os.close(fd)
        return VaultResolution(location=None, refusal=VAULT_DIR_EMPTY)
    return VaultResolution(
        location=VaultLocation(
            path=root / config.bot_dir_name / VAULT_DIR_NAME / chosen, dir_fd=fd
        ),
        refusal=None,
    )


#: Ceiling on any single file read out of a user's ``config/`` directory.
#:
#: Same purpose as ``OVERLAY_READ_CAP_BYTES`` — stop a multi-gigabyte file
#: planted at a fixed name from being pulled into the daemon — and deliberately
#: not the same number. An overlay over its cap is refused and the skill loses
#: a customization; USER.md over its cap is a person's whole memory, and it is a
#: file the *product* grows, one curated bullet at a time. 1 MiB was close
#: enough to a real one to be reachable by padding, which turned a refusal into
#: an erasure once the curator saw it (the curator now refuses to write on an
#: unreadable read, so this is depth rather than the guard).
#:
#: Not silent: every refusal logs, and ``read_user_memory_v2`` returning None
#: here means the prompt loses the user's memory, which is a condition an
#: operator has to be able to see.
USER_CONFIG_READ_CAP_BYTES = 16 * 1024 * 1024


def read_user_config_file(
    config: "Config", user_id: str, filename: str
) -> str | None:
    """Text of ``{bot_dir}/config/{filename}``, or None where there is none.

    The hardened read for every host-side reader of that directory. The
    directory is walked from the user's root with no link followed and held
    by descriptor (ISSUE-981), then ``read_overlay_bytes`` on the leaf — ``O_NOFOLLOW``
    so a symlink planted at the filename cannot put another file's bytes into
    the prompt, ``S_ISREG`` behind ``O_NONBLOCK`` so a FIFO left there is
    refused rather than blocking ``open(2)`` forever, and the size checked on
    the fd before the read.

    The FIFO half is the one with no timeout behind it: prompt assembly runs
    *before* the ``BrainRequest`` exists, so one ``mkfifo`` would wedge every
    later task for that user, silently and for good.

    ``None`` means *could not read it* — refused, outside the tree, or not
    UTF-8. A file that is simply not there comes back as ``""``, following
    ``read_overlay_bytes``' own contract. The two are worth keeping apart even
    though the prompt-assembly callers treat them alike: the nightly curator
    re-reads USER.md after the LLM call and aborts on a sha mismatch, so
    folding an emptied file into "unchanged" would let it clobber a runtime
    write that had just truncated the file.

    A refusal is logged rather than raised. Two callers run somewhere an
    exception has no home — prompt assembly, and the daemon's workspace
    seeding — and the never-raises contract is what lets both degrade to "no
    such file" instead of failing a task.
    """
    if not config.has_workspace:
        return None
    text, reason = read_user_config_text(config, user_id, filename)
    if reason is not None:
        logger.warning(
            "user_config_read_refused user=%s file=%s reason=%s",
            user_id, filename, reason,
        )
    return text


def read_regular_file(
    path: Path, *, max_bytes: int = USER_CONFIG_READ_CAP_BYTES, dir_fd: int | None = None,
) -> tuple[str | None, str | None]:
    """``read_user_config_file`` for a caller that already holds a safe path.

    Returns ``(text, refusal_reason)``; exactly one is set, and a missing file
    is ``("", None)``. This is the leaf half on its own, and it exists because
    re-deriving a path is not a free way to re-read one: ``resolve_user_config_
    dir`` returns a resolved path precisely so a caller stops walking the
    unresolved name, and the nightly curator resolves once, holds the path
    across a whole LLM call, and then has to read the *same* file back to
    compare fingerprints. Going through ``read_user_config_file`` there would
    re-resolve ``config/`` from scratch, so the guard would compare whatever the
    directory points at now against a write going to the path resolved minutes
    earlier — an in-tree link swap during the brain call, which is permitted and
    which the model can perform, would make the anti-clobber check read a stale
    copy, pass, and let the curator overwrite the runtime write it exists to
    protect.

    Containment of the *ancestors* is the caller's, exactly as for
    ``write_regular_file``. What this covers is the last component; with
    ``dir_fd``, ``path`` is a name in that directory and the ancestors are the
    descriptor's.
    """
    # noqa: PLC0415 - import cycle
    from .skills._loader import OVERLAY_NOT_UTF8, read_overlay_bytes

    data, reason, _size = read_overlay_bytes(path, max_bytes=max_bytes, dir_fd=dir_fd)
    if reason is not None:
        return None, reason
    assert data is not None
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        # `_loader`'s published vocabulary, like every other reason this
        # returns. The prefix is wider than its name now that four surfaces
        # report these codes about USER.md, PERSONA.md and CHANNEL.md as well as
        # overlays — but one word for one condition is worth more than a name
        # that reads well in isolation, and a second spelling here would make
        # this the only surface saying something different about the same file.
        return None, OVERLAY_NOT_UTF8


#: Bound on ``read_owner_text``. Generous: the text reaches a model whole,
#: and a cap is what keeps a daemon read from being unbounded.
OWNER_FILE_MAX_BYTES = 1024 * 1024

# Refusals a path decides, as opposed to a fault that may
# clear by itself (a missing file, an unreadable mount).
OWNER_FILE_OUTSIDE_OWNER = "outside_owner_workspace"
OWNER_FILE_SYMLINK = "symlink"
OWNER_FILE_NOT_A_DIRECTORY = "not_a_directory"
OWNER_FILE_NOT_A_REGULAR_FILE = "not_a_regular_file"
OWNER_FILE_TOO_LARGE = "too_large"
OWNER_FILE_NOT_UTF8 = "not_utf8"
OWNER_FILE_MISSING = "missing"
OWNER_FILE_UNREADABLE = "unreadable"


def _classify_dir_refusal(root: Path, dirs: list[str]) -> tuple[str, bool]:
    """Why ``open_overlay_dir`` refused, for the hold decision only.

    The read has already been refused; this decides whether the refusal holds
    the sync (a fault) or drops the job (the path itself). A race here costs
    at most that choice, never a read.
    """
    current = root
    for part in dirs:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return OWNER_FILE_MISSING, False
        except OSError:
            return OWNER_FILE_UNREADABLE, False
        if stat.S_ISLNK(st.st_mode):
            return OWNER_FILE_SYMLINK, True
        if not stat.S_ISDIR(st.st_mode):
            return OWNER_FILE_NOT_A_DIRECTORY, True
    return OWNER_FILE_UNREADABLE, False


def read_owner_text(
    config: "Config", user_id: str, path: str, *, max_bytes: int = OWNER_FILE_MAX_BYTES,
) -> tuple[str | None, str | None, bool]:
    """Read a user-named file in the daemon: ``(text, refusal, definitive)``.

    For a path a user chose and the daemon reads outside every sandbox — a
    CRON.md ``prompt_file``, a briefing source's ``path`` — so it is scoped
    like any daemon read of a model-chosen host path (ISSUE-596): the owner's
    own ``{mount}/Users/{user_id}`` and nothing else — no other user, no
    ``Channels/`` (a shared room's files are written by everyone in it), no
    ``Talk/``, nothing outside the mount. ``path`` is mount-relative, in the
    form ``skill_host_paths.owner_path_parts`` takes. Never raises.

    ``definitive`` separates a refusal the path itself decides (outside the
    tree, a symlink, not a regular file, too large, not UTF-8) from a fault
    that may clear by itself (missing, unreadable), for a caller that holds
    state on a fault and drops it on a refusal.

    Containment is by construction rather than by comparison:
    ``open_overlay_dir`` walks every directory below the user root with
    ``O_NOFOLLOW | O_DIRECTORY``, and ``read_overlay_bytes`` opens the leaf
    ``O_NOFOLLOW | O_NONBLOCK`` relative to that fd, refuses anything not a
    regular file, and caps the read. A symlink at any component is refused,
    including one that points back inside the user's own tree: the tree is
    bound read-write into the user's sandbox, so a resolve-then-compare
    check is a race the model can win.
    """
    from .skills._loader import (  # noqa: PLC0415 - import cycle
        OVERLAY_IS_A_SYMLINK,
        OVERLAY_NOT_A_REGULAR_FILE,
        OVERLAY_UNREADABLY_LARGE,
        open_overlay_dir,
        read_overlay_bytes,
    )

    parts = owner_path_parts(path, user_id)
    root = config.workspace_root(user_id)
    if parts is None or root is None:
        return None, OWNER_FILE_OUTSIDE_OWNER, True
    *dirs, leaf = parts

    fd = open_overlay_dir(root, *dirs)
    if fd is None:
        reason, definitive = _classify_dir_refusal(root, dirs)
        return None, reason, definitive
    try:
        data, reason, size = read_overlay_bytes(
            Path(leaf), max_bytes=max_bytes, dir_fd=fd,
        )
    finally:
        os.close(fd)

    if reason == OVERLAY_IS_A_SYMLINK:
        return None, OWNER_FILE_SYMLINK, True
    if reason == OVERLAY_NOT_A_REGULAR_FILE:
        return None, OWNER_FILE_NOT_A_REGULAR_FILE, True
    if reason == OVERLAY_UNREADABLY_LARGE:
        return None, OWNER_FILE_TOO_LARGE, True
    if reason is not None:
        return None, OWNER_FILE_UNREADABLE, False
    if size is None:
        # `read_overlay_bytes` reports a missing file as empty with no size.
        return None, OWNER_FILE_MISSING, False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, OWNER_FILE_NOT_UTF8, True
    # Universal newlines, as the `read_text()` this replaced applied.
    return text.replace("\r\n", "\n").replace("\r", "\n"), None, False


def create_file_if_absent(path: Path, text: str, *, dir_fd: int | None = None) -> bool:
    """Create ``path`` holding ``text``, or leave whatever is already there.

    The seeding counterpart to ``read_user_config_file``, and it replaces the
    ``if not path.exists(): path.write_text(...)`` pattern rather than
    supplementing it: ``exists()`` *follows* a link, so a **dangling** symlink
    planted at one of the seeded names reads as absent and the write then lands
    at the far end of it — a file of the daemon's making, at a path of the
    model's choosing. ``O_CREAT | O_EXCL | O_NOFOLLOW`` answers both halves in
    one syscall, and closes the gap between the check and the write as well.

    False when something was already there (link included) or the write failed;
    True only when this call created the file. A refusal is **logged** — the
    "already there" case is the ordinary one on every call after the first, but
    an existing *non-regular* inode at a seeded name is a planted one, and
    ``O_EXCL | O_NOFOLLOW`` reports a symlink as ``EEXIST`` rather than
    ``ELOOP``, so without the ``lstat`` the hostile inode is refused correctly
    and reported by nothing, forever.

    Never raises. The callers are workspace seeding paths that must degrade
    rather than abort a start-up, so ``ValueError`` is caught beside ``OSError``
    — a lone surrogate in ``text`` raises ``UnicodeEncodeError``, which is not
    an ``OSError`` and would otherwise escape the contract.

    With ``dir_fd``, ``path`` is a name in a directory the caller opened
    without following a link (ISSUE-723).
    """
    try:
        fd = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
            dir_fd=dir_fd,
        )
    except FileExistsError:
        _warn_if_not_regular(path, dir_fd=dir_fd)
        return False
    except OSError as e:
        logger.warning("seed_file_refused path=%s errno=%s", path.name, e.errno)
        return False
    owned = False
    try:
        owned = True
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return True
    except (OSError, ValueError) as e:
        logger.warning("seed_file_failed path=%s error=%s", path.name, type(e).__name__)
        return False
    finally:
        if not owned:
            os.close(fd)


def _warn_if_not_regular(path: Path, *, dir_fd: int | None = None) -> None:
    """Report a planted inode at a seeded name. Never raises."""
    try:
        if not stat.S_ISREG(os.stat(path, dir_fd=dir_fd, follow_symlinks=False).st_mode):
            logger.warning(
                "seed_file_refused path=%s reason=not_a_regular_file", path.name,
            )
    except OSError:
        pass


def write_regular_file(
    path: Path, text: str | bytes, *, dir_fd: int | None = None,
    keep_mode: bool = False,
) -> bool:
    """Replace ``path``'s contents, refusing anything that is not a plain file.

    For the writers that legitimately overwrite — ``init_user_memory_v2``, the
    ``examples/`` refresh and the nightly curator. ``O_NOFOLLOW`` refuses a
    symlink at the last component; the ``S_ISREG`` check on the fd refuses a
    FIFO or a device, and ``O_NONBLOCK`` keeps the open from blocking while it
    decides. Ancestor containment is the caller's, through
    ``resolve_user_config_dir``.

    **The probe and the write are separate files.** Truncating the target and
    writing into it means an ``OSError`` partway — ENOSPC, EDQUOT, or a FUSE
    fault on the mount this runs on — returns False with the file now zero
    bytes, and every caller reads False as "nothing was written". For the
    curator that is USER.md destroyed and reported as a no-op. So the target is
    opened only to *check* it, the content goes to a staging file in the same
    directory, and ``os.replace`` publishes it atomically, through
    ``atomic_write.replace_at``. ``os.replace`` does not follow
    a symlink at the destination, so the probe is what keeps a planted link from
    being quietly replaced with a real file rather than being the thing that
    stops the write landing elsewhere.

    False on refusal or failure, never an exception: the curator runs
    unattended and its caller treats False as "nothing was written tonight".

    **With ``dir_fd``, ``path`` is a name in that directory**, which the caller
    opened without following a link, and the probe, the staging file and the
    replace all go through it (ISSUE-723). Checking a directory through a
    descriptor and then writing by path leaves a window in which a task can
    swap a component for a link; holding the descriptor closes it. Without
    one, the parent is opened here, following links as the path always did,
    and the caller owns ancestor containment as before.

    ``keep_mode`` gives the new file the permission bits the old one had, for
    an editor of the user's own files, where a script's executable bit matters.
    """
    path = Path(path)
    try:
        fd = os.open(
            path,
            os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o644,
            dir_fd=dir_fd,
        )
    except OSError as e:
        logger.warning("write_refused path=%s errno=%s", path.name, e.errno)
        return False
    try:
        probed = os.fstat(fd).st_mode
        if not stat.S_ISREG(probed):
            logger.warning("write_refused path=%s reason=not_a_regular_file", path.name)
            return False
    except OSError as e:
        logger.warning("write_refused path=%s errno=%s", path.name, e.errno)
        return False
    finally:
        os.close(fd)

    try:
        data = text.encode("utf-8") if isinstance(text, str) else text
        target_fd = dir_fd
        if dir_fd is None:
            target_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # 0o644, the mode every workspace file has (and the one the user
            # reads it with over Nextcloud); `replace_at` applies it to the
            # descriptor rather than the name.
            mode = stat.S_IMODE(probed) if keep_mode else 0o644
            replace_at(target_fd, path.name, data, mode=mode)
        finally:
            if dir_fd is None:
                os.close(target_fd)
        return True
    except (OSError, ValueError) as e:
        logger.warning("write_failed path=%s error=%s", path.name, type(e).__name__)
        return False


def remove_regular_file(path: Path, *, dir_fd: int | None = None) -> bool:
    """Delete ``path``, refusing anything that is not a plain file.

    For the ``examples/`` refresh, the one caller here that removes rather than
    writes. An example we have stopped shipping has to leave the workspace or
    it sits in a bot-managed directory for ever with nothing keeping it
    current — the refresh overwrites what it still ships and would simply stop
    mentioning the rest.

    **The probe is doing a different job from ``write_regular_file``'s.** What
    it buys is that nothing but a regular file is removed, so a directory, a
    device or a link the model planted at the name survives and is reported
    instead of being tidied away — the posture the write already takes at these
    same names. ``O_NOFOLLOW`` refuses a symlink at the last component and
    ``O_NONBLOCK`` keeps the probe from blocking on a FIFO while it decides;
    ``S_ISREG`` on the fd is what refuses the FIFO and the device, and it is
    reached only for something ``O_NOFOLLOW`` let through.

    **``unlink`` does not follow a symlink at the leaf, and that is a claim
    about the leaf alone.** A link planted at ``BRIEFINGS.md`` costs its
    target nothing. A link planted at ``examples/`` is a different matter:
    ``unlink`` resolves every component above the last, so containment there is
    the caller's ``_contained_under_user_root``, which is a realpath comparison
    rather than a descriptor pinned to an inode. That is the ISSUE-341 window
    ``skills/_loader.open_overlay_dir`` exists to close, and it is open here:
    every component under ``{mount}/Users/{user_id}`` is model-writable, the
    check runs before the five ``write_regular_file`` calls above this one, and
    a ``mv``/``ln -s``/``mv`` in that window lands the unlink on a regular file
    named ``BRIEFINGS.md`` outside the user's tree. The probe does not narrow
    it either — the fd is closed before the unlink, which re-resolves the path
    by name from scratch.

    **With ``dir_fd``** (the examples refresh passes one since ISSUE-981),
    ``path`` is a name in that directory and the probe and the unlink both go
    through it, which closes that window by construction rather than by
    comparison. Without one the residual above stands.

    False on refusal, on failure and on an absent file — the ordinary case
    after the first sweep — never an exception. The caller runs on every task,
    every scheduler pass and every inbound email, and treats the result as
    advisory.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning("remove_refused path=%s errno=%s", path.name, e.errno)
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            logger.warning(
                "remove_refused path=%s reason=not_a_regular_file", path.name,
            )
            return False
    except OSError as e:
        logger.warning("remove_refused path=%s errno=%s", path.name, e.errno)
        return False
    finally:
        os.close(fd)

    try:
        os.unlink(path, dir_fd=dir_fd)
        return True
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning("remove_failed path=%s error=%s", path.name, type(e).__name__)
        return False


def open_user_skill_overlays(
    config: "Config", user_id: str
) -> tuple[Path | None, int | None]:
    """The user's overlay directory and an open descriptor on it.

    Every reader of this directory used to answer containment with
    ``resolve_user_skill_overlays_dir`` and then resolve the path by name again
    for each file it read. The comparison is only true for as long as nobody
    moves anything, and every component under ``{mount}/Users/{user_id}`` is
    model-writable — ``build_bwrap_cmd`` binds that tree read-write into the
    user's own sandbox — so ``mv config config.real && ln -s /anywhere config``
    lands in the middle of the window. ``open_overlay_dir`` walks each component
    with ``O_NOFOLLOW | O_DIRECTORY`` instead and hands back a descriptor
    pinned to an inode, which is containment by construction rather than by a
    comparison (ISSUE-341 item 3, ISSUE-344).

    **There are exactly two answers, and the path never comes back without the
    descriptor.** Either ``(path, fd)`` — the directory is open, ``path`` is the
    resolved spelling for messages and index keys, ``fd`` is what every read
    goes through, and **the caller closes it** — or ``(None, None)``, meaning
    there is nothing to read: no mount, no directory, a directory outside the
    user's own tree, or one that could not be opened without following a
    symlink.

    The first draft of this returned a third answer, ``(path, None)``, for the
    ordinary case of a directory that does not exist yet. That was the bug both
    reviews of ISSUE-344 found, and it reintroduced the very race the issue
    exists to close: the prompt loader took the path, had no descriptor to read
    through, and re-resolved it by name — so a task that created
    ``config/skills`` as a symlink between this function's ``is_dir`` and
    ``load_skills``' own put a file from outside the mount into the next
    prompt. Reproduced end to end before it was removed. A caller holding a
    usable path with no descriptor is the shape that produced this issue in the
    first place, and offering it as a documented return value only made it
    easier to reach. **Do not reintroduce it**: a surface that needs to tell an
    absent directory from a refused one (the ``skills`` read verbs do, to
    report an empty inventory rather than an error) asks that question for
    itself, where the answer is used for wording rather than for reaching a
    file.

    ``open_overlay_dir`` is deliberately stricter than ``contained_overlay_dir``
    — it refuses a symlink at any component, including one landing back inside
    the user's own tree, because refusing is the only answer that survives the
    path being rewritten underneath it. So the two can disagree, and on this
    layout the second answer is the one that stands.

    **The returned path is for display and for index keys, never for opening.**
    It is realpath'd *before* the walk, so under a concurrent swap the two can
    name different inodes; every consumer reaches files through the descriptor
    and uses the path only for ``path.name`` and for messages, which is what
    makes that harmless. Held by
    ``tests/test_overlay_dir_containment.py::TestTheReturnedPathIsDisplayOnly``
    rather than by convention.

    An operator ``bot_dir_name`` that is not a single plain filename component
    (a ``/``, ``.``, ``..`` or NUL) is refused by the walk while
    ``resolve_user_skill_overlays_dir`` accepts it, so such a deployment reads
    as "no overlays" rather than erroring. Fail-closed, and unreachable through
    a sanitized config.
    """
    from .skills._loader import open_overlay_dir  # noqa: PLC0415 - import cycle

    overlay_dir = resolve_user_skill_overlays_dir(config, user_id)
    if overlay_dir is None:
        return None, None
    # No `is_dir` precheck. The `openat` walk below answers "is there a
    # directory here" and "is it reachable without following a link" in one
    # act, and a stat first would only be a second, name-based resolution of a
    # model-writable path — which is the thing being removed, not a shortcut to
    # it. A missing directory fails the walk with ENOENT like anything else.
    user_root = _get_mount_path(config, f"Users/{user_id}")
    fd = open_overlay_dir(user_root, config.bot_dir_name, "config", "skills")
    if fd is None:
        return None, None
    return overlay_dir, fd


CRON_TEMPLATE = """\
# Scheduled Jobs

See `examples/CRON.md` for all options and cron format reference.

```toml
# [[jobs]]
# name = "daily-report"
# cron = "0 9 * * *"             # 9am daily, in the timezone below
# timezone = "America/New_York"  # omit to follow your own timezone
# prompt = "Generate my daily report"
# target = "talk"                 # "talk", "email", or omit
# room = "{conversation_token}"   # Talk room token (required for target = "talk")
```
"""

CRON_EXAMPLE = """\
# Scheduled Jobs

CRON.md is for running tasks and commands on a schedule.
For monitoring conditions and alerting on failures, use HEARTBEAT.md instead.

Configure recurring tasks that run on a schedule.
The scheduler reads this file automatically — changes take effect within ~60 seconds.

## Example

```toml
[[jobs]]
name = "morning-briefing"
cron = "0 9 * * *"               # 9am daily (in your timezone)
prompt = "Generate my morning briefing"
target = "talk"                   # Post result to Talk room
room = "abc123"                   # Conversation token

[[jobs]]
name = "weekly-review"
cron = "0 18 * * 0"              # 6pm Sundays
prompt = "Generate weekly review of completed tasks"
target = "email"                  # Send result via email

[[jobs]]
name = "check-deadlines"
cron = "0 8 * * 1-5"             # 8am weekdays
prompt = "Check for any upcoming deadlines this week"
target = "talk"
room = "abc123"
silent_unless_action = true       # Only post if something needs attention

[[jobs]]
name = "market-close"
cron = "20 16 * * 1-5"           # 4:20pm weekdays in New York
timezone = "America/New_York"     # stays put when you travel
prompt = "Summarise today's US market close"
target = "email"
```

## Fields

- **name** — Unique identifier for the job (e.g., `daily-report`, `weekly-cleanup`)
- **cron** — Standard 5-field cron expression (minute hour day month weekday)
- **timezone** — The zone **cron** is read in: `"UTC"` or a name such as \
`"America/New_York"`. Omit it, or write `"user"`, to follow your own timezone, \
which moves when you travel. A name the server does not know stops the job \
until it is fixed
- **prompt** — The full prompt text that will be executed as a task. A backslash or a double quote must be escaped (`\\\\` and `\\"`), or the whole file stops being read and none of your jobs run — use **prompt_file** for anything long or awkward
- **target** — Where to deliver results: `"talk"` or `"email"` (omit for no delivery)
- **room** — Talk conversation token (required when target is `"talk"`)
- **enabled** — Set to `false` to pause the job (default: true)
- **silent_unless_action** — When true, only posts output if response starts with \
`ACTION:` (default: false)

## Runtime Control

Use `!cron` in Talk to manage jobs at runtime:

- `!cron` — List all jobs and their status
- `!cron enable <name>` — Re-enable a disabled job (resets failure count)
- `!cron disable <name>` — Disable a job

Jobs auto-disable after 5 consecutive failures. Use `!cron enable` to re-activate.

## Cron Format

Standard 5-field cron: `minute hour day-of-month month day-of-week`

- `0 9 * * *` — Every day at 9:00 AM
- `0 9 * * 1-5` — Weekdays at 9:00 AM
- `30 18 * * 0` — Sundays at 6:30 PM
- `0 */6 * * *` — Every 6 hours
- `0 8 1 * *` — First of every month at 8:00 AM

Evaluated in the user's configured timezone, unless the job sets **timezone**.
"""


WORKFLOW_EXAMPLE = """\
# Development workflow

There is no `config/WORKFLOW.md`. A development workflow is written in
`config/skills/developer.md`, in `config/USER.md`, or in a project room's
`CHANNEL.md`. This file is the vocabulary — what you can set, not what you
should set.

The developer skill prescribes none of the decisions below. Say nothing about
a decision and it is left to each request, so a workflow of three lines is a
perfectly good one.

## Where to write it

- **config/skills/developer.md** — the usual home. It is read only when the
  `developer` skill loads, which is exactly when a workflow decision applies,
  and it costs nothing on the tasks that will never write code. Edit it as a
  file, then run `istota-skill skills overlays` and check it says `binds: true`.
- **config/USER.md** — applies to every task, coding or not. The right home for
  a rule that would still be wrong to ignore on a task where the `developer`
  skill did not load. Anything about what this machine can afford belongs here:
  an admin task can reach a checkout whenever the developer feature is on,
  whether or not the skill was selected, so "don't run the whole suite in the
  foreground on this box" has to be somewhere it will actually be read.
- **CHANNEL.md** in a project's room — applies to tasks from that room only.
- Where `USER.md` and a room's `CHANNEL.md` disagree, `CHANNEL.md` wins for a
  task from that room. It is the more specific statement, and the room is the
  project.
- The overlay says it takes precedence over the `developer` skill's own text,
  and claims nothing about the other two files. So do not write the same decision into an
  overlay and into `USER.md` expecting a defined winner — there isn't one.
  Write each decision in one place.

## What you can set

- **Worktree per task** — whether each task cuts its own worktree, or works \
somewhere you name.
- **Change tiers** — how much process a change gets, and what decides which tier \
it is.
- **When a test gets written** — before the implementation, alongside it, or by \
a rule of your own.
- **When tests run, and which** — the scope of the pass: the tests covering \
the change, the whole suite, lint and typecheck, or none unless asked.
- **Commit granularity** — coherent steps, one commit per task, or your own rule.
- **Whether a review runs** — at which tiers, and whether at all.
- **An MR or PR rather than a merge** — how work lands. Usually a property of \
the project rather than of you, so a room's `CHANNEL.md` is the better home.
- **Report shape** — the block a finished task reports in.

## What you cannot set

Deployment mechanics do not yield: the forge boundary and its refused verbs, the
network allowlist, the ceiling on how long one command may run, the credential
rules, where builds and tests run, the pre-submission checks, and every delete
path. An instruction that collides with one of those is reported back to you
rather than followed.

## Example

```markdown
## Development workflow

- Worktree per task, always.
- No review below Standard tier.
- Land as a merge request; never merge to the default branch yourself.
```

Every decision that block does not mention is left to the request.
"""


def _build_cron_seed(config: "Config", user_id: str) -> str:
    """Build seed CRON.md content, filling conversation_token from admin config."""
    token = ""
    user_config = config.users.get(user_id)
    if user_config:
        for b in user_config.briefings:
            if b.conversation_token:
                token = b.conversation_token
                break
    return CRON_TEMPLATE.format(conversation_token=token)


def get_user_inbox_path(user_id: str) -> str:
    """Get the path to a user's inbox directory."""
    return f"{get_user_base_path(user_id)}/inbox"


def _inbox_name(name: str) -> str:
    """The name a file is given in the inbox (ISSUE-593).

    Only the byte limit binds here, not the stem cap: callers prefix a name the
    rule already capped (`<id>_<name>`), and capping again would cut two
    distinct names down to one.
    """
    return safe_filename(name, max_stem=MAX_NAME_BYTES)


# =============================================================================
# Mount-aware storage functions
# =============================================================================


def _get_mount_path(config: "Config", path: str) -> Path:
    """Get the local mount path for a Nextcloud path."""
    return config.workspace_path / path.lstrip("/")


# The legacy migrations below run in the user's tree, which their tasks can
# write, so nothing in them follows a link (ISSUE-723). Every directory is
# reached through a descriptor opened without following one, a file is copied
# only when it is a regular file, created only where nothing is at the name,
# and a move is a rename between two such descriptors, never a copy.
_MIGRATE_MAX_BYTES = 64 * 1024 * 1024


def _open_plain_dir(root: Path, *parts: str) -> int | None:
    """A descriptor on an existing directory below ``root``, or None."""
    from .skills._loader import open_overlay_dir  # noqa: PLC0415 - import cycle

    if not parts:
        try:
            return os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            return None
    return open_overlay_dir(root, *parts)


def _lstat_at(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None


def _copy_regular_at(src_fd: int, name: str, dst_fd: int, dst_name: str) -> bool:
    """Copy one regular file between two pinned directories, never replacing."""
    from .skills._loader import read_overlay_bytes  # noqa: PLC0415 - import cycle

    st = _lstat_at(src_fd, name)
    if st is None or not stat.S_ISREG(st.st_mode) or _lstat_at(dst_fd, dst_name) is not None:
        return False
    data, reason, _size = read_overlay_bytes(
        Path(name), max_bytes=_MIGRATE_MAX_BYTES, dir_fd=src_fd,
    )
    if reason is not None or data is None:
        logger.warning("migrate_copy_refused name=%s reason=%s", name, reason)
        return False
    try:
        fd = os.open(
            dst_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
            dir_fd=dst_fd,
        )
    except OSError as e:
        logger.warning("migrate_copy_refused name=%s errno=%s", dst_name, e.errno)
        return False
    with os.fdopen(fd, "wb") as fh:
        os.fchmod(fh.fileno(), stat.S_IMODE(st.st_mode))
        fh.write(data)
    return True


def move_at(src_fd: int, name: str, dst_fd: int, dst_name: str) -> bool:
    """Rename one entry between two pinned directories, never replacing.

    A rename moves a link as a link, so the entry itself may be anything; what
    must not be a link is either directory, and the descriptors settle that.
    No copy fallback: the user's tree is one filesystem, and a copy would
    follow what a rename does not.
    """
    if _lstat_at(src_fd, name) is None or _lstat_at(dst_fd, dst_name) is not None:
        return False
    try:
        os.rename(name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
    except OSError as e:
        logger.warning("migrate_move_failed name=%s errno=%s", name, e.errno)
        return False
    return True


def _is_plain_dir_at(dir_fd: int, name: str) -> bool:
    st = _lstat_at(dir_fd, name)
    return st is not None and stat.S_ISDIR(st.st_mode)


def _migrate_old_layout(user_base: Path) -> None:
    """
    Migrate from old directory layout to new one.

    Old layout:
        context/memory.md → USER.md
        context/YYYY-MM-DD.md → memories/YYYY-MM-DD.md

    Only runs if context/ exists and target files don't. Safe to call repeatedly.
    Not shutil's copy here: its xattr step raises EIO on some FUSE workspace
    mounts (#694), and it follows a link at either end.
    """
    from .workspace.writes import open_or_create_dirs  # noqa: PLC0415 - import cycle

    context_fd = _open_plain_dir(user_base, "context")
    if context_fd is None:
        return
    base_fd = memories_fd = None
    try:
        base_fd = _open_plain_dir(user_base)
        if base_fd is None:
            return
        if _copy_regular_at(context_fd, "memory.md", base_fd, "USER.md"):
            logger.info("Migrated %s → %s", user_base / "context" / "memory.md", user_base / "USER.md")

        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
        names = [n for n in os.listdir(context_fd) if date_pattern.match(n)]
        if not names:
            return
        try:
            memories_fd = open_or_create_dirs(user_base, ["memories"])
        except OSError as e:
            logger.warning("migrate_dir_refused dir=memories errno=%s", e.errno)
            return
        for name in names:
            if _copy_regular_at(context_fd, name, memories_fd, name):
                logger.info("Migrated context/%s → memories/%s", name, name)
    finally:
        for fd in (context_fd, base_fd, memories_fd):
            if fd is not None:
                os.close(fd)


def _migrate_notes_to_workspace(user_base: Path) -> None:
    """
    Migrate from notes/ to workspace/ directory.

    Only runs if notes/ is a plain directory and workspace/ doesn't exist.
    Safe to call repeatedly.
    """
    base_fd = _open_plain_dir(user_base)
    if base_fd is None:
        return
    try:
        if _is_plain_dir_at(base_fd, "notes") and move_at(base_fd, "notes", base_fd, "workspace"):
            logger.info("Migrated %s → %s", user_base / "notes", user_base / "workspace")
    finally:
        os.close(base_fd)


def _migrate_workspace_files(user_base: Path) -> None:
    """
    Migrate USER.md and TASKS.md from user root into workspace/.

    Only runs if workspace/ already exists (from a previous migration).
    Does not create workspace/ — the bot_dir layout supersedes it.
    """
    workspace_fd = _open_plain_dir(user_base, "workspace")
    if workspace_fd is None:
        return
    base_fd = _open_plain_dir(user_base)
    try:
        if base_fd is None:
            return
        for filename in ("USER.md", "TASKS.md"):
            st = _lstat_at(base_fd, filename)
            if st is None or not stat.S_ISREG(st.st_mode):
                continue
            if move_at(base_fd, filename, workspace_fd, filename):
                logger.info("Migrated %s → %s", user_base / filename, user_base / "workspace" / filename)
    finally:
        os.close(workspace_fd)
        if base_fd is not None:
            os.close(base_fd)


# Config files that live in bot_name/config/
_CONFIG_FILES = (
    "USER.md", "TASKS.md", "BRIEFINGS.md", "HEARTBEAT.md",
    "CRON.md",
)


def _migrate_workspace_to_bot_dir(user_base: Path, bot_dir: str) -> None:
    """
    Migrate from workspace/ to bot directory layout.

    1. If workspace/ is a plain directory and bot dir doesn't exist → rename
       workspace/ → bot_dir/
    2. Move config .md files from bot_dir/ root into bot_dir/config/

    Safe to call repeatedly.
    """
    from .workspace.writes import open_or_create_dirs  # noqa: PLC0415 - import cycle

    base_fd = _open_plain_dir(user_base)
    if base_fd is None:
        return
    try:
        if _is_plain_dir_at(base_fd, "workspace") and move_at(base_fd, "workspace", base_fd, bot_dir):
            logger.info("Migrated %s → %s", user_base / "workspace", user_base / bot_dir)
    finally:
        os.close(base_fd)

    bot_fd = _open_plain_dir(user_base, bot_dir)
    if bot_fd is None:
        return
    config_fd = None
    try:
        try:
            config_fd = open_or_create_dirs(user_base, [bot_dir, "config"])
        except OSError as e:
            logger.warning("migrate_dir_refused dir=config errno=%s", e.errno)
            return
        for filename in _CONFIG_FILES:
            st = _lstat_at(bot_fd, filename)
            if st is None or not stat.S_ISREG(st.st_mode):
                continue
            if move_at(bot_fd, filename, config_fd, filename):
                logger.info("Migrated %s/%s → %s/config/%s", bot_dir, filename, bot_dir, filename)
    finally:
        os.close(bot_fd)
        if config_fd is not None:
            os.close(config_fd)


def _migrate_dir_into_bot_dir(user_base: Path, name: str, bot_dir: str) -> None:
    """Move every entry of ``{user_base}/{name}/`` into ``{bot_dir}/{name}/``."""
    from .workspace.writes import open_or_create_dirs  # noqa: PLC0415 - import cycle

    old_fd = _open_plain_dir(user_base, name)
    if old_fd is None:
        return
    new_fd = None
    try:
        entries = os.listdir(old_fd)
        if not entries:
            return
        try:
            new_fd = open_or_create_dirs(user_base, [bot_dir, name])
        except OSError as e:
            logger.warning("migrate_dir_refused dir=%s errno=%s", name, e.errno)
            return
        for entry in entries:
            if move_at(old_fd, entry, new_fd, entry):
                logger.info("Migrated %s/%s → %s/%s/%s", name, entry, bot_dir, name, entry)
    finally:
        os.close(old_fd)
        if new_fd is not None:
            os.close(new_fd)


def _seed_config_files(config: "Config", user_id: str, bot_dir: str, config_fd: int) -> None:
    """Create TASKS.md, HEARTBEAT.md and CRON.md in ``config_fd`` where absent.

    No BRIEFINGS.md is seeded. The file is retired as an input: briefings are
    the TOML config plus the `briefing_configs` table the web UI and `istota
    briefing` write. An existing one is left alone rather than deleted, since
    it is the user's file, which is what separates it from the
    `examples/BRIEFINGS.md` tombstone in `RETIRED_EXAMPLES`, ours to remove.
    """
    seeds = (
        ("TASKS.md", TASKS_FILE_TEMPLATE),
        ("HEARTBEAT.md", _build_heartbeat_seed(config, user_id)),
        ("CRON.md", _build_cron_seed(config, user_id)),
    )
    for name, text in seeds:
        if create_file_if_absent(Path(name), text, dir_fd=config_fd):
            logger.debug("Created %s/config/%s for %s", bot_dir, name, user_id)


def ensure_user_directories_v2(config: "Config", user_id: str) -> bool:
    """
    Create the bot-managed directory structure for a user (mount-aware).

    Returns True if all directories were created or already exist.
    """
    bot_dir = config.bot_dir_name
    if config.has_workspace:
        base = _get_mount_path(config, get_user_base_path(user_id))

        # Containment runs **first**, before the migrations (ISSUE-339).
        #
        # The leaf-level `O_NOFOLLOW` in the seed writers below covers the last
        # path component only, so a symlink at `{bot_dir}/` or at `config/` sent
        # every seeded file out of the tree — measured, four files written into
        # a directory outside the mount as the daemon user — and
        # `mkdir(exist_ok=True)` follows such a link quite happily.
        #
        # The ordering is the part that is easy to get wrong and was: the check
        # sat after the migrations, and `_migrate_workspace_to_bot_dir` derives
        # `base / bot_dir / "config"` itself, `mkdir`s it and moves
        # into it. So a redirected `{bot_dir}/` was still followed — the
        # refusal fired, returned False, and a `config/` directory had already
        # appeared outside the tree. Nothing may touch these paths before they
        # are known to be contained.
        bot_dir_path = _contained_under_user_root(config, user_id, base / bot_dir)
        if bot_dir_path is None:
            logger.warning(
                "ensure_user_directories_refused user=%s reason=bot_dir_outside_user_tree",
                user_id,
            )
            return False
        config_dir = _contained_under_user_root(
            config, user_id, bot_dir_path / "config"
        )
        if config_dir is None:
            logger.warning(
                "ensure_user_directories_refused user=%s reason=config_dir_outside_user_tree",
                user_id,
            )
            return False

        # Run migrations before creating directories
        _migrate_old_layout(base)
        _migrate_notes_to_workspace(base)
        _migrate_workspace_files(base)
        _migrate_workspace_to_bot_dir(base, bot_dir)

        subdirs = ["inbox", "memories", bot_dir, "shared"]
        for subdir in subdirs:
            path = base / subdir
            path.mkdir(parents=True, exist_ok=True)
        logger.debug("Ensured user directories for %s via mount", user_id)

        # Each made through a walk from the user's root with no link followed,
        # not by the containment-checked path: a bot dir swapped for a link in
        # between put these in another user's tree (ISSUE-981).
        from .sandbox.confined import open_or_create_dirs as _make_dirs  # noqa: PLC0415

        for sub in BOT_SUBDIRS:
            try:
                os.close(_make_dirs(config.workspace_root(user_id), [bot_dir, sub]))
            except (OSError, ValueError, TypeError) as e:
                logger.warning(
                    "ensure_user_directories_refused user=%s dir=%s errno=%s",
                    user_id, sub, getattr(e, "errno", None),
                )
                return False
        # Migrate scripts/ and exports/ from the user root into the bot dir
        _migrate_dir_into_bot_dir(base, "scripts", bot_dir)
        _migrate_dir_into_bot_dir(base, "exports", bot_dir)

        # Every seed below goes through `create_file_if_absent` rather than
        # `if not exists(): write_text(...)`. `exists()` follows a link, so a
        # dangling symlink planted at one of these names read as absent and the
        # seed landed wherever it pointed, written by the daemon (ISSUE-339).
        #
        # And each one is written through a descriptor walked from the user's
        # root with no link followed, never by the containment-checked path:
        # the check and the writes are separate calls, and a `config` or bot
        # dir swapped in between sent the seeds into another user's tree
        # (ISSUE-981).
        from .sandbox.confined import open_dir, open_or_create_dirs  # noqa: PLC0415

        user_root = config.workspace_root(user_id)
        bot_fd = open_dir(user_root, bot_dir) if user_root is not None else None
        if bot_fd is not None:
            try:
                if create_file_if_absent(Path("README.md"), WORKSPACE_README, dir_fd=bot_fd):
                    logger.debug("Created %s README for %s", bot_dir, user_id)
            finally:
                os.close(bot_fd)

        # Seed config/ with default files
        config_fd, _absent = _walk_user_config_dir(config, user_id, create=True)
        if config_fd is None:
            logger.warning(
                "ensure_user_directories_refused user=%s reason=config_dir_not_openable",
                user_id,
            )
            return False
        try:
            _seed_config_files(config, user_id, bot_dir, config_fd)
        finally:
            os.close(config_fd)

        # No PERSONA.md is seeded. The persona is the operator's
        # `{root}/PERSONA.md` for every user, and the copies earlier releases
        # seeded are retired by `istota init` (`maintenance.persona_retire`).

        # Write example files (always overwrite to stay current). These are the
        # one place an overwrite is intended, and they were the last unhardened
        # write in this function: a plain `write_text` follows a link, so a
        # symlink planted at `examples/CRON.md` had the template written over a
        # victim of the model's choosing on *every* call — and a FIFO there
        # blocked prompt assembly, which is the wedge this whole issue is about
        # (measured both, ISSUE-339).
        try:
            examples_fd = open_or_create_dirs(user_root, [bot_dir, "examples"])
        except (OSError, ValueError, TypeError):
            examples_fd = None
        if examples_fd is None:
            logger.warning(
                "examples_refresh_refused user=%s reason=dir_not_openable", user_id,
            )
        else:
            try:
                examples = {
                    "README.md": workspace_readme_example(config),
                    "TASKS.md": TASKS_FILE_EXAMPLE,
                    "HEARTBEAT.md": HEARTBEAT_EXAMPLE,
                    "CRON.md": CRON_EXAMPLE,
                    "WORKFLOW.md": WORKFLOW_EXAMPLE,
                }
                for filename, content in examples.items():
                    write_regular_file(Path(filename), content, dir_fd=examples_fd)
                # Dropping a name from the dict above only stops the overwrite;
                # the file stays on every workspace that ever got one. This
                # directory is ours and is rewritten wholesale on every call, so a
                # retired example is removed rather than abandoned.
                #
                # The bare-name check is what keeps "the user's own `config/`
                # files are never in this list" structural rather than a promise
                # about future edits: a `/` or a `..` in an entry would escape
                # `examples/` on the join, before any of the leaf guards in
                # `remove_regular_file` run.
                for filename in RETIRED_EXAMPLES:
                    if filename != Path(filename).name or filename in (".", ".."):
                        logger.error(
                            "retired_example_refused name=%s reason=not_a_bare_name",
                            filename,
                        )
                        continue
                    if remove_regular_file(Path(filename), dir_fd=examples_fd):
                        logger.info(
                            "Removed retired %s example %s for %s",
                            bot_dir, filename, user_id,
                        )
                logger.debug("Updated %s examples for %s", bot_dir, user_id)
            finally:
                os.close(examples_fd)

        # Auto-share bot dir back to the user (OCS). Only when the workspace
        # is the bot's Nextcloud files: on a local workspace the path does not
        # exist in Nextcloud, with or without a URL.
        #
        # `auto_share_bot_dir` is the second guard, and it is a deployment
        # shape rather than a preference. On bare metal this share is how the
        # user gets the bot workspace at all. On the Docker shape
        # `provision-nc.sh` gives them a `files_external` mount over the very
        # same directory at first provisioning, so the share would put a second
        # copy of it in their file list under a different name.
        if config.storage_is_nextcloud and config.nextcloud.auto_share_bot_dir:
            bot_path = get_user_bot_path(user_id, bot_dir)
            share_folder_with_user(config, bot_path, user_id)

        return True
    return False


def ensure_workspace_roots(config: "Config") -> bool:
    """Create the workspace's top-level ``Users/``, ``Channels/`` and ``Groups/``.

    Called at boot beside ``ensure_user_directories_v2`` so the tree is whole
    before the first room or group task, rather than made lazily by it. A root
    that is a link is refused and reported, never followed. True when all
    three are plain directories.
    """
    from .workspace.writes import open_or_create_dirs  # noqa: PLC0415 - import cycle

    if not config.has_workspace:
        return False
    ok = True
    for base in (BOT_USER_BASE, CHANNEL_BASE, GROUP_BASE):
        name = base.lstrip("/")
        try:
            os.close(open_or_create_dirs(config.workspace_path, [name]))
        except OSError as e:
            logger.warning("workspace_root_refused name=%s errno=%s", name, e.errno)
            ok = False
    return ok


def user_directories_exist_v2(config: "Config", user_id: str) -> dict[str, bool]:
    """
    Check which user directories exist (mount-aware).

    Returns dict mapping directory name to existence status.
    """
    if config.has_workspace:
        base = _get_mount_path(config, get_user_base_path(user_id))
        subdirs = ["inbox", "memories", config.bot_dir_name, "shared"]
        return {subdir: (base / subdir).exists() for subdir in subdirs}
    return {subdir: False for subdir in ["inbox", "memories", config.bot_dir_name, "shared"]}


def read_user_memory_v2(config: "Config", user_id: str) -> str | None:
    """
    Read the user's memory file (mount-aware).

    Returns the content of the memory file, or None if it doesn't exist or is empty.

    USER.md reaches every task's prompt, and it lives in a directory bound
    read-write into that user's sandbox, so the read is hardened rather than a
    plain ``read_text`` — see ``read_user_config_file`` (ISSUE-339).
    """
    if config.has_workspace:
        content = read_user_config_file(config, user_id, "USER.md")
        if content is None or not content.strip():
            return None
        return content
    return None


def init_user_memory_v2(config: "Config", user_id: str) -> bool:
    """
    Initialize the user's memory file with a template (mount-aware).

    Returns True on success.

    The directory is walked with no link followed and the write refuses
    to follow a link at ``USER.md`` itself. Both halves are needed: the caller
    reaches here precisely when the file reads as absent, and a *dangling*
    symlink is what that looks like (ISSUE-339).
    """
    if config.has_workspace:
        return write_user_config_file(config, user_id, "USER.md", MEMORY_TEMPLATE)
    return False


def ensure_workspace_for_user(config: "Config", user_id: str) -> bool:
    """Seed a user's full workspace (directories + memory template).

    Shared by ``istota setup`` (first-run) and the daemon startup path so both
    guarantee the same layout. Directory creation is idempotent; the USER.md
    memory template is written only when absent (never clobbers existing
    memory on a re-run). Returns True on success.
    """
    ok = ensure_user_directories_v2(config, user_id)
    if get_memory_line_count_v2(config, user_id) is None:
        init_user_memory_v2(config, user_id)
    return ok


def get_memory_line_count_v2(config: "Config", user_id: str) -> int | None:
    """
    Get the line count of a user's memory file (mount-aware).

    Returns None if file doesn't exist.
    """
    content = read_user_memory_v2(config, user_id)
    if content is None:
        return None
    return len(content.splitlines())


def upload_file_to_inbox_v2(
    config: "Config",
    user_id: str,
    local_path: Path,
    remote_filename: str | None = None,
) -> str | None:
    """Copy a local file into the user's ``inbox/``, never over another file.

    A name already taken is numbered (``doc (2).txt``) rather than replaced,
    and ``inbox/`` and the leaf are opened without following a link: the user
    root is bound read-write into the user's tasks, so either could be one.

    Returns the workspace path written, or None when there is no workspace, no
    such source file, or the write was refused.
    """
    from .workspace.listing import ListingError  # noqa: PLC0415 - import cycle
    from .workspace.writes import open_or_create_dirs, write_new_file  # noqa: PLC0415

    if not local_path.exists():
        return None
    user_root = config.workspace_root(user_id) if user_id else None
    if user_root is None or not config.has_workspace:
        return None

    # Every inbox writer goes through here, so the name rule sits here too: a
    # name Nextcloud refuses stays in the mount's VFS cache for good (ISSUE-593).
    filename = _inbox_name(remote_filename or local_path.name)
    try:
        os.close(open_or_create_dirs(user_root, ["inbox"]))
        with open(local_path, "rb") as src:
            size = os.fstat(src.fileno()).st_size
            written = write_new_file(
                user_root, ["inbox"], filename, iter(lambda: src.read(1024 * 1024), b""),
                max_bytes=size, max_stem=MAX_NAME_BYTES,
            )
    except (OSError, ValueError, ListingError) as e:
        logger.warning(
            "inbox_upload_refused user=%s error=%s", user_id,
            getattr(e, "errno", None) or type(e).__name__,
        )
        return None
    return f"{get_user_inbox_path(user_id)}/{written}"


# Date pattern for dated memory files (YYYY-MM-DD.md)
_DATED_MEMORY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")


def workspace_mount_problem(config: "Config") -> str | None:
    """Why a configured workspace mount cannot be trusted now, or None.

    A mount that went away leaves its mountpoint behind as an empty local
    directory, or a host folder's empty stand-in, in which nothing written
    survives (ISSUE-1152) and every file reads as deleted. None for a local
    workspace, which has no mount to lose.
    """
    mount = getattr(config, "workspace_mount_path", None)
    if mount is None:
        return None
    try:
        resolved = Path(mount).resolve()
    except (OSError, RuntimeError, ValueError):
        resolved = Path(mount)
    return mount_problem(resolved, bool(getattr(config, "storage_is_nextcloud", False)))


def open_walked_dir(root: Path | None, *parts: str) -> tuple[int | None, bool]:
    """``(fd, absent)`` on ``{root}/{parts...}``, walked with no link followed.

    For a directory below a tree a task writes (a user's ``memories/``, a
    room's ``memories/``): a check of the path and a read or unlink by name
    let a task swap a component for a link to another user's in between
    (ISSUE-981). ``absent`` is True only when a component does not exist.
    """
    from .sandbox.confined import open_dir  # noqa: PLC0415

    if root is None:
        return None, False
    try:
        return open_dir(root, *parts, raise_errors=True), False
    except FileNotFoundError:
        return None, True
    except (OSError, ValueError):
        return None, False


def is_dated_memory_name(name: str) -> bool:
    return _DATED_MEMORY_PATTERN.match(name) is not None


def dated_memory_names(dir_fd: int) -> list[str]:
    """The regular ``YYYY-MM-DD.md`` files in ``dir_fd``, sorted by name."""
    with os.scandir(dir_fd) as entries:
        listed = sorted(e.name for e in entries if is_dated_memory_name(e.name))
    names = []
    for name in listed:
        try:
            if stat.S_ISREG(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                names.append(name)
        except OSError:
            continue
    return names


def read_dated_memories(
    config: "Config",
    user_id: str,
    max_days: int = 7,
    max_chars: int = 4000,
) -> str | None:
    """
    Read recent dated memory files from a user's memories directory.

    Scans /Users/{user_id}/memories/ for YYYY-MM-DD.md files within max_days,
    concatenates newest-first, and caps at max_chars.

    Returns concatenated content, or None if no dated files found.
    """
    if not config.has_workspace:
        return None  # Only supported with mount

    # Walked from the user's root and read through the descriptor: a swap of
    # `memories/` put another user's dated memories into this prompt (ISSUE-981).
    dir_fd, _absent = open_walked_dir(config.workspace_root(user_id), "memories")
    if dir_fd is None:
        return None
    try:
        return _read_dated_memories_at(config, user_id, dir_fd, max_days, max_chars)
    finally:
        os.close(dir_fd)


def _read_dated_memories_at(
    config: "Config", user_id: str, dir_fd: int, max_days: int, max_chars: int,
) -> str | None:
    # Cutoff is computed in the user's timezone so it lines up with the
    # filenames the sleep cycle writes (which are user-local YYYY-MM-DD).
    # Falling back to UTC matches the historical behavior for callers
    # without a configured user timezone.
    # Live DB timezone so the cutoff matches the user-local filenames the
    # sleep cycle writes, even after a web-UI tz change (ISSUE-099). Those
    # filenames name the day the memories are about rather than the day the
    # run fired (ISSUE-470), so `max_days` counts days of content — one
    # calendar day fewer than the stems used to reach back.
    tz_name = (
        config.resolve_user_timezone(user_id)
        if hasattr(config, "resolve_user_timezone")
        else "UTC"
    )
    try:
        user_tz = ZoneInfo(tz_name)
    except Exception:
        user_tz = ZoneInfo("UTC")
    cutoff = datetime.now(user_tz) - timedelta(days=max_days)
    cutoff_str = cutoff.strftime("%Y-%m-%d")

    # Find matching files. A symlink at `memories/2026-08-29.md` used to put
    # up to `max_chars` of any daemon-readable file into the prompt (ISSUE-339);
    # `dated_memory_names` keeps regular files only and `read_regular_file`
    # opens the leaf `O_NOFOLLOW`.
    dated_files = []
    for name in dated_memory_names(dir_fd):
        date_str = name[:-3]  # e.g. "2026-01-28"
        if date_str >= cutoff_str:
            dated_files.append((date_str, name))

    if not dated_files:
        return None

    # Sort newest-first
    dated_files.sort(key=lambda x: x[0], reverse=True)

    # Concatenate with headers, respecting max_chars
    parts = []
    total = 0
    for date_str, name in dated_files:
        text, reason = read_regular_file(Path(name), dir_fd=dir_fd)
        if reason is not None:
            logger.warning(
                "dated_memory_read_refused user=%s file=%s reason=%s",
                user_id, name, reason,
            )
            continue
        content = (text or "").strip()
        if not content:
            continue
        entry = f"### {date_str}\n\n{content}\n"
        if total + len(entry) > max_chars:
            # Include partial if we have nothing yet
            if not parts:
                remaining = max_chars - total
                parts.append(entry[:remaining] + "...[truncated]")
            break
        parts.append(entry)
        total += len(entry)

    if not parts:
        return None

    return "\n".join(parts)


# =============================================================================
# Channel memory functions
# =============================================================================

CHANNEL_MEMORY_TEMPLATE = """# Channel Memory

This file contains remembered information about this channel/room.
The bot can append to this file to remember things relevant to all participants.

## Notes

"""


_TOKEN_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


def validate_conversation_token(token: str) -> str:
    """Validate that a conversation token is safe for filesystem use."""
    if not token or not _TOKEN_PATTERN.match(token):
        raise ValueError(f"Invalid conversation token: {token!r}")
    return token


def get_channel_base_path(conversation_token: str) -> str:
    """Get the base path for a channel's bot-managed directory."""
    validate_conversation_token(conversation_token)
    return f"{CHANNEL_BASE}/{conversation_token}"


def get_channel_memory_path(conversation_token: str) -> str:
    """Get the path to a channel's memory file."""
    return f"{get_channel_base_path(conversation_token)}/CHANNEL.md"


def get_channel_memories_path(conversation_token: str) -> str:
    """Get the path to a channel's dated memories directory."""
    return f"{get_channel_base_path(conversation_token)}/memories"


def ensure_channel_directories(config: "Config", conversation_token: str) -> bool:
    """Create ``Channels/{token}/memories/``, refusing a link at any level.

    ``Channels/{token}`` is bound read-write into every task in the room, so a
    link there or at ``memories`` is something a task can plant. The token
    directory must resolve to itself (``_contained_channel_dir``) and every
    component is then created with ``O_NOFOLLOW``.

    Also migrates the old ``context/memory.md`` to ``CHANNEL.md`` once, reading
    the old file through a pinned directory and creating the new one only
    where nothing is at the name. False on no workspace or a refusal.
    """
    from .workspace.writes import open_or_create_dirs  # noqa: PLC0415 - import cycle

    if not config.has_workspace:
        return False
    channel_dir = _contained_channel_dir(config, conversation_token)
    if channel_dir is None:
        logger.warning(
            "channel_dir_refused token=%s reason=outside_channel_root", conversation_token,
        )
        return False
    channels = _get_mount_path(config, CHANNEL_BASE)
    try:
        os.close(open_or_create_dirs(channels, [conversation_token, "memories"]))
    except (OSError, ValueError) as e:
        logger.warning(
            "channel_dir_refused token=%s errno=%s", conversation_token,
            getattr(e, "errno", None),
        )
        return False

    old_memory = _read_legacy_channel_memory(channel_dir)
    if old_memory is not None and create_file_if_absent(channel_dir / "CHANNEL.md", old_memory):
        logger.info("Migrated channel memory for %s to CHANNEL.md", conversation_token)

    logger.debug("Ensured channel directories for %s", conversation_token)
    return True


def _read_legacy_channel_memory(channel_dir: Path) -> str | None:
    """``context/memory.md`` under ``channel_dir``, or None. Follows no link."""
    from .skills._loader import open_overlay_dir, read_overlay_bytes  # noqa: PLC0415

    fd = open_overlay_dir(channel_dir, "context")
    if fd is None:
        return None
    try:
        data, reason, size = read_overlay_bytes(
            Path("memory.md"), max_bytes=USER_CONFIG_READ_CAP_BYTES, dir_fd=fd,
        )
    finally:
        os.close(fd)
    if reason is not None:
        logger.warning("channel_memory_migration_refused reason=%s", reason)
        return None
    if size is None or data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def channel_memory_tokens(config: "Config", conversation_token: str) -> list[str]:
    """Canonical name first, then live aliases, while the mount catches up.

    A read-only open must not create a database on storage-only callers. A
    deleted room's permanent mapping is a tombstone, never a fallback path.
    """
    import sqlite3
    from contextlib import closing

    from istota.lib.sqlite_util import connect_read_only

    validate_conversation_token(conversation_token)
    try:
        with closing(connect_read_only(config.db_path.resolve())) as conn:
            from . import db
            conn.row_factory = sqlite3.Row
            canonical = db._canonical_room_token(conn, conversation_token, cross_surface=False)
            if db.get_room(conn, canonical) is None and conn.execute(
                "SELECT 1 FROM room_token_migration WHERE old_token=? OR new_token=?",
                (conversation_token, conversation_token),
            ).fetchone():
                return []
            tokens = db._room_ref_tokens(conn, canonical, include_surface_refs=False)
        return [validate_conversation_token(t) for t in tokens]
    except (sqlite3.Error, OSError, AttributeError):
        return [conversation_token]


def read_channel_memory(config: "Config", conversation_token: str) -> str | None:
    """
    Read the channel's memory file (mount-aware).

    Returns the content of the memory file, or None if it doesn't exist or is empty.

    Hardened on the same terms as USER.md, and for the same reason: CHANNEL.md
    goes into every prompt for a conversation, and ``{mount}/Channels/{token}``
    is bound read-write into the sandbox of every task in that room. That makes
    it the same vector byte for byte — a symlink puts another file's bytes in
    the prompt, and a FIFO blocks prompt assembly where no task timeout reaches
    it (ISSUE-339). Containment is under ``{mount}/Channels`` rather than a user
    root, since a room is not owned by one user; ``validate_conversation_token``
    bounds the *name*, which is not the same question as where it resolves to.

    ``read_regular_file`` decodes as UTF-8 explicitly, which the previous
    ``read_text(encoding="utf-8")`` also did deliberately: the web save hashes
    the content as UTF-8 to build its revision tag, so a locale-dependent decode
    here would make the same bytes hash two ways and every save read as a
    conflict.
    """
    if not config.has_workspace:
        return None
    for token in channel_memory_tokens(config, conversation_token):
        channel_dir = _contained_channel_dir(config, token)
        if channel_dir is None:
            logger.warning("channel_memory_read_refused token=%s reason=outside_channel_root", token)
            return None
        try:
            (channel_dir / "CHANNEL.md").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        content, reason = read_regular_file(channel_dir / "CHANNEL.md")
        if reason is not None:
            logger.warning("channel_memory_read_refused token=%s reason=%s", token, reason)
            return None
        # Only absence falls back. An intentionally empty canonical file
        # must not revive notes somebody just cleared.
        if content is None:
            continue
        return content if content.strip() else None
    return None


def write_channel_memory(
    config: "Config", conversation_token: str, content: str,
) -> bool:
    """Replace the channel's memory file with `content` (mount-aware).

    Returns False on a write that failed; raises `ValueError` on a token that
    isn't filesystem-safe.

    On the mount the write is tmp + `os.replace`: a reader — the executor
    loading the file into a prompt, or the sleep cycle re-indexing it — must
    never see a half-written file. The caller owns the read-modify-write window
    around it (`memory_md_lock` plus a revision check); this only guarantees the
    write itself is not observable half-done.

    **The staging name is unique per writer, not `CHANNEL.md.tmp`.** `os.replace`
    is atomic but the staging is not, and a fixed name is shared: the memory
    skill CLI computes the byte-identical path for the same target, and its lock
    anchor is per-user (`ISTOTA_DEFERRED_DIR`), so a web save by one member of a
    shared Talk room and a task write by another are genuinely concurrent under
    different locks. Two interleaved writes into one staging file publish a
    mixture of both, which the revision check cannot catch — it guards against a
    lost update, and the tearing happens after it. The per-call staging name
    `atomic_write` mints is what makes the promise above true rather than
    merely intended.
    """
    if config.has_workspace:
        from .workspace.writes import open_or_create_dirs  # noqa: PLC0415 - import cycle

        # A task in the room can plant a link at `Channels/<token>`: the
        # directory is opened without following one, and the write goes
        # through that descriptor rather than by name again (ISSUE-723).
        validate_conversation_token(conversation_token)
        try:
            channel_fd = open_or_create_dirs(
                _get_mount_path(config, CHANNEL_BASE), [conversation_token],
            )
        except OSError as e:
            logger.warning(
                "channel memory write refused for %s: errno=%s", conversation_token, e.errno,
            )
            return False
        try:
            # 0o644: the file is about to become CHANNEL.md, which has the
            # mode of every other file in the channel dir. `replace_at`
            # unlinks its staging file on any failure, so no stray dot-file
            # is left sitting in the user's channel directory.
            replace_at(channel_fd, "CHANNEL.md", content.encode("utf-8"), mode=0o644)
            return True
        except (OSError, ValueError) as e:
            logger.warning("channel memory write failed for %s: %s", conversation_token, e)
            return False
        finally:
            os.close(channel_fd)
    return False


def init_channel_memory(config: "Config", conversation_token: str) -> bool:
    """Seed the channel's CHANNEL.md with the template, where none exists.

    True only when this call created the file. An existing file, or anything
    planted at the name, is left alone.
    """
    if not ensure_channel_directories(config, conversation_token):
        return False
    channel_dir = _contained_channel_dir(config, conversation_token)
    if channel_dir is None:
        return False
    return create_file_if_absent(channel_dir / "CHANNEL.md", CHANNEL_MEMORY_TEMPLATE)


# =============================================================================
# Group memory functions
# =============================================================================

#: Past this, a group file still loads, with a warning: several members write
#: it and no curator trims it (groups spec, open question 2). The hard bound is
#: ``USER_CONFIG_READ_CAP_BYTES``, the same read cap as USER.md.
GROUP_MEMORY_SOFT_LIMIT_BYTES = 32 * 1024

GROUP_MEMORY_TEMPLATE = """\
<!-- Group memory for "{name}". Everything in this file may be said in
     front of every current and future member of this group, in any room where
     the group's material loads. Nothing else goes in it. When in doubt it goes
     in USER.md. Written only when a member explicitly asks; no automatic
     extraction writes here. -->

# {name}

## Members

## Conventions

## Reference
"""


def get_group_base_path(group_id: str) -> str:
    """``/Groups/{group_id}``. Raises ``ValueError`` on an unusable id."""
    from .db import is_valid_group_id  # noqa: PLC0415 - keep storage light

    if not is_valid_group_id(group_id):
        raise ValueError(f"Invalid group id: {group_id!r}")
    return f"{GROUP_BASE}/{group_id}"


def get_group_memory_path(group_id: str) -> str:
    return f"{get_group_base_path(group_id)}/GROUP.md"


def _contained_group_dir(config: "Config", group_id: str) -> Path | None:
    """``{mount}/Groups/{group_id}`` resolved, or None if it leads anywhere else.

    ``_contained_channel_dir``'s rule, under ``{mount}/Groups``: equality with
    the resolved root plus the id, so a link at ``Groups/<id>`` cannot put
    another group's file in this group's prompt or take this group's write.
    None for an unusable id or no workspace.
    """
    from .skills._loader import contained_group_dir  # noqa: PLC0415 - import cycle

    if not config.has_workspace:
        return None
    return contained_group_dir(_get_mount_path(config, GROUP_BASE), group_id)


def _group_heading(display_name: str, group_id: str) -> str:
    """One line, and nothing that closes the seed's HTML comment."""
    name = " ".join(str(display_name or "").split())
    while "--" in name:
        name = name.replace("--", "-")
    return name or group_id


def ensure_group_directories(
    config: "Config", group_id: str, *, display_name: str = "",
) -> bool:
    """Create ``Groups/{group_id}/memories/`` and seed ``GROUP.md`` once.

    The seed carries the charter (groups spec D3) and is created with
    ``create_file_if_absent``, so an existing file — or anything planted at the
    name — is never overwritten. Mount only: the bind and the read both need
    the mount, so a deployment without one has no group directory. Never
    raises; False when nothing usable could be made.
    """
    group_dir = _contained_group_dir(config, group_id)
    if group_dir is None:
        if config.has_workspace:
            logger.warning(
                "group_dir_refused group=%r reason=group_dir_outside_group_root",
                group_id,
            )
        return False
    try:
        # Never recreate a missing workspace when its storage is unavailable.
        _get_mount_path(config, GROUP_BASE).mkdir(exist_ok=True)
        group_dir.mkdir(exist_ok=True)
        (group_dir / "memories").mkdir(exist_ok=True)
    except OSError as e:
        logger.warning("group_dir_create_failed group=%s errno=%s", group_id, e.errno)
        return False
    if _contained_group_dir(config, group_id) != group_dir:
        return False
    create_file_if_absent(
        group_dir / "GROUP.md",
        GROUP_MEMORY_TEMPLATE.format(name=_group_heading(display_name, group_id)),
    )
    return True


def _open_group_dir(config: "Config", group_id: str) -> tuple[int | None, str | None]:
    from .db import is_valid_group_id
    from .skills._loader import open_overlay_dir

    if not config.has_workspace:
        return None, "storage_unavailable"
    if not is_valid_group_id(group_id):
        return None, "group_dir_outside_group_root"
    try:
        fd = open_overlay_dir(_get_mount_path(config, "/"), "Groups", group_id,
                              raise_errors=True)
    except OSError as exc:
        import errno
        reason = "group_dir_outside_group_root" if exc.errno in {errno.ELOOP, errno.ENOTDIR} else "storage_unavailable"
        return None, reason
    return (fd, None) if fd is not None else (None, "unsafe_directory")


def read_group_memory_result(config: "Config", group_id: str) -> dict:
    """A confirmed missing leaf, readable UTF-8, or a bounded refusal reason."""
    from .skills._loader import OVERLAY_NOT_UTF8, read_overlay_bytes

    fd, reason = _open_group_dir(config, group_id)
    if fd is not None:
        try:
            data, reason, size = read_overlay_bytes(
                Path("GROUP.md"), max_bytes=USER_CONFIG_READ_CAP_BYTES, dir_fd=fd)
        finally:
            os.close(fd)
        if reason is None:
            if size is None:
                return {"status": "missing"}
            try:
                content = data.decode("utf-8")
            except UnicodeDecodeError:
                reason = OVERLAY_NOT_UTF8
            else:
                if size > GROUP_MEMORY_SOFT_LIMIT_BYTES:
                    logger.warning("group_memory_large group=%s bytes=%d soft_limit=%d",
                                   group_id, size, GROUP_MEMORY_SOFT_LIMIT_BYTES)
                return {"status": "readable", "content": content}
    logger.warning("group_memory_read_refused group=%r reason=%s", group_id, reason)
    return {"status": "refused", "reason": reason}


def read_group_memory(config: "Config", group_id: str) -> str | None:
    """Prompt compatibility: skip absent, refused and blank notebooks."""
    result = read_group_memory_result(config, group_id)
    content = result.get("content")
    return content if content and content.strip() else None


def write_group_memory(config: "Config", group_id: str, content: str) -> bool:
    """Replace through a validated directory descriptor, refusing unsafe leaves."""
    fd, reason = _open_group_dir(config, group_id)
    if fd is None:
        logger.warning("group_memory_write_refused group=%r reason=%s", group_id, reason)
        return False
    try:
        return write_regular_file(Path("GROUP.md"), content, dir_fd=fd)
    finally:
        os.close(fd)


# =============================================================================
# My notes: one member's private notes about one room (ISSUE-608)
# =============================================================================

#: The cap on a room's CHANNEL.md and on a member's notes about a room, as the
#: web panes save them: prompt text a person writes by hand, so far above any
#: standing instruction and far below a pasted corpus.
NOTES_MAX_BYTES = 256 * 1024

ROOM_NOTES_DIR = "rooms"


def _room_notes_dir(config: "Config", user_id: str) -> Path | None:
    """``{bot_dir}/config/rooms`` resolved under the user's own root, or None.

    ``rooms/`` is an entry in a directory the user's sandbox writes, so it is
    contained the way ``config/`` itself is rather than trusted by name.
    """
    config_dir = resolve_user_config_dir(config, user_id)
    if config_dir is None:
        return None
    return _contained_under_user_root(config, user_id, config_dir / ROOM_NOTES_DIR)


def room_notes_path(config: "Config", user_id: str, token: str) -> Path | None:
    """Where ``user_id``'s notes about room ``token`` live, or None on refusal.

    ``{mount}/Users/{user}/{bot_dir}/config/rooms/{token}.md``: under
    ``config/``, so the memory refusals in ``sandbox.host_paths`` cover it.
    """
    try:
        validate_conversation_token(token)
    except ValueError:
        return None
    notes_dir = _room_notes_dir(config, user_id)
    if notes_dir is None:
        return None
    return notes_dir / f"{token}.md"


def read_room_notes(config: "Config", user_id: str, token: str) -> str | None:
    """The user's notes about a room, or None when absent or blank.

    Tried under the canonical token first and then its live aliases, and only
    a missing file falls through, as ``read_channel_memory`` does. Never raises.
    """
    try:
        tokens = channel_memory_tokens(config, token)
    except ValueError:
        return None
    for candidate in tokens:
        path = room_notes_path(config, user_id, candidate)
        if path is None:
            return None
        # Through the directory's descriptor, never the path (ISSUE-981).
        dir_fd, absent = _walk_user_config_dir(config, user_id, below=(ROOM_NOTES_DIR,))
        if dir_fd is None:
            if absent:
                continue
            return None
        try:
            try:
                os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                return None
            content, reason = read_regular_file(
                Path(path.name), max_bytes=NOTES_MAX_BYTES, dir_fd=dir_fd,
            )
        finally:
            os.close(dir_fd)
        if reason is not None:
            logger.warning("room_notes_read_refused user=%s token=%s reason=%s",
                           user_id, candidate, reason)
            return None
        return content if content and content.strip() else None
    return None


def write_room_notes(config: "Config", user_id: str, token: str, text: str) -> bool:
    """Replace the user's notes about a room (canonical token only).

    The caller holds ``memory_md_lock`` on the path. False on refusal or
    failure, never an exception.
    """
    path = room_notes_path(config, user_id, token)
    if path is None:
        return False
    # Made and written through one descriptor walked from the user's root,
    # never by the path (ISSUE-981).
    dir_fd, _absent = _walk_user_config_dir(
        config, user_id, create=True, below=(ROOM_NOTES_DIR,),
    )
    if dir_fd is None:
        logger.warning("room_notes_write_failed user=%s reason=dir_not_openable", user_id)
        return False
    try:
        return write_regular_file(Path(path.name), text, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def room_notes_tokens(config: "Config", user_id: str) -> set[str]:
    """The tokens ``user_id`` has a non-empty notes file for, as named on disk.

    Names only: a file the listing finds is read through ``read_room_notes``
    before anything shows it. Never raises; an unreadable directory is empty.
    """
    if _room_notes_dir(config, user_id) is None:
        return set()
    found: set[str] = set()
    dir_fd, _absent = _walk_user_config_dir(config, user_id, below=(ROOM_NOTES_DIR,))
    if dir_fd is None:
        return set()
    try:
        with os.scandir(dir_fd) as entries:
            names = [entry.name for entry in entries]
        for name in names:
            if not name.endswith(".md"):
                continue
            token = name[:-3]
            if not _TOKEN_PATTERN.match(token):
                continue
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                found.add(token)
    except OSError:
        return set()
    finally:
        os.close(dir_fd)
    return found


def delete_room_notes_for(config: "Config", user_ids, token: str, *, aliases=()) -> None:
    """Remove every listed user's notes about a deleted room. Best effort.

    ``aliases`` are the room's earlier tokens, which ``read_room_notes`` falls
    back to; the caller reads them before the room's rows go.

    The directory is opened component by component with ``O_NOFOLLOW`` and the
    leaf unlinked relative to that fd, because this runs once per member and a
    link planted at ``config`` or ``rooms`` must not land the unlink anywhere
    else (the residual ``remove_regular_file`` names for a by-name unlink).
    """
    from .skills._loader import open_overlay_dir  # noqa: PLC0415 - import cycle

    if not config.has_workspace:
        return
    leaves = []
    for name in [token, *aliases]:
        try:
            validate_conversation_token(name)
        except ValueError:
            continue
        if f"{name}.md" not in leaves:
            leaves.append(f"{name}.md")
    for user_id in user_ids:
        if not is_scopable_user_id(user_id):
            continue
        user_root = _get_mount_path(config, f"Users/{user_id}")
        fd = open_overlay_dir(user_root, config.bot_dir_name, "config", ROOM_NOTES_DIR)
        if fd is None:
            continue
        try:
            for leaf in leaves:
                _unlink_regular_at(fd, leaf, user_id)
        finally:
            os.close(fd)


def _unlink_regular_at(dir_fd: int, leaf: str, user_id: str) -> None:
    try:
        st = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            logger.warning("room_notes_delete_refused user=%s reason=not_a_regular_file",
                           user_id)
            return
        os.unlink(leaf, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning("room_notes_delete_failed user=%s errno=%s", user_id, e.errno)


# =============================================================================
# Nextcloud OCS sharing functions
# =============================================================================


def share_folder_with_user(config: "Config", folder_path: str, user_id: str) -> bool:
    """
    Share a folder with a Nextcloud user via the OCS Sharing API.

    Creates a user share (shareType=0) with full permissions (read+write).
    Idempotent: checks existing shares first.

    Delegates to nextcloud_client.ocs_share_folder.
    """
    from istota.nextcloud.compat import ocs_share_folder
    return ocs_share_folder(config, folder_path, user_id)
