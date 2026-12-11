"""Running `git` against a repository whose config the model writes.

The `-c` overrides, the environment policy and the subprocess wrapper that
applies both. `GIT_HARDENING` is the list; `GIT_SUBPROCESS_ENV` and
`GIT_SUBPROCESS_ENV_UNSET` are the two halves of the environment policy and
:func:`git_env` is what applies them together; :func:`run_git` is what
daemon-side code runs `git` through when the repository it runs against is one
the model can write — `worktree_reaper` and `repos_relocate` under
`developer.repos_dir`.

Two callers here deliberately do not go through `run_git` and each says why at
its own definition: `git_remote_scrub._git_config`, which names a file rather
than a repository and must keep raising, and `code_review.engine._run_git`,
which streams bounded output. Both take `git_env`.

## The environment

Built from nothing, never `os.environ` (ISSUE-1141). No `-c` list closes every
route to a program: a `.gitattributes` line `* filter=x` plus a repo-local
`filter.x.clean` runs a command whenever `git status` hashes a file with stale
stat data, and the driver name is the writer's, so no override can name it.
Whatever such a program runs with, it gets the daemon's environment unless the
environment is built here, and on the stack that environment holds
`ISTOTA_SECRET_KEY`, the master key every user's stored credentials are
encrypted under. So `git_env` keeps a short list of named variables
(`GIT_INHERITED_ENV`) and nothing else, and `git_namespace.namespaced` passes
`--clearenv` with the same list.

## The `-c` overrides

Repo-local `.git/config` cannot be switched off by environment variable.
`GIT_CONFIG_NOSYSTEM` and `GIT_CONFIG_GLOBAL` cover the system and user files
and leave the repository's own untouched — and under `developer.repos_dir` the
repository's own is the one the model can write, because that directory is
bound read-write into the sandbox. So any daemon-side `git` run against a
checkout there executes whatever `core.fsmonitor` names, as the daemon user,
with the daemon's environment (forge tokens included).

These are `-c` overrides rather than environment settings for that reason: a
later `-c` beats the repository's own value. Per-attribute drivers (a clean or
smudge filter, a diff driver's `command` or `textconv`) are not here, because
their names are chosen by the writer; the environment above is what bounds
them.

Every entry but the first is a config key that either runs a command or
reshapes output a caller parses; `--no-replace-objects` leads the list and says
at its own line why it is there. `core.fsmonitor`, `diff.external` and the
`gpg.*` programs, `credential.helper` and `core.askPass` are the run-a-command
ones — `gpg.program` is reached from a
plain `git log` whenever `log.showSignature` is on, which is itself just a
repo-local boolean, and that pair was a working escape past the first three.
`color.ui` is not an execution route but is just as load-bearing for a parser:
with colour forced on, output arrives wrapped in ANSI escapes that a matcher
misses, and the caller is handed what looks like an empty result with nothing
reporting a loss.

Extracted from `skills/code_review/engine.py`, which paid for the list and
still re-exports it. It lives here because `istota.skills.__init__`
star-imports every skill (~190ms), so anything outside `skills/` that needs the
list — `worktree_reaper`, which runs `git status` inside exactly those
model-writable checkouts — cannot reach for it there. Same reason
`forge_bin.py` exists.

stdlib-only leaf: `os`, `subprocess` and `pathlib`. The one package import is
`git_namespace`, at function scope and only for a call that names a `scope`.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

GIT_HARDENING = (
    # Not a `-c` override, and the only entry here that is not a config key.
    # A `refs/replace/*` ref is repository *content*, so a model with write
    # access to a checkout can forge one, and it rewrites what `merge-base
    # --is-ancestor` and `rev-list --parents` answer — which is the whole of
    # `worktree_reaper`'s proof that a branch is merged and its worktree may be
    # removed. Measured on git 2.55: a replace ref pointing the main commit at
    # a forged parent turns "not merged" into "merged", and this flag turns it
    # back (ISSUE-457, found reviewing the environment half of the same hole).
    "--no-replace-objects",
    "-c",
    "core.fsmonitor=",
    "-c",
    "diff.external=",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "log.showSignature=false",
    "-c",
    "gpg.program=/nonexistent",
    "-c",
    "gpg.openpgp.program=/nonexistent",
    "-c",
    "gpg.ssh.program=/nonexistent",
    "-c",
    "gpg.x509.program=/nonexistent",
    # A challenged https fetch asks both of these, and each names a program in
    # repository config; `GIT_TERMINAL_PROMPT=0` stops neither. An empty
    # `credential.helper` clears the list, an empty `core.askPass` disables it
    # (ISSUE-615). `GIT_ASKPASS` in the daemon's environment still outranks it.
    "-c",
    "credential.helper=",
    "-c",
    "core.askPass=",
    "-c",
    "color.ui=false",
    "-c",
    "diff.noprefix=false",
    "-c",
    "diff.mnemonicPrefix=false",
    "-c",
    "core.quotePath=false",
)

#: Settings for a daemon-side `git`, applied over what `GIT_INHERITED_ENV` keeps.
#:
#: The pair with the `-c` list above, not a substitute for it: these cover the
#: system and user config, the credential prompt, the optional index lock and
#: the transport, and none of them touches the repository's own config, which
#: is the file the model can write.
#:
#: `GIT_CONFIG_NOSYSTEM` and `GIT_CONFIG_GLOBAL=/dev/null` keep a developer's
#: `~/.gitconfig` — aliases, `url.*.insteadOf` rewrites, a credential helper —
#: out of a daemon run, so the daemon answers the same question on a workstation
#: as on the host.
#:
#: `GIT_TERMINAL_PROMPT=0` makes an authenticating fetch fail rather than hang
#: on a prompt no one is at. The scheduler holds no git credential of its own,
#: so a private-repo fetch failing fast is the expected path, not an error case.
#:
#: `GIT_OPTIONAL_LOCKS=0` is load-bearing rather than tidiness: without it
#: `git status` rewrites the worktree's index, and that mtime is what
#: `worktree_reaper` reads as the idle clock — every sweep would reset the clock
#: of every worktree it examined and nothing would ever be reaped after the
#: first pass.
#:
#: `GIT_NO_LAZY_FETCH=1` and `GIT_ALLOW_PROTOCOL=https` are the transport half
#: (ISSUE-615). In a partial clone any object read fetches what is missing from
#: the promisor remote, and a fetch runs whatever transport repository config
#: describes: `remote.<name>.uploadpack` for a local path or `file://`, the
#: command line of an `ext::` URL (`protocol.ext.allow` is repository config
#: too), `core.sshCommand` for ssh. Each is a program run as the daemon user,
#: outside the sandbox. The first makes a missing object an error instead of a
#: fetch (git 2.44 and later; older git ignores it), the second refuses every
#: transport but https whatever the config says, and also stands behind the
#: first on an older git. `worktree_reaper`'s explicit `git fetch origin` is the
#: one caller that fetches on purpose, and only an https remote can still
#: answer it. That closes program execution. It fetches only when the origin is a
#: configured forge (`worktree_reaper._origin_is_a_forge`); it still reads `http.*`
#: config such as `http.cookieFile`, whose URL-scoped spelling would outrank a `-c`
#: override, and what that sends goes to the forge.
#: In the reaper's namespace (`run_git`'s `scope`) such a file can only be one
#: in the same user's subtree.
#:
#: Half the policy: what is *set*. The other half is `GIT_SUBPROCESS_ENV_UNSET`
#: below, and `git_env` is what applies both — reach for that rather than for
#: either constant, or a call site ends up with half the policy.
#:
#: A mapping proxy rather than a dict, for the same reason `GIT_HARDENING` is a
#: tuple: a caller that mutates a shared safety constant in place removes a
#: variable from every other caller with nothing reporting the loss.
GIT_SUBPROCESS_ENV: Mapping[str, str] = MappingProxyType(
    {
        "GIT_CONFIG_NOSYSTEM": "1",
        # `os.devnull`, not the literal, because `code_review.engine` wrote it
        # that way and folding it in here should not narrow the expression.
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "https",
    }
)

#: Removed from a daemon-side `git` environment, whatever the daemon inherited.
#:
#: Setting is not enough, because these are read at a scope that outranks what
#: a caller passes on the command line. Measured on git 2.55: with `GIT_DIR`
#: set, `git -C <repo> rev-parse --absolute-git-dir` answers with the *other*
#: repository, and `GIT_WORK_TREE` sends `status` at another tree. The caller
#: that makes this matter is `worktree_reaper`, which runs `worktree remove`,
#: so a redirection there deletes from a repository nobody named (ISSUE-457).
#:
#: `GIT_COMMON_DIR` is the one to keep in mind, because the obvious sanity
#: check does not catch it: with it set, `rev-parse --absolute-git-dir` still
#: answers with *this* repository while the common dir — where `worktree list`
#: and `worktree remove` read and write `worktrees/<name>/` — points at the
#: other one.
#:
#: `GIT_GRAFT_FILE` is not a redirection and is the most direct of the lot. It
#: rewrites parentage, so it forges the answer to `merge-base --is-ancestor`
#: and `rev-list --parents` — which is exactly `worktree_reaper`'s proof that a
#: branch is merged and its worktree may be deleted. The `--no-replace-objects`
#: in `GIT_HARDENING` closes the same forgery from the repository side.
#:
#: `GIT_EXTERNAL_DIFF` is neither, and is here because it **beats** the
#: `-c diff.external=` in `GIT_HARDENING`, which that list names as one of its
#: three run-a-command defences; removing the variable is what makes the claim
#: true. No caller runs a diff today, so it is hardening ahead of one.
#:
#: What is deliberately *not* here, each measured rather than assumed:
#:
#: - `GIT_CONFIG_COUNT` with its numbered `GIT_CONFIG_KEY_*`/`GIT_CONFIG_VALUE_*`
#:   pair, and `GIT_CONFIG_PARAMETERS`, all inject config — but a `-c` beats
#:   every one of them, so each key `GIT_HARDENING` names is already safe. A key
#:   it does not name is reachable through them, and equally through the
#:   repository's own config, which is the exposure this module is built around
#:   rather than a new one. A credential helper registered through them is
#:   cleared by the `-c credential.helper=` in `GIT_HARDENING` all the same.
#: - `GIT_CEILING_DIRECTORIES` can only *narrow* discovery: it turns an upward
#:   walk into a refusal, never into a different repository. Measured, it does
#:   not bite any caller here at all, since every one passes a path whose `.git`
#:   is found without walking up. Removing it would delete the one containment
#:   lever an operator can still set from the environment — the same one
#:   `code_review.engine._git_env` sets deliberately — and buy nothing.
#: - `GIT_ASKPASS` names a program, but it comes from the daemon's environment
#:   rather than the repository, and it is a deployment's legitimate way to
#:   give the reaper's fetch an identity, from a program under `/usr` since the
#:   fetch runs in a namespace. `GIT_SSH_COMMAND` is unreachable now that
#:   `GIT_ALLOW_PROTOCOL` refuses ssh.
#:
#: Since ISSUE-1141 none of these reaches git anyway, because `git_env` keeps
#: only `GIT_INHERITED_ENV`. The removal stays as the guard for a name ever
#: added to that list by mistake.
GIT_SUBPROCESS_ENV_UNSET: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_GRAFT_FILE",
    "GIT_EXTERNAL_DIFF",
)


#: What a daemon-side `git` keeps of the daemon's environment, by name.
#:
#: Everything else is dropped, credentials above all (ISSUE-1141): a clean
#: filter, a smudge filter or any other program the repository manages to run
#: sees exactly this. The locale and `PATH`, then what the reaper's one https
#: fetch needs from the operator: the askpass program (see above), a CA bundle
#: and a proxy. `GIT_CEILING_DIRECTORIES` can only narrow discovery and is the
#: operator's one containment lever. The `GIT_TRACE` family is not kept:
#: `GIT_TRACE_CURL` writes request headers. A proxy URL carrying userinfo is
#: kept as it is, so that credential does reach git's children, and bwrap's
#: argv through `namespaced`'s `--setenv`.
#:
#: Where bwrap is unavailable this bounds nothing a deliberate filter wants:
#: it runs as the daemon user and can read the key file, or the scheduler's
#: `/proc/<pid>/environ`, the same as the model's own tools on that shape.
GIT_INHERITED_ENV: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "GIT_ASKPASS",
    "GIT_CEILING_DIRECTORIES",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


def git_env() -> dict[str, str]:
    """The environment for a daemon-side `git`, built from nothing.

    `GIT_INHERITED_ENV` from the daemon's environment, both halves of the git
    policy applied on top. A fresh dict every call, so a caller adding a
    variable of its own cannot edit the daemon's environment.

    Removals happen before the overlay rather than after, which matters only if
    a name ever appears in both — the overlay would then win, which is the
    reading a caller expects of something called an overlay.
    """
    env = {name: os.environ[name] for name in GIT_INHERITED_ENV if name in os.environ}
    for name in GIT_SUBPROCESS_ENV_UNSET:
        env.pop(name, None)
    env.update(GIT_SUBPROCESS_ENV)
    return env


def run_git(
    cwd: Path,
    *args: str,
    timeout: float = 30.0,
    merge_stderr: bool = False,
    on_error: str | None = "",
    scope: Path | None = None,
    network: bool = False,
) -> tuple[int, str]:
    """``(exit_status, output)`` from ``git`` in ``cwd``. Never raises.

    ``GIT_HARDENING`` first, before ``-C``: the repository this runs against is
    model-writable, and a plain ``git`` there executes ``core.fsmonitor``,
    ``diff.external``, a ``gpg.*`` program or a credential program of the
    writer's choosing, as the daemon user. A later ``-c`` beats the
    repository's own value, which is why the overrides lead. What the
    overrides cannot name, a clean filter, runs with :func:`git_env` and so
    with none of the daemon's credentials.

    Bytes are decoded, never rejected. ``text=True`` would raise
    ``UnicodeDecodeError`` — a ``ValueError``, caught by neither ``OSError`` nor
    ``SubprocessError`` — on a repository holding one non-UTF-8 path or commit
    message, and would abort a sweep from inside a helper every caller treats as
    total.

    ``merge_stderr`` appends stderr to stdout, for a caller that reports git's
    own diagnosis to an operator rather than parsing the output.

    ``on_error`` is the text returned beside exit 1 when git could not be run at
    all — a missing binary, a timeout. ``None`` means the exception's own
    message, which is what a caller that surfaces the output wants; the default
    ``""`` is for a caller that parses it and must not be handed prose.

    ``scope`` runs git in :mod:`istota.sandbox.git_namespace`, with that one
    directory bound read-write, because nothing here stops a git directory
    pointing at another repository. ``network`` keeps the network there, for the
    one call that fetches. A bwrap that fails to start reads as a non-zero exit,
    which every caller already treats as unanswered.
    """
    argv = ["git", *GIT_HARDENING, "-C", str(cwd), *args]
    env = git_env()
    try:
        wrapped = None
        if scope is not None:
            from istota.sandbox.git_namespace import namespaced

            wrapped = namespaced(
                argv, scope, cwd, env=env, writable=True, network=network
            )
        proc = subprocess.run(
            wrapped or argv,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return 1, str(exc) if on_error is None else on_error
    out = proc.stdout + proc.stderr if merge_stderr else proc.stdout
    return proc.returncode, out.decode("utf-8", "surrogateescape")
