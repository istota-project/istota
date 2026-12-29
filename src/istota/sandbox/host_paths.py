"""Host-path allowlist shared by the skill CLIs that take one.

A skill CLI does not run in the sandbox. The proxy spawns it host-side, with
the daemon's filesystem view, precisely so it can reach the databases the model
cannot. That makes any verb accepting a *host* path an arbitrary-file read or
write unless it is scoped — and the model chooses the path.

There are two allowlists here, for two kinds of path.

``resolve_host_path`` scopes a path inside the caller's own workspace against
the mount roots below.

**Who the consumers are is not written down here, and that is the point.** It
used to be, as a hand-maintained sentence naming three of them — and a
hand-maintained list goes stale in silence, so by the time anyone walked the
tree three write verbs and a read were outside it and sixteen path arguments
went through no allowlist at all (ISSUE-447). The disposition now lives on each
argument, as a stamp ``skills/_hostpath.host_path`` applies and
``skills/_cli.parse_and_resolve`` reads back at the parse, so an argument that
is declared is enforced. ``tests/test_skill_host_paths_coverage.py`` walks
every skill's parser — argparse and Click both — and fails by name on one that
carries no disposition, which is what makes it an enumeration nobody maintains.

``resolve_under_repos`` scopes a *worktree* against ``DEVELOPER_REPOS_DIR``,
which is somewhere else entirely and is bound into the sandbox only for a user who may
develop.
Its consumer is the ``code_review`` CLI. The two live in one module so neither
the roots nor the error convention can drift apart, but they are separate
allowlists and a path admitted by one is not admitted by the other.

The rule lives here rather than in any skill: a leaf module importing the
stdlib and ``user_scope`` and nothing else, so a skill subprocess can reach it
without dragging in the framework.

**The roots mirror what the sandbox binds, per user.** `NEXTCLOUD_MOUNT_PATH`
is deliberately the *shared* mount root for everyone — every consumer builds
`$NEXTCLOUD_MOUNT_PATH/Users/<uid>/…` itself, and per-user isolation comes from
`build_bwrap_cmd` binding only the caller's own subtree plus each CLI
self-scoping by `ISTOTA_USER_ID`. A host-side path argument does neither, so
taking the mount root as a root would hand back any other user's workspace
through `kv get`. The roots here are therefore the same three the sandbox
binds: the task's deferred dir, `{mount}/Users/{ISTOTA_USER_ID}`, and the
task's own `{mount}/Channels/{ISTOTA_CONVERSATION_TOKEN}` — plus, for reads
only, the copies of the task's own attachments in its control directory
(`ISTOTA_ATTACHMENTS_DIR`), which the sandbox binds read-only. Never the flat
`{mount}/Talk`, which holds every conversation's files (ISSUE-880). With no
`ISTOTA_USER_ID` in the environment the mount contributes nothing; the
deferred dir stands alone. An `ISTOTA_USER_ID` that is set but does not name a
child of `{mount}/Users` costs that one root and no other — the channel root
is scoped by the conversation token, not by the user id — because the
collapsed join is `{mount}/Users`, every user's directory at once
(ISSUE-402).

`DEVELOPER_REPOS_DIR` is scoped the same way, and it did not used to be. It
named the whole of `developer.repos_dir`, one tree shared by every admin, so
`code_review --worktree <another admin's checkout>` passed containment and came
back as reviewer-prompt text. The variable is now the caller's own subtree and
`developer_repos_root` re-derives that scope from `ISTOTA_USER_ID` rather than
trusting it.

**Validation is not an open.** The returned name carries the scope decision, but every component can change afterwards. Consumers use `open_resolved`, `read_resolved`, `read_resolved_text` or `write_resolved`: they walk the absolute name from the filesystem root with no links followed, and use the opened descriptor. A consumer that requires a pathname gets a private copy through `stage_resolved`. These operations do not grant access; the caller must still validate the name against its own roots.

**One rule, two derivations.** The containment rule itself is
``path_under_roots`` plus ``resolve_in_roots``, and the roots it works against
are built in exactly one place, ``workspace_roots``. What varies is where the
ingredients come from. A skill CLI reads them out of its own environment
(``env_host_roots``, and ``resolve_host_path`` on top of it), because the proxy
sets them per task. The daemon has no such environment — a deferred op is
replayed and a held draft released long after the task that wrote them is over
— so ``scheduler_deferred`` and ``outbound_drafts`` pass the mount and the user
id explicitly and ask ``path_under_roots`` directly. Four separately written
copies of this rule stood in the tree before ISSUE-447, and they had drifted in
their roots, in their symlink handling and in whether the conversation token
was guarded.

Unifying the *implementation* is not unifying the *roots*, and the difference
is deliberate. The deferred replay has no conversation token and no
attachments root; a draft is confined to its owner's workspace alone. Each
caller states its own root set at its own call site, which is why the
attachments directory is opt-in rather
than implied by ``writable``: a read whose bytes leave the task is not the same
question as a read whose bytes stay in it.
"""

import errno
import os
import stat
import shutil
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path

from .confined import (  # noqa: F401 - NotRegularFile is what open_resolved raises
    NotRegularFile, open_dir, open_or_create_dirs, open_regular, valid_parts,
)
from .user_scope import ROOM_NOTES_WITHHELD, is_within, scoped_user_dir


def workspace_roots(
    *,
    mount: Path | str | None,
    user_id: object,
    deferred_dir: Path | str | None = None,
    conversation_token: str | None = None,
    writable: bool = False,
    attachments_dir: Path | str | None = None,
    own_workspace: bool = True,
) -> list[Path]:
    """The roots one caller may operate inside, derived from explicit values.

    ``own_workspace=False`` drops ``{mount}/Users/{user_id}`` and keeps the
    rest: a shared room that withholds ``files`` binds no workspace, and a
    host-side CLI must not reach what the sandbox does not.

    The single derivation. Every consumer of this module gets its root list
    from here — the skill CLIs through `env_host_roots`, the daemon-side
    callers by passing the mount and the user id they already hold. Before
    ISSUE-447 four separately written copies of this derivation stood in the
    tree and disagreed about three separate things.

    **Each ingredient is optional and each is dropped rather than widened.**
    `{mount}/Users/{user_id}` goes through `scoped_user_dir`, so a `.`, a
    `..`, an absolute or a nested user id costs that one root instead of
    collapsing it to `{mount}/Users` — every user's directory at once
    (ISSUE-402). The conversation token goes through it too, under
    `Channels/`, the rule the channel bind uses (#979). An *absent* user id
    is different from an unscopable one and contributes nothing from the
    mount at all: without an identity there is no per-user subtree, and the
    channel root would then be the only thing standing between the caller and
    a directory it has no claim to.

    **`attachments_dir` is opt-in rather than implied by `writable`.** It is
    the task's own attachment copies, bound read-only, and a task may read one
    into its own reasoning. Whether those bytes may then *leave* the task — be
    mailed out, or indexed into something later searchable — is a different
    question, and the caller is the only one that knows the answer. A writable
    call never gets it. It replaced `{mount}/Talk`, which held every
    conversation's attachments (ISSUE-880).

    **The user id is passed to `scoped_user_dir` exactly as given, and in
    particular is not stripped.** `is_scopable_user_id` refuses surrounding
    whitespace by name, because `{mount}/Users/ alice` is what the sandbox
    would bind while a stripping allowlist admitted `{mount}/Users/alice` —
    two directories for one task, and the second is somebody else's. Stripping
    here would have put that disagreement between this function and
    `Config.workspace_root`, which asks the same question of the same value
    and does not strip. The environment readers strip their *own* variables
    before calling in, which is where that normalisation has always lived and
    where it changes nothing.

    Returns `[]` when nothing resolves. An empty allowlist means refuse
    everything; `resolve_in_roots` and `path_under_roots` both read it that way.
    """
    roots: list[Path] = []

    if deferred_dir:
        try:
            roots.append(Path(deferred_dir).resolve())
        except OSError:
            pass

    if not mount or not user_id:
        return roots
    try:
        mount_path = Path(mount).resolve()
    except (OSError, TypeError, ValueError):
        return roots

    own = scoped_user_dir(mount_path / "Users", user_id) if own_workspace else None
    if own is not None:
        roots.append(own)

    token = conversation_token.strip() if isinstance(conversation_token, str) else ""
    channel = scoped_user_dir(mount_path / "Channels", token) if token else None
    if channel is not None:
        roots.append(channel)

    if attachments_dir and not writable:
        try:
            roots.append(Path(attachments_dir).resolve())
        except (OSError, TypeError, ValueError):
            pass
    return roots


def user_workspace_root() -> Path | None:
    """`{ISTOTA_WORKSPACE_PATH}/Users/{ISTOTA_USER_ID}`, or None.

    The one root a skill CLI can *derive a destination inside* rather than
    merely validate one against, which is why it is a function of its own
    rather than `allowed_host_roots()[n]`: that list is ordered by how the
    roots were added, its first entry is usually the task's deferred dir — a
    temp directory nothing serves and the scheduler sweeps — and a caller
    picking an element out of it would be choosing a destination by list
    position. `browse screenshot` needs this one specifically, because the
    file it writes has to be somewhere the task can read back *and*
    `/chat/files` can serve, and only the workspace is both.

    Derived by asking `workspace_roots` for that one ingredient and nothing
    else — one derivation, so a default destination cannot land somewhere the
    allowlist would then refuse, or (worse) somewhere it would not. The
    indexing is safe here and is not the list-position choice warned against
    above: the call requests exactly one root, so the list is empty or has one
    element. None when either variable is unset or blank, and None when the
    user id does not name a child of `{mount}/Users`: the collapsed join is
    `{mount}/Users` itself, every user's directory at once (ISSUE-402).
    """
    workspace = os.environ.get("ISTOTA_WORKSPACE_PATH", "").strip()
    legacy_workspace = os.environ.get("NEXTCLOUD_MOUNT_PATH", "").strip()
    own = workspace_roots(
        mount=workspace or legacy_workspace or None,
        user_id=os.environ.get("ISTOTA_USER_ID", "").strip(),
        own_workspace=not _files_withheld(),
    )
    return own[0] if own else None


#: Set by `task_env` in the proxy's base env for a shared-room task, naming
#: what the room withholds. Never in the model's env; the proxy is its only
#: route to a skill CLI.
WITHHELD_SCOPES_VAR = "ISTOTA_WITHHELD_SCOPES"

#: Set by `task_env` in the proxy's base env beside the withheld scopes: who
#: wrote this turn, as `rooms.scopes.turn_author` answers it (`own`, `guest` or
#: `correspondent`). Never in the model's env, for the reason above.
TURN_AUTHOR_VAR = "ISTOTA_TURN_AUTHOR"

#: Set by `task_env`: the task's own attachment copies, under its control
#: directory (`executor.stage_attachments`), a read-only root (ISSUE-880).
ATTACHMENTS_DIR_VAR = "ISTOTA_ATTACHMENTS_DIR"

#: Set by `task_env` in the proxy's base env, naming the task's resolved group
#: set (`room_scopes.task_group_ids`), comma-separated. `kv --group` refuses a
#: group not named here (multiplayer D21); absent means none. Never in the
#: model's env, for the reason above.
TASK_GROUPS_VAR = "ISTOTA_TASK_GROUPS"


#: Set by `task_env` in the proxy's base env beside `TASK_GROUPS_VAR`: the
#: groups of that set the task may read and not write
#: (`groups.system.task_read_only_groups`), comma-separated.
READ_ONLY_GROUPS_VAR = "ISTOTA_READ_ONLY_GROUPS"


def _withheld_from_env() -> set[str]:
    raw = os.environ.get(WITHHELD_SCOPES_VAR, "")
    return {part.strip() for part in raw.split(",") if part.strip()}


def _files_withheld() -> bool:
    return "files" in _withheld_from_env()


def memory_dir_parts(bot_dir_name: str) -> list[tuple[str, ...]]:
    """Where the ``memory`` scope lives inside a user's workspace, relative to it.

    ``memories/`` (dated memories), and under the bot directory ``config/``
    (``USER.md`` and the per-skill overlays) and ``playbooks/``. The one list
    the host-path refusal below and the nextcloud skill's WebDAV refusal both
    read. The bot entries are dropped for a bot directory
    name that is not a single path component.
    """
    parts: list[tuple[str, ...]] = [("memories",)]
    bot = (bot_dir_name or "").strip()
    if bot and "/" not in bot and bot not in (".", ".."):
        parts += [(bot, "config"), (bot, "playbooks")]
    return parts


def withheld_from_env() -> frozenset[str]:
    """The scopes the proxy says the calling task's room withholds."""
    return frozenset(_withheld_from_env())


def memory_refusal(resolved: Path) -> str | None:
    """A refusal when ``resolved`` is the user's memory and the room withholds it.

    Since ISSUE-576 anything withheld is every scope, ``files`` included,
    which already drops the workspace root; this stays as the narrower
    refusal should the two ever be withheld apart. None when nothing is
    refused.
    """
    if "memory" not in _withheld_from_env():
        return None
    own = user_workspace_root()
    if own is None:
        return None
    denied = [
        own.joinpath(*parts)
        for parts in memory_dir_parts(os.environ.get("ISTOTA_BOT_DIR_NAME", ""))
    ]
    if path_under_roots(resolved, denied):
        return (
            f"Refusing {resolved}: this room withholds your memory, and the "
            "path is in it."
        )
    return None


def env_host_roots(
    *, writable: bool = False, attachments: bool = True, channel: bool = True,
) -> list[Path]:
    """`workspace_roots` for a skill CLI, from the environment the proxy set.

    The four variables are the ones `build_task_runtime` exports per task, and
    they are the reason this is a separate entry point rather than a default:
    the daemon has none of them set, so a daemon-side caller reading them would
    silently get an empty allowlist (or, worse, another task's).

    `attachments=False` and `channel=False` together are for a read whose bytes leave
    the task — see `workspace_roots` for why that is the caller's question and
    not this module's. They are two switches rather than one because the two
    roots are shared in different ways and a future caller may well want one
    and not the other; what they never drop is the deferred directory, which
    is the task's own and is a root on a deployment with no mount at all.
    """
    workspace = os.environ.get("ISTOTA_WORKSPACE_PATH", "").strip()
    legacy_workspace = os.environ.get("NEXTCLOUD_MOUNT_PATH", "").strip()
    return workspace_roots(
        mount=workspace or legacy_workspace or None,
        user_id=os.environ.get("ISTOTA_USER_ID", "").strip(),
        deferred_dir=os.environ.get("ISTOTA_DEFERRED_DIR", "").strip() or None,
        conversation_token=(
            os.environ.get("ISTOTA_CONVERSATION_TOKEN", "").strip()
            if channel and ROOM_NOTES_WITHHELD not in _withheld_from_env()
            else ""
        ),
        writable=writable,
        attachments_dir=(
            os.environ.get(ATTACHMENTS_DIR_VAR, "").strip() or None
        ) if attachments else None,
        own_workspace=not _files_withheld(),
    )


def allowed_host_roots(*, writable: bool = False) -> list[Path]:
    """Host directories a skill CLI may read from (or write to).

    Deprecated alias for `env_host_roots`, kept for the call sites outside this
    module that still name it. Prefer `env_host_roots` in new code, and
    `workspace_roots` wherever the caller can state its own ingredients.
    """
    return env_host_roots(writable=writable)


def resolve_host_path(
    path: Path, *, writable: bool, operation: str,
) -> tuple[Path | None, str | None]:
    """Validate `path` against the skill CLI's own allowlist.

    `resolve_in_roots` over `env_host_roots`. Returns `(resolved, None)` on
    success or `(None, error)` on refusal. **Use the returned path**, not the
    one passed in — see the module docstring.

    `writable=False` means an existing source to read; `writable=True` means a
    destination that need not exist yet.
    """
    resolved, error = resolve_in_roots(
        path, env_host_roots(writable=writable),
        writable=writable, operation=operation,
    )
    if resolved is not None:
        refusal = memory_refusal(resolved)
        if refusal is not None:
            return None, refusal
    return resolved, error


def resolve_in_roots(
    path: Path, roots: Sequence[Path], *, writable: bool, operation: str,
) -> tuple[Path | None, str | None]:
    """The containment rule itself, against roots the caller derived.

    **It never touches the filesystem except to read it.** An earlier version
    created the destination's parent here, which made answering "may this path
    be used" a mutation — and once resolution moves to parse time that side
    effect fires before dispatch on every write argument, so a verb refusing
    for an unrelated reason would leave a tree behind on every invocation.
    `write_resolved` ensures the parent instead, where the write happens.
    """
    if not roots:
        # No allowlist resolvable — a CLI smoke test outside the executor, or a
        # misconfigured deployment. Refuse rather than silently widening the
        # boundary to the whole filesystem.
        return None, (
            f"No allowed host roots configured (ISTOTA_DEFERRED_DIR / "
            f"NEXTCLOUD_MOUNT_PATH + ISTOTA_USER_ID unset). {operation} refused."
        )

    try:
        if not writable:
            if path.is_symlink():
                return None, f"Refusing host-side symlink: {path}"
            if not path.exists():
                return None, f"Path not found: {path}"
            resolved = path.resolve(strict=True)
        else:
            # A destination need not exist yet, so anchor on the parent.
            parent = path.parent
            if parent.is_symlink():
                return None, f"Refusing host-side symlink on dest parent: {parent}"
            resolved_parent = parent.resolve()
            if not path_under_roots(resolved_parent, roots):
                return None, _outside(resolved_parent)
            # `path_under_roots` is lexical, and the join below makes a
            # `..` leaf reachable: the parent is resolved, so a `..` anywhere
            # above the last component is collapsed and caught, but
            # `{root}/..` passes `relative_to` and names the root's parent.
            # Today the kernel refuses it with EISDIR at the open; a boundary
            # should not rest on that.
            if path.name in ("", ".", ".."):
                return None, f"Not a file name: {path}"
            resolved = resolved_parent / path.name
            # The leaf, and it is not covered by anything above. The parent is
            # resolved and contained, so `resolved` is inside a root *as a
            # name* — but a symlink standing at that name is not resolved by
            # the join, and every writer here opens by name: `cp-out` does
            # `dest.write_bytes`, `export-opml` hands the path to a CLI that
            # opens it. Both follow the link and land wherever it points, with
            # containment already reported as passed. The tree is bound
            # read-write into the sandbox, so such a link is model-plantable.
            # Refusing it does not make the later open atomic — a caller that
            # opens the result should still pass `O_NOFOLLOW`, which is what
            # the module docstring means by the window path validation cannot
            # close on its own — but it is what turns "wrote outside the
            # allowlist" into a race rather than a one-liner.
            if resolved.is_symlink():
                return None, f"Refusing host-side symlink as destination: {resolved}"
    except OSError as e:
        return None, f"Path resolution failed: {e}"

    if not path_under_roots(resolved, roots):
        return None, _outside(resolved)
    return resolved, None


def _absolute_parts(path: str | Path) -> tuple[Path, tuple[str, ...]]:
    # Do not resolve again: the no-follow walk must see every component.
    path = Path(path)
    if not path.is_absolute() or not valid_parts(path.parts[1:]):
        raise OSError(errno.EINVAL, "expected an absolute resolved file path")
    return Path(path.anchor), path.parts[1:]


def open_resolved(path: str | Path) -> int:
    """Open an authorized absolute path without following any component links.

    Scope checks remain the caller's responsibility. The filesystem root
    anchors the walk because validation already returned a resolved name.
    The caller owns the returned regular-file descriptor. A refusal is an
    ``OSError`` carrying its errno and ``strerror``: ``NotRegularFile`` when
    the leaf opened and is not a regular file, the failed open's own error
    otherwise.
    """
    anchor, parts = _absolute_parts(path)
    fd = open_regular(anchor, parts, raise_errors=True)
    if fd is None:
        raise OSError(errno.EINVAL, "could not open the file")
    return fd


def read_resolved(path: str | Path) -> bytes:
    with os.fdopen(open_resolved(path), "rb") as handle:
        return handle.read()


def read_resolved_text(
    path: str | Path, *, encoding: str = "utf-8", errors: str = "strict",
) -> str:
    with os.fdopen(open_resolved(path), encoding=encoding, errors=errors) as handle:
        return handle.read()


def mkdir_resolved(path: str | Path) -> None:
    """Create an authorized directory without following component links."""
    anchor, parts = _absolute_parts(path)
    os.close(open_or_create_dirs(anchor, parts))


@contextmanager
def skill_file_env(env: dict[str, str]):
    """Give one host skill invocation private staging, reaped by its parent."""
    with tempfile.TemporaryDirectory(prefix="istota-skill-files-") as directory:
        yield {**env, "ISTOTA_HOST_FILES_DIR": directory}


@contextmanager
def stage_resolved(
    path: str | Path, *, readonly: bool = False, parent: str | Path | None = None,
):
    """A private copy for a consumer that only accepts a pathname.

    The copy goes under `parent` when given, else `$ISTOTA_HOST_FILES_DIR`.
    """
    if parent is None:
        parent = os.environ.get("ISTOTA_HOST_FILES_DIR")
    with os.fdopen(open_resolved(path), "rb") as source:
        with tempfile.TemporaryDirectory(prefix="istota-host-file-", dir=parent) as directory:
            staged = Path(directory) / Path(path).name
            with staged.open("xb") as target:
                shutil.copyfileobj(source, target)
            if readonly:
                staged.chmod(0o400)
                Path(directory).chmod(0o500)
            try:
                yield staged
            finally:
                if readonly:
                    Path(directory).chmod(0o700)


def write_resolved(path: Path, data: bytes, *, exclusive: bool = False) -> None:
    """Write an authorized destination through a no-follow parent descriptor."""
    anchor, parts = _absolute_parts(path)
    if not parts:
        raise OSError("Expected a file name")
    parent_fd = open_or_create_dirs(anchor, parts[:-1])
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        if exclusive:
            flags |= os.O_EXCL
        fd = os.open(parts[-1], flags, 0o666, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Destination is not a regular file")
        os.ftruncate(fd, 0)
        handle = os.fdopen(fd, "wb")
    except BaseException:
        # Only this call. Past it the descriptor belongs to `handle`, and
        # closing it a second time would close whatever number was reused.
        os.close(fd)
        raise
    with handle:
        handle.write(data)


def validate_host_path(
    path: Path, *, must_exist: bool, operation: str,
) -> str | None:
    """Error-only wrapper for callers that don't need the resolved path.

    Prefer `resolve_host_path`: reading the unresolved path reopens the symlink
    window this check exists to close.
    """
    _, err = resolve_host_path(path, writable=not must_exist, operation=operation)
    return err


def developer_repos_root() -> Path | None:
    """The calling task's own subtree of the developer repos tree, or None.

    Separate from `allowed_host_roots` on purpose. The mount roots scope a path
    the model names inside its own workspace; this scopes a *worktree* the model
    names, which lives somewhere else entirely. Mixing the two would let a
    review read the user's workspace and a `kv --value-file` read a checkout.

    **The root is one user's subtree, and that is checked here rather than
    assumed.** `developer.repos_dir` is a root of per-user subtrees; the
    developer skill's `setup_env` derives `DEVELOPER_REPOS_DIR` as
    `{repos_dir}/{ISTOTA_USER_ID}` and `build_bwrap_cmd` binds the same path.
    While the variable named the shared root, `resolve_under_repos` admitted
    another admin's checkout — and that path runs *host-side*, outside the
    sandbox, so none of the bwrap-side scoping reached it. Re-deriving the
    scope from `ISTOTA_USER_ID` is what the rest of this module does with the
    mount root, and it means a variable that regresses to the shared root is
    refused here instead of quietly widening containment to every user's tree.

    Two checks, mirroring `executor.get_user_repos_dir`. The name as written
    must be the user id, which refuses a root one level too high or one naming
    somebody else; and the resolved path must equal the resolved *parent* plus
    that name, which refuses a symlink standing where the subtree should be.
    The tree was bound read-write and shared for as long as the old layout
    stood, so such a link is model-plantable rather than hypothetical. The
    second is deliberately not a second `.name` test — a planted link would be
    named for its victim, so `{repos_dir}/alice -> /anywhere/alice` resolves to
    a name that still passes one.

    **What it does not check** is that the parent is `developer.repos_dir`, so
    `/anywhere/at/all/alice` passes. It cannot: this is a stdlib-only leaf with
    no access to the loaded config, which is why `executor.get_user_repos_dir`
    — which does know the configured root — is the seam that spells the whole
    equality out. Read `{repos_dir}/{ISTOTA_USER_ID}` above as the shape this
    checks *against*, not as an equality enforced here.

    One consequence is worth naming because it looks like a bug and is not
    fixable from here: where the user id happens to equal the last component of
    `developer.repos_dir` (`repos_dir = /srv/dev`, user `dev`), the shared root
    and that user's subtree are indistinguishable to this function and the
    shared root is accepted. `/srv/dev` is a legitimate per-user root for `dev`
    under `repos_dir = /srv`, and nothing in the environment says which. The
    boundary against that is upstream, where the value is derived. Nothing
    reaches this today that could steer it: the variable is daemon-set and is
    never model-supplied.

    None when the variable is unset or blank, when `ISTOTA_USER_ID` is unset or
    blank, or when either check fails. Refusing is this module's posture for a
    root it cannot resolve, and an unscoped root is one it cannot resolve.

    **This resolves the root; it does not decide who may use it.** A non-`None`
    return says nothing about authorization; the `is_admin` check belongs to the
    calling CLI.
    """
    raw = os.environ.get("DEVELOPER_REPOS_DIR", "").strip()
    if not raw:
        return None
    user_id = os.environ.get("ISTOTA_USER_ID", "").strip()
    if not user_id:
        return None
    try:
        root = Path(raw).resolve()
    except (OSError, ValueError):
        return None

    # A relative value would anchor on wherever the CLI happened to be started,
    # which is not a boundary anyone chose.
    if not Path(raw).is_absolute():
        return None
    # `/` passes every containment check there is. Refusing an unset variable
    # "rather than widening to the whole filesystem" and then accepting the one
    # value that widens to the whole filesystem is not a boundary. Two
    # components is the shallowest plausible real root (`/srv/alice`).
    if len(root.parts) < 3:
        return None
    # Two checks, and the second is structural rather than a second name
    # comparison. The name as written must be the user id — that refuses a root
    # one level too high, or one naming somebody else. Then the *resolved* path
    # must be the child that name denotes inside the resolved parent, which is
    # `executor.get_user_repos_dir`'s rule with the one term this module cannot
    # know (`developer.repos_dir`) replaced by the parent it was given. A
    # second `.name` test would not do: `{repos_dir}/alice -> /anywhere/alice`
    # resolves to a path whose name is still `alice`, and a planted link would
    # of course be named for its victim.
    #
    # Resolving the parent separately is what keeps a symlinked deployment root
    # (`/srv/repos` -> `/data/repos`) working: that link is above the user
    # component, so both sides resolve through it and agree.
    if Path(raw).name != user_id:
        return None
    try:
        if Path(raw).parent.resolve() / user_id != root:
            return None
    except (OSError, ValueError):
        return None
    return root


def resolve_under_repos(path: str | Path) -> tuple[Path | None, str | None]:
    """Validate a worktree directory against the caller's own repos subtree.

    The root is whatever `developer_repos_root` returns, which is
    `{developer.repos_dir}/{ISTOTA_USER_ID}` — so another user's checkout is
    outside it and refused. Nothing in the body changed when the layout split;
    containment has always been against whatever that function answers, which
    is why the fix belongs there and not here.

    Returns `(resolved, None)` on success or `(None, error)` on refusal, the
    same shape as `resolve_host_path` — one module, one error convention, and
    the caller has to turn the failure into a JSON envelope either way.

    **The symlink rule differs from `resolve_host_path`, deliberately.** That
    one refuses a symlinked argument outright. This one follows links and then
    checks containment, because a worktree is legitimately reached through one
    and refusing would break ordinary layouts. A link that stays inside the root
    is therefore accepted; one that leaves it resolves outside and is refused.
    Following is what catches the escape, so it has to happen before the check.

    **Use the returned path**, and do not re-walk the argument — see the module
    docstring for what that does and does not guarantee.

    **Containment is not sufficient to make a git invocation on the result
    safe.** A path fully inside the root can still be a repository that runs
    code or reads outside it, because `repos_dir` is bound read-write into the
    sandbox and a repository's behaviour lives in files the model can write:

    - `.git/config` in a contained worktree can set `diff.external`,
      `core.fsmonitor` or a textconv filter, each of which makes `git diff`
      execute an arbitrary command as the daemon user.
    - A plain-directory argument makes git search *upward* for a repository, so
      it can operate on one above the root.
    - A `.git` file containing `gitdir: <outside>` redirects the repository out
      of the root while `rev-parse --show-toplevel` still reports the contained
      path.

    Callers must therefore neutralise repository-supplied configuration and
    confirm the resolved git directory, not just the worktree path. See the
    `code_review` CLI for the invocation that does this; do not call git on the
    result of this function without it.
    """
    root = developer_repos_root()
    if root is None:
        return None, (
            "No developer repos root resolved for this task, so no worktree "
            "path can be validated. DEVELOPER_REPOS_DIR must be set and must "
            "name this task's own subtree (ISTOTA_USER_ID). Refusing rather "
            "than widening to the whole filesystem."
        )

    # `Path("")` is `.`, which would resolve to wherever the daemon happens to
    # have been started. Refuse explicitly rather than letting the outcome
    # depend on the process CWD.
    if not isinstance(path, (str, os.PathLike)):
        # The contract is to return an error, never to raise. `Path(None)` is a
        # TypeError, and `args.worktree` is None whenever the flag is omitted.
        return None, f"Invalid worktree path of type {type(path).__name__}"

    raw = str(path).strip()
    if not raw:
        return None, "Empty worktree path"

    try:
        candidate = Path(raw)
        if not candidate.exists():
            return None, f"Path not found: {candidate}"
        resolved = candidate.resolve(strict=True)
        if not resolved.is_dir():
            return None, f"Not a directory: {resolved}"
    except (OSError, ValueError) as e:
        # ValueError covers an embedded NUL, which `exists()` raises rather than
        # returning False on some versions.
        return None, f"Path resolution failed: {e}"

    if not path_under_roots(resolved, [root]):
        return None, (
            f"Path {resolved} is outside the developer repos root ({root})"
        )
    return resolved, None


def owner_path_parts(path: str, user_id: str) -> list[str] | None:
    """The components of a mount-relative path below ``Users/{user_id}``, or None.

    For a path written into a user's own config file (CRON.md ``prompt_file``,
    HEARTBEAT.md ``file-watch``) that the daemon then opens host-side, with no
    task env to derive roots from (ISSUE-596). The form is the one those files
    have always used, ``/Users/<owner>/...`` with the leading slash optional,
    and the rule is lexical: the second component must be the owner's exact
    id, and no component may be empty, ``.``, ``..`` or carry a NUL. A ``..``
    that would land back inside the tree is refused too, since accepting it
    means resolving it. What this returns is meant for a walk that refuses a
    symlink at every component (``sandbox.confined.open_dir``), which is
    the half a lexical rule cannot cover.

    At least one component must remain, so ``/Users/<owner>`` alone is None.
    """
    if not isinstance(path, str) or not isinstance(user_id, str) or not user_id:
        return None
    parts = path.lstrip("/").split("/")
    if len(parts) < 3 or parts[0] != "Users" or parts[1] != user_id:
        return None
    rest = parts[2:]
    if not valid_parts(rest):
        return None
    return rest


def linked_resource_parts(workspace: Path, resource_path: object) -> tuple[str, ...] | None:
    """The components of a `folder` or `shared_file` resource below the workspace
    root, when no component is a link and the last is a directory or a regular
    file; otherwise None (ISSUE-782).

    A resource row names a path somebody else's tasks may control: the
    organizer writes `/Users/{owner}/shared/{item}`, and a task in that home can
    swap the item for a link to another user's directory. Resolving the path
    made the link's target the reader's root, so the walk refuses a link at
    every component, from the workspace root down, and callers open the
    resource by walking these parts from that same root again rather than by
    the name this returns.
    """
    if not isinstance(resource_path, str):
        return None
    parts = tuple(resource_path.strip("/").split("/"))
    if not valid_parts(parts):
        return None
    dir_fd = open_dir(workspace, *parts[:-1])
    if dir_fd is None:
        return None
    try:
        info = os.stat(parts[-1], dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        return None
    return parts


def path_under_roots(resolved: Path, roots: Sequence[Path]) -> bool:
    """Is `resolved` at or under one of `roots`?

    Lexical, so the caller resolves first — which every caller does, because a
    symlink out of the workspace is a child by name and elsewhere on disk.
    Keeping the resolution outside is what lets the daemon-side callers reuse
    this without also inheriting the skill CLIs' symlink *refusal*, which is a
    different rule and one of them (`outbound_drafts`) states its own version.

    An empty `roots` is False, never True. Refusing is this module's posture
    for an allowlist it could not build.

    The per-root test is `user_scope.is_within` and the *root set* stays a
    parameter, which is the whole shape of ISSUE-447: the deferred replay's
    roots carry no conversation token and no attachments root while a skill CLI's do,
    and one predicate over two root sets is not the same thing as one root set.
    """
    return any(is_within(resolved, root) for root in roots)


def _outside(resolved: Path) -> str:
    """The refusal, which deliberately does not enumerate the roots.

    Naming them tells a model that has just tried to read another user's
    directory what the other directories are called, and the refused path is
    already in the message.
    """
    return f"Path {resolved} is outside allowed roots"
