"""A cgroup v2 group per task, so one task's process tree cannot take the host.

``MemoryHigh=`` and ``CPUWeight=`` on the unit bound the *daemon*. They do
nothing about the case the 2026-08-20 outage was: a single task running a test
suite, an ``npm ci`` or a build, whose process tree walks the machine into a
global OOM and takes an unrelated victim with it. The bwrap sandbox gives that
tree filesystem and network isolation and no resource isolation at all.

This module is the enforcement point. It puts each task's subprocesses in
``<delegation root>/task-<id>/`` with ``memory.max``, ``memory.swap.max``,
``pids.max`` and ``cpu.max`` set, so a tree that overruns is OOM-killed *inside its own cgroup*:
one failed task instead of a host-wide event.

**Where the directory goes, and why not under the daemon's own cgroup.**
cgroup v2 forbids a non-root cgroup from both holding member processes and
enabling controllers for its children — the write to ``cgroup.subtree_control``
returns ``EBUSY``. So a ``task-<id>/`` made inside the cgroup the daemon sits
in would be created successfully and then contain no ``memory.max`` at all.
Stage 2's ``DelegateSubgroup=supervisor`` exists for this: systemd puts the
daemon in a ``supervisor/`` leaf, leaving the *unit* cgroup free to enable
controllers for its children. Task cgroups are therefore siblings of that leaf,
and :func:`resolve_root` walks up from ``/proc/self/cgroup`` to the
``.service``/``.scope`` component to find it.

**Fail open, but never fail silent.** A deployment that has not run the updated
unit file — no ``Delegate=``, no delegated subtree, an older systemd that
ignored ``DelegateSubgroup=`` — must keep working exactly as before. Every
function here returns quietly instead of raising, and :func:`create` returns
``None`` so the caller spawns as it always did. What it does not do is swallow
the difference: the reason is logged once per process, because "containment
never engaged" and "containment engaged" must not look alike in a log. That
distinction is the one the spec's own A6 notes were written to force.

The kernel is what proves the controller is there. On a real cgroup2fs the
interface files are made by the kernel and cannot be created by a writer, so a
``memory.max`` write that succeeds is evidence the memory controller is enabled
for this subtree, and one that fails is evidence it is not. There is no
separate probe, and no fixture can disagree with the host about it.

Roots are parameters, as in ``host_pressure``, so a test can point the whole
module at a tree under ``tmp_path``. A leaf (stdlib plus ``istota.lib.mountinfo``): no config import, no
logging of anything a caller did not pass in, and it never raises.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from istota.lib import mountinfo

__all__ = [
    "ROOT_ENV",
    "CgroupLimits",
    "cgroup2_mount_root",
    "create",
    "declared_root_problem",
    "destroy",
    "place",
    "placement",
    "probe",
    "read_events",
    "resolve_root",
    "sweep_stale",
    "verify_placement",
]

logger = logging.getLogger(__name__)

# cgroup v2 expresses `cpu.max` as "<quota_us> <period_us>". A 100 ms period is
# the kernel default and what every other writer of this file uses, so a
# percentage of one core is that many thousands of microseconds.
_CPU_PERIOD_US = 100_000

# How long `destroy` waits for the kernel to finish a `cgroup.kill` before it
# gives the directory up to the next startup sweep. Half a second, spent only
# on a cgroup that still held processes when the task ended.
_KILL_REAP_ATTEMPTS = 10
_KILL_REAP_INTERVAL_S = 0.05

# Warnings that describe the *deployment* rather than the task: the absence of
# a delegated subtree is one fact about the host, and logging it per task would
# print it every few minutes for the life of the daemon. Keyed so a genuinely
# different reason still gets through.
_logged: set[str] = set()


def _log_once(key: str, msg: str, *args: object) -> bool:
    """Log ``msg`` at warning the first time ``key`` is seen. True if it logged."""
    if key in _logged:
        return False
    _logged.add(key)
    logger.warning(msg, *args)
    return True


def _reset_log_state() -> None:
    """Forget which one-shot warnings have fired. For tests only.

    Module-level state is per-process, and the suite runs under ``-n auto``, so
    a test that asserts "logs once" and a test that asserts "logs" would
    otherwise depend on which of them their worker ran first.
    """
    _logged.clear()


@dataclass(frozen=True)
class CgroupLimits:
    """What to write into a task's cgroup. Millisecond-cheap, all optional.

    ``memory_max_mb`` is the one that matters: it is what turns a runaway tree
    into a failed task. ``pids_max`` bounds a fork storm. ``cpu_max_percent`` is
    a percentage of one core (200 = two cores) and ``0`` leaves CPU unbounded,
    which is the documented way to opt out of the one limit that was never the
    binding constraint in the incident.

    ``swap_max_mb`` is what the tree may swap out on top of its memory, since
    ``memory.max`` does not count swapped pages. A provisioned host's swap is
    zram, which is memory too: unbounded, a task over its limit goes on taking
    memory from the rest of the machine rather than failing. The default leaves
    room for a short burst.
    """

    memory_max_mb: int = 2048
    swap_max_mb: int = 512
    pids_max: int = 512
    cpu_max_percent: int = 200


#: Where a container's root phase says it delegated the container's own cgroup.
ROOT_ENV = "ISTOTA_TASK_CGROUP_ROOT"

#: The leaf the root phase moves itself (and so the daemon) into, `root-phase.sh`'s
#: `supervisor`, the container's counterpart of `DelegateSubgroup=supervisor`.
SUPERVISOR_LEAF = "supervisor"


def cgroup2_mount_root(path: Path, *, proc_root: Path = Path("/proc")) -> str | None:
    """The mountinfo ``root`` of the cgroup2 mount ``path`` sits on, or ``None``.

    ``/`` is a mount of the namespace's root cgroup: the container's own in a
    private cgroup namespace, the VM's whole tree under ``cgroup: host``, which
    is why :func:`declared_root_problem` asks a second question. Anything else
    (``/../..`` under a bind of the host's ``/sys/fs/cgroup``) is a view of
    somebody else's tree. A path whose covering mount is not cgroup2 has no
    answer.
    """
    text = mountinfo.read_mountinfo(proc_root)
    if text is None:
        return None
    mount = mountinfo.covering_mount(path, text)
    if mount is None or mount.fstype != "cgroup2":
        return None
    return mount.root


def own_cgroup_path(proc_root: Path = Path("/proc")) -> str | None:
    """This process's cgroup v2 path, as its cgroup namespace names it.

    cgroup v2 puts the process on a single ``0::<path>`` line. A v1 line
    (``11:memory:/…``) names a controller-specific hierarchy with no
    ``cgroup.subtree_control`` in it, so it is not an answer.
    """
    text = _read_text(Path(proc_root) / "self" / "cgroup")
    if text is None:
        return None
    for line in text.splitlines():
        fields = line.split(":", 2)
        if len(fields) == 3 and fields[0] == "0" and fields[1] == "":
            return fields[2].strip()
    return None


def _in_private_namespace(own: str) -> bool:
    """Whether ``own`` is where a process sits in a private cgroup namespace
    the root phase delegated: its root, the supervisor leaf, or a task's
    cgroup. Under ``cgroup: host`` the path is the VM's name for the
    container (``/system.slice/docker-<id>.scope/…``), which none of these is.
    """
    first = own.strip("/").split("/", 1)[0]
    return first == "" or first == SUPERVISOR_LEAF or first.startswith("task-")


def declared_root_problem(path: Path, *, proc_root: Path = Path("/proc")) -> str | None:
    """Why ``path`` cannot be the delegated root a root phase declared, or ``None``.

    Four conditions, each one the kernel's answer rather than a convention:
    a cgroup2 directory, on a mount of its namespace's root cgroup (root
    ``/``), in a cgroup namespace of the container's own (this process's
    cgroup is that namespace's root, the supervisor leaf or a task's cgroup),
    whose ``cgroup.subtree_control`` this process can write. The middle two
    are what a writability probe cannot see: a bind of the host's tree reads
    ``/../..``, and ``cgroup: host`` reads ``/`` with this process at the
    VM's path for the container. Both are writable, probe clean, and are the
    VM's whole hierarchy.
    """
    path = Path(path)
    if not path.is_dir():
        return f"{path} is not a directory"
    root = cgroup2_mount_root(path, proc_root=proc_root)
    if root is None:
        return f"{path} is not on a cgroup2 mount"
    if root != "/":
        return (
            f"the cgroup2 mount at {path} is rooted at {root}, not at this "
            "container's own cgroup (/)"
        )
    own = own_cgroup_path(proc_root)
    if own is None:
        return "this process has no cgroup v2 line in /proc/self/cgroup"
    if not _in_private_namespace(own):
        return (
            f"this process's cgroup is {own}, so the cgroup namespace is the "
            f"host's (`cgroup: host`) and {path} is the VM's whole tree"
        )
    if not os.access(path / "cgroup.subtree_control", os.W_OK):
        return f"{path}/cgroup.subtree_control is not writable by this process"
    return None


def resolve_root(
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """The directory task cgroups are created in, or ``None`` where there is none.

    **In a container** the entrypoint's root phase remounts the private
    namespace's cgroup2 mount read-write, delegates its root to the daemon's
    uid, and names it in :data:`ROOT_ENV`. That arm runs first and is taken only
    when :func:`declared_root_problem` finds nothing wrong; otherwise the unit
    walk below decides, as it always has.

    Reads the calling process's unified-hierarchy cgroup from
    ``/proc/self/cgroup`` and truncates at the ``.service`` / ``.scope``
    component. That component is the unit cgroup: the subtree ``Delegate=``
    chowned to the unit's ``User=``, and — with ``DelegateSubgroup=`` in effect
    — the one holding no processes of its own and therefore able to enable
    controllers for its children.

    Truncating rather than taking the path verbatim is deliberate, for the same
    reason :func:`istota.maintenance.host_pressure.read_memory_events` walks up — the leaf
    carries no controller files. The two are not the same walk, though: that one
    starts at the leaf and climbs until it finds ``memory.events``, using the
    unit component only as a floor, while this goes straight to the unit.
    ``/proc/self/cgroup`` reports ``…/<unit>.service/supervisor``, and a
    ``task-<id>/`` made *there* would inherit the leaf's emptiness of
    controllers rather than the unit's delegation.

    ``None`` where there is no unit component at all — a dev machine, cgroup v1,
    a container whose cgroup line names no systemd unit. In that case there is
    no subtree this module can be confident it owns, and creating directories
    in one it does not own is worse than leaving the task uncontained.
    """
    env = os.environ if environ is None else environ
    declared = env.get(ROOT_ENV, "")
    if declared:
        try:
            if declared_root_problem(Path(declared), proc_root=proc_root) is None:
                return Path(declared)
        except (OSError, ValueError):
            pass
    try:
        # Matching a v1 line loosely would build a path that either does not
        # exist or means something else entirely.
        rel = own_cgroup_path(proc_root)
        if rel is None:
            return None

        # `..` is dropped rather than trusted. A real procfs cannot emit one,
        # but this reader takes its roots as parameters so a fixture — or a
        # container's rewritten cgroup line — can, and joining it would escape
        # `cgroup_root`.
        parts = [p for p in rel.split("/") if p and p != ".."]

        # The *last* unit component, not the first. Under a systemd user
        # manager the line is
        # `/user.slice/user-1000.slice/user@1000.service/app.slice/istota.service/…`,
        # and taking the first match resolves to `user@1000.service` — the user
        # manager's own cgroup, which is delegated and writable, so `mkdir` and
        # the `memory.max` write both succeed and the kernel-is-the-probe rule
        # returns a false positive. Task cgroups would land beside every other
        # unit that user runs, outside this unit's accounting, and `sweep_stale`
        # would then be deleting `task-*` out of a directory it does not own.
        unit_end = None
        for i, part in enumerate(parts):
            if part.endswith((".service", ".scope")):
                unit_end = i + 1
        if unit_end is None:
            return None

        root = Path(cgroup_root).joinpath(*parts[:unit_end])
        if not root.is_dir():
            return None
        return root
    except (OSError, ValueError):
        return None


def enable_controllers(root: Path) -> list[str]:
    """Turn on memory/pids/cpu for ``root``'s children. Returns what took.

    Best-effort and idempotent: enabling a controller that is already on is a
    successful no-op, so this can run before every ``create`` without a probe.

    Each controller is written separately rather than as one
    ``"+memory +pids +cpu"`` line, because that write is all-or-nothing — a host
    where ``cpu`` is not available above us would lose ``memory`` with it, which
    is the only one that turns a runaway tree into a failed task.
    """
    enabled = []
    control = Path(root) / "cgroup.subtree_control"
    for controller in ("memory", "pids", "cpu"):
        try:
            control.write_text(f"+{controller}\n")
            enabled.append(controller)
        except OSError:
            # EBUSY (this cgroup holds processes — no DelegateSubgroup),
            # EACCES (not delegated to us), ENOENT (no cgroup2fs here), or the
            # controller is not available from the parent. All are "no", and
            # `create` reports the consequence once it sees the limit write fail.
            continue
    return enabled


def create(
    task_id: int,
    limits: CgroupLimits,
    *,
    attempt: int | None = None,
    root: Path | None = None,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> Path | None:
    """Make ``task-<id>/`` with its limits written, or ``None`` if it cannot.

    ``None`` is the fail-open answer and covers every way delegation can be
    absent: no unit cgroup, a root that is not writable, a subtree with no
    memory controller. The caller spawns exactly as it would have.

    ``memory.max`` is written first and is load-bearing twice over. It is the
    limit that matters, and on a real cgroup2fs a successful write to it is the
    proof that the memory controller is actually enabled for this subtree —
    kernfs does not let a writer create the file, so it exists only if the
    kernel made it. A failure there means containment would not engage, so the
    directory is removed again and ``None`` returned rather than leaving an
    empty cgroup that looks like containment in ``systemd-cgls``.

    ``memory.swap.max``, ``pids.max`` and ``cpu.max`` are not load-bearing in the
    same way: a kernel without swap accounting has no ``memory.swap.max``, and a
    controller may not be delegated. Memory-only containment is still most of the
    value, so those failures are logged once and the cgroup is kept.
    """
    if root is None:
        root = resolve_root(proc_root=proc_root, cgroup_root=cgroup_root)
    if root is None:
        _log_once(
            "no-root",
            "task cgroups unavailable: no delegated unit cgroup found "
            "(Delegate= not applied, or not a cgroup v2 systemd host); "
            "tasks run uncontained",
        )
        return None

    # The attempt is in the name because the task id is not unique over time.
    # A retry reuses the same row, so attempt 2 of task 41 would otherwise land
    # in the directory attempt 1 left behind — and attempt 1 is the one whose
    # tree escaped its process group, which is why the directory is still there
    # at all. The new attempt would then share its budget with the runaway that
    # caused the retry and be OOM-killed on the spot.
    name = f"task-{int(task_id)}" if attempt is None else f"task-{int(task_id)}-{int(attempt)}"
    path = Path(root) / name
    try:
        path.mkdir(exist_ok=True)
    except OSError as exc:
        _log_once(
            "mkdir-failed",
            "task cgroups unavailable: cannot create %s (%s); tasks run uncontained",
            path,
            exc.strerror or exc,
        )
        return None

    enable_controllers(root)

    memory_max = "max" if limits.memory_max_mb <= 0 else str(limits.memory_max_mb * 1024 * 1024)
    try:
        (path / "memory.max").write_text(memory_max + "\n")
    except OSError as exc:
        _log_once(
            "no-memory-controller",
            "task cgroups unavailable: %s has no memory.max (%s) — the memory "
            "controller is not delegated to this subtree, most likely because "
            "the daemon's own cgroup holds its processes (DelegateSubgroup= "
            "missing or unsupported); tasks run uncontained",
            path,
            exc.strerror or exc,
        )
        destroy(path)
        return None

    swap_max = "max" if limits.swap_max_mb <= 0 else str(limits.swap_max_mb * 1024 * 1024)
    try:
        (path / "memory.swap.max").write_text(swap_max + "\n")
    except OSError as exc:
        _log_once(
            "no-swap-accounting",
            "task cgroup %s has no memory.swap.max (%s); memory is still "
            "bounded, swap is not",
            path,
            exc.strerror or exc,
        )

    pids_max = "max" if limits.pids_max <= 0 else str(limits.pids_max)
    try:
        (path / "pids.max").write_text(pids_max + "\n")
    except OSError as exc:
        _log_once(
            "no-pids-controller",
            "task cgroup %s has no pids.max (%s); memory is still bounded",
            path,
            exc.strerror or exc,
        )

    # 0 means "leave CPU alone", so the file is not written at all rather than
    # written with `max`. The distinction shows up in `systemd-cgls`/`cat`, and
    # an operator reading it should see the knob they set.
    if limits.cpu_max_percent > 0:
        quota = limits.cpu_max_percent * (_CPU_PERIOD_US // 100)
        try:
            (path / "cpu.max").write_text(f"{quota} {_CPU_PERIOD_US}\n")
        except OSError as exc:
            _log_once(
                "no-cpu-controller",
                "task cgroup %s has no cpu.max (%s); memory is still bounded",
                path,
                exc.strerror or exc,
            )

    return path


def probe(root: Path) -> str | None:
    """Try the whole thing once. ``None`` if containment will work, else why not.

    The module's own argument is that the kernel is the only honest capability
    check — interface files cannot be created by a writer, so a ``memory.max``
    write that succeeds proves the controller is delegated. The startup report
    was the one place not taking that advice: it asked :func:`resolve_root`,
    which answers on any systemd host whether or not ``Delegate=`` was ever
    applied, and then printed the limits as though they were in force.

    That is the failure the spec's A6 notes name directly — "containment would
    never engage and nothing would report it" — reintroduced by the very line
    written to prevent it. So this does a real ``mkdir`` + ``memory.max`` write
    + ``rmdir`` under a reserved name, at startup, once. Three syscalls to turn
    a claim into a measurement.

    Delegation is still not the whole answer, because it is not the whole
    feature: ISSUE-285 was a deployment where every write here succeeded and
    every task ran uncontained anyway, because the tree was never placed. So
    this also opens the scratch group's ``cgroup.procs`` for writing, which is
    the one part of placement that varies by deployment — a subtree can be
    delegated for its controller files and still not be writable for
    membership. What it deliberately does not do is prove that a forked
    descendant inherits the group. That is a kernel invariant rather than a
    deployment fact, it costs a subprocess spawn to observe, and it is what
    ``tests/test_task_cgroup_placement.py`` exists to hold down. Per task, the
    honest answer comes from :func:`verify_placement` instead, which reads real
    membership after a real spawn.
    """
    # Named per process. A fixed `task-probe` is not reentrant: two probes
    # against the same root interleave `mkdir` / write / `rmdir` on one
    # directory, and the one that loses gets ENOENT on `memory.max` and reports
    # the memory controller missing — a false negative that reads exactly like
    # a deployment with no delegation. One daemon probes once at startup, so
    # this was not reachable in production, but the tests probe concurrently
    # under `-n auto` and it is a footgun either way. `sweep_stale` still
    # collects it: the name stays inside `task-*`.
    scratch = Path(root) / f"task-probe-{os.getpid()}"
    try:
        scratch.mkdir(exist_ok=True)
    except OSError as exc:
        return f"cannot create cgroups under {root} ({exc.strerror or exc})"

    enable_controllers(root)
    try:
        (scratch / "memory.max").write_text("max\n")
    except OSError as exc:
        destroy(scratch)
        return (
            f"no memory.max in a new cgroup ({exc.strerror or exc}) — the memory "
            "controller is not delegated to this subtree"
        )

    with placement(scratch, quiet=True) as preexec:
        placeable = preexec is not None
    destroy(scratch)
    if not placeable:
        return (
            "cgroup.procs in a new cgroup cannot be opened for writing — the "
            "limits would be set and no task would ever be put under them"
        )
    return None


def read_events(path: Path, name: str = "memory.events") -> dict[str, int]:
    """A cgroup's flat-keyed counter file, or ``{}`` where it cannot be read.

    Read before :func:`destroy`, because ``rmdir`` takes the counters with it.
    Without this a task killed by its own ``memory.max`` is unattributable: the
    brain reports a killed child, and nothing anywhere mentions a cap. That is
    a bad trade for a feature that is on by default and whose first visible
    effect on a real host is that builds which used to pass start failing.

    ``pids.events`` has the same shape and the same argument behind it. Its
    ``max`` counter is the only record that a fork was refused, and a task that
    hits ``pids.max`` sees ``fork: Resource temporarily unavailable`` from
    whatever it was running — a message with no mention of a cgroup in it. The
    counter only started moving when placement began working (ISSUE-285): while
    the cgroup held one sleeping ``bwrap``, none of the three limits was ever
    reached by anything.
    """
    events: dict[str, int] = {}
    text = _read_text(Path(path) / name)
    if text is None:
        return events
    for line in text.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            events[fields[0]] = int(fields[1])
        except ValueError:
            continue
    return events


@contextlib.contextmanager
def placement(
    path: Path | None, *, quiet: bool = False
) -> Iterator[Callable[[], None] | None]:
    """A ``preexec_fn`` that puts the child in ``path`` before it execs.

    This is the placement that works, and :func:`place` is the one that does
    not (ISSUE-285). Membership is inherited at ``fork``, so a process moved
    *after* it has already forked leaves those children where they were, for
    good. ``bwrap`` forks its inner process while setting up namespaces, well
    before ``Popen`` returns, so the post-hoc write reached the outer ``bwrap``
    and nothing else: on the deployment server a task cgroup with a 2 GiB cap
    held one sleeping process and ``memory.current=0`` eighteen minutes in,
    while the CLI, its bash grandchildren and a ``pytest -n auto`` ran unbounded
    in the daemon's own leaf.

    Doing it from ``preexec_fn`` closes the window rather than narrowing it:
    that hook runs in the forked child, after ``fork`` and before ``exec``, so
    the process is already a member when it goes on to fork anything.

    ``preexec_fn`` in a threaded daemon is a real hazard and the reason this is
    shaped the way it is. Only one thread survives the fork, and any lock the
    others held is held forever, so the callable must not take one. The open
    happens in the parent; all the child does is one ``os.write`` of two bytes
    to an already-open descriptor, which allocates nothing on the success path
    — no import, no logging, no formatting. ``0`` means "the writing process",
    which is why the child needs to know nothing about its own pid. CPython
    runs ``preexec_fn`` before it closes the inherited descriptors, so the fd is
    still open when the callable runs. The kernel-native form is
    ``clone3(CLONE_INTO_CGROUP)``, which ``subprocess`` does not expose.

    Be clear about what that argument does **not** cover, because it is the
    sentence a later reader will trust. Passing ``preexec_fn`` at all is what
    makes ``subprocess`` run CPython's own fork machinery: the parent takes the
    import lock and runs every ``os.register_at_fork(before=...)`` handler —
    ``logging._prepareFork`` takes a module-level ``RLock`` — and the child runs
    every ``after_in_child`` handler, ``threading._after_fork`` and logging's
    lock reinitialisation among them, before this callable gets control. Those
    exist to repair exactly what the fork broke, and on glibc the residual risk
    is small, but a dependency registering a lock-taking at-fork handler would
    sit inside that window and nothing here would catch it. Passing
    ``preexec_fn`` also rules out CPython's ``vfork`` fast path, so each spawn
    is a real ``fork`` of the daemon rather than a page-table-sharing one.

    The failure path in the callable allocates too, to build the ``OSError`` it
    then discards. All of this is accepted against the alternative, which is not
    a cheaper fix but no containment at all.

    Errors are swallowed on both sides. ``None`` where the cgroup cannot be
    opened at all, so the caller passes ``preexec_fn=None`` and spawns exactly
    as it would have; and the callable itself never raises, because an
    exception out of ``preexec_fn`` makes ``Popen`` raise and would cost the
    task its subprocess. Losing containment must not cost the work.

    That silence is what :func:`verify_placement` is for: the parent checks
    membership after the spawn, so a placement that did not take is named
    rather than assumed.
    """
    if path is None:
        yield None
        return

    procs = Path(path) / "cgroup.procs"
    try:
        # No O_CREAT. The kernel makes this file and a writer cannot, so its
        # absence is the module's usual evidence that this is not a delegated
        # cgroup — fabricating it would make `probe` answer yes on a
        # mis-resolved root, and leave the regular file it created behind for
        # the startup sweep to report as a surviving process tree.
        fd = os.open(procs, os.O_WRONLY)
    except OSError as exc:
        # `quiet` is for :func:`probe`, which calls this to *measure* whether
        # placement would engage and reports its own reason. Without it the
        # startup probe would take the one-shot key under the scratch group's
        # path, and the identical failure on a real task would then be silent —
        # which is the failure mode this module's logging rules exist to stop.
        if not quiet:
            _log_once(
                f"placement-open-failed:{exc.errno}",
                "task cgroup: cannot open %s (%s); this task runs uncontained",
                procs,
                exc.strerror or exc,
            )
        yield None
        return

    def _place_self() -> None:
        try:
            os.write(fd, b"0\n")
        except OSError:
            # In the child, between fork and exec. Nothing here can report a
            # failure to anyone, and raising would abort the spawn.
            pass

    try:
        yield _place_self
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _is_live(pid: int, proc_root: Path) -> bool:
    """True while ``pid`` is a running process. False once it is gone or a zombie.

    The kernel drops a task from its cgroup in ``cgroup_exit()``, before it
    becomes a zombie and long before anyone reaps it, so "absent from
    ``cgroup.procs``" and "already finished" are the same observation. This is
    what tells them apart. Missing ``/proc`` — macOS, a masked mount — reads as
    not live, which suppresses a warning nobody could act on anyway; there are
    no cgroups to be placed in there either.
    """
    text = _read_text(Path(proc_root) / str(int(pid)) / "stat")
    if text is None:
        return False
    # `comm` is parenthesised and may itself contain spaces and brackets, so the
    # state field is found from the *last* ')' rather than by splitting.
    tail = text.rpartition(")")[2].split()
    return bool(tail) and tail[0] != "Z"


def verify_placement(pid: int, path: Path, *, proc_root: Path = Path("/proc")) -> bool:
    """True if ``pid`` is a member of ``path``. Says so when a live one is not.

    :func:`placement` writes from the child and has no way to report what
    happened, so this is where the module keeps its "fail open, never fail
    silent" promise for the spawn path. One small read per spawn.

    Matched field-wise rather than by substring: ``cgroup.procs`` is one pid per
    line, and a text search for ``4`` finds ``42``.

    A child that has already exited is not a failure and is not reported. The
    Bash tool spawns a fresh process per tool call, plenty of them shorter-lived
    than the round trip back to this read, and :func:`place` carves out the same
    race for the same reason. Getting this wrong is worse than not checking:
    with the warning keyed per cgroup, one spurious hit would take the key that
    a genuine miss on that task needed.

    Keyed per cgroup rather than on a constant, which is the rule :func:`place`
    states for itself — a placement failure is a fact about *this* task, and one
    shared key would report the first uncontained task and silence every one
    after it.
    """
    text = _read_text(Path(path) / "cgroup.procs")
    if text is not None and str(int(pid)) in text.split():
        return True
    if not _is_live(pid, proc_root):
        return False
    _log_once(
        f"placement-not-applied:{Path(path).name}",
        "task cgroup: pid %d is not a member of %s after spawn; this task runs "
        "uncontained",
        pid,
        path,
    )
    return False


def place(pid: int, path: Path) -> bool:
    """Move ``pid`` into ``path`` after the fact. Prefer :func:`placement`.

    Writing to ``cgroup.procs`` moves the writer's whole thread group, which is
    why the caller passes a child's pid and never the daemon's own. What it
    does **not** move is children that pid already forked: cgroup v2 membership
    is inherited at ``fork``, and this function used to claim otherwise. For a
    child that has not forked yet the two are equivalent; for anything that
    forks during startup — ``bwrap`` every time — the descendants stay outside
    the cgroup permanently (ISSUE-285).

    So this remains only for a pid the daemon did not spawn itself and cannot
    reach a ``preexec_fn`` for. Containing its group leader is worth more than
    containing nothing.

    False rather than an exception for the ordinary misses. A process that
    exited between spawn and this write gives ``ESRCH``, which is a race the
    caller cannot avoid and does not need to hear about; anything else is
    logged once, because it means the task is running uncontained.
    """
    try:
        (Path(path) / "cgroup.procs").write_text(f"{int(pid)}\n")
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            # Already gone. Nothing to contain, nothing wrong.
            logger.debug("task cgroup: pid %d exited before placement", pid)
            return False
        # Keyed on the errno, not on a constant. A placement failure is a fact
        # about *this* task, not about the deployment, and the two other keys
        # here are deployment facts. With one shared key the first uncontained
        # task would be the only one ever reported and every later one would be
        # silent — the "must not look alike in a log" rule this module states
        # for itself, broken by its own logging.
        _log_once(
            f"place-failed:{exc.errno}",
            "task cgroup: cannot place pid %d into %s (%s); this task runs uncontained",
            pid,
            path,
            exc.strerror or exc,
        )
        return False


def destroy(path: Path) -> bool:
    """Remove a task cgroup, killing anything still in it. True if it is gone.

    ``EBUSY`` means processes are still in there — a tree that outlived the
    brain subprocess, which is the exact shape of ISSUE-257: a `pytest -n auto`
    whose workers survived the kill aimed at their parent. Leaving them is not
    an option this module can defend. They are the task's own runaway
    descendants, the task is over, and they now hold a memory budget nobody is
    watching; the next daemon start cannot reclaim the directory either, since
    ``rmdir`` keeps returning ``EBUSY`` for as long as they live.

    So the ``EBUSY`` path writes ``cgroup.kill``, which has been in cgroup v2
    since Linux 5.14 (Debian 13 ships 6.x). It kills **every** member of the
    cgroup, including descendants that escaped their process group — the one
    guarantee ``killpg`` cannot make, and the reason this is worth doing here
    rather than leaving it to :func:`process_group.kill_process_group`.

    A failure to kill is logged at warning, not swallowed: a task cgroup that
    cannot be emptied is a live runaway, which is the thing this module exists
    to prevent.
    """
    path = Path(path)
    try:
        path.rmdir()
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        if exc.errno != errno.EBUSY:
            logger.debug(
                "task cgroup: could not remove %s (%s)", path, exc.strerror or exc
            )
            return False

    try:
        (path / "cgroup.kill").write_text("1\n")
    except OSError as exc:
        logger.warning(
            "task cgroup %s still holds processes and cannot be killed (%s); "
            "a runaway task tree is still running",
            path,
            exc.strerror or exc,
        )
        return False

    # `cgroup.kill` is asynchronous: it delivers SIGKILL to every member and
    # returns, so an immediate `rmdir` routinely still finds them. That used to
    # be rare enough to leave to the next daemon start, because the cgroup held
    # one `bwrap` that died with the task. Now that it holds the whole tree
    # (ISSUE-285) this is the ordinary teardown path, and giving up here would
    # leave a `task-*` directory behind for every killed task — accumulating in
    # the one listing an operator reads during an incident, and reported by the
    # startup sweep as a tree that survived its kill. So: wait a moment for the
    # kernel to finish, bounded, on a path that is already the exceptional one.
    last: OSError | None = None
    for attempt in range(_KILL_REAP_ATTEMPTS):
        if attempt:
            time.sleep(_KILL_REAP_INTERVAL_S)
        try:
            path.rmdir()
            logger.warning(
                "task cgroup %s still held processes at task exit; killed them", path
            )
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            last = exc
    logger.debug(
        "task cgroup: %s not removable %.1fs after kill (%s)",
        path,
        _KILL_REAP_ATTEMPTS * _KILL_REAP_INTERVAL_S,
        (last.strerror or last) if last else "unknown",
    )
    return False


def sweep_stale(root: Path | None = None, *, proc_root: Path = Path("/proc"),
                cgroup_root: Path = Path("/sys/fs/cgroup")) -> tuple[int, int]:
    """Remove ``task-*`` left by a previous run. Returns ``(removed, surviving)``.

    Both numbers, because the second is the interesting one. A directory that
    will not go is one whose processes are still alive — the daemon died and
    the tree that killed it did not — and counting only removals reports that
    case identically to a clean start. :func:`destroy` kills what it finds, so
    a survivor here means even the kill did not take.

    A daemon killed hard — the OOM killer, ``SIGKILL``, a reboot — leaves its
    task cgroups on disk. They hold nothing and cost nothing, but they
    accumulate and they make ``systemd-cgls`` unreadable during the next
    incident, which is when it is wanted most.

    Only ``task-*`` is touched. The daemon's own ``supervisor/`` leaf is a
    sibling of these and must survive, so the prefix match is what keeps this
    from removing the cgroup the sweeping process is sitting in.
    """
    if root is None:
        root = resolve_root(proc_root=proc_root, cgroup_root=cgroup_root)
    if root is None:
        return (0, 0)

    removed = 0
    surviving = 0
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return (0, 0)

    for name in entries:
        if not name.startswith("task-"):
            continue
        candidate = Path(root) / name
        if not candidate.is_dir():
            continue
        if destroy(candidate):
            removed += 1
        else:
            surviving += 1
            logger.warning(
                "task cgroup %s survived the startup sweep — a process tree from "
                "a previous run is still alive in it",
                candidate,
            )
    return (removed, surviving)


def _read_text(path: Path) -> str | None:
    """Read a file, or ``None`` for every ordinary way it can be unreadable."""
    try:
        return path.read_text()
    except (OSError, ValueError):
        return None
