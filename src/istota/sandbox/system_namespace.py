"""A namespace holding the system directories, the binds a caller names, and
nothing else.

For a daemon-side program that reads somebody else's bytes and is not a task:
git over a tree a model writes (`git_namespace`) and the image decoder
(`decode_worker`). `build_bwrap_cmd` is not it: that one needs a `Config` and a
task, and binds the temp dir and the workspace.

The network, process, IPC and UTS namespaces are always private, and there is
no `/proc`. The environment is cleared and holds `env` alone, whatever the
caller passes to the subprocess call.

Function-scope imports because `executor` imports this package's neighbours.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path


def wrap(
    argv: list[str],
    binds: Iterable[tuple[Path | str, Path | str, bool]],
    *,
    chdir: Path | str,
    env: Mapping[str, str],
    etc: Iterable[str],
) -> list[str] | None:
    """`argv` in such a namespace, or None where bwrap cannot make one.

    `binds` are `(source, destination, writable)`, `etc` the paths under
    `/etc` to show read-only where they exist.
    """
    from istota.executor import (
        _bwrap_available,
        _bwrap_requires_unshare_user,
        _bwrap_supports_disable_userns,
    )
    from istota.sandbox.shell_exec import on_daemon_path

    bwrap = on_daemon_path("bwrap") if _bwrap_available() else None
    if bwrap is None:
        return None
    wrapped = [bwrap]
    disable_userns = _bwrap_supports_disable_userns()
    if disable_userns or _bwrap_requires_unshare_user():
        wrapped.append("--unshare-user")
    if disable_userns:
        wrapped.append("--disable-userns")
    wrapped += ["--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net"]
    wrapped += [
        "--unshare-cgroup-try", "--die-with-parent",
        "--ro-bind", "/usr", "/usr",
    ]
    for compat in ("/bin", "/lib", "/lib64", "/sbin"):
        directory = Path(compat)
        if directory.is_symlink():
            wrapped += ["--symlink", str(directory.readlink()), compat]
        elif directory.exists():
            wrapped += ["--ro-bind", compat, compat]
    for path in etc:
        wrapped += ["--ro-bind-try", path, path]
    wrapped += ["--dev", "/dev", "--tmpfs", "/tmp"]
    for source, dest, writable in binds:
        wrapped += ["--bind" if writable else "--ro-bind", str(source), str(dest)]
    wrapped.append("--clearenv")
    for name, value in env.items():
        wrapped += ["--setenv", name, value]
    return [*wrapped, "--chdir", str(chdir), "--", *argv]
