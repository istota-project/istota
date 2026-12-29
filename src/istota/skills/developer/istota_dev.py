#!/usr/bin/env python3
"""``istota-dev``: the developer skill's repository mechanics, as a program.

Four verbs replace shell recipes the skill body used to ask the model to copy:
``clone`` (the bare clone and its invariants), ``worktree`` (a task worktree),
``show`` (current source from a bare clone) and ``verify-remote`` (the
pre-submission namespace check). Each recipe shipped defects a model retyping
it could make again (ISSUE-125, ISSUE-264, ISSUE-269, ISSUE-291); a program
makes each mistake at most once.

Where it runs. ``setup_env`` copies this file into the task's own directory in
``.developer``, beside the forge wrappers, so it runs as a child of the model's own shell,
inside the sandbox, with the model's own ``git``, credential helper and CONNECT
proxy. It adds no capability the model does not already have. That is why it
is not an ``istota-skill`` verb: a skill CLI runs host-side with the daemon's
network and filesystem view.

Keep it stdlib-only and free of ``istota`` imports: it is run by a bare
``python3`` from a copy outside the package, and ``tests/test_istota_dev.py``
pins both halves of that.

Static inputs come from ``istota-dev.json`` beside the program, written by
``setup_env``, never from the environment. The one per-task input is
``ISTOTA_TASK_ID``.

Every verb prints one JSON object on stdout (``show`` prints the file on
success), git's own output goes to stderr, and the exit code says what
happened:

    0  done
    1  the remote is not the repository named, or is that path on another server
    2  usage error: bad arguments, missing config, repos_dir mismatch, no task id
    3  stop: a credential in repository config or a remote URL
    4  a git command failed
    5  the repository or worktree is not where the verb expected

No verb prints a credential value. Credential findings name the config key,
with any userinfo inside the key itself redacted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_USAGE = 2
EXIT_CREDENTIAL = 3
EXIT_GIT = 4
EXIT_MISSING = 5

CONFIG_NAME = "istota-dev.json"
CONFIG_VERSION = 1
# The names in `istota.sandbox.forge_cli.FORGES`; a test holds them equal.
FORGES = ("gitlab", "github", "gitea")
# Accepted from the caller. Output and the config file say the real name.
FORGE_ALIASES = {"forgejo": "gitea"}

NETWORK_TIMEOUT = 300
LOCAL_TIMEOUT = 60
ERROR_TAIL = 2000

# Forge token prefixes, matched case-sensitively when they appear as a URL's
# username with no password. A copy of `istota.sandbox.git_remote_scrub`'s
# `_TOKEN_PREFIXES`, which this file cannot import; a test holds them equal.
TOKEN_PREFIXES = (
    "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_",
    "glpat-", "gldt-", "glrt-", "glsoat-", "glptt-",
    "glcbt-", "glimt-",
    "ATATT",
    "xoxb-", "xoxp-",
)
# A Gitea or Forgejo token has no prefix. The scrub's rule as well.
_HEX_TOKEN_RE = re.compile(r"[0-9a-f]{40}")

# Inherited git variables that outrank `-C`, so a stray one in the model's
# shell would point every call below at a repository nobody named.
_GIT_ENV_DROP = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
)

_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/?#@\s]*)@")
_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$")
_BOT_DIR_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ORIGIN_REF_RE = re.compile(r"^origin/[A-Za-z0-9._/-]+$")
_OBJECT_ID_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_EXTRAHEADER_RE = re.compile(r"^http\..*extraheader$", re.IGNORECASE)


class Stop(Exception):
    """End the verb with ``code`` and ``payload`` printed as JSON."""

    def __init__(self, code: int, payload: dict) -> None:
        super().__init__(payload.get("error", ""))
        self.code = code
        self.payload = payload


def usage(message: str, **extra: object) -> Stop:
    return Stop(EXIT_USAGE, {"error": message, **extra})


class HelperConfig(NamedTuple):
    repos_dir: Path
    bot_dir: str
    forges: dict  # forge name -> base URL, no trailing slash


class Repo(NamedTuple):
    forge: str | None
    path: str  # namespace/.../project
    bare_dir: Path


class Remote(NamedTuple):
    host: str
    port: int | None  # None for ssh
    path: str


class WorktreeRecord(NamedTuple):
    path: str
    branch: str  # full refname, or "" when detached or bare
    bare: bool


# --------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------

def redact(text: str) -> str:
    """``text`` with the userinfo of every ``scheme://…@`` replaced by ``***``."""
    return _USERINFO_RE.sub(r"\1***@", text)


def _userinfo_is_credential(userinfo: str) -> bool:
    if ":" in userinfo:
        return userinfo.split(":", 1)[1] != ""
    return (userinfo.startswith(TOKEN_PREFIXES)
            or _HEX_TOKEN_RE.fullmatch(userinfo) is not None)


def has_credentialed_url(text: str) -> bool:
    """Whether ``text`` holds a ``scheme://`` URL carrying a secret: a non-empty
    password, or a username shaped like a forge token."""
    for match in _USERINFO_RE.finditer(text):
        if _userinfo_is_credential(match.group(2)):
            return True
    return False


def config_findings(entries: list[tuple[str, str]]) -> list[str]:
    """The keys among ``entries`` that expose a credential, redacted.

    Three rules, the tripwire the skill body used to carry as awk: a
    credentialed URL in the key (``url.<base>.insteadOf``), any
    ``http.*.extraheader``, and a credentialed URL in the value. Stricter than
    `git_remote_scrub` on extraheaders, which it flags whatever the header is:
    this one only stops, it never rewrites.
    """
    found: list[str] = []
    for key, value in entries:
        if has_credentialed_url(key):
            found.append(redact(key))
        elif _EXTRAHEADER_RE.match(key) or has_credentialed_url(value):
            found.append(key)
    return found


def parse_config_list(data: str) -> list[tuple[str, str]]:
    """Entries from ``git config --list -z``: ``key\\nvalue`` records, NUL-ended.

    The NUL form because a value holding a newline would otherwise split into a
    second record of the writer's choosing.
    """
    entries = []
    for record in data.split("\0"):
        if not record:
            continue
        key, _, value = record.partition("\n")
        entries.append((key, value))
    return entries


def credential_findings(bare_dir: Path) -> list[str]:
    out = git(bare_dir, "config", "--list", "--includes", "-z")
    return config_findings(parse_config_list(out))


def _stop_on_credentials(bare_dir: Path, result: dict | None = None) -> None:
    keys = credential_findings(bare_dir)
    if keys:
        payload = dict(result or {})
        payload.update({
            "error": "credential in repository config; do not work in this "
                     "repository, report these keys as a credential to rotate",
            "keys": keys,
            "bare_dir": str(bare_dir),
        })
        raise Stop(EXIT_CREDENTIAL, payload)


# --------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------

def _git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(cwd: Path | None, *args: str, timeout: int = LOCAL_TIMEOUT,
        check: bool = True) -> str:
    """Stdout of ``git -C cwd args``. Raises :class:`Stop` (exit 4) on failure
    when ``check``; returns ``""`` on failure otherwise."""
    argv = ["git"] + (["-C", str(cwd)] if cwd is not None else []) + list(args)
    try:
        proc = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            errors="replace", timeout=timeout, env=_git_env(),
        )
    except subprocess.TimeoutExpired:
        raise Stop(EXIT_GIT, {"error": f"timed out after {timeout}s",
                              "command": [redact(a) for a in argv]})
    except OSError as exc:
        raise Stop(EXIT_GIT, {"error": f"could not run git: {exc.strerror}",
                              "command": [redact(a) for a in argv]})
    if proc.returncode != 0:
        if not check:
            return ""
        raise Stop(EXIT_GIT, {"error": redact(proc.stderr)[-ERROR_TAIL:],
                              "command": [redact(a) for a in argv]})
    if proc.stderr:
        sys.stderr.write(redact(proc.stderr))
    return proc.stdout


def git_ok(cwd: Path, *args: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=LOCAL_TIMEOUT, env=_git_env(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def default_branch(bare_dir: Path) -> str:
    """The default branch ``refs/remotes/origin/HEAD`` names, refreshing it
    first when it does not resolve (absent, or dangling after an upstream
    rename)."""
    if not git_ok(bare_dir, "rev-parse", "-q", "--verify", "refs/remotes/origin/HEAD"):
        git(bare_dir, "remote", "set-head", "origin", "-a", timeout=NETWORK_TIMEOUT,
            check=False)
    ref = git(bare_dir, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False).strip()
    prefix = "refs/remotes/origin/"
    if not ref.startswith(prefix) or ref == prefix or not git_ok(
        bare_dir, "rev-parse", "-q", "--verify", ref
    ):
        raise Stop(EXIT_GIT, {"error": "origin has no default branch",
                              "bare_dir": str(bare_dir)})
    return ref[len(prefix):]


def worktree_records(bare_dir: Path) -> list[WorktreeRecord]:
    """Records from ``git worktree list --porcelain -z``.

    The NUL form for the reason `maintenance/worktree_reaper.py` gives: the
    line form does not quote a newline in a path, so one forges a record.
    """
    data = git(bare_dir, "worktree", "list", "--porcelain", "-z")
    records: list[WorktreeRecord] = []
    path: str | None = None
    branch = ""
    bare = False
    for field in data.split("\0") + [""]:
        if field.startswith("worktree "):
            if path is not None:
                records.append(WorktreeRecord(path, branch, bare))
            path, branch, bare = field[len("worktree "):], "", False
        elif field.startswith("branch "):
            branch = field[len("branch "):]
        elif field == "bare":
            bare = True
        elif field == "" and path is not None:
            records.append(WorktreeRecord(path, branch, bare))
            path, branch, bare = None, "", False
    return records


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------

def default_config_path() -> Path:
    return Path(os.path.abspath(__file__)).parent / CONFIG_NAME


def load_config(path: Path) -> HelperConfig:
    try:
        raw = json.loads(Path(path).read_text())
    except FileNotFoundError:
        raise usage(f"no config file at {path}; the developer skill writes it at task setup")
    except (OSError, ValueError) as exc:
        raise usage(f"unreadable config file {path}: {type(exc).__name__}")
    if not isinstance(raw, dict) or raw.get("version") != CONFIG_VERSION:
        raise usage(f"config file {path} is not version {CONFIG_VERSION}")

    repos_dir = raw.get("repos_dir")
    if not isinstance(repos_dir, str) or not os.path.isabs(repos_dir):
        raise usage("config file has no absolute repos_dir")
    bot_dir = raw.get("bot_dir")
    if not isinstance(bot_dir, str) or not _BOT_DIR_RE.fullmatch(bot_dir):
        raise usage("config file has no valid bot_dir")

    forges: dict = {}
    for name, entry in (raw.get("forges") or {}).items():
        url = entry.get("url") if isinstance(entry, dict) else None
        if name not in FORGES or not isinstance(url, str) or not url:
            raise usage(f"config file has an invalid forge entry {name!r}")
        try:
            parts = urlsplit(url)
        except ValueError:
            raise usage(f"config file has an unparseable {name} URL")
        if "@" in parts.netloc:
            raise Stop(EXIT_CREDENTIAL, {
                "error": f"the configured {name} URL carries userinfo; refusing "
                         "to use it. Report it as a credential to rotate",
            })
        forges[name] = url.rstrip("/")

    env_dir = os.environ.get("DEVELOPER_REPOS_DIR")
    if env_dir and os.path.normpath(env_dir) != os.path.normpath(repos_dir):
        raise usage("DEVELOPER_REPOS_DIR differs from the config file's repos_dir",
                    config_repos_dir=repos_dir, env_repos_dir=env_dir)
    return HelperConfig(Path(repos_dir), bot_dir, forges)


def _validate_repo_path(path: str) -> str:
    components = path.split("/")
    if len(components) < 2:
        raise usage(f"repository must be <namespace>/<project>, got {path!r}")
    for part in components:
        if (not part or part in (".", "..") or part.startswith("-")
                or not _COMPONENT_RE.fullmatch(part)):
            raise usage(f"invalid repository path component {part!r} in {path!r}")
    # Any component, not only the last: `group/sub.git/x` would nest a clone
    # inside another bare clone, where the reaper and the scrub stop walking.
    if any(part.endswith(".git") for part in components):
        raise usage(f"no path component may end in .git, got {path!r}")
    return path


def forge_name(value: str) -> str:
    return FORGE_ALIASES.get(value, value)


def parse_repo(arg: str, forge: str | None, cfg: HelperConfig,
               need_forge: bool = True) -> Repo:
    """``<forge>:<namespace>/<project>`` or ``<namespace>/<project>`` with
    ``--forge``. With neither, the single configured forge."""
    named = None
    path = arg
    head, sep, tail = arg.partition(":")
    if sep:
        named, path = forge_name(head), tail
    if named is not None and forge is not None and named != forge:
        raise usage(f"{arg!r} names forge {named!r} but --forge is {forge!r}")
    chosen = named or forge
    if chosen is not None and chosen not in FORGES:
        raise usage(f"unknown forge {chosen!r}; use one of {', '.join(FORGES)}")
    path = _validate_repo_path(path)

    if need_forge:
        if chosen is None:
            if len(cfg.forges) != 1:
                raise usage("say which forge: <forge>:<namespace>/<project> or --forge",
                            configured=sorted(cfg.forges))
            chosen = next(iter(cfg.forges))
        elif chosen not in cfg.forges:
            raise usage(f"forge {chosen!r} is not configured on this deployment",
                        configured=sorted(cfg.forges))
    if chosen == "gitea" and path.count("/") != 1:
        raise usage(f"a gitea repository is <owner>/<repo>, got {path!r}")

    namespace, _, project = path.rpartition("/")
    bare_dir = cfg.repos_dir / namespace / f"{project}.git"
    return Repo(chosen, path, bare_dir)


def task_id() -> str:
    value = os.environ.get("ISTOTA_TASK_ID", "")
    if not value.isdigit() or int(value) <= 0:
        raise usage("ISTOTA_TASK_ID is missing or not a task id")
    return str(int(value))


# --------------------------------------------------------------------------
# Verbs
# --------------------------------------------------------------------------

def _clone_url(repo: Repo, cfg: HelperConfig) -> str:
    return f"{cfg.forges[repo.forge]}/{repo.path}.git"


def _move_origin(repo: Repo, cfg: HelperConfig) -> None:
    """Point the clone at the named forge. Its branches and worktrees stay."""
    bare, url = repo.bare_dir, _clone_url(repo, cfg)
    # Before anything changes, so a wrong name leaves the clone as it was.
    git(bare, "ls-remote", "--heads", url, timeout=NETWORK_TIMEOUT)
    git(bare, "remote", "set-url", "origin", url)
    git(bare, "config", "--unset-all", "remote.origin.pushurl", check=False)
    # The old server's default branch. `default_branch` asks the new one.
    git(bare, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD", check=False)


def cmd_clone(args: argparse.Namespace, cfg: HelperConfig) -> dict:
    repo = parse_repo(args.repo, args.forge, cfg)
    bare = repo.bare_dir
    fresh = False
    if not bare.exists():
        bare.parent.mkdir(parents=True, exist_ok=True)
        git(None, "clone", "--bare", _clone_url(repo, cfg), str(bare), timeout=NETWORK_TIMEOUT)
        fresh = True
    else:
        # Read-only and local, so it costs nothing ahead of the fetch: a planted
        # credential is a common reason a fetch fails, and exit 4 there would
        # send the model to `git config --list` to find out why.
        _stop_on_credentials(bare)
        try:
            _stop_on_another_server(repo, cfg)
        except Stop:
            if not args.moved:
                raise
            _move_origin(repo, cfg)

    # ISSUE-623: every run, not only on clone day. `clone --bare` writes no
    # refspec, so a clone interrupted before this line fetches no
    # refs/remotes/origin/* and every later run stopped at exit 4.
    # The value pattern replaces only this line, or adds it: a plain set
    # refuses (exit 5) on a clone carrying a second refspec, such as one for
    # merge-request heads.
    git(bare, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*",
        r"^\+refs/heads/\*:refs/remotes/origin/\*$")
    git(bare, "fetch", "origin", "--prune", timeout=NETWORK_TIMEOUT)
    # ISSUE-291: core.hooksPath is per-clone config; without it a repository's
    # committed hooks never run in the worktrees cut from this clone.
    git(bare, "config", "core.hooksPath", ".githooks")

    default = default_branch(bare)
    # ISSUE-269: `worktree add -b` aborts on a HEAD outside refs/heads/.
    head = git(bare, "symbolic-ref", "-q", "HEAD", check=False).strip()
    if head != f"refs/heads/{default}":
        git(bare, "symbolic-ref", "HEAD", f"refs/heads/{default}")

    # ISSUE-125: clone-day refs/heads/* never move again, so a local `main`
    # silently returns stale source. Every local head is a fossil only on
    # clone day; later refs/heads/ also holds task branches, one of which may
    # be the only copy of its work.
    if fresh:
        heads = git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/").split()
        candidates = [h[len("refs/heads/"):] for h in heads]
    else:
        candidates = [default]
    checked_out = {r.branch for r in worktree_records(bare) if r.branch}
    removed = []
    for name in candidates:
        ref = f"refs/heads/{name}"
        if ref in checked_out or not git_ok(bare, "rev-parse", "-q", "--verify", ref):
            continue
        git(bare, "update-ref", "-d", ref)
        removed.append(name)

    result = {
        "bare_dir": str(bare),
        "default_branch": default,
        "fresh": fresh,
        "fossils_removed": removed,
        "hooks_path": ".githooks",
    }
    _stop_on_credentials(bare, result)
    return result


def _same_path(a: str | Path, b: str | Path) -> bool:
    return os.path.realpath(str(a)) == os.path.realpath(str(b))


def cmd_worktree(args: argparse.Namespace, cfg: HelperConfig) -> dict:
    repo = parse_repo(args.repo, args.forge, cfg, need_forge=False)
    tid = task_id()
    slug = args.slug
    if not _SLUG_RE.fullmatch(slug):
        raise usage("slug must be lowercase [a-z0-9-], 1 to 48 characters, "
                    "no leading or trailing '-'", slug=slug)
    base = args.base
    if base is not None and (not _ORIGIN_REF_RE.fullmatch(base) or ".." in base):
        raise usage("--base must be origin/<branch>; a bare clone has no "
                    "maintained local branches", base=base)

    bare = repo.bare_dir
    if not bare.is_dir():
        raise Stop(EXIT_MISSING, {"error": f"no bare clone at {bare}",
                                  "hint": "run istota-dev clone first"})

    _stop_on_credentials(bare)
    _stop_on_another_server(repo, cfg)
    git(bare, "fetch", "origin", "--prune", timeout=NETWORK_TIMEOUT)
    _stop_on_credentials(bare)

    branch = f"{cfg.bot_dir}/{tid}-{slug}"
    namespace, _, project = repo.path.rpartition("/")
    work_dir = cfg.repos_dir / namespace / f"{project}--{cfg.bot_dir}-{tid}-{slug}"

    existing = False
    if os.path.lexists(work_dir):
        ours = [
            r for r in worktree_records(bare)
            if _same_path(r.path, work_dir) and r.branch == f"refs/heads/{branch}"
        ]
        if not ours or not work_dir.is_dir():
            raise Stop(EXIT_MISSING, {
                "error": f"{work_dir} exists and is not the worktree of {branch}",
                "work_dir": str(work_dir),
            })
        existing = True
        # This call's base says nothing about the one the worktree was cut
        # from, so an existing worktree reports none.
        base = None
    else:
        if base is None:
            base = f"origin/{default_branch(bare)}"
        git(bare, "worktree", "add", "-b", branch, str(work_dir), base)

    agents_file = None
    for name in ("AGENTS.md", "CLAUDE.md"):
        if (work_dir / name).is_file():
            agents_file = name
            break
    return {
        "work_dir": str(work_dir),
        "branch": branch,
        "base": base,
        "existing": existing,
        "agents_file": agents_file,
    }


def cmd_show(args: argparse.Namespace, cfg: HelperConfig) -> None:
    repo = parse_repo(args.repo, args.forge, cfg, need_forge=False)
    ref = args.ref
    if not ((_ORIGIN_REF_RE.fullmatch(ref) and ".." not in ref) or _OBJECT_ID_RE.fullmatch(ref)):
        raise usage("--ref must be origin/<branch> or an object id; a local "
                    "branch name in a bare clone is a stale clone-day copy", ref=ref)
    if not args.path or args.path.startswith("/"):
        raise usage("path must be relative to the repository root", path=args.path)
    bare = repo.bare_dir
    if not bare.is_dir():
        raise Stop(EXIT_MISSING, {"error": f"no bare clone at {bare}",
                                  "hint": "run istota-dev clone first"})
    _stop_on_another_server(repo, cfg)
    git(bare, "fetch", "-q", "origin", timeout=NETWORK_TIMEOUT)
    argv = ["git", "-C", str(bare), "show", f"{ref}:{args.path}"]
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=LOCAL_TIMEOUT, env=_git_env())
    except subprocess.TimeoutExpired:
        raise Stop(EXIT_GIT, {"error": f"timed out after {LOCAL_TIMEOUT}s", "command": argv})
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace")
        raise Stop(EXIT_GIT, {"error": redact(stderr)[-ERROR_TAIL:], "command": argv})
    sys.stdout.flush()
    sys.stdout.buffer.write(proc.stdout)
    sys.stdout.flush()


def _parse_remote(url: str) -> tuple[Remote, str] | None:
    """The remote a URL names and the URL's userinfo, scp-style included."""
    if "://" in url:
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            port = parts.port if parts.scheme in ("http", "https") else None
            if parts.scheme in ("http", "https") and port in (None, 80):
                port = 443
        except ValueError:
            return None
        userinfo = parts.netloc.rpartition("@")[0] if "@" in parts.netloc else ""
        return Remote(host, port, parts.path), userinfo
    # No `@` past the user part: `user:secret@host:path` must not parse with
    # the secret inside a path that a mismatch would then print.
    match = re.fullmatch(r"(?:([^@/:]+)@)?([^:/@]+):([^@]+)", url)
    if not match:
        return None
    return Remote(match.group(2).lower(), None, "/" + match.group(3)), match.group(1) or ""


def _parse_origin_url(url: str, label: str = "origin URL") -> Remote:
    """The remote an origin URL names, stopping on a credential in it."""
    parsed = _parse_remote(url)
    if parsed is None and "@" in url:
        raise Stop(EXIT_CREDENTIAL, {"error": "origin URL holds userinfo in an unrecognised "
                                              "form; treat it as a credential to rotate"})
    if parsed is None:
        raise Stop(EXIT_GIT, {"error": f"could not parse the {label}"})
    remote, userinfo = parsed
    if userinfo and _userinfo_is_credential(userinfo):
        raise Stop(EXIT_CREDENTIAL, {"error": "credential embedded in the origin URL; "
                                              "report it as a credential to rotate"})
    return remote


def _repo_paths(remote: Remote, cfg: HelperConfig) -> dict[str, str]:
    """The repository path of ``remote`` under each configured forge that serves it.

    A forge below a path of another's address is the one meant there.
    """
    found: dict[str, tuple[int, str]] = {}
    for name, base_url in cfg.forges.items():
        parsed = _parse_remote(base_url)
        if parsed is None:
            continue
        base = parsed[0]
        if base.host != remote.host:
            continue
        # An ssh remote has no web port to compare.
        if remote.port is not None and remote.port != base.port:
            continue
        prefix = base.path.rstrip("/")
        if prefix and not remote.path.startswith(prefix + "/"):
            continue
        found[name] = len(prefix), _repo_path(remote.path[len(prefix):])
    longest = max((length for length, _ in found.values()), default=0)
    return {name: path for name, (length, path) in found.items() if length == longest}


def _repo_path(path: str) -> str:
    path = path.strip("/")
    return path[: -len(".git")] if path.endswith(".git") else path


def _match_remote(remote: Remote, cfg: HelperConfig) -> tuple[str | None, str]:
    """``(forge, "path")`` for a remote; forge is ``None`` when no configured
    forge serves it."""
    for name, path in _repo_paths(remote, cfg).items():
        return name, path
    return None, _repo_path(remote.path)


def _stop_on_another_server(repo: Repo, cfg: HelperConfig) -> None:
    """The clone's directory is its path alone, so a clone of the same path on
    another server is in the same place (ISSUE-1548)."""
    if repo.forge is None:
        return
    url = git(repo.bare_dir, "remote", "get-url", "origin", check=False).strip()
    parsed = _parse_remote(url)
    if parsed is None:
        return
    remote = parsed[0]
    serving = _repo_paths(remote, cfg)
    configured = repo.forge in cfg.forges
    if repo.forge in serving or (not configured and not serving):
        return
    # git's own `insteadOf` can send the configured address elsewhere.
    if configured and url == git(
        repo.bare_dir, "ls-remote", "--get-url", _clone_url(repo, cfg), check=False
    ).strip():
        return
    actual, path = _match_remote(remote, cfg)
    wanted = f"{repo.forge}:{repo.path}"
    payload = {
        "error": f"the clone here is not from the configured address of {repo.forge}; "
                 "nothing was changed",
        "remote": f"{remote.host}/{path}",
        "forge": actual,
        "expected": wanted,
        "bare_dir": str(repo.bare_dir),
    }
    if configured:
        payload["hint"] = ("ask the user whether the repository moved, and only then run "
                           "to_move_it. Two repositories with one path cannot both be cloned")
        payload["to_move_it"] = f"istota-dev clone {wanted} --moved"
    else:
        payload["hint"] = f"no address is configured for {repo.forge}"
    raise Stop(EXIT_MISMATCH, payload)


def cmd_verify_remote(args: argparse.Namespace, cfg: HelperConfig) -> tuple[int, dict]:
    wanted = parse_repo(args.expected, None, cfg, need_forge=False)
    expected = f"{wanted.forge}:{wanted.path}" if wanted.forge else wanted.path
    cwd = Path.cwd()
    fetch_url = git(cwd, "remote", "get-url", "origin").strip()
    # ISSUE-622: `git push` goes to `remote.origin.pushurl` (and through
    # `pushInsteadOf`) when set; with neither this returns the fetch URL.
    push_urls = git(cwd, "remote", "get-url", "--push", "--all", "origin").splitlines()
    # Every URL is parsed before any is compared, and a credential in any of
    # them outranks both a mismatch and an unparseable URL in another.
    labelled = [(fetch_url, "origin URL")] + [(u, "origin push URL") for u in push_urls]
    parsed = []
    failures = []
    for url, label in labelled:
        try:
            parsed.append(_parse_origin_url(url, label))
        except Stop as stop:
            failures.append(stop)
    if failures:
        raise next((s for s in failures if s.code == EXIT_CREDENTIAL), failures[0])

    def is_wanted(origin: Remote) -> bool:
        paths = _repo_paths(origin, cfg)
        if wanted.forge:
            return paths.get(wanted.forge) == wanted.path
        return wanted.path in paths.values()

    forge, path = _match_remote(parsed[0], cfg)
    remote = f"{parsed[0].host}/{path}"
    if not is_wanted(parsed[0]):
        return EXIT_MISMATCH, {
            "error": "origin does not match the expected repository",
            "remote": remote,
            "expected": expected,
            "forge": forge,
        }
    for push in parsed[1:]:
        push_forge, push_path = _match_remote(push, cfg)
        if not is_wanted(push):
            return EXIT_MISMATCH, {
                "error": "origin's push URL does not match the expected repository",
                "remote": remote,
                "push_remote": f"{push.host}/{push_path}",
                "expected": expected,
                "forge": push_forge,
            }
    return EXIT_OK, {"remote": remote, "forge": wanted.forge or forge}


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # type: ignore[override]
        raise usage(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="istota-dev", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="verb", parser_class=_Parser)

    p = sub.add_parser("clone", help="bare-clone a repository, or bring one up to date")
    p.add_argument("repo")
    p.add_argument("--forge", type=forge_name, choices=FORGES)
    p.add_argument("--moved", action="store_true",
                   help="the repository moved: point an older clone at this server")

    p = sub.add_parser("worktree", help="cut this task's worktree")
    p.add_argument("repo")
    p.add_argument("slug")
    p.add_argument("--forge", type=forge_name, choices=FORGES)
    p.add_argument("--base")

    p = sub.add_parser("show", help="print current source from a bare clone")
    p.add_argument("repo")
    p.add_argument("path")
    p.add_argument("--ref", default="origin/HEAD")
    p.add_argument("--forge", type=forge_name, choices=FORGES)

    p = sub.add_parser("verify-remote", help="check this worktree's origin")
    p.add_argument("expected")
    return parser


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None, *, config_path: Path | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
        if args.verb is None:
            raise usage("name a verb: clone, worktree, show, verify-remote")
        cfg = load_config(config_path or default_config_path())
        if args.verb == "clone":
            _emit(cmd_clone(args, cfg))
            return EXIT_OK
        if args.verb == "worktree":
            _emit(cmd_worktree(args, cfg))
            return EXIT_OK
        if args.verb == "show":
            cmd_show(args, cfg)
            return EXIT_OK
        code, payload = cmd_verify_remote(args, cfg)
        _emit(payload)
        return code
    except Stop as stop:
        _emit(stop.payload)
        return stop.code
    except Exception as exc:  # noqa: BLE001 - the contract is JSON on stdout
        traceback.print_exc(file=sys.stderr)
        _emit({"error": f"internal: {type(exc).__name__}"})
        return EXIT_GIT


if __name__ == "__main__":
    sys.exit(main())
