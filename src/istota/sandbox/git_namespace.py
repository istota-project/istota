"""Running git where only one user's repositories exist.

The `-c` overrides in `git_hardening` stop a repository's config running a
program. They say nothing about where its git directory points: `worktrees`,
`refs` or `objects` as links, a `commondir` file or an `objects/info/alternates`
line each take git to another repository, and git reads and writes there as if
it were this one. Those are files in a tree the model writes, so no check of them
holds until the git process has finished. In a namespace holding the system
directories and one user's subtree, a path out of that subtree names nothing.

The code review engine's reads bind read-only. The worktree reaper and the repos
migrator write, which is what `writable` is for. No caller has a network: the
reaper's fetch was removed (ISSUE-1183), because the repository's own `http.*`
config decided where it went.

The namespace clears its environment and sets only the `env` it is given
(ISSUE-1141). A clean filter or any other program the repository manages to
run inherits git's environment, and the caller's process environment is the
daemon's, master key included; `--clearenv` holds that whatever the caller
passes to the subprocess call.

Where bwrap is unavailable this answers None and the caller runs git unwrapped.
The model's own tools have the daemon's view on those shapes too, so there is no
boundary between users to keep.

The namespace itself is `system_namespace.wrap`'s. Function-scope imports because
`git_hardening` reaches this module from code that has to stay a leaf when it
passes no scope.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path


def namespaced(
    argv: list[str],
    root: Path,
    chdir: Path,
    *,
    env: Mapping[str, str],
    writable: bool = False,
) -> list[str] | None:
    """`argv` in a namespace holding the system and `root`, or None.

    None where bwrap cannot make one. `root` is bound read-only unless
    `writable`, and the network namespace is always private. `env` is the
    whole environment `argv` runs with.
    """
    from istota.sandbox import system_namespace
    from istota.sandbox.plan import _ETC_BINDS

    # Both spellings, because a `.git` file holds whichever the task's own
    # namespace showed it, and the variable's may run through a link.
    dests = dict.fromkeys((str(root), str(root.resolve())))
    return system_namespace.wrap(
        argv, [(root, dest, writable) for dest in dests],
        chdir=chdir, env=env, etc=_ETC_BINDS,
    )
